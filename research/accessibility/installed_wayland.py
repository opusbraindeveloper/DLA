"""Exercise the installed DLA on a private Wayland compositor."""
import argparse
from contextlib import ExitStack, closing
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from installed_orca_late import BINARY, OPEN_LABEL, SOURCE_LABEL, digest, find_control, owned_accessible_application, package_identity
from registry_timing import BUS, BUS_OBJECT, call, spawn, start_registry
from renderer_timing import display, wait


PUBLIC_SAMPLE = 'https://mdn.github.io/learning-area/html/multimedia-and-embedding/video-and-audio-content/rabbit320.webm'
PUBLIC_SAMPLE_SHA256 = '074b046f0832c1c262a7a3e015b042092fa226b1550b83a7d14cca9025d34e1e'
PUBLIC_SAMPLE_SIZE = 330618
GITHUB_RELEASE = 'https://github.com/astral-sh/uv/releases/tag/0.13.9'
GITHUB_ASSET = 'uv-x86_64-unknown-linux-gnu.tar.gz'
GITHUB_ASSET_SIZE = 17068176
GITHUB_ASSET_SHA256 = 'a7fbaff2b9a271d85c1bdb540941090fd1ce011797b4abeb48e4dcd39c2471d5'
GITHUB_ASSET_ID = '758513954'
GITHUB_ASSET_COUNT = 42
COMMONS_CATEGORY = 'https://commons.wikimedia.org/wiki/Category:Apollo_11'
COMMONS_IMAGE = '1969-Apollo-11-Saturn-V-Launch-Pad-Camera-4.gif'
COMMONS_SIZE = 6142052
COMMONS_SHA1 = 'cd5b8811fb57f9cc2100b30a8084ddbc5f258587'
COMMONS_SHA256 = 'c2cb230dc1ea4eb3b254ff1fba17be248baa3ddcde1744b5e68335cec6361f55'
COMMONS_SOURCE_ID = '182741095:' + COMMONS_SHA1
COMMONS_IMAGE_COUNT = 133
DROPBOX_FILE = 'billboard-2.0.1-mirex.tar.gz'
DROPBOX_LINK = 'https://www.dropbox.com/s/fg8lvy79o7etiyc/' + DROPBOX_FILE
DROPBOX_SIZE = 1297692
DROPBOX_MD5 = '97e5754699f3b45aa5cc70d8a7611c54'
DROPBOX_SHA256 = 'de28351031ba00d568ca6ab26fdbb42603541f44ff39728c2215f3536b5f37dd'
DROPBOX_MODERN_LINK = 'https://www.dropbox.com/scl/fi/2c0mvrmhuj0pxs09ggi3v/data.csv'
DROPBOX_MODERN_QUERY = '?rlkey=3vkyl3legz0j67bh88zr8pgfo&dl=0'
DROPBOX_MODERN_SHA256 = '55793aa6e7f07eca2a068eedcfbaebb5dd5d6fa7ba63c29f3c75ded550abf39c'
RSS_VECTORS = {
    'audio': (
        'https://wwws.loc.gov/podcasts/digitalpreservation/digitalpreservation.xml',
        'Chris Greer, Office of Science and Technology Policy, Executive Office of the President of the United States.mp3',
        16, 21876083, 21876736, '070f8199de1e052c324058c7f0399b57875dc1fc3d9dc07aea1314f024c4e9ed',
    ),
    'video': (
        'https://media.ccc.de/c/eh22/podcast/mp4-lq.xml', 'Closing (eh22).mp4',
        27, 41662463082496, 39732421, 'a9ed48d9539f90915dbb41a90781581d5639cd3be047a07ad898852629f17a4f',
    ),
}
REBOOT_PROFILE = Path(os.environ.get("DLA_REBOOT_PROFILE") or (Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "dla-reboot-profile"))
LIFECYCLE_GALLERY_PROFILE = Path(os.environ.get('DLA_LIFECYCLE_PROFILE', str(Path.home() / 'dla-upgrade-gallery')))
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


def exercise(private, stack, public_download=False, recovery_interface=None, network_control=None,
             reboot_phase=None, public_dash=False, runtime_inventory=False, public_github=False,
             public_commons=False, public_dropbox=False, public_dropbox_modern=False, public_rss=None,
             native_reports=False, library_redownload=False, native_tree=False, destination_control=None,
             public_youtube=False, public_gallery=None, lifecycle_gallery=None, gallery_runtime=None):
    public_dropbox = public_dropbox or public_dropbox_modern
    public_download = any((public_download, public_github, public_commons, public_dropbox, public_rss,
                           library_redownload))
    expected_inventory_count = None
    minimum_prefix = 128 * 1024
    if public_github:
        url, filename, size, sha = GITHUB_RELEASE, GITHUB_ASSET, GITHUB_ASSET_SIZE, GITHUB_ASSET_SHA256
        expected_inventory_count = GITHUB_ASSET_COUNT
        minimum_prefix = 4 * 1024 * 1024
    elif public_commons:
        url, filename, size, sha = COMMONS_CATEGORY, COMMONS_IMAGE, COMMONS_SIZE, COMMONS_SHA256
        expected_inventory_count = COMMONS_IMAGE_COUNT
        minimum_prefix = 1024 * 1024
    elif public_dropbox_modern:
        url, filename = DROPBOX_MODERN_LINK + DROPBOX_MODERN_QUERY, 'data.csv'
        size, sha = 434, DROPBOX_MODERN_SHA256
    elif public_dropbox:
        url, filename, size, sha = DROPBOX_LINK, DROPBOX_FILE, DROPBOX_SIZE, DROPBOX_SHA256
        minimum_prefix = 256 * 1024
    elif public_rss:
        feed, filename, expected_inventory_count, estimate, size, sha = RSS_VECTORS[public_rss]
        url = 'rss+' + feed
        minimum_prefix = 4 * 1024 * 1024
    else:
        url, filename, size, sha = PUBLIC_SAMPLE, 'rabbit320.webm', PUBLIC_SAMPLE_SIZE, PUBLIC_SAMPLE_SHA256
    profile = REBOOT_PROFILE if reboot_phase else LIFECYCLE_GALLERY_PROFILE if lifecycle_gallery else private
    if profile != private and (not profile.is_dir() or profile.resolve() != profile or profile.stat().st_uid != os.getuid()):
        raise RuntimeError('Persistent test profile must be provisioned by the VM runner')
    (private / 'runtime').mkdir(mode=0o700)
    if reboot_phase != 'resume' and lifecycle_gallery != 'after-upgrade':
        for name in ('config', 'data', 'cache', 'destination'):
            (profile / name).mkdir(mode=0o700)
    for name in ('DISPLAY', 'XAUTHORITY', 'WAYLAND_SOCKET', 'LD_PRELOAD', 'LD_LIBRARY_PATH',
                 'GI_TYPELIB_PATH', 'WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS'):
        os.environ.pop(name, None)
    os.environ.update(XDG_RUNTIME_DIR=str(private / 'runtime'), XDG_CONFIG_HOME=str(profile / 'config'),
                      XDG_DATA_HOME=str(profile / 'data'), XDG_CACHE_HOME=str(profile / 'cache'),
                      GDK_BACKEND='wayland', WAYLAND_DISPLAY='dla-wayland', GTK_A11Y='always',
                      NO_AT_BRIDGE='0', GSETTINGS_BACKEND='memory', LANGUAGE='en', LC_ALL='C.UTF-8')
    if native_reports or public_youtube or gallery_runtime:
        # A retiring renderer may still write Mesa's cache during temporary-profile cleanup.
        os.environ['MESA_SHADER_CACHE_DISABLE'] = 'true'
    address, connection = start_registry(stack, private)
    os.environ.update(AT_SPI_BUS_ADDRESS=address, DBUS_SESSION_BUS_ADDRESS=address)
    # Give Weston an input seat while keeping the application on Wayland only.
    compositor_env = display(stack, private)
    weston = spawn(stack, ['weston', '--backend=x11-backend.so', '--use-pixman', '--no-config',
                           '--width=1100', '--height=780', '--socket=dla-wayland',
                           '--log=' + str(private / 'weston.log')],
                   env=compositor_env)
    socket_path = private / 'runtime/dla-wayland'
    wait(lambda: socket_path.is_socket() or weston.poll() is not None, 15, 'Weston socket')
    if weston.poll() is not None:
        raise RuntimeError('Weston exited before exposing its Wayland socket')
    protocol = subprocess.check_output(['wayland-info'], text=True, timeout=7)
    if 'xdg_wm_base' not in protocol or 'wl_seat' not in protocol:
        raise RuntimeError('Private Wayland compositor did not offer a desktop shell and input seat')

    report_log = private / 'native-reports-stderr.log'
    report_stderr = stack.enter_context(report_log.open('w')) if native_reports else None

    def launch():
        launcher = Path('/usr/bin/downloadanything')
        if launcher.resolve() != BINARY:
            raise RuntimeError('Installed launcher does not resolve to the verified executable')
        args = [str(launcher)]
        if gallery_runtime:
            args.extend(('--gallery-runtime', str(gallery_runtime)))
        if public_dash:
            args.append('--enable-supervised-dash')
        if native_reports:
            from installed_reports import PORT
            args.extend(('--port', str(PORT)))
        process = spawn(stack, args, start_new_session=True, stderr=report_stderr)
        application, atspi = owned_accessible_application(process.pid, None)
        names = lambda: call(connection, BUS, BUS_OBJECT, 'ListNames')[0]
        wait(lambda: any('.Sandboxed.WebProcess-' in name for name in names()), 15, 'sandboxed renderer')
        return process, application, atspi

    def control(application, atspi, name, role, *, prefix=False, scroll=False, sensitive=False, max_nodes=700):
        names = (name,) if isinstance(name, str) else name
        def lookup():
            app = application()
            if app is not None:
                for label in names:
                    state = atspi.StateType.SENSITIVE if sensitive else None
                    item = find_control(app, atspi, label, role, state=state, prefix=prefix,
                                        showing=not scroll, max_nodes=max_nodes)
                    if item:
                        if scroll and not item.get_state_set().contains(atspi.StateType.SHOWING):
                            component = item.get_component_iface()
                            if component:
                                component.scroll_to(atspi.ScrollType.ANYWHERE)
                        return item
        return wait(lookup, 12, name)

    def settings(application, atspi):
        locate = partial(control, application, atspi)
        if not locate('Settings', atspi.Role.TOGGLE_BUTTON).get_action_iface().do_action(0):
            raise RuntimeError('Settings action failed')
        return (locate('Default destination folder', atspi.Role.ENTRY, scroll=True),
                locate('Save preferences', atspi.Role.PUSH_BUTTON, scroll=True))

    def text(atspi, entry):
        interface = entry.get_text_iface()
        return atspi.Text.get_text(interface, 0, atspi.Text.get_character_count(interface))

    def focus_input(entry):
        # Weston receives these keys on its private X11 backend and delivers them to DLA over Wayland.
        tree = subprocess.check_output(['xwininfo', '-root', '-tree'], env=compositor_env, text=True, timeout=5)
        windows = re.findall(r'^\s+(0x[0-9a-f]+) "Weston Compositor[^"\n]*"', tree, re.MULTILINE)
        if len(windows) != 1:
            raise RuntimeError('Expected exactly one Weston window on the owned X11 display')
        run = partial(subprocess.run, env=compositor_env, cwd=Path(__file__).parent, check=True, timeout=12)
        run([sys.executable, '-B', '-c',
             'import sys; from nested_x import focus_owned_nested_window; focus_owned_nested_window(int(sys.argv[1], 16))',
             windows[0]])
        if not entry.get_component_iface().grab_focus():
            raise RuntimeError('Could not focus the input field')
        return run

    def choose_keys(entry, *keys):
        run = focus_input(entry)
        run([sys.executable, '-B', '-c', 'import sys; from nested_x import press_nested_key\n'
             'for key in sys.argv[1:]: press_nested_key(key)', *keys])

    def move_to_last_option(entry):
        choose_keys(entry, 'End')

    def type_text(entry, value):
        run = focus_input(entry)
        run([sys.executable, '-B', '-c',
             "import sys; from nested_x import press_nested_key\n"
             "press_nested_key('a', ('Control_L',))\n"
             "for character in sys.argv[1]:\n"
             "    keys = {'/': 'slash', '-': 'minus', '_': 'minus', '.': 'period', ':': 'semicolon', '?': 'slash', '=': 'equal', '&': '7', '+': 'equal', '\\n': 'Return'}\n"
             "    key = keys.get(character, character.lower())\n"
             "    press_nested_key(key, ('Shift_L',) if character in '_:?&+' or character.isupper() else ())",
             value])

    def renderer_shutdown():
        wait(lambda: not any('.Sandboxed.WebProcess-' in name for name in
                             call(connection, BUS, BUS_OBJECT, 'ListNames')[0]), 10, 'renderer shutdown')

    def close(process):
        process.terminate()
        if process.wait(timeout=10) != 0:
            raise RuntimeError('Installed DLA did not close cleanly')
        renderer_shutdown()

    db_path = profile / 'data/dla/tasks.db'
    if destination_control:
        from installed_destination import DESTINATION, recover
    target = str(DESTINATION if destination_control else profile / 'destination')

    def saved_preference():
        with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
            row = db.execute("SELECT value FROM preferences WHERE key='default_destination'").fetchone()
            return row is not None and json.loads(row[0]) == target

    transfer = dash = reports = tree = youtube = gallery = None
    if reboot_phase != 'resume':
        process, application, atspi = launch()
    if native_tree:
        from installed_large_tree import exercise as exercise_tree, seed_profile, selected as fixture_selected
        close(process)
        seed_profile(db_path, target)
        process, application, atspi = launch()
        tree = exercise_tree(partial(control, application, atspi, max_nodes=3500), atspi, wait, db_path)
    elif native_reports:
        from installed_reports import exercise as exercise_reports, reset_loopback_request
        reports = exercise_reports(application, atspi, partial(control, application, atspi),
                                   type_text, text, db_path, target)
        reports['tcp_reset_after_partial_request'] = True
        reports['subsequent_request_http_status'] = reset_loopback_request()
    elif public_youtube:
        from installed_youtube import exercise as exercise_youtube
        youtube = exercise_youtube(partial(control, application, atspi), atspi, type_text, text,
                                   choose_keys, wait, db_path, target, mode=public_youtube)
    elif public_gallery:
        if lifecycle_gallery == 'after-upgrade':
            from installed_gallery import completed
            gallery = completed(db_path, target, public_gallery['files'])
            if gallery is None:
                raise RuntimeError('The gallery created by the prior version is unavailable after upgrading')
        else:
            from installed_gallery import exercise as exercise_gallery
            gallery = exercise_gallery(application, partial(control, application, atspi), atspi, type_text, text,
                                       wait, db_path, target, public_gallery)
    elif public_dash:
        from installed_dash import exercise as exercise_dash
        def dash_control(*args, **kwargs):
            return control(application, atspi, *args, **kwargs)

        def restart_dash(snapshot):
            nonlocal process, application, atspi
            if os.getpgid(process.pid) != process.pid:
                raise RuntimeError('DLA is not in the process group created for this test')
            os.killpg(process.pid, signal.SIGSTOP)
            try:
                retained = snapshot()
            finally:
                os.killpg(process.pid, signal.SIGKILL)
            if process.wait(timeout=10) != -signal.SIGKILL:
                raise RuntimeError('DLA did not exit from the requested interruption')
            renderer_shutdown()
            if retained != snapshot():
                raise RuntimeError('Durable DASH resources changed before relaunch')
            process, application, atspi = launch()
            return retained, {'signal': 'SIGKILL', 'completed_resources_intact_before_relaunch': True}

        capture_runtime = None
        if runtime_inventory:
            from installed_dash_runtime import observe
            capture_runtime = partial(observe, process, BINARY)
        dash = exercise_dash(dash_control, atspi, type_text, text, move_to_last_option, db_path, target,
                             restart=restart_dash if recovery_interface else None, capture_runtime=capture_runtime)
    elif public_download:
        def activate(name, role, **options):
            if not control(application, atspi, name, role, sensitive=True, **options).get_action_iface().do_action(0):
                raise RuntimeError(f'Could not activate {name}')

        def file_record(source_url=url):
            with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
                db.row_factory = sqlite3.Row
                return db.execute('SELECT files.*, jobs.index_complete, jobs.state job_state, jobs.error job_error, '
                                  'jobs.destination job_destination, jobs.name job_name '
                                  'FROM files JOIN jobs ON jobs.id=files.job_id '
                                  'WHERE jobs.source=? AND files.path=?', (source_url, filename)).fetchone()

        def save_source(source_url):
            activate(OPEN_LABEL, atspi.Role.PUSH_BUTTON)
            source = control(application, atspi, SOURCE_LABEL, atspi.Role.ENTRY)
            type_text(source, source_url)
            wait(lambda: text(atspi, source) == source_url, 5, 'public HTTPS URL typed through Wayland')
            destination = control(application, atspi, 'Destination folder', atspi.Role.ENTRY, scroll=True)
            type_text(destination, target)
            wait(lambda: text(atspi, destination) == target, 5, 'project destination typed through Wayland')
            activate('Save source', atspi.Role.PUSH_BUTTON)
            return wait(lambda: (row := file_record(source_url)) and row['index_complete'] and row,
                        35, 'public HTTPS inventory')

        def paths_for(row):
            folder = Path(row['job_destination']).resolve(strict=True)
            project_prefix = 'Drive-' if public_github else 'DLA-'
            if folder.parent != Path(target) or folder.name != project_prefix + row['job_id'][:12]:
                raise RuntimeError('DLA chose a project directory outside the requested destination')
            return folder / filename, folder / f'.gdd-{row["id"]}.part'

        def inspect_checkpoint(row, part, published, expected_state, expected_job='running'):
            offset = row['bytes']
            strong_etag = row['etag'] if re.fullmatch(r'"[^"\r\n]+"', row['etag'] or '') else None
            valid_validator = not strong_etag if public_dropbox else (
                strong_etag or (public_commons and row['source_id'] == COMMONS_SOURCE_ID))
            if (row['state'] != expected_state or not (minimum_prefix <= offset < size)
                    or row['job_state'] != expected_job or published.exists()
                    or not valid_validator):
                raise RuntimeError('Interruption did not leave the expected unpublished checkpoint')
            staged = part.stat()
            with part.open('rb') as stream:
                prefix = stream.read(offset)
            if (len(prefix) != offset or offset > staged.st_size or staged.st_size >= size
                    or hashlib.sha256(prefix).hexdigest() != row['prefix_hash']):
                raise RuntimeError('Staged data does not contain the durable prefix recorded in SQLite')
            return staged, {'durable_prefix_bytes': offset, 'durable_prefix_sha256': row['prefix_hash'],
                            'staged_bytes_at_interruption': staged.st_size, 'strong_etag': strong_etag}

        if recovery_interface:
            rx_counter = Path('/sys/class/net') / recovery_interface / 'statistics/rx_bytes'

            def receive_count():
                return int(rx_counter.read_text())

        checkpoint = None
        reboot_checkpoint_file = profile / 'checkpoint.json'
        if reboot_phase == 'resume':
            observed = json.loads(reboot_checkpoint_file.read_text())
            boot_id = BOOT_ID.read_text().strip()
            if boot_id == observed['boot_id']:
                raise RuntimeError('The guest kernel has not restarted')
            listed = interrupted = file_record()
            if listed is None:
                raise RuntimeError('The installed app database did not survive the restart')
            published, part = paths_for(interrupted)
            staged, checkpoint = inspect_checkpoint(interrupted, part, published, 'downloading')
            if (checkpoint != observed['partial'] or staged.st_ino != observed['inode']
                    or interrupted['job_id'] != observed['job_id'] or interrupted['id'] != observed['file_id']
                    or interrupted['selected'] != 1 or interrupted['attempts'] != observed['attempts']):
                raise RuntimeError('The restored transfer does not match the pre-restart checkpoint')
            checkpoint.update(boot_id_before=observed['boot_id'], boot_id_after=boot_id,
                              inode_before_restart=staged.st_ino)
            received_before = receive_count()
            process, application, atspi = launch()
        else:
            activate(('Downloads 0', 'Downloads'), atspi.Role.TOGGLE_BUTTON)
            listed = save_source(url)
            published, part = paths_for(listed)
            expected_sizes = (estimate,) if public_rss else (None, size)
            if (listed['state'] != 'pending' or listed['bytes']
                    or listed['size'] not in expected_sizes or published.exists()):
                raise RuntimeError(f'Unexpected source review state: {listed["state"]}, '
                                   f'{listed["bytes"]} written bytes, declared size {listed["size"]}')
            def selected_assets():
                with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
                    return db.execute('SELECT count(*), sum(selected) FROM files WHERE job_id=?',
                                      (listed['job_id'],)).fetchone()

            selection = 'Include file ' + filename
            if public_github:
                if (listed['source_id'] != GITHUB_ASSET_ID or listed['size'] != size
                        or listed['source_sha256'] != sha):
                    raise RuntimeError('GitHub inventory does not match the expected release asset and digest')
            if public_commons and (listed['source_id'] != COMMONS_SOURCE_ID or listed['size'] != size):
                raise RuntimeError('Commons inventory does not match the expected original revision')
            if public_dropbox:
                wire_url = url.removesuffix('&dl=0') + '&dl=1' if public_dropbox_modern else url + '?dl=1'
                expected_source = hashlib.sha256(('dropbox-shared-file\0' + wire_url).encode()).hexdigest()
                if listed['source_id'] != expected_source or selected_assets() != (1, 1):
                    raise RuntimeError(f'Expected one selected file with the Dropbox provider identity: {selected_assets()}')
            if expected_inventory_count is not None:
                if selected_assets() != (expected_inventory_count, expected_inventory_count):
                    raise RuntimeError(f'Unexpected initial inventory or selection: {selected_assets()}')
                activate('Exclude folder', atspi.Role.PUSH_BUTTON, scroll=True)
                wait(lambda: selected_assets() == (expected_inventory_count, 0), 10, 'inventory excluded')
            else:
                activate(filename, atspi.Role.TOGGLE_BUTTON, prefix=True)
                activate(selection, atspi.Role.CHECK_BOX, scroll=True)
                wait(lambda: file_record()['selected'] == 0, 10, 'deselection persisted')
            activate(selection, atspi.Role.CHECK_BOX, scroll=True)
            if expected_inventory_count is not None:
                wait(lambda: selected_assets() == (expected_inventory_count, 1), 10, 'one file selected')
            wait(lambda: file_record()['selected'] == 1, 10, 'selection persisted')
            activate('Download pending files', atspi.Role.PUSH_BUTTON, scroll=True)

        if recovery_interface and reboot_phase != 'resume':
            def durable_prefix():
                row = file_record()
                if row['state'] in ('completed', 'failed'):
                    raise RuntimeError('Transfer ended before it could be interrupted')
                return row['state'] == 'downloading' and row['bytes'] >= minimum_prefix

            try:
                wait(durable_prefix, 45 if expected_inventory_count or public_dropbox else 20,
                     'durable partial from the live HTTPS transfer')
            except RuntimeError as error:
                row = file_record()
                keys = ('state', 'job_state', 'bytes', 'attempts', 'error', 'job_error')
                error.add_note(str({key: row[key] for key in keys}))
                raise
            if public_commons:
                activate('Pause', atspi.Role.PUSH_BUTTON, scroll=True)

                def paused_file():
                    row = file_record()
                    return row if row['job_state'] == 'paused' and row['state'] == 'pending' else None

                paused = wait(paused_file, 12, 'paused original with a durable prefix')
                _, pause_checkpoint = inspect_checkpoint(paused, part, published, 'pending', 'paused')
                activate('Download pending files', atspi.Role.PUSH_BUTTON, scroll=True)

                def resumed_progress():
                    row = file_record()
                    if row['state'] in ('completed', 'failed'):
                        raise RuntimeError('Original finished before the resumed transfer could be interrupted')
                    return (row['job_state'] == 'running' and row['state'] == 'downloading'
                            and row['attempts'] > paused['attempts'] and row['bytes'] > paused['bytes'])

                wait(resumed_progress, 25, 'additional durable bytes after resuming in the UI')
            if reboot_phase == 'checkpoint':
                if os.getpgid(process.pid) != process.pid:
                    raise RuntimeError('DLA is not in the process group created for this test')
                # Hold the transfer stable while the guest resets with DLA still open.
                os.killpg(process.pid, signal.SIGSTOP)
                try:
                    interrupted = file_record()
                    staged, partial_checkpoint = inspect_checkpoint(interrupted, part, published, 'downloading')
                    observed = {'boot_id': BOOT_ID.read_text().strip(), 'partial': partial_checkpoint,
                                'inode': staged.st_ino, 'job_id': interrupted['job_id'],
                                'file_id': interrupted['id'], 'attempts': interrupted['attempts']}
                    pending = reboot_checkpoint_file.with_suffix('.pending')
                    with pending.open('x') as stream:
                        json.dump(observed, stream)
                        stream.flush()
                        os.fsync(stream.fileno())
                    print('DLA_REBOOT_CHECKPOINT=' + json.dumps(observed), flush=True)
                    pending.rename(reboot_checkpoint_file)
                    wait(lambda: False, 25, 'guest restart while DLA is stopped')
                finally:
                    os.killpg(process.pid, signal.SIGCONT)
            if destination_control:
                resume = partial(activate, 'Download pending files', atspi.Role.PUSH_BUTTON, scroll=True)
                interrupted, staged, checkpoint, received_before = recover(
                    destination_control, db_path, resume, file_record, inspect_checkpoint, published, part,
                    wait, receive_count)
            elif network_control:
                (network_control / 'disconnect').touch(exist_ok=False)
                wait((network_control / 'disconnected').is_file, 5, 'guest network link down')

                def scheduled_retry():
                    row = file_record()
                    if process.poll() is not None or row['state'] in ('completed', 'failed'):
                        raise RuntimeError('Live download ended while the link was down')
                    return row if row['state'] == 'pending' and row['error'] and row['next_attempt'] > 0 else None

                interrupted = wait(scheduled_retry, 45, 'network failure and scheduled retry')
            else:
                if os.getpgid(process.pid) != process.pid:
                    raise RuntimeError('DLA is not in the process group created for this test')
                os.killpg(process.pid, signal.SIGKILL)
                if process.wait(timeout=10) != -signal.SIGKILL:
                    raise RuntimeError('DLA did not exit from the requested interruption')
                renderer_shutdown()
                interrupted = file_record()
            if not destination_control:
                staged, checkpoint = inspect_checkpoint(
                    interrupted, part, published, 'pending' if network_control else 'downloading')
                received_before = receive_count()
            if network_control:
                checkpoint['retry_error_while_offline'] = interrupted['error']
                (network_control / 'reconnect').touch(exist_ok=False)
                wait((network_control / 'reconnected').is_file, 5, 'guest network link restored')
            elif not destination_control:
                checkpoint['exit_signal'] = 'SIGKILL'
                process, application, atspi = launch()

        def finished_file():
            row = file_record()
            if row and row['state'] in ('completed', 'failed'):
                if row['state'] == 'failed':
                    raise RuntimeError('DLA reported a terminal transfer failure')
                return row

        try:
            completed = wait(finished_file, 100 if expected_inventory_count or public_dropbox else 45,
                             'public HTTPS transfer')
        except RuntimeError as error:
            row = file_record()
            if row is not None:
                keys = ('state', 'job_state', 'bytes', 'attempts', 'error', 'job_error', 'next_attempt')
                error.add_note(str({key: row[key] for key in keys}))
            raise
        if (completed['bytes'] != size or completed['local_hash'] != sha
                or published.stat().st_size != size or digest(published) != sha):
            raise RuntimeError('Published bytes do not match the expected source sample')
        transfer = {'url': url, 'bytes': size, 'sha256': sha,
                    'preview_size': listed['size'],
                    'selection_toggled_in_ui': True, 'completed_and_published': True}
        if public_github:
            if completed['verification'] != 'source-sha256' or list(published.parent.iterdir()) != [published]:
                raise RuntimeError('Expected publisher SHA-256 verification and only the selected asset on disk')
            transfer.update(asset_id=GITHUB_ASSET_ID, inventory_asset_count=GITHUB_ASSET_COUNT,
                            publisher_sha256_verified=True, only_selected_asset_published=True)
        if public_commons:
            if (completed['verification'] != 'source-sha1' or completed['source_id'] != COMMONS_SOURCE_ID
                    or list(published.parent.iterdir()) != [published]):
                raise RuntimeError('Expected the selected Commons revision verified against its published SHA-1')
            transfer.update(file_id=COMMONS_SOURCE_ID, inventory_image_count=COMMONS_IMAGE_COUNT,
                            publisher_sha1=COMMONS_SHA1, only_selected_original_published=True,
                            ui_pause_and_resume=pause_checkpoint)
        if public_rss:
            if not (checkpoint and checkpoint['strong_etag'].startswith('"dla-rss:')
                    and completed['size'] == size and list(published.parent.iterdir()) == [published]):
                raise RuntimeError('Expected a scoped RSS checkpoint and only the selected episode on disk')
            transfer.update(feed_url=feed, episode=filename, media=public_rss,
                            inventory_episode_count=expected_inventory_count)
        if public_dropbox_modern:
            if list(published.parent.iterdir()) != [published]:
                raise RuntimeError('Expected only the selected Dropbox CSV on disk')
            transfer['url'] = DROPBOX_MODERN_LINK
            transfer['inventory_file_count'] = 1
            missing_key_url = DROPBOX_MODERN_LINK + '?dl=0'
            inaccessible = save_source(missing_key_url)
            unavailable, empty_part = paths_for(inaccessible)
            if inaccessible['job_id'] == completed['job_id']:
                raise RuntimeError('The missing access key reused the previous project')
            activate('Download pending files', atspi.Role.PUSH_BUTTON, scroll=True)
            rejected = wait(lambda: (row := file_record(missing_key_url))
                            and row['state'] in ('failed', 'completed') and row, 35, 'Dropbox access diagnostic')
            with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
                diagnostic = db.execute(
                    "SELECT code FROM diagnostic_records WHERE table_name='files' AND row_id=? AND field_name='error'",
                    (rejected['id'],)).fetchone()
            if (rejected['state'] != 'failed' or rejected['bytes'] or unavailable.exists()
                    or (empty_part.exists() and empty_part.stat().st_size)
                    or diagnostic != ('provider_dropbox_download_restricted',)):
                raise RuntimeError('Dropbox content without the access key was not rejected as expected')
            transfer['without_key'] = {'diagnostic': diagnostic[0], 'no_file_published': True,
                                       'downloaded_bytes': rejected['bytes']}
        elif public_dropbox:
            with published.open('rb') as stream:
                md5 = hashlib.file_digest(stream, 'md5').hexdigest()
            if md5 != DROPBOX_MD5 or list(published.parent.iterdir()) != [published]:
                raise RuntimeError('Expected only the selected Dropbox archive with its published MD5')
            transfer.update(publisher_md5=md5, inventory_file_count=1)
        if checkpoint:
            received = receive_count() - received_before
            final = published.stat()
            missing = size - checkpoint['durable_prefix_bytes']
            if (part.exists()
                    or (staged.st_dev, staged.st_ino) != (final.st_dev, final.st_ino)
                    or completed['attempts'] <= interrupted['attempts']
                    or completed['job_id'] != interrupted['job_id'] or completed['id'] != interrupted['id']):
                raise RuntimeError('DLA did not publish the original staged file after reopening the same job')
            if public_dropbox:
                with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
                    resets = db.execute(
                        "SELECT message FROM events WHERE job_id=? AND file_id=? AND kind='restart' ORDER BY id",
                        (completed['job_id'], completed['id'])).fetchall()
                expected_reset = 'Parcial reiniciado: no hay identidad remota y prefijo verificables'
                if resets != [(expected_reset,)] or not size <= received < size + minimum_prefix // 2:
                    raise RuntimeError(f'DLA did not restart the full Dropbox transfer ({received} bytes received)')
                checkpoint['partial_discarded_and_full_file_downloaded'] = True
            elif public_rss == 'video' and size <= received < size + minimum_prefix // 2:
                with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
                    events = set(db.execute(
                        "SELECT kind, message FROM events WHERE job_id=? AND file_id=?",
                        (completed['job_id'], completed['id'])))
                reasons = {
                    ('restart', 'Servidor ignoró Range; reinicio seguro'): 'range_ignored',
                    ('transfer_error', 'El archivo remoto cambió; se reiniciará'): 'validator_changed',
                }
                safe_resets = sorted(reasons[event] for event in events & reasons.keys())
                if not safe_resets:
                    raise RuntimeError(f'RSS received the full file without a recorded range reset ({received} bytes)')
                checkpoint.update(partial_discarded_and_full_file_downloaded=True, range_reset_reasons=safe_resets)
            elif not missing <= received < size:
                raise RuntimeError(f'DLA did not reuse the staged prefix ({received} bytes received)')
            elif public_rss:
                checkpoint['reused_durable_prefix'] = True
            transfer['interrupted_recovery'] = checkpoint | {
                'received_on_interface_until_completion': received,
                'staged_inode_published': True}
            if reboot_phase == 'resume':
                transfer['interrupted_recovery']['automatic_resume_after_os_restart'] = True
            elif network_control:
                if process.poll() is not None:
                    raise RuntimeError('Original DLA process stopped during network recovery')
                transfer['interrupted_recovery']['automatic_resume_in_same_process'] = True
            elif not destination_control:
                transfer['interrupted_recovery']['automatic_resume_after_relaunch'] = True
    else:
        entry, save = settings(application, atspi)
        type_text(entry, target)
        wait(lambda: text(atspi, entry) == target, 5, 'destination typed through Wayland')
        if not save.get_action_iface().do_action(0):
            raise RuntimeError('Could not save the default destination')
        wait(saved_preference, 10, 'destination preference in SQLite')

    close(process)
    reopened, application, atspi = launch()
    if tree:
        if fixture_selected(db_path) != (0,) or any(Path(target).iterdir()):
            raise RuntimeError('Large-tree selection did not survive restart or a transfer wrote to the destination')
        tree['selection_preserved_after_relaunch'] = True
    elif reports:
        with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
            if db.execute('SELECT count(*) FROM batches').fetchone() != (1,):
                raise RuntimeError('Reopening DLA did not restore the exported batch')
        reports['batch_restored_after_relaunch'] = True
    elif youtube:
        from installed_youtube import completed_file
        control(application, atspi, ('Library 1', 'Library'), atspi.Role.TOGGLE_BUTTON).get_action_iface().do_action(0)
        control(application, atspi, youtube['name'], atspi.Role.HEADING, scroll=True)
        restored = completed_file(db_path, target)
        if restored is None or restored['sha256'] != youtube['sha256']:
            raise RuntimeError('The YouTube download changed after relaunch')
        youtube['library_entry_and_bytes_restored'] = True
    elif gallery:
        from installed_gallery import completed
        control(application, atspi, ('Library 1', 'Library'), atspi.Role.TOGGLE_BUTTON).get_action_iface().do_action(0)
        control(application, atspi, gallery['name'], atspi.Role.HEADING, scroll=True)
        restored = completed(db_path, target, public_gallery['files'])
        if restored is None or restored['files'] != gallery['files']:
            raise RuntimeError('The public gallery changed after relaunch')
        gallery['library_entry_and_bytes_restored'] = True
    elif dash:
        control(application, atspi, ('Library 1', 'Library'), atspi.Role.TOGGLE_BUTTON).get_action_iface().do_action(0)
        with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
            row = db.execute('SELECT state,local_hash FROM files').fetchone()
        if row != ('completed', dash['published']['sha256']):
            raise RuntimeError('Completed DASH transfer changed after relaunch')
        dash['completed_receipt_preserved_after_relaunch'] = True
    elif transfer:
        library = control(application, atspi, ('Library 1', 'Library'), atspi.Role.TOGGLE_BUTTON)
        row = file_record()
        if row['state'] != 'completed' or row['local_hash'] != sha or digest(published) != sha:
            raise RuntimeError('Completed transfer changed after relaunch')
        if public_commons or public_dropbox or public_rss or library_redownload:
            if not library.get_action_iface().do_action(0):
                raise RuntimeError('Could not open Library')
            control(application, atspi, row['job_name'], atspi.Role.HEADING, scroll=True)
            transfer['library_entry_visible_after_relaunch'] = True
        if library_redownload:
            def library_versions():
                with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
                    return db.execute('''SELECT path,state,bytes,local_hash,retired,source_status
                        FROM files WHERE job_id=? ORDER BY id''', (row['job_id'],)).fetchall()

            before = library_versions()
            stat = published.stat()
            title = 'Download this project again?'

            def confirmation():
                activate('Download again', atspi.Role.PUSH_BUTTON, scroll=True)
                return control(application, atspi, title, atspi.Role.DIALOG)

            dialog = confirmation()
            back = find_control(dialog, atspi, 'Back', atspi.Role.PUSH_BUTTON)
            if back is None or not back.get_action_iface().do_action(0):
                raise RuntimeError('Could not cancel the Library confirmation')
            wait(lambda: not find_control(application(), atspi, title, atspi.Role.DIALOG),
                 8, 'Library confirmation dismissed')
            if library_versions() != before or list(published.parent.iterdir()) != [published]:
                raise RuntimeError('Cancelling Library redownload created a new copy')
            dialog = confirmation()
            confirm = find_control(dialog, atspi, 'Download again', atspi.Role.PUSH_BUTTON)
            if confirm is None or not confirm.get_action_iface().do_action(0):
                raise RuntimeError('Could not confirm the Library redownload')

            new_file = published.with_name(published.stem + '~v1' + published.suffix)
            expected = [(filename, 'completed', size, sha, 1, 'superseded'),
                        (new_file.name, 'completed', size, sha, 0, before[0][-1])]
            wait(lambda: library_versions() == expected, 40, 'new Library version completed')
            original = published.stat()
            if ((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
                    != (original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns)
                    or new_file.stat().st_ino == original.st_ino
                    or digest(new_file) != sha or digest(published) != sha
                    or set(published.parent.iterdir()) != {published, new_file}):
                raise RuntimeError('Library redownload did not preserve the original and create an exact new copy')
            close(reopened)
            reopened, application, atspi = launch()
            activate(('Library 1', 'Library'), atspi.Role.TOGGLE_BUTTON)
            control(application, atspi, row['job_name'], atspi.Role.HEADING, scroll=True)
            if library_versions() != expected or digest(new_file) != sha or digest(published) != sha:
                raise RuntimeError('Library versions did not survive a second relaunch')
            transfer['library_redownload'] = {
                'cancelled_confirmation_created_no_version': True,
                'confirmed_from_library': True,
                'original_filename': filename,
                'new_filename': new_file.name,
                'original_identity_and_bytes_preserved': True,
                'new_copy_sha256': sha,
                'both_versions_preserved_after_relaunch': True,
            }
        transfer['completed_state_and_bytes_preserved_after_relaunch'] = True
    else:
        entry, _ = settings(application, atspi)
        if text(atspi, entry) != target or not saved_preference():
            raise RuntimeError('Relaunched window did not restore the saved destination')
    close(reopened)
    if reports:
        stderr = report_log.read_text(errors='replace')
        if any(marker in stderr for marker in ('Exception occurred during processing of request',
                                               'BrokenPipeError', 'ConnectionResetError', 'ConnectionAbortedError')):
            raise RuntimeError('Installed report workflow logged an unhandled request error:\n' + stderr[-4000:])
        reports['unhandled_request_errors_logged'] = 0
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
        jobs = db.execute('SELECT count(*) FROM jobs').fetchone()[0]
        expected_jobs = 2 if native_reports else int(bool(public_download or public_dash or native_tree or public_youtube or gallery)) + int(public_dropbox_modern)
        if db.execute('PRAGMA integrity_check').fetchone() != ('ok',) or jobs != expected_jobs:
            raise RuntimeError('Unexpected SQLite integrity or job count')
    if public_github:
        for path in (db_path, db_path.with_name(db_path.name + '-wal')):
            if path.is_file() and b'release-assets.githubusercontent.com' in path.read_bytes():
                raise RuntimeError('Temporary GitHub download host was persisted in SQLite')
        transfer['temporary_download_urls_absent_from_database'] = True
    return {'compositor': subprocess.check_output(['weston', '--version'], text=True).strip(),
            'compositor_backend': 'nested X11 with Pixman', 'gdk_backend': 'wayland',
            'x11_display_available_to_dla': False, 'wayland_shell_protocol': True,
            'sandboxed_renderer_on_both_launches': True, 'installed_launcher': '/usr/bin/downloadanything',
            'destination_saved_in_sqlite_and_restored_in_window': None if public_download or public_dash or reports or tree or youtube or gallery else True,
            'both_launches_closed_cleanly': True,
            'database_integrity': 'ok', 'jobs_created': jobs, 'public_download': transfer,
            **({'public_dash': dash} if dash else {}), **({'native_reports': reports} if reports else {}),
            **({'native_tree': tree} if tree else {}), **({'public_youtube': youtube} if youtube else {}),
            **({'public_gallery': gallery} if gallery else {})}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dla-version', required=True)
    parser.add_argument('--dla-deb', required=True, type=Path)
    parser.add_argument('--dla-deb-sha256', required=True)
    parser.add_argument('--webkit-version', required=True)
    parser.add_argument('--webkit-sha256', required=True)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--public-download', action='store_true')
    source.add_argument('--public-dash', action='store_true')
    source.add_argument('--public-youtube', nargs='?', const='video', choices=('video', 'combined'))
    source.add_argument('--public-gallery', type=Path)
    source.add_argument('--public-github', action='store_true')
    source.add_argument('--public-commons', action='store_true')
    source.add_argument('--public-dropbox', action='store_true')
    source.add_argument('--public-dropbox-modern', action='store_true')
    source.add_argument('--public-rss', choices=sorted(RSS_VECTORS))
    source.add_argument('--native-reports', action='store_true')
    source.add_argument('--library-redownload', action='store_true')
    source.add_argument('--native-tree', action='store_true')
    parser.add_argument('--recovery-interface', help='Receive counters for the dedicated paced recovery VM')
    parser.add_argument('--network-control', type=Path, help='Link control directory of the disposable VM test runner')
    parser.add_argument('--destination-control', type=Path, help='Mount control directory of the disposable VM test runner')
    parser.add_argument('--reboot-phase', choices=('checkpoint', 'resume'),
                        help='Persistent profile phase within the disposable VM')
    parser.add_argument('--lifecycle-gallery', choices=('before-upgrade', 'after-upgrade'),
                        help='Read or create the persistent gallery used only by the disposable upgrade VM')
    parser.add_argument('--gallery-runtime', type=Path,
                        help='Use the extracted private browser runtime with the installed public gallery')
    parser.add_argument('--runtime-inventory', action='store_true',
                        help='Capture live executable mappings during installed DASH media processing')
    args = parser.parse_args()
    if args.runtime_inventory and (not args.public_dash or args.recovery_interface):
        parser.error('--runtime-inventory requires the standalone DASH workflow')
    public_transfer = any((args.public_download, args.public_dash, args.public_github,
                           args.public_commons, args.public_dropbox, args.public_rss))
    if args.recovery_interface and (not public_transfer or not re.fullmatch(r'[A-Za-z0-9_-]+', args.recovery_interface)):
        parser.error('--recovery-interface requires a public transfer and a valid interface name')
    if args.network_control and (not args.public_download or not args.recovery_interface or args.network_control != Path('/run/dla-network-probe')):
        parser.error('--network-control requires the dedicated paced recovery VM')
    if args.destination_control:
        from installed_destination import CONTROL
        if (not args.public_download or not args.recovery_interface or args.network_control
                or args.reboot_phase or args.destination_control != CONTROL):
            parser.error('--destination-control requires the dedicated destination VM')
    if args.reboot_phase and (not args.public_download or not args.recovery_interface or args.network_control):
        parser.error('--reboot-phase requires the paced recovery VM without link control')
    if args.public_github and not args.recovery_interface:
        parser.error('--public-github requires the paced recovery VM')
    if args.public_commons and not args.recovery_interface:
        parser.error('--public-commons requires the paced recovery VM')
    if args.public_dropbox and not args.recovery_interface:
        parser.error('--public-dropbox requires the paced recovery VM')
    if args.public_rss and not args.recovery_interface:
        parser.error('--public-rss requires the paced recovery VM')
    if args.lifecycle_gallery and (not args.public_gallery or args.reboot_phase):
        parser.error('--lifecycle-gallery requires a public gallery reference')
    if args.gallery_runtime and (not args.public_gallery or not args.gallery_runtime.is_absolute()
                                 or not args.gallery_runtime.is_dir()):
        parser.error('--gallery-runtime requires a public gallery and an absolute runtime directory')
    identity = package_identity(args)
    with TemporaryDirectory(prefix='dla-wayland-') as tmp, ExitStack() as stack:
        private = Path(tmp)
        try:
            identity.update(exercise(private, stack, args.public_download, args.recovery_interface,
                                     args.network_control, args.reboot_phase, args.public_dash, args.runtime_inventory,
                                     args.public_github, args.public_commons, args.public_dropbox,
                                     args.public_dropbox_modern, args.public_rss, args.native_reports,
                                     args.library_redownload, args.native_tree, args.destination_control,
                                     args.public_youtube,
                                     json.loads(args.public_gallery.read_text()) if args.public_gallery else None,
                                     args.lifecycle_gallery, args.gallery_runtime))
        except (RuntimeError, subprocess.SubprocessError) as error:
            log = private / 'weston.log'
            if log.exists():
                error.add_note(log.read_text()[-4000:])
            raise
    print(json.dumps(identity | {'temporary_profile_removed': not private.exists()}, indent=2))


if __name__ == '__main__':
    main()
