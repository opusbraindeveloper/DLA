"""Desktop launcher and maintenance commands."""
from __future__ import annotations

import argparse
import errno
import json
import os
from pathlib import Path
import shutil
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser

from .server import LocalServer, read_token, write_token
from .media_backend import bundled_backend
from .media_merge_backend import bundled_merge_backend
from .google_drive_api import GoogleDriveAPI, read_drive_api_key
from .providers import ProviderRegistry

UNIT = 'google-drive-direct-downloader.service'
DEFAULT_DATA = Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share')) / 'gdrive-downloader'
DEFAULT_DESKTOP_DATA = Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share')) / 'dla'
if os.name == 'nt':
    DEFAULT_DATA = DEFAULT_DESKTOP_DATA = Path(os.environ.get('LOCALAPPDATA') or
                                               Path.home() / 'AppData' / 'Local') / 'DLA'
elif sys.platform == 'darwin':
    DEFAULT_DATA = DEFAULT_DESKTOP_DATA = Path.home() / 'Library' / 'Application Support' / 'DLA'


def ready(port, data_dir):
    try:
        token = read_token(data_dir)
        request = urllib.request.Request(f'http://127.0.0.1:{port}/api/health', headers={'X-App-Token': token})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=1) as response:
            return json.load(response).get('ok') is True
    except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError):
        return False


def launch(args):
    if os.name == 'nt':
        return _windows_browser(args)
    if sys.platform == 'darwin':
        return _macos_browser(args)
    args.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not ready(args.port, args.data_dir):
        # Fail before spawning anything if an unrelated process owns the port.
        with socket.socket() as probe:
            try:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(('127.0.0.1', args.port))
            except OSError as exc:
                raise RuntimeError(f'El puerto {args.port} está ocupado por otra aplicación.') from exc
        unit = Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'systemd/user' / UNIT
        child = None
        if unit.exists() and args.port == 18789 and args.data_dir == DEFAULT_DATA:
            names = [name for name in ('DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'DBUS_SESSION_BUS_ADDRESS') if name in os.environ]
            if names:
                subprocess.run(['systemctl', '--user', 'import-environment', *names], check=True, timeout=10)
            subprocess.run(['systemctl', '--user', 'start', UNIT], check=True, timeout=20)
        else:
            fd = os.open(args.data_dir / 'service.log', os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'ab') as log:
                child = subprocess.Popen([sys.executable, '-m', 'drive_downloader', 'serve', '--port', str(args.port),
                                  '--data-dir', str(args.data_dir)], stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=log, start_new_session=True)
        for _ in range(100):
            if ready(args.port, args.data_dir):
                break
            time.sleep(.1)
        else:
            if child is not None:
                child.terminate()
                try:
                    child.wait(timeout=40)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
            raise RuntimeError('No se pudo iniciar la aplicación. Consulta service.log en la carpeta de datos o el diario del servicio.')
    url = f'http://127.0.0.1:{args.port}/#token={read_token(args.data_dir)}'
    if not webbrowser.open(url, new=1):
        raise RuntimeError('No se pudo abrir el navegador predeterminado.')


def _open_engine(args, *, notifications):
    from .engine import Engine
    backend = bundled_backend()
    merge_backend = bundled_merge_backend()
    supervised_dash = getattr(args, 'enable_supervised_dash', False)
    if supervised_dash and (backend is None or merge_backend is None):
        raise RuntimeError('DASH requiere el extractor y los procesadores multimedia del paquete.')
    key_path = getattr(args, 'drive_api_key_file', None)
    provider = None if key_path is None else ProviderRegistry(
        drive=GoogleDriveAPI(read_drive_api_key(key_path)))
    return Engine(args.data_dir / 'tasks.db', provider=provider, notifications=notifications,
                  media_backend=backend, media_merge_backend=merge_backend,
                  dash_remote_video_queue=supervised_dash)


def _serve_requests(server, engine, *, open_browser=False, shutdown=None):
    stop = shutdown if shutdown is not None else threading.Event()
    server.timeout = .5
    handlers = {}
    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            handlers[signum] = signal.signal(signum, lambda *_: stop.set())
        if stop.is_set():
            return
        engine.start()
        if open_browser and not webbrowser.open(f'{server.expected_origin}/#token={server.token}', new=1):
            raise RuntimeError('No se pudo abrir el navegador predeterminado.')
        while not stop.is_set():
            server.handle_request()
    finally:
        for signum, previous in handlers.items():
            signal.signal(signum, previous)


def _browser_session(args, *, shutdown=None):
    engine = _open_engine(args, notifications=False)
    try:
        with LocalServer(args.port, engine, secrets.token_urlsafe(32)) as server:
            _serve_requests(server, engine, open_browser=True, shutdown=shutdown)
    finally:
        engine.close()


def _windows_browser(args):
    from .windows_state import private_state_directory, runtime_mutex

    if getattr(args, 'enable_supervised_dash', False):
        raise ValueError('El lanzador de Windows aún no admite DASH supervisado.')
    with runtime_mutex(), private_state_directory(args.data_dir):
        return _browser_session(args)


def _macos_browser(args, *, shutdown=None):
    from .macos_state import private_state_directory

    with private_state_directory(args.data_dir):
        return _browser_session(args, shutdown=shutdown)


def serve(args):
    if os.name == 'nt':
        raise ValueError('Usa launch en Windows para abrir la sesión local en el navegador.')
    if sys.platform == 'darwin':
        from .macos_state import private_state_directory

        with private_state_directory(args.data_dir):
            return _serve_unix(args, notifications=False)
    return _serve_unix(args, notifications=True)


def _serve_unix(args, *, notifications):
    args.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    engine = _open_engine(args, notifications=notifications)
    server = None
    try:
        # Bind before rotating the token: a duplicate launch must not invalidate the live app.
        server = LocalServer(args.port, engine, '', gallery_renderer=_gallery_renderer(args))
        server.token = write_token(args.data_dir)
        _serve_requests(server, engine)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            raise RuntimeError(f'El puerto {args.port} está ocupado. No se ha iniciado otra instancia.') from exc
        raise
    finally:
        if server is not None:
            server.server_close()
        engine.close()


def _gallery_renderer(args):
    if not sys.platform.startswith('linux'):
        return None
    from .gallery_renderer import GalleryRenderer, installed_renderer

    if getattr(args, 'gallery_runtime', None) is not None:
        return GalleryRenderer(args.gallery_runtime)
    if getattr(sys, 'frozen', False):
        return installed_renderer()
    return None


def desktop(args):
    """Owned Linux native session; closing preserves intent for the next launch."""
    if os.name == 'nt':
        return _windows_browser(args)
    if sys.platform == 'darwin':
        return _macos_browser(args)
    from .desktop import NativeWindow, load_native_libraries
    GLib, Gtk, _ = load_native_libraries()
    if not Gtk.init_check([])[0]:
        raise RuntimeError("No graphical display is available for the native window")
    engine = _open_engine(args, notifications=False)
    server = None
    thread = None
    window = None
    signal_sources = []
    try:
        experimental = getattr(args, 'gallery_runtime', None) is not None or getattr(args, 'enable_supervised_dash', False)
        server = LocalServer(args.port, engine, secrets.token_urlsafe(32),
                             gallery_renderer=_gallery_renderer(args) if experimental else None,
                             youtube_only=not experimental)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        window = NativeWindow(server.expected_origin, server.token, locale=engine.preferences()['locale'],
                              locale_getter=lambda: engine.preferences()['locale'])
        engine.start()
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal_sources.append(GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, lambda: (window.close(), False)[1]))
        window.run()
    finally:
        for source in signal_sources:
            if GLib.MainContext.default().find_source_by_id(source):
                GLib.source_remove(source)
        if window is not None:
            window.close()
            window.cleanup()
        if server is not None:
            if thread is not None:
                server.shutdown()
                thread.join(3)
            server.server_close()
        engine.close()


def preflight(args):
    import requests
    import bs4
    if os.name == 'nt' or sys.platform == 'darwin':
        if os.name == 'nt':
            from .windows_state import private_state_directory
        else:
            from .macos_state import private_state_directory
        with private_state_directory(args.data_dir), LocalServer(args.port, None, '') as server:
            checks = {'ok': True, 'private_state_verified': True, 'loopback': server.expected_origin}
        print(json.dumps(checks, ensure_ascii=False, indent=2))
        return 0
    args.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    probe = args.data_dir / '.write-test'
    with probe.open('x') as stream:
        stream.write('ok')
    probe.unlink()
    checks = {'python': sys.version.split()[0], 'requests': requests.__version__, 'beautifulsoup4': bs4.__version__,
              'data_writable': True, 'zenity': bool(shutil.which('zenity')),
              'file_manager': bool(shutil.which('nemo') or shutil.which('xdg-open')),
              'graphical_session': bool(os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')),
              'service_healthy': ready(args.port, args.data_dir)}
    with socket.socket() as probe_socket:
        try:
            probe_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe_socket.bind(('127.0.0.1', args.port))
            checks['port_available'] = True
        except OSError:
            checks['port_available'] = False
    checks['ok'] = all(checks[k] for k in ('data_writable', 'zenity', 'file_manager', 'graphical_session')) and (checks['port_available'] or checks['service_healthy'])
    print(json.dumps(checks, ensure_ascii=False, indent=2))
    return 0 if checks['ok'] else 1


def backup(args):
    source = args.data_dir / 'tasks.db'
    if not source.is_file():
        raise ValueError('No existe todavía una base de datos para guardar.')
    target = args.target.expanduser().absolute()
    target.parent.mkdir(parents=True, exist_ok=True)
    # Never overwrite an earlier backup, even if another process creates it concurrently.
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        with sqlite3.connect(source.as_uri() + '?mode=ro', uri=True) as live, sqlite3.connect(target) as destination:
            live.backup(destination)
            result = destination.execute('PRAGMA integrity_check').fetchone()[0]
            if result != 'ok':
                raise RuntimeError('La comprobación de la copia no fue correcta.')
    except Exception:
        target.unlink(missing_ok=True)
        raise
    print(str(target))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if sys.platform.startswith('linux') and len(argv) == 2 and argv[0] == '--gallery-render-worker':
        from .gallery_renderer import worker

        return worker(argv[1])
    if os.name == 'nt' and argv == ['--windows-folder-dialog']:
        from .windows_picker_worker import main as folder_dialog

        return folder_dialog()
    parser = argparse.ArgumentParser(description='DLA — DownLoadAnything. Descargas locales con historial y recuperación.')
    sub = parser.add_subparsers(dest='command', required=True)
    browser_host = os.name == 'nt' or sys.platform == 'darwin'
    dynamic_port = {'desktop', 'launch', 'preflight'} if browser_host else {'desktop'}
    for name in ('serve', 'launch', 'desktop', 'preflight', 'backup'):
        command = sub.add_parser(name)
        command.add_argument('--port', type=int, default=0 if name in dynamic_port else 18789)
        command.add_argument('--data-dir', type=lambda x: Path(x).expanduser().absolute(), default=DEFAULT_DESKTOP_DATA if name == 'desktop' else DEFAULT_DATA)
        if name in ('desktop', 'serve'):
            command.add_argument('--enable-supervised-dash', action='store_true',
                                 help='Habilita DASH supervisado con los backends multimedia del paquete.')
            if sys.platform.startswith('linux'):
                command.add_argument('--gallery-runtime', type=Path,
                                     help='Activa la revisión dinámica con el navegador aislado de la carpeta de prueba.')
        if name in ('desktop', 'serve') or (browser_host and name == 'launch'):
            command.add_argument('--drive-api-key-file', type=lambda value: Path(value).expanduser(),
                                 help='Usa la API oficial para inventarios públicos con una clave local privada.')
        if name == 'backup':
            command.add_argument('target', type=Path)
    args = parser.parse_args(argv)
    minimum_port = 0 if args.command in dynamic_port else 1
    if not minimum_port <= args.port <= 65535:
        parser.error(f'El puerto debe estar entre {minimum_port} y 65535.')
    try:
        return {'serve': serve, 'launch': launch, 'desktop': desktop, 'preflight': preflight, 'backup': backup}[args.command](args) or 0
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f'Error: {exc}', file=sys.stderr)
        if not browser_host and args.command == 'launch' and shutil.which('zenity'):
            subprocess.run(['zenity', '--error', '--title=DLA — DownLoadAnything', '--text=' + str(exc)[:1000]], check=False)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
