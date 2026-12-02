"""Isolated native WebKit fixture for the unavailable DASH UI contract.

The fixture serves a minimal page and mock API on owned loopback only. It does
not start LocalServer, Engine, a media backend, or any production endpoint.
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'research/accessibility'))
from drive_downloader.desktop import NativeWindow
from nested_x import NestedXServer


HTML = b'''<!doctype html><html lang="en"><meta charset="utf-8"><title>DLA native media fixture</title>
<body><section id="media-panel">
<p id="media-capability"></p><form id="media-form"><input id="media-source"><button id="media-preview"></button><button id="media-cancel"></button></form>
<p id="media-error"></p><p id="media-status"></p><ul id="media-drafts"></ul>
<section id="media-detail" hidden><h1 id="media-draft-title" tabindex="-1"></h1><p id="media-draft-state"></p><p id="media-review"></p><p id="media-saved"></p>
<select id="media-mode"><option value="original">Original</option><option value="audio">Audio</option><option value="video">Video</option><option value="combined">Combined</option></select>
<div id="media-formats"></div><p id="media-choice"></p><input id="media-destination"><p id="media-transfer-help"></p>
<button id="media-activate">Add to Downloads</button><button id="media-save"></button><button id="media-clear"></button><button id="media-refresh"></button><button id="media-delete"></button>
</section></section><script type="module">
import {createMediaUI} from '/media.js';
window.fixtureErrors=[]; window.fixtureLoaded=false;
addEventListener('error',event=>fixtureErrors.push(event.message));
addEventListener('unhandledrejection',event=>fixtureErrors.push(String(event.reason)));
const fixtureCase=__FIXTURE_CASE__;
window.fixtureCase=fixtureCase;
async function api(path,options={}) {
  const response=await fetch('/mock'+path+'?case='+encodeURIComponent(fixtureCase),{
    method:options.method||'GET',body:options.body,headers:options.body?{'Content-Type':'application/json'}:undefined
  });
  if(!response.ok) throw new Error('mock '+response.status);
  return response.json();
}
const ui=createMediaUI({api,formatBytes:value=>String(value),escapeHTML:value=>String(value).replace(/[&<>"']/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char])),defaultDestination:()=>'/fixture/downloads'});
await ui.load(); document.querySelector('[data-media-open]').click(); window.fixtureLoaded=true;
</script></body></html>'''


class MockServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address):
        super().__init__(address, MockHandler)
        self.lock = threading.Lock()
        self.fixture_case = 'dash'
        self.calls = []

    def set_case(self, value):
        with self.lock:
            self.fixture_case = value

    def record(self, method, path, case, body=None):
        with self.lock:
            self.calls.append({'method': method, 'path': path, 'case': case, 'body': body})

    def activation_calls(self, case):
        with self.lock:
            return [row.copy() for row in self.calls if row['case'] == case and row['method'] == 'POST'
                    and row['path'] == '/mock/media/drafts/fixture-draft/activate']


class MockHandler(BaseHTTPRequestHandler):
    server_version = 'DLAOwnedMock/1'

    def log_message(self, *_args):
        pass

    def send_bytes(self, status, body, content_type):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, value, status=200):
        self.send_bytes(status, json.dumps(value, separators=(',', ':')).encode(), 'application/json')

    def case(self, query):
        requested = parse_qs(query).get('case', [None])[0]
        with self.server.lock:
            current = self.server.fixture_case
        return requested if requested in ('dash', 'http_dash_segments', 'https') else current

    def do_GET(self):
        parsed = urlsplit(self.path)
        case = self.case(parsed.query)
        if parsed.path == '/':
            page = HTML.replace(b'__FIXTURE_CASE__', json.dumps(case).encode())
            self.send_bytes(200, page, 'text/html; charset=utf-8')
        elif parsed.path == '/media.js':
            self.send_bytes(200, (ROOT / 'drive_downloader/static/media.js').read_bytes(), 'text/javascript')
        elif parsed.path == '/i18n.js':
            self.send_bytes(200, (ROOT / 'drive_downloader/static/i18n.js').read_bytes(), 'text/javascript')
        elif parsed.path == '/mock/media/capabilities':
            self.send_json({'discovery': True, 'transfers': True, 'merging': True,
                            'hls_continuous': True, 'hls_pairs': True, 'collections': False, 'busy': False})
        elif parsed.path == '/mock/media/drafts':
            self.send_json([{'id': 'fixture-draft', 'title': 'Owned fixture', 'status': 'selected'}])
        elif parsed.path == '/mock/media/drafts/fixture-draft':
            self.send_json({'id': 'fixture-draft', 'revision': 2, 'status': 'selected',
                'catalog': {'title': 'Owned fixture', 'extractor': 'Generic', 'media_id': 'fixture', 'formats': [{
                    'format_id': 'fixture-format', 'extension': 'mp4', 'protocol': case,
                    'width': 640, 'height': 360, 'fps': 30, 'video_codec': 'avc1',
                    'audio_codec': 'aac', 'language': 'en', 'size': 1024, 'estimated_size': None, 'drm': False}]},
                'selection': {'schema_version': 1, 'extractor': 'Generic', 'media_id': 'fixture',
                              'mode': 'original', 'format_ids': ['fixture-format']}})
        else:
            self.send_json({'error': 'fixture_not_found'}, 404)

    def do_POST(self):
        parsed = urlsplit(self.path)
        case = self.case(parsed.query)
        length = int(self.headers.get('Content-Length', '0'))
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            body = 'invalid-json'
        self.server.record('POST', parsed.path, case, body)
        if parsed.path == '/mock/media/drafts/fixture-draft/activate':
            self.send_json({'id': 'fixture-job', 'state': 'ready'})
        else:
            self.send_json({'error': 'fixture_not_found'}, 404)


def run_fixture():
    result = {'fixture_only': True, 'native_webkit': True, 'real_app_endpoint': False,
              'external_network': False, 'api': 'owned loopback mock', 'cases': {}, 'errors': []}
    server = MockServer(('127.0.0.1', 0))
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    origin = f'http://127.0.0.1:{server.server_port}'
    window = NativeWindow(origin, 'fixture-token')
    GLib = window.GLib
    cases = ('dash', 'http_dash_segments', 'https')
    case_index = 0
    server.set_case(cases[case_index])
    phase = 'waiting'
    busy = False
    clicked_at = None
    positive_seen_at = None
    started = time.monotonic()

    def fail(error):
        result['errors'].append(str(error))
        window.close()

    def evaluate(script, callback):
        def done(_view, task, _data):
            try:
                value = window.view.evaluate_javascript_finish(task)
                callback(json.loads(value.to_string()))
            except Exception as error:
                fail(error)
        window.view.evaluate_javascript(script, -1, None, None, None, done, None)

    def next_case():
        nonlocal case_index, phase, clicked_at, positive_seen_at
        case_index += 1
        clicked_at = positive_seen_at = None
        if case_index == len(cases):
            window.close()
            return
        server.set_case(cases[case_index])
        phase = 'waiting'
        # Fragment-only navigation does not replace the document. Force a real
        # reload so each case receives fresh HTML and a fresh mock API binding.
        window.view.reload()

    def clicked(_value):
        nonlocal busy, phase, clicked_at
        busy = False
        clicked_at = time.monotonic()
        phase = 'clicked'

    def inspect(state):
        nonlocal busy, phase
        busy = False
        try:
            if state['errors']:
                raise AssertionError(state['errors'])
            if phase != 'waiting' or not state['loaded'] or not state['detail']:
                return
            case = cases[case_index]
            assert state['fixture_case'] == case, (case, state)
            expected_disabled = case != 'https'
            assert state['disabled'] is expected_disabled, (case, state)
            assert state['destination'] == '/fixture/downloads'
            if expected_disabled:
                assert 'DASH' in state['help'] and ('disabled' in state['help'] or 'deshabilitado' in state['help'])
            result['cases'][case] = {'button_disabled': state['disabled'], 'help': state['help']}
            phase = 'clicking'
            busy = True
            evaluate("document.getElementById('media-activate').click();JSON.stringify(true)", clicked)
        except Exception as error:
            fail(error)

    def tick():
        nonlocal busy, positive_seen_at
        try:
            if window._closed:
                return False
            if time.monotonic() - started > 20:
                fail(f'native media DASH fixture timeout at {cases[case_index]}:{phase}')
                return False
            case = cases[case_index]
            if phase == 'clicked':
                calls = server.activation_calls(case)
                if case != 'https' and time.monotonic() - clicked_at >= .35:
                    assert not calls, (case, calls)
                    result['cases'][case]['activate_posts'] = 0
                    next_case()
                elif case == 'https' and len(calls) == 1:
                    if positive_seen_at is None:
                        positive_seen_at = time.monotonic()
                    elif time.monotonic() - positive_seen_at >= .2:
                        assert calls[0]['body'] == {'expected_revision': 2, 'destination': '/fixture/downloads'}
                        result['cases'][case]['activate_posts'] = 1
                        result['cases'][case]['request_body'] = calls[0]['body']
                        next_case()
                elif case == 'https' and len(calls) > 1:
                    fail(f'positive control emitted {len(calls)} activate requests')
                return True
            if phase == 'waiting' and not busy:
                busy = True
                evaluate("JSON.stringify({errors:window.fixtureErrors||[],fixture_case:window.fixtureCase||null,loaded:window.fixtureLoaded===true,detail:document.getElementById('media-detail')?.hidden===false,disabled:document.getElementById('media-activate')?.disabled,help:document.getElementById('media-transfer-help')?.textContent||'',destination:document.getElementById('media-destination')?.value||''})", inspect)
            return True
        except Exception as error:
            fail(error)
            return False

    timer = GLib.timeout_add(50, tick)
    try:
        window.run()
    finally:
        if GLib.MainContext.default().find_source_by_id(timer):
            GLib.source_remove(timer)
        result['sandbox_enabled'] = window.context.get_sandbox_enabled()
        result['ephemeral'] = window.context.is_ephemeral()
        result['staging_removed'] = window.cleanup() and not window.temporary_path.exists()
        server.shutdown(); server.server_close(); server_thread.join(3)
        result['mock_server_stopped'] = not server_thread.is_alive()
    result['passed'] = not result['errors'] and all((
        result['cases'].get('dash', {}).get('button_disabled') is True,
        result['cases'].get('dash', {}).get('activate_posts') == 0,
        result['cases'].get('http_dash_segments', {}).get('button_disabled') is True,
        result['cases'].get('http_dash_segments', {}).get('activate_posts') == 0,
        result['cases'].get('https', {}).get('button_disabled') is False,
        result['cases'].get('https', {}).get('activate_posts') == 1,
        result.get('sandbox_enabled'), result.get('ephemeral'), result.get('staging_removed'),
        result.get('mock_server_stopped')))
    result['elapsed_seconds'] = round(time.monotonic() - started, 3)
    return result


def main():
    result_path = ROOT / 'research/desktop-poc/native-media-dash-ui-result.json'
    if '--isolated-child' in sys.argv:
        result = run_fixture()
        result_path.write_text(json.dumps(result, indent=2) + '\n')
        print(json.dumps(result))
        return 0 if result['passed'] else 1
    result_path.unlink(missing_ok=True)
    child = None
    nested = None
    result = {'passed': False}
    with tempfile.TemporaryDirectory(prefix='dla-native-media-dash-session-') as temporary:
        base = Path(temporary)
        env = dict(os.environ)
        for name in ('DBUS_SESSION_BUS_ADDRESS', 'AT_SPI_BUS_ADDRESS'):
            env.pop(name, None)
        for name in ('CONFIG', 'DATA', 'CACHE', 'RUNTIME'):
            directory = base / name.lower()
            directory.mkdir(mode=0o700)
            env['XDG_' + name + ('_DIR' if name == 'RUNTIME' else '_HOME')] = str(directory)
        env.update(GSETTINGS_BACKEND='memory', GTK_USE_PORTAL='0')
        log_path = base / 'xephyr.log'
        try:
            with NestedXServer(base, log_path, host_env=env) as nested:
                child = subprocess.run(
                    ['dbus-run-session', '--', sys.executable, str(Path(__file__).resolve()), '--isolated-child'],
                    cwd=ROOT, env=nested.env, capture_output=True, text=True, timeout=35)
                result = json.loads(result_path.read_text()) if result_path.exists() else {'passed': False}
                result.update(exit_code=child.returncode, isolated_xdg=True, private_session_bus=True,
                              nested_display=True, stderr_present=bool(child.stderr))
            result['nested_socket_removed'] = nested.socket_removed
        except Exception as error:
            result.update(passed=False, launcher_error=str(error), isolated_xdg=True,
                          private_session_bus=False, nested_display=False,
                          xephyr_log_tail=log_path.read_text(errors='replace')[-4000:] if log_path.exists() else '')
    result['private_runtime_removed'] = not base.exists()
    result['passed'] = bool(result.get('passed') and child is not None and child.returncode == 0
                            and result.get('nested_socket_removed') and result['private_runtime_removed'])
    result_path.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
