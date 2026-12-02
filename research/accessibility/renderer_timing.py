"""Exercise the installed GTK WebKit renderer with an owned Xvnc display."""
import argparse
import json
import os
import secrets
from contextlib import ExitStack
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from gi.repository import Gio, GLib
from registry_timing import BUS, BUS_OBJECT, MEMBERS, OBJECT, REGISTRY, call, pump, spawn, start_registry

def display(stack, directory):
    auth = directory / 'authority'
    auth.touch(mode=0o600)
    number = next(n for n in range(6400, 6500) if not Path(f'/tmp/.X11-unix/X{n}').exists()
                  and not Path(f'/tmp/.X{n}-lock').exists())
    name = f':{number}'
    env = dict(os.environ, DISPLAY=name, XAUTHORITY=str(auth), GDK_BACKEND='x11',
               DLA_PROBE_NESTED_DISPLAY=name)
    subprocess.run(['xauth', '-f', str(auth)], input=f'add {name} MIT-MAGIC-COOKIE-1 {secrets.token_hex(16)}\n',
                   encoding='ascii', env=env, check=True)
    log = stack.enter_context((directory / 'xvnc.log').open('w+'))
    server = spawn(stack, ['Xvnc', name, '-rfbport', '-1', '-nolisten', 'tcp', '-nolisten', 'local',
                           '-listen', 'unix', '-noreset', '-geometry', '1100x800', '-auth', str(auth)],
                   stdout=log, stderr=log, env=env)
    deadline = time.monotonic() + 25
    client_error = ''
    while server.poll() is None and time.monotonic() < deadline:
        try:
            info = subprocess.run(['xdpyinfo'], env=env, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, text=True, timeout=3)
            if info.returncode == 0:
                return env
            client_error = info.stderr.strip()
        except subprocess.TimeoutExpired:
            client_error = 'xdpyinfo timed out'
        time.sleep(.1)
    log.seek(0)
    socket_path = Path(f'/tmp/.X11-unix/X{number}')
    raise RuntimeError(f'Xvnc readiness failed ({client_error}, Unix socket: {socket_path.is_socket()}):\n'
                       f'{log.read()}')


def wayland_display(stack, directory, env):
    compositor_env = display(stack, directory)
    compositor_env['XDG_RUNTIME_DIR'] = env['XDG_RUNTIME_DIR']
    app_env = dict(env, GDK_BACKEND='wayland', WAYLAND_DISPLAY='dla-wayland')
    for key in ('DISPLAY', 'XAUTHORITY', 'WAYLAND_SOCKET', 'DLA_PROBE_NESTED_DISPLAY'):
        app_env.pop(key, None)
    weston = spawn(stack, ['weston', '--backend=x11-backend.so', '--use-pixman', '--no-config',
                           '--width=1100', '--height=780', '--socket=dla-wayland',
                           '--log=' + str(directory / 'weston.log')], env=compositor_env)
    socket = Path(env['XDG_RUNTIME_DIR']) / 'dla-wayland'
    wait(lambda: socket.is_socket() or weston.poll() is not None, 15, 'private Weston socket')
    if weston.poll() is not None:
        raise RuntimeError('Weston exited before exposing its private Wayland socket')
    protocols = subprocess.check_output(['wayland-info'], env=app_env, text=True, timeout=7)
    if 'xdg_wm_base' not in protocols or 'wl_seat' not in protocols:
        raise RuntimeError('Private Weston compositor did not offer a desktop shell and input seat')
    return compositor_env, app_env


def wait(predicate, seconds, description):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        pump(.08)
    raise RuntimeError(f'Timed out waiting for {description}')


def measure(mode, policy_library=None, *, orca_late=False):
    with TemporaryDirectory(prefix='dla-webkit-timing-') as tmp, ExitStack() as stack:
        directory = Path(tmp)
        env = display(stack, directory)
        address, connection = start_registry(stack, directory, display_env=env)
        env.update(AT_SPI_BUS_ADDRESS=address, DBUS_SESSION_BUS_ADDRESS=address,
                   XDG_RUNTIME_DIR=tmp, XDG_CONFIG_HOME=tmp, XDG_DATA_HOME=tmp, XDG_CACHE_HOME=tmp,
                   GSETTINGS_BACKEND='memory', GTK_MODULES='gail:atk-bridge', GTK_A11Y='always',
                   WEBKIT_ENABLE_A11Y_DBUS_PROXY_LOGGING='1')
        env.pop('WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS', None)
        env.pop('LD_PRELOAD', None)
        incoming = []
        focus = []
        connection.signal_subscribe(REGISTRY, REGISTRY, None, OBJECT, None, Gio.DBusSignalFlags.NONE,
                                    lambda _c, _s, _p, _i, member, _args:
                                    incoming.append(member) if member in MEMBERS else None)
        connection.signal_subscribe(None, 'org.a11y.atspi.Event.Object', 'StateChanged', None, 'focused',
                                    Gio.DBusSignalFlags.NONE,
                                    lambda _c, sender, path, _i, _m, args:
                                    focus.append((sender, path, args.unpack()[1])))

        def register():
            call(connection, REGISTRY, OBJECT, 'RegisterEvent',
                 GLib.Variant('(sass)', ('object:state-changed:focused', [], '')))
            wait(lambda: 'EventListenerRegistered' in incoming, 3, 'real registry broadcast')

        if mode == 'early':
            register()
        log_path = directory / 'web.log'
        with log_path.open('w') as log:
            if policy_library:
                env['LD_PRELOAD'] = str(policy_library)
            ui = spawn(stack, ['/usr/bin/python3', '-B', __file__, 'ui', tmp],
                       env=env, stdout=log, stderr=log)
            wait(lambda: (directory / 'ready').exists() or ui.poll() is not None, 15, 'web view')
            assert ui.poll() is None and (directory / 'ready').exists(), log_path.read_text()

            def webkit_bus_name():
                return next((name for name in call(connection, BUS, BUS_OBJECT, 'ListNames')[0]
                             if '.Sandboxed.WebProcess-' in name), None)

            wait(webkit_bus_name, 4, 'WebKit renderer on private accessibility bus')
            webkit_name = webkit_bus_name()
            unique_name = call(connection, BUS, BUS_OBJECT, 'GetNameOwner',
                               GLib.Variant('(s)', (webkit_name,)))[0]
            wait(lambda: 'GetRegisteredEvents' in log_path.read_text(), 4,
                 'initial registry query through the WebKit proxy')
            pump(.25)
            if orca_late:
                with (directory / 'orca.log').open('w') as orca_log:
                    # Launch the reader in the same owned session, with its ordinary libraries.
                    orca_env = {key: value for key, value in env.items() if key != 'LD_PRELOAD'}
                    orca_process = spawn(stack, ['/usr/bin/python3', '-B', __file__, 'orca', tmp, str(ui.pid)],
                                         env=orca_env, stdout=orca_log, stderr=orca_log)
                    ready = directory / 'orca-ready'
                    wait(lambda: ready.exists() or orca_process.poll() is not None, 8, 'late Orca')
                    assert ready.exists(), (directory / 'orca.log').read_text()
                    wait(lambda: 'EventListenerRegistered' in incoming, 3, 'Orca registration broadcast')
            elif mode == 'late':
                register()
            focus.clear()
            (directory / 'navigate').touch()
            wait(lambda: (directory / 'dom').exists(), 5, 'trusted native Tab')
            pump(.8)
            proxy_receipt = [line for line in log_path.read_text().splitlines()
                             if 'EventListenerRegistered' in line or 'GetRegisteredEvents' in line]
            dom = json.loads((directory / 'dom').read_text())
            assert dom['focused'] in {'first', 'second'} and dom['trusted_tab'], (dom, proxy_receipt, focus)
            positive_focus_events = sum(sender == unique_name and bool(detail) for sender, _, detail in focus)
            changes = log_path.read_text().count('DLA test: replaced exactly two AT-SPI proxy rules')
            assert changes == int(bool(policy_library)), (mode, changes)
            expected = 2 if mode == 'early' or policy_library else 0
            assert positive_focus_events == expected, (mode, dom, focus, proxy_receipt)
            registration_seen = any(f'signal {REGISTRY}.EventListenerRegistered at' in line
                                    for line in proxy_receipt)
            assert registration_seen == (mode == 'late'), (mode, proxy_receipt)
            utterances = []
            if orca_late:
                utterances = [json.loads(line) for line in (directory / 'utterances.jsonl').read_text().splitlines()]
                assert any('Second control' in text for text in utterances) == bool(policy_library), utterances
            return {'listener_timing': mode, 'webkit_renderer_on_private_bus': True,
                    'corrected_policy_used': bool(policy_library),
                    'proxy_argument_vectors_corrected': changes,
                    'actual_orca_late_registration': orca_late,
                    'orca_utterances': utterances,
                    'initial_registry_query_seen_before_late_registration': True,
                    'actual_registry_broadcast_seen': 'EventListenerRegistered' in incoming,
                    'late_broadcast_seen_at_proxy_ingress': registration_seen,
                    'trusted_native_tab_focused': dom['focused'],
                    'webkit_positive_focus_events': positive_focus_events,
                    'proxy_registry_lines': proxy_receipt}


def ui(directory):
    # The library is already loaded in this fixture's launcher. Descendants
    # run with their ordinary installed libraries.
    os.environ.pop('LD_PRELOAD', None)
    import gi
    gi.require_version('Gtk', '3.0')
    gi.require_version('GdkX11', '3.0')
    gi.require_version('WebKit2', '4.1')
    from gi.repository import GdkX11, Gtk, WebKit2
    from nested_x import focus_owned_nested_window, press_nested_key
    Gtk.init([])
    window = Gtk.Window(title='Owned AT-SPI renderer control')
    context = WebKit2.WebContext.new_ephemeral()
    context.set_sandbox_enabled(True)
    view = WebKit2.WebView.new_with_context(context)
    Gtk.Widget.set_size_request(view, 480, 250)
    window.add(view)
    window.show_all()
    view.grab_focus()
    focus_owned_nested_window(GdkX11.X11Window.get_xid(window.get_window()))

    def loaded(_view, event):
        if event == WebKit2.LoadEvent.FINISHED:
            (directory / 'ready').touch()
    view.connect('load-changed', loaded)
    view.load_html("""<!doctype html><title>WebKit control</title><button id=first>First control</button>
<button id=second>Second control</button><script>let trustedTab=false;
document.addEventListener('keydown', e=>{if (e.key === 'Tab' && e.isTrusted) trustedTab=true;});</script>""")

    def done(widget, result, _data):
        state = widget.evaluate_javascript_finish(result).to_string()
        (directory / 'dom').write_text(state)

    def inspect():
        view.evaluate_javascript('JSON.stringify({focused:document.activeElement.id,trusted_tab:trustedTab})',
                                 -1, None, None, None, done, None)
        return False

    def key():
        press_nested_key('Tab')
        return False

    def navigate():
        if not (directory / 'navigate').exists():
            return True
        window.present()
        focus_owned_nested_window(GdkX11.X11Window.get_xid(window.get_window()))
        view.grab_focus()
        GLib.timeout_add(120, key)
        GLib.timeout_add(420, key)
        GLib.timeout_add(770, inspect)
        return False

    GLib.timeout_add(80, navigate)
    Gtk.main()


def run_orca(directory, ui_pid):
    import gi
    gi.require_version('Atspi', '2.0')
    gi.require_version('Gdk', '3.0')
    gi.require_version('Gtk', '3.0')
    from gi.repository import Atspi
    from orca import event_manager, orca, orca_modifier_manager, orca_state, settings_manager, speech

    if os.environ.get('GDK_BACKEND') == 'wayland':
        from gi.repository import Gdk

        runtime = directory / 'runtime'
        display_name = os.environ.get('WAYLAND_DISPLAY')
        gdk_display = Gdk.Display.get_default()
        x11_display = os.environ.get('DISPLAY')
        private_x11 = (x11_display is None or
                       x11_display != ':0' and x11_display == os.environ.get('DLA_PROBE_NESTED_DISPLAY')
                       and os.environ.get('XAUTHORITY') == str(directory / 'authority'))
        private_display = (display_name == 'dla-wayland' and private_x11
                           and os.environ.get('XDG_RUNTIME_DIR') == str(runtime)
                           and (runtime / display_name).is_socket()
                           and gdk_display is not None and gdk_display.get_name() == display_name)
    else:
        display_name = os.environ.get('DISPLAY')
        private_display = (display_name not in {None, ':0'}
                           and display_name == os.environ.get('DLA_PROBE_NESTED_DISPLAY'))
    if os.environ.get('AT_SPI_BUS_ADDRESS') != 'unix:path=' + str(directory / 'bus') or not private_display:
        raise RuntimeError('Orca requires the test-owned bus and display')

    print('Orca loaded its runtime and verified the private bus and display.', file=sys.stderr, flush=True)
    def owned_application_ready():
        desktop = Atspi.get_desktop(0)
        app_pids = set()
        for index in range(desktop.get_child_count()):
            application = desktop.get_child_at_index(index)
            if application is not None:
                app_pids.add(application.get_process_id())
        if app_pids - {0, ui_pid}:
            raise RuntimeError(f'Unexpected application PIDs on the private accessibility bus: {sorted(app_pids)} '
                               f'(expected {ui_pid})')
        return app_pids == {ui_pid}

    wait(owned_application_ready, 5, 'owned application on the accessibility bus before Orca registration')
    print('Orca resolved the owned application.', file=sys.stderr, flush=True)

    manager = settings_manager.getManager()
    manager.activate(str(directory / 'orca-prefs'),
                     {'enableSpeech': True, 'enableBraille': False, 'enableSound': False,
                      'enableMouseReview': False, 'orcaModifierKeys': [], 'speechFactoryModules': []})
    speech.init = lambda: None
    modifiers = orca_modifier_manager.getManager()
    modifiers.refresh_orca_modifiers = lambda *_args: None
    modifiers.unset_orca_modifiers = lambda *_args: None
    original = speech._speak

    with (directory / 'utterances.jsonl').open('w', buffering=1) as output:
        def capture(text, acss, interrupt):
            output.write(json.dumps(text) + '\n')
            return original(text, acss, interrupt)

        speech._speak = capture
        print('Orca is initializing the AT-SPI listener.', file=sys.stderr, flush=True)
        orca.init()
        device = orca_state.device
        assert device is not None and hasattr(device, 'key_watcher')
        assert event_manager.getManager()._scriptListenerCounts.get('object:state-changed:focused')
        assert speech._speechserver is None
        (directory / 'orca-ready').touch()
        GLib.MainLoop().run()


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'ui':
        ui(Path(sys.argv[2]))
    elif len(sys.argv) == 4 and sys.argv[1] == 'orca':
        run_orca(Path(sys.argv[2]), int(sys.argv[3]))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument('--corrected-policy-library', type=Path,
                            help='test-only policy argument library built from webkit_proxy_policy_probe.c')
        parser.add_argument('--orca', action='store_true',
                            help='compare late starts with the installed Orca reader')
        args = parser.parse_args()
        library = args.corrected_policy_library
        if args.orca:
            if library is None:
                parser.error('--orca requires --corrected-policy-library')
            results = [measure('late', orca_late=True),
                       measure('late', library.resolve(strict=True), orca_late=True)]
        else:
            results = [measure('early'), measure('late')]
            if library:
                results.append(measure('late', library.resolve(strict=True)))
        print(json.dumps(results, indent=2))
