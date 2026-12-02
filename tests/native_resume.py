"""Close a real native window mid-transfer, reopen and verify exact resume."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'research/accessibility'))
from drive_downloader.desktop import NativeWindow
from drive_downloader.engine import Engine
from drive_downloader.http_transport import PinnedHTTPClient
from drive_downloader.providers import ProviderRegistry
from drive_downloader.server import LocalServer
from test_engine import TransferServer, PAYLOAD
from nested_x import NestedXServer


def run_fixture():
    result = {'fixture_only': True}
    with tempfile.TemporaryDirectory(prefix='dla-native-resume-') as directory:
        base = Path(directory)
        destination = base / 'downloads'; destination.mkdir()
        transfer = TransferServer()
        payload = PAYLOAD * 16
        transfer.payloads['resume'] = payload
        transfer.modes['resume'] = 'slow'
        worker = threading.Thread(target=transfer.serve_forever, daemon=True); worker.start()

        def session(first):
            registry = ProviderRegistry(http_client=PinnedHTTPClient(allow_private=True, allowed_ports=(transfer.server_port,)))
            engine = Engine(base / 'state.db', registry)
            if first:
                job = engine.create(f'http://127.0.0.1:{transfer.server_port}/file?id=resume', str(destination))
                deadline = time.monotonic() + 5
                while job['id'] in engine.indexing and time.monotonic() < deadline:
                    time.sleep(.01)
                assert engine.get(job['id'])['index_complete']
                engine.action(job['id'], 'start')
            else:
                result['running_intent_preserved'] = engine.jobs()[0]['state'] == 'running'
            server = LocalServer(0, engine, secrets.token_urlsafe(32))
            thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
            window = NativeWindow(server.expected_origin, server.token)
            started = time.monotonic()
            expired = False

            def tick():
                nonlocal expired
                rows = engine.db.rows('SELECT state,bytes FROM files')
                ready = rows and (rows[0]['bytes'] >= 262144 if first else rows[0]['state'] == 'completed')
                if ready:
                    if first:
                        result['closed_during_transfer'] = rows[0]['state'] != 'completed'
                    window.close()
                    return False
                if time.monotonic() - started > 15:
                    expired = True
                    window.close()
                    return False
                return True

            timer = window.GLib.timeout_add(50, tick)
            engine.start()
            try:
                window.run()
            finally:
                if window.GLib.MainContext.default().find_source_by_id(timer):
                    window.GLib.source_remove(timer)
                assert window.cleanup()
                server.shutdown(); server.server_close(); thread.join(3)
                engine.close()
            assert not expired, 'Native session timed out'
            return not window.temporary_path.exists() and not thread.is_alive() and not engine.thread.is_alive()

        try:
            result['first_cleanup'] = session(True)
            transfer.modes['resume'] = 'normal'
            result['second_cleanup'] = session(False)
            result['range_used'] = any(headers.get('Range', '').startswith('bytes=') for _, headers in transfer.requests_seen)
            files = [path for path in destination.rglob('*') if path.is_file()]
            result['exact_bytes'] = len(files) == 1 and hashlib.sha256(files[0].read_bytes()).digest() == hashlib.sha256(payload).digest()
            result['payload_bytes'] = len(payload)
        finally:
            transfer.shutdown(); transfer.server_close(); worker.join(3)
    result['passed'] = all(result.get(key) for key in ('closed_during_transfer', 'running_intent_preserved', 'first_cleanup', 'second_cleanup', 'range_used', 'exact_bytes'))
    (ROOT / 'research/desktop-poc/native-resume-result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))
    return 0 if result['passed'] else 1


def main():
    if '--isolated-child' in sys.argv:
        return run_fixture()
    result_path = ROOT / 'research/desktop-poc/native-resume-result.json'
    with tempfile.TemporaryDirectory(prefix='dla-native-resume-session-') as temporary:
        base = Path(temporary)
        env = dict(os.environ)
        for name in ('DBUS_SESSION_BUS_ADDRESS', 'AT_SPI_BUS_ADDRESS'):
            env.pop(name, None)
        for name in ('CONFIG', 'DATA', 'CACHE', 'RUNTIME'):
            directory = base / name.lower()
            directory.mkdir(mode=0o700)
            env['XDG_' + name + ('_DIR' if name == 'RUNTIME' else '_HOME')] = str(directory)
        env.update(GSETTINGS_BACKEND='memory', GTK_USE_PORTAL='0')
        with NestedXServer(base, base / 'xephyr.log', host_env=env) as nested:
            child = subprocess.run(
                ['dbus-run-session', '--', sys.executable, str(Path(__file__).resolve()), '--isolated-child'],
                cwd=ROOT, env=nested.env, capture_output=True, text=True, timeout=45)
            result = json.loads(result_path.read_text()) if result_path.exists() else {}
            result.update(exit_code=child.returncode, isolated_xdg=True,
                          private_session_bus=True, nested_display=True,
                          stderr_present=bool(child.stderr))
        result['nested_socket_removed'] = nested.socket_removed
    result['private_runtime_removed'] = not base.exists()
    result['passed'] = bool(result.get('passed') and child.returncode == 0
                            and result['nested_socket_removed'] and result['private_runtime_removed'])
    result_path.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
