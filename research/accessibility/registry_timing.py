#!/usr/bin/python3
"""Compare AT-SPI registration before and after the WebKit proxy connects."""
import json
import os
from pathlib import Path
import select
import subprocess
from tempfile import TemporaryDirectory
import time
from contextlib import ExitStack

from gi.repository import Gio, GLib

REGISTRY = 'org.a11y.atspi.Registry'
OBJECT = '/org/a11y/atspi/registry'
EVENT = 'object:state-changed:focused'
MEMBERS = ('EventListenerRegistered', 'EventListenerDeregistered')
BUS = 'org.freedesktop.DBus'
BUS_OBJECT = '/org/freedesktop/DBus'
FLAGS = (Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
         | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION)


def call(connection, name, path, method, params=None):
    reply = connection.call_sync(name, path, name, method, params, None,
                                 Gio.DBusCallFlags.NONE, 2500, None)
    return reply.unpack()


def pump(duration):
    end = time.monotonic() + duration
    while time.monotonic() < end:
        while GLib.MainContext.default().pending():
            GLib.MainContext.default().iteration(False)
        time.sleep(0.01)


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def spawn(stack, command, **kwargs):
    process = subprocess.Popen(command, **kwargs)
    stack.callback(stop, process)
    return process


def connect(stack, address):
    connection = Gio.DBusConnection.new_for_address_sync(address, FLAGS, None, None)
    connection.set_exit_on_close(False)
    stack.callback(connection.close_sync, None)
    return connection


def registered(connection):
    return call(connection, REGISTRY, OBJECT, 'GetRegisteredEvents')[0]


def start_registry(stack, directory, display_env=None):
    address = 'unix:path=' + str(directory / 'bus')
    config = directory / 'bus.conf'
    config.write_text(
        '<busconfig><type>session</type><listen>' + address + '</listen>'
        '<auth>EXTERNAL</auth><policy context="default"><allow own="*"/>'
        '<allow send_destination="*"/><allow receive_sender="*"/>'
        '</policy></busconfig>')
    bus = spawn(stack, ['dbus-daemon', '--nofork', '--config-file=' + str(config),
                        '--print-address=1'], stdout=subprocess.PIPE, text=True)
    assert select.select([bus.stdout], [], [], 3)[0], 'Private bus did not start'
    announced_address = bus.stdout.readline().strip()
    assert announced_address.startswith(address + ',guid=')
    stack.callback(bus.stdout.close)
    env = dict(os.environ, AT_SPI_BUS_ADDRESS=address, DBUS_SESSION_BUS_ADDRESS=address,
               GSETTINGS_BACKEND='memory', DISPLAY='', WAYLAND_DISPLAY='',
               XDG_RUNTIME_DIR=str(directory), XDG_CONFIG_HOME=str(directory),
               XDG_DATA_HOME=str(directory), XDG_CACHE_HOME=str(directory))
    if display_env:
        env.update(DISPLAY=display_env['DISPLAY'], XAUTHORITY=display_env['XAUTHORITY'])
    spawn(stack, ['/usr/libexec/at-spi2-registryd'], env=env, stdout=subprocess.DEVNULL)
    connection = connect(stack, address)
    for _ in range(60):
        if call(connection, BUS, BUS_OBJECT, 'NameHasOwner', GLib.Variant('(s)', (REGISTRY,)))[0]:
            return address, connection
        time.sleep(.05)
    raise RuntimeError('Private AT-SPI registry did not start')


def test():
    with TemporaryDirectory(prefix='dla-registry-') as tmp, ExitStack() as stack:
        directory = Path(tmp)
        address, early = start_registry(stack, directory)
        call(early, REGISTRY, OBJECT, 'RegisterEvent', GLib.Variant('(sass)', (EVENT, [], '')))
        assert len(registered(early)) == 1
        observations = {}
        clients = {}
        for mode in ('direct', 'webkit', 'corrected'):
            client_address = address
            if mode != 'direct':
                path = directory / mode
                policy = [f'--broadcast={REGISTRY}.{member}=@{OBJECT}' if mode == 'webkit'
                          else f'--broadcast={REGISTRY}={REGISTRY}.{member}@{OBJECT}'
                          for member in MEMBERS]
                proxy = spawn(stack, ['xdg-dbus-proxy', address, str(path), '--filter', '--sloppy-names',
                                     f'--call={REGISTRY}={REGISTRY}.GetRegisteredEvents@{OBJECT}', *policy])
                for _ in range(60):
                    assert proxy.poll() is None, f'{mode} proxy stopped'
                    if path.is_socket():
                        break
                    time.sleep(.05)
                else:
                    raise RuntimeError(f'{mode} proxy did not create its socket')
                client_address = 'unix:path=' + str(path)
            client = connect(stack, client_address)
            state = observations[mode] = {'initial_registration_readable': False, 'signals': []}
            for member in MEMBERS:
                client.signal_subscribe(REGISTRY, REGISTRY, member, OBJECT, None, Gio.DBusSignalFlags.NONE,
                                        lambda _conn, _sender, _path, _iface, signal, _params, state=state:
                                        state['signals'].append(signal))
            before = registered(client)
            assert len(before) == 1 and before[0][0] == early.get_unique_name()
            state['initial_registration_readable'] = True
            clients[mode] = client

        late = connect(stack, address)
        call(late, REGISTRY, OBJECT, 'RegisterEvent', GLib.Variant('(sass)', (EVENT, [], '')))
        pump(.35)
        for name, client in clients.items():
            observations[name]['late_registration_readable_on_new_query'] = any(
                entry[0] == late.get_unique_name() for entry in registered(client))
        call(late, REGISTRY, OBJECT, 'DeregisterEvent', GLib.Variant('(s)', (EVENT,)))
        pump(.35)

        assert observations['direct']['signals'] == list(MEMBERS), observations
        assert observations['webkit']['signals'] == [], observations
        assert observations['corrected']['signals'] == list(MEMBERS), observations
        assert all(state['late_registration_readable_on_new_query'] for state in observations.values())
    return observations


if __name__ == '__main__':
    print(json.dumps(test(), indent=2))
