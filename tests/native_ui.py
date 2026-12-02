"""Real GTK/WebKit import, transfer and report fixture; no user downloads.

Native chooser decisions are injected with fixture paths. WebKit's chooser,
File API, DLA UI, authenticated server, writer and download signals are real.
DOM actions target the fixture; native chooser paths are injected.
"""
import hashlib
import json
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from drive_downloader.desktop import NativeWindow
from drive_downloader.engine import Engine
from drive_downloader.http_transport import PinnedHTTPClient
from drive_downloader.providers import ProviderRegistry
from drive_downloader.server import LocalServer
from test_engine import TransferServer, PAYLOAD


def main():
    native_dialogs = '--native-dialogs' in sys.argv
    output = ROOT / 'research/desktop-poc' / ('native-dialog-workflow-result.json' if native_dialogs else 'native-workflow-result.json')
    result = {'fixture_only': True, 'chooser_decisions': 'actual GTK dialogs with automated local choices' if native_dialogs else 'injected fixture paths', 'errors': []}
    with tempfile.TemporaryDirectory(prefix='dla-native-workflow-') as temporary:
        base = Path(temporary)
        destination = base / 'downloads'; destination.mkdir()
        transfer = TransferServer()
        transfer_thread = threading.Thread(target=transfer.serve_forever, daemon=True); transfer_thread.start()
        registry = ProviderRegistry(http_client=PinnedHTTPClient(allow_private=True, allowed_ports=(transfer.server_port,)))
        engine = Engine(base / 'state.db', registry)
        server = LocalServer(0, engine, secrets.token_urlsafe(32))
        server_thread = threading.Thread(target=server.serve_forever, daemon=True); server_thread.start()
        engine.start()
        source = base / 'links.txt'
        links = '\n'.join(f'http://127.0.0.1:{transfer.server_port}/file?id=native{i}' for i in range(2))
        source.write_text(links)
        exported = base / 'report.jsonl'
        window = NativeWindow(server.expected_origin, server.token,
                              choose_import=None if native_dialogs else lambda: source,
                              choose_export=None if native_dialogs else lambda _name: exported)
        GLib, Gtk, WebKit2 = window.GLib, window.Gtk, window.WebKit2
        window.view.get_user_content_manager().add_script(WebKit2.UserScript.new(
            "window.nativeErrors=[];addEventListener('error',e=>nativeErrors.push(e.message));addEventListener('unhandledrejection',e=>nativeErrors.push(String(e.reason)));",
            WebKit2.UserContentInjectedFrames.TOP_FRAME, WebKit2.UserScriptInjectionTime.START, None, None))
        stage = 0
        busy = False
        started = time.monotonic()

        def fail(error):
            result['errors'].append(str(error))
            window.close()

        def evaluate(script, callback=None):
            def done(_view, task, _data):
                try:
                    value = window.view.evaluate_javascript_finish(task)
                    if callback:
                        callback(json.loads(value.to_string()))
                except Exception as error:
                    fail(error)
            window.view.evaluate_javascript(script, -1, None, None, None, done, None)

        def inspect(state):
            nonlocal stage, busy
            busy = False
            try:
                if state['errors']:
                    raise AssertionError(state['errors'])
                if stage == 0 and state['ready']:
                    stage = 1
                    script = "document.getElementById('new-job').click();document.getElementById('destination').value=" + json.dumps(str(destination)) + ";document.getElementById('source-file').focus();JSON.stringify(true)"
                    def choose(_value):
                        window.view.grab_focus()
                        evaluate("document.getElementById('source-file').click();JSON.stringify(true)")
                    evaluate(script, choose)
                elif stage == 1 and state['source'] == links:
                    result['native_import'] = 'import_selected' in window.events
                    stage = 2
                    evaluate("document.getElementById('create-submit').click();JSON.stringify(true)")
                elif stage == 2 and state['preview']:
                    stage = 3
                    evaluate("document.getElementById('create-submit').click();JSON.stringify(true)")
                elif stage == 3 and len(engine.jobs()) == 2 and all(job['index_complete'] for job in engine.jobs()) and state['group']:
                    result['reviewed_creation'] = True
                    stage = 4
                    evaluate("document.querySelector('[data-group-action=start]').click();JSON.stringify(true)")
                elif stage == 4 and state['export_ready'] and all(job['state'] == 'completed' for job in engine.jobs()):
                    for job in engine.jobs():
                        item = engine.files(job['id'])['items'][0]
                        assert hashlib.sha256((Path(job['destination']) / item['path']).read_bytes()).digest() == hashlib.sha256(PAYLOAD).digest()
                    result['exact_native_transfers'] = 2
                    stage = 5
                    evaluate("document.querySelector('[data-group-action=export]').click();JSON.stringify(true)")
                elif stage == 5 and exported.exists():
                    records = [json.loads(line) for line in exported.read_text().splitlines()]
                    assert records[-1].get('complete') is True
                    result['native_report_export'] = 'export_finished' in window.events
                    result['report_records'] = len(records)
                    stage = 6
                    evaluate("document.getElementById('library-view').click();JSON.stringify(true)")
                elif stage == 6 and state['library_cards'] == 2:
                    result['library_destination_visible'] = state['library_destinations'] == 2
                    stage = 7
                    evaluate("(()=>{const b=document.querySelector('[data-library-action=details]');b.focus();b.click();b.click();b.dispatchEvent(new MouseEvent('dblclick',{bubbles:true,detail:2}));return JSON.stringify(true)})()")
                elif stage == 7 and state['active'] == 'detail-title':
                    assert len(engine.jobs()) == 2
                    result['library_double_click_idempotent'] = True
                    result['library_detail_focus'] = True
                    window.view.set_zoom_level(2.0)
                    stage = 8
                    evaluate("(()=>{document.getElementById('settings-view').click();document.getElementById('settings-language').value='es';document.getElementById('settings-motion').checked=true;document.getElementById('settings-form').requestSubmit();return JSON.stringify(true)})()")
                elif stage == 8 and state['locale'] == 'es' and state['motion'] and not state['settings_busy']:
                    result['spanish_native_render'] = state['settings_label'] == 'Ajustes'
                    result['webkit_zoom_200'] = abs(window.view.get_zoom_level() - 2.0) < .01
                    result['zoom_200_no_document_overflow'] = not state['overflow']
                    stage = 9
                    evaluate("(()=>{document.getElementById('settings-language').value='en';document.getElementById('settings-form').requestSubmit();return JSON.stringify(true)})()")
                elif stage == 9 and state['locale'] == 'en' and state['motion'] and not state['settings_busy']:
                    result['english_native_render'] = state['settings_label'] == 'Settings'
                    result['reduced_motion_native_render'] = True
                    window.view.set_zoom_level(1.0)
                    stage = 10
                    window.view.load_uri('http://127.0.0.1:1/forbidden')
                elif stage == 10 and 'navigation_denied' in window.events:
                    stage = 11
                    window.view.load_uri('file:///dla-native-forbidden')
                elif stage == 11 and window.events.count('navigation_denied') >= 2:
                    result['external_and_file_navigation_denied'] = True
                    result['privileged_bridge_absent'] = state['bridge_absent']
                    result['token_removed_from_fragment'] = state['no_fragment']
                    window.close()
            except Exception as error:
                fail(error)

        def tick():
            nonlocal busy
            if window._closed:
                return False
            if time.monotonic() - started > 35:
                fail(f'Native workflow timeout at stage {stage}; events={window.events}')
                return False
            if not busy:
                busy = True
                evaluate("JSON.stringify({errors:window.nativeErrors||[],ready:document.getElementById('settings-fields')?.disabled===false,source:document.getElementById('source')?.value,preview:document.getElementById('batch-preview')?.hidden===false,group:document.getElementById('group-select')?.value,export_ready:document.querySelector('[data-group-action=export]')?.disabled===false,library_cards:document.querySelectorAll('.library-card').length,library_destinations:document.querySelectorAll('.library-destination').length,active:document.activeElement?.id,locale:document.documentElement.lang,motion:document.documentElement.classList.contains('reduced-motion'),settings_busy:document.getElementById('settings-save')?.disabled===true,settings_label:document.getElementById('settings-view')?.innerText.trim(),overflow:document.documentElement.scrollWidth>document.documentElement.clientWidth,bridge_absent:typeof window.require==='undefined'&&typeof window.pywebview==='undefined'&&typeof window.__TAURI__==='undefined',no_fragment:location.hash===''})", inspect)
            return True

        dialogs_seen = set()
        def choose_native_dialog():
            for dialog in list(window._dialogs):
                if not isinstance(dialog, Gtk.FileChooserDialog):
                    continue
                save = dialog.get_action() == Gtk.FileChooserAction.SAVE
                target = exported if save else source
                if dialog not in dialogs_seen:
                    dialogs_seen.add(dialog)
                    if save:
                        dialog.set_current_folder(str(target.parent))
                        dialog.set_current_name(target.name)
                    else:
                        dialog.set_filename(str(target))
                    continue
                if dialog.get_filename() == str(target):
                    result['native_save_dialog' if save else 'native_open_dialog'] = True
                    dialog.response(Gtk.ResponseType.OK)
            return not window._closed

        chooser_timer = GLib.timeout_add(100, choose_native_dialog) if native_dialogs else None
        timer = GLib.timeout_add(100, tick)
        try:
            window.run()
        finally:
            if GLib.MainContext.default().find_source_by_id(timer):
                GLib.source_remove(timer)
            if chooser_timer and GLib.MainContext.default().find_source_by_id(chooser_timer):
                GLib.source_remove(chooser_timer)
            result['events'] = list(window.events)
            result['sandbox_enabled'] = window.context.get_sandbox_enabled()
            result['ephemeral'] = window.context.is_ephemeral()
            result['staging_removed'] = window.cleanup() and not window.temporary_path.exists()
            server.shutdown(); server.server_close(); server_thread.join(3)
            engine.close()
            transfer.shutdown(); transfer.server_close(); transfer_thread.join(3)
            result['threads_stopped'] = not any(thread.is_alive() for thread in (server_thread, transfer_thread, engine.thread))
    result['passed'] = not result['errors'] and all(result.get(key) for key in (
        'native_import', 'reviewed_creation', 'exact_native_transfers', 'native_report_export',
        'library_destination_visible', 'library_double_click_idempotent', 'library_detail_focus',
        'spanish_native_render', 'english_native_render', 'webkit_zoom_200',
        'zoom_200_no_document_overflow', 'reduced_motion_native_render',
        'external_and_file_navigation_denied', 'privileged_bridge_absent', 'token_removed_from_fragment',
        'sandbox_enabled', 'ephemeral', 'staging_removed', 'threads_stopped'))
    if native_dialogs:
        result['passed'] = result['passed'] and result.get('native_open_dialog', False) and result.get('native_save_dialog', False)
    result['elapsed_seconds'] = round(time.monotonic() - started, 3)
    output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
