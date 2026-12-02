"""Exercise late Orca registration through the installed Debian DLA window."""
import argparse
from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from gi.repository import GLib

from nested_x import focus_owned_nested_window, press_nested_key
from registry_timing import BUS, BUS_OBJECT, OBJECT, REGISTRY, call, pump, registered, spawn, start_registry
from renderer_timing import display, wait, wayland_display

DLA_PACKAGE = 'downloadanything'
WEBKIT_PACKAGE = 'libwebkit2gtk-4.1-0:amd64'
BINARY = Path('/opt/downloadanything/dla-native-poc')
WEBKIT_LIBRARY = Path('/usr/lib/x86_64-linux-gnu/libwebkit2gtk-4.1.so.0')
OPEN_LABEL = 'Open project'
SOURCE_LABEL = 'HTTP/HTTPS, Google Drive or public GitHub release links'


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def installed_version(package):
    value = subprocess.check_output(
        ['dpkg-query', '-W', '-f=${Status}\t${Version}', package], text=True,
    )
    status, version = value.split('\t')
    if status != 'install ok installed':
        raise RuntimeError(f'{package} is not configured')
    return version


def verify_installed_payload(archive, expected_hash, installed_runtime):
    if digest(archive) != expected_hash:
        raise RuntimeError('DLA Debian archive does not match the expected SHA-256')
    packaging = Path(__file__).resolve().parents[2] / 'packaging/native-linux'
    sys.path.insert(0, str(packaging))
    try:
        from verify_candidate import payload
    finally:
        sys.path.pop(0)
    with TemporaryDirectory(prefix='dla-package-comparison-') as tmp:
        subprocess.run(['dpkg-deb', '--extract', str(archive), tmp], check=True)
        expected = payload(Path(tmp) / 'opt/downloadanything')
        if not expected or payload(installed_runtime) != expected:
            raise RuntimeError('Installed DLA payload differs from the exact Debian archive')
    return len(expected)


def package_identity(args):
    dla = installed_version(DLA_PACKAGE)
    webkit = installed_version(WEBKIT_PACKAGE)
    if (dla, webkit) != (args.dla_version, args.webkit_version):
        raise RuntimeError(f'Unexpected installed package versions: DLA {dla}, WebKitGTK {webkit}')
    runtime_entries = verify_installed_payload(args.dla_deb, args.dla_deb_sha256, BINARY.parent)
    library_hash = digest(WEBKIT_LIBRARY)
    if library_hash != args.webkit_sha256:
        raise RuntimeError('Installed WebKitGTK library does not match the expected hash')
    return {'dla_version': dla, 'webkit_version': webkit,
            'dla_deb_sha256': args.dla_deb_sha256, 'dla_executable_sha256': digest(BINARY),
            'installed_dla_payload_entries_verified': runtime_entries, 'webkit_library_sha256': library_hash}


def focus_dla_window(pid):
    display_name = os.environ.get('DISPLAY')
    if display_name in {None, ':0'} or display_name != os.environ.get('DLA_PROBE_NESTED_DISPLAY'):
        raise RuntimeError('Window inspection requires the owned display')
    tree = subprocess.check_output(['xwininfo', '-root', '-tree'], text=True, timeout=4)
    for xid in re.findall(r'^\s+(0x[0-9a-f]+)\s+"DLA"', tree, flags=re.MULTILINE):
        owner = subprocess.check_output(['xprop', '-id', xid, '_NET_WM_PID'], text=True, timeout=3)
        if owner.rsplit('=', 1)[-1].strip() == str(pid):
            focus_owned_nested_window(int(xid, 16))
            return True
    return False


def stale_accessible(error):
    return error.domain == 'atspi_error' and (
        'disconnected from message bus' in error.message or error.message == 'The application no longer exists'
        or error.message.startswith('No such interface “org.a11y.atspi.Accessible” on object at path '
                                    '/org/a11y/atspi/accessible/'))


def find_control(root, atspi, name, role, *, state=None, prefix=False, showing=True, max_nodes=700):
    """Find a named control and optionally require visibility or a native state."""
    root.clear_cache()
    pending = [root]
    for _ in range(max_nodes):
        if not pending:
            return None
        obj = pending.pop()
        if obj is None:
            continue
        try:
            label = obj.get_name() if obj.get_role() == role else None
            if label == name or prefix and label is not None and label.startswith(name):
                obj.clear_cache()
                states = obj.get_state_set()
                if ((not showing or states.contains(atspi.StateType.SHOWING))
                        and (state is None or states.contains(state))):
                    return obj
            pending.extend(obj.get_child_at_index(index) for index in reversed(range(obj.get_child_count())))
        except GLib.Error as error:
            if not stale_accessible(error):
                raise
    raise RuntimeError('Unexpectedly large accessibility tree in the fresh DLA profile')


def exercise(application, atspi, utterance_path, key=press_nested_key):
    focus = atspi.StateType.FOCUSED

    def control(name, role, *, state=None):
        app = application()
        if app is not None:
            return find_control(app, atspi, name, role, state=state)

    def opener():
        return control(OPEN_LABEL, atspi.Role.PUSH_BUTTON, state=focus)

    wait(lambda: control(OPEN_LABEL, atspi.Role.PUSH_BUTTON), 7, 'DLA project button')
    for _ in range(12):
        if opener():
            break
        key('Tab')
        pump(.25)
    else:
        if not opener():
            raise RuntimeError('Tab did not focus the Open project button')

    key('space')
    wait(lambda: control(OPEN_LABEL, atspi.Role.HEADING, state=focus),
         4, 'focused project dialog heading')

    def utterances():
        return [json.loads(line) for line in utterance_path.read_text().splitlines()]

    pump(.45)
    mark = len(utterances())
    key('Tab')
    wait(lambda: control('Close', atspi.Role.PUSH_BUTTON, state=focus),
         4, 'focused Close button')
    key('Tab')
    def get_source():
        return control(SOURCE_LABEL, atspi.Role.ENTRY, state=focus)

    source = wait(get_source, 4, 'focused source entry')
    if not source.get_state_set().contains(atspi.StateType.REQUIRED):
        raise RuntimeError('The focused source entry did not expose the required state')
    pump(1)
    source_utterances = utterances()[mark:]
    key('Escape')
    wait(opener, 4, 'restored project button focus')
    if control(OPEN_LABEL, atspi.Role.HEADING):
        raise RuntimeError('Escape left the project dialog visible')
    return source_utterances


def owned_accessible_application(pid, orca_pid):
    # AT-SPI initializes its connection lazily. Import it after setting the
    # private bus and before making any calls that inspect accessible objects.
    import gi
    gi.require_version('Atspi', '2.0')
    from gi.repository import Atspi

    Atspi.init()

    def application():
        desktop = Atspi.get_desktop(0)
        desktop.clear_cache()
        apps = {}
        for index in range(desktop.get_child_count()):
            child = desktop.get_child_at_index(index)
            if child is None:
                continue
            try:
                owner = child.get_process_id()
            except GLib.Error as error:
                if not stale_accessible(error):
                    raise
                continue
            if owner not in {pid, orca_pid}:
                raise RuntimeError(f'Unexpected application PID {owner} on the owned accessibility bus')
            apps[owner] = child
        return apps.get(pid)

    wait(application, 5, 'owned application on the accessibility bus')
    return application, Atspi


def run(args):
    identity = package_identity(args)
    with TemporaryDirectory(prefix='dla-installed-orca-') as tmp, ExitStack() as stack:
        private = Path(tmp)
        for name in ('config', 'data', 'cache', 'runtime'):
            (private / name).mkdir(mode=0o700)
        if args.wayland:
            compositor_env, env = wayland_display(
                stack, private, dict(os.environ, XDG_RUNTIME_DIR=str(private / 'runtime')))
            address, connection = start_registry(
                stack, private, display_env=compositor_env if args.orca_x11_compat else None)

            def press_key(key):
                subprocess.run([sys.executable, '-B', '-c',
                                'import sys; from nested_x import press_nested_key; press_nested_key(sys.argv[1])',
                                key], cwd=Path(__file__).parent, env=compositor_env, check=True, timeout=5)
        else:
            env = display(stack, private)
            address, connection = start_registry(stack, private, display_env=env)
            press_key = press_nested_key
        env.update(AT_SPI_BUS_ADDRESS=address, DBUS_SESSION_BUS_ADDRESS=address,
                   XDG_CONFIG_HOME=str(private / 'config'), XDG_DATA_HOME=str(private / 'data'),
                   XDG_CACHE_HOME=str(private / 'cache'), XDG_RUNTIME_DIR=str(private / 'runtime'),
                   GSETTINGS_BACKEND='memory', GTK_MODULES='gail:atk-bridge', GTK_A11Y='always',
                   WEBKIT_ENABLE_A11Y_DBUS_PROXY_LOGGING='1', NO_AT_BRIDGE='0',
                   LC_ALL='C.UTF-8', LANGUAGE='en')
        for key in ('LD_PRELOAD', 'LD_LIBRARY_PATH', 'GI_TYPELIB_PATH', 'PYTHONPATH', 'PYTHONHOME',
                    'WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS'):
            env.pop(key, None)
            os.environ.pop(key, None)
        os.environ.update(env)

        app_log = private / 'app.log'
        log = stack.enter_context(app_log.open('w'))
        child = spawn(stack, [str(BINARY)], env=env, stdout=log, stderr=log)
        reader_ready = private / 'orca-ready'

        def renderer_names():
            names = call(connection, BUS, BUS_OBJECT, 'ListNames')[0]
            return {name for name in names if '.Sandboxed.WebProcess-' in name}

        def renderer_ready():
            if child.poll() is not None:
                raise RuntimeError(f'Installed DLA exited before WebKit was ready ({child.returncode})')
            names = renderer_names()
            query = f'call {REGISTRY}.GetRegisteredEvents at {OBJECT}'
            return names if query in app_log.read_text() else None

        initial_renderers = wait(renderer_ready, 20, 'sandboxed renderer and initial listener query')
        pump(.25)
        if registered(connection):
            raise RuntimeError('An accessibility listener registered before Orca')
        maps = Path(f'/proc/{child.pid}/maps').read_text()
        if not any(line.split(maxsplit=5)[-1] == str(WEBKIT_LIBRARY.resolve())
                   for line in maps.splitlines()):
            raise RuntimeError('The installed DLA process did not map the expected WebKitGTK library')

        reader_log_path = private / 'orca.log'
        reader_log = stack.enter_context(reader_log_path.open('w'))
        reader_env = env.copy()
        if args.orca_x11_compat:
            # AT-SPI 2.52's Wayland device opens X11 for its legacy keyboard implementation.
            for key in ('DISPLAY', 'XAUTHORITY', 'DLA_PROBE_NESTED_DISPLAY'):
                reader_env[key] = compositor_env[key]
        reader = spawn(stack, [sys.executable, '-B', '-X', 'faulthandler',
                              str(Path(__file__).with_name('renderer_timing.py')), 'orca', tmp, str(child.pid)],
                       env=reader_env, stdout=reader_log, stderr=reader_log)
        try:
            wait(lambda: reader_ready.exists() or reader.poll() is not None, 30, 'Orca registration')
        except RuntimeError:
            raise RuntimeError(f'Orca registration timed out:\n{reader_log_path.read_text()[-4000:]}') from None
        if not reader_ready.is_file():
            raise RuntimeError(f'Orca exited before registering ({reader.returncode}):\n'
                               f'{reader_log_path.read_text()[-4000:]}')
        if not registered(connection):
            raise RuntimeError('The private registry did not retain the late listeners')

        application, atspi = owned_accessible_application(child.pid, reader.pid)
        if args.wayland:
            tree = subprocess.check_output(['xwininfo', '-root', '-tree'], env=compositor_env, text=True, timeout=5)
            windows = re.findall(r'^\s+(0x[0-9a-f]+) "Weston Compositor[^"\n]*"', tree, re.MULTILINE)
            if len(windows) != 1:
                raise RuntimeError('Expected exactly one Weston window on the owned X11 display')
            subprocess.run([sys.executable, '-B', '-c',
                            'import sys; from nested_x import focus_owned_nested_window; '
                            'focus_owned_nested_window(int(sys.argv[1], 16))',
                            windows[0]], cwd=Path(__file__).parent, env=compositor_env, check=True, timeout=5)
        else:
            wait(lambda: focus_dla_window(child.pid), 7, 'owned DLA top-level window')
        try:
            utterances = exercise(application, atspi, private / 'utterances.jsonl', key=press_key)
        except (RuntimeError, GLib.Error) as error:
            app_messages = re.sub(r'(?i)(#token=|bearer\s+)\S+', r'\1[redacted]', app_log.read_text())
            raise RuntimeError(f'{error} (DLA exit: {child.poll()}, Orca exit: {reader.poll()}, '
                               f'renderers: {sorted(renderer_names())})\n{app_messages[-6000:]}') from error
        if renderer_names() != initial_renderers:
            raise RuntimeError('The sandboxed renderer changed after Orca started')
        has_label = any(SOURCE_LABEL in text for text in utterances)
        if args.expect_source:
            checks = (has_label, any('required' in text.lower() for text in utterances),
                      any('Up to 50 links per batch' in text for text in utterances))
            if not all(checks):
                raise RuntimeError(f'Orca did not announce the source label, required state and help: {utterances}')
        elif has_label:
            raise RuntimeError('The comparison runtime announced the source unexpectedly')
        child.terminate()
        if child.wait(timeout=7) != 0:
            raise RuntimeError('Installed DLA failed to close cleanly')
        state = private / 'data/dla/tasks.db'
        with closing(sqlite3.connect(state.as_uri() + '?mode=ro', uri=True)) as database:
            jobs = database.execute('SELECT count(*) FROM jobs').fetchone()[0]
        if jobs != 0:
            raise RuntimeError('A keyboard-only inspection created download jobs')
        result = dict(identity, late_orca=True, sandboxed_renderer=True,
                      source_reached_and_required=True, escape_restored_focus=True,
                      source_label_announced=has_label, source_utterances=utterances,
                      private_profile_jobs=jobs)
        if args.wayland:
            result.update(gdk_backend='wayland', x11_display_available_to_dla=False,
                          orca_legacy_x11_display=args.orca_x11_compat,
                          compositor=subprocess.check_output(['weston', '--version'], text=True).strip(),
                          compositor_backend='nested X11 with Pixman', wayland_shell_and_input_seat=True)
    return dict(result, temporary_profile_removed=not private.exists())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dla-version', required=True)
    parser.add_argument('--dla-deb', type=Path, required=True)
    parser.add_argument('--dla-deb-sha256', required=True)
    parser.add_argument('--webkit-version', required=True)
    parser.add_argument('--webkit-sha256', required=True)
    parser.add_argument('--expect-source', action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument('--wayland', action='store_true', help='Run DLA and Orca as clients of private Weston')
    parser.add_argument('--orca-x11-compat', action='store_true',
                        help='Expose only the owned X11 display to Orca for legacy AT-SPI keyboard initialization')
    args = parser.parse_args()
    if args.orca_x11_compat and not args.wayland:
        parser.error('--orca-x11-compat requires --wayland')
    print(json.dumps(run(args), indent=2))


if __name__ == '__main__':
    main()
