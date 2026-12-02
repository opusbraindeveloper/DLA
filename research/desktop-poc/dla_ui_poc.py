#!/usr/bin/env python3
"""Actual DLA UI + Engine + LocalServer in a disposable empty database.

No project is created. No provider URL, live service, credential file or user
download is used. Only the process-local token is handed to its own WebKit view.

Native downloads and file choosers are deliberately denied in this startup PoC.
Production report export and link-file import require explicit narrow flows;
this harness is not a replacement launcher for those features.
"""
import hashlib
import json
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from desktop_poc import GLib, Gtk, WebKit2

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from drive_downloader.engine import Engine  # noqa: E402
from drive_downloader.server import LocalServer  # noqa: E402


OBSERVER = """
(() => {
  window.__dlaPoc = {errors:[], fetches:[]};
  const record = value => window.__dlaPoc.errors.push(String(value).slice(0,500));
  addEventListener('error', event => record(event.message || 'resource error'), true);
  addEventListener('unhandledrejection', event => record(event.reason));
  const originalError = console.error;
  console.error = (...args) => {record(args.map(String).join(' ')); originalError.apply(console,args)};
  const originalFetch = window.fetch;
  window.fetch = (...args) => originalFetch(...args).then(response => {
    window.__dlaPoc.fetches.push({path:new URL(response.url).pathname,status:response.status});
    return response;
  });
})();
"""

READ_STATE = """
JSON.stringify({
 errors:window.__dlaPoc?.errors || ['observer missing'],
 fetches:window.__dlaPoc?.fetches || [],
 title:document.title,
 ready_state:document.readyState,
 connection:document.getElementById('connection-label')?.textContent,
 connection_error:!document.getElementById('connection')?.hidden,
 jobs_text:document.getElementById('queue-total')?.textContent,
 credentials_removed_from_fragment:location.hash === '',
 privileged_bridge_absent:typeof window.pywebview === 'undefined' && typeof window.__TAURI__ === 'undefined' && typeof window.require === 'undefined',
 tabs:['discover','queue','library','history','settings'].map(name => ({name, exists:!!document.getElementById(name+'-view')})),
 preferences_enabled:!document.getElementById('settings-fields')?.disabled,
 stylesheet_loaded:[...document.styleSheets].some(sheet => sheet.href?.endsWith('/static/style.css')),
 nav_checks:window.__dlaPoc.nav_checks || []
})
"""


def main():
    output = Path(__file__).resolve().parent
    result = {"fixture_only":True, "actual_dla_components":["Engine", "LocalServer", "static/index.html", "static/app.js", "static/style.css"],
              "dependencies_added":[], "requested_resources":[], "navigation_denials":[]}
    result["asset_sha256"] = {name:hashlib.sha256((ROOT / "drive_downloader/static" / name).read_bytes()).hexdigest()
                              for name in ("index.html", "app.js", "style.css", "brand.svg", "i18n.js")}
    result["versions"] = {"gtk":".".join(map(str,(Gtk.get_major_version(),Gtk.get_minor_version(),Gtk.get_micro_version()))),
                          "webkit":".".join(map(str,(WebKit2.get_major_version(),WebKit2.get_minor_version(),WebKit2.get_micro_version())))}
    started = time.monotonic()
    completed = False
    timeout_source = None
    with tempfile.TemporaryDirectory(prefix="dla-desktop-poc-") as temporary:
        engine = Engine(Path(temporary) / "fixture.sqlite", notifications=False)
        server = LocalServer(0, engine, secrets.token_urlsafe(32))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        engine.start()
        context = None
        window = None
        view = None

        def finish(reason):
            nonlocal completed
            if completed:
                return False
            completed = True
            result["finish_reason"] = reason
            if view:
                view.stop_loading()
            if window:
                window.destroy()
            if Gtk.main_level():
                Gtk.main_quit()
            return False

        def policy(_view, decision, kind):
            if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
                uri = urlsplit(decision.get_navigation_action().get_request().get_uri())
                if (uri.scheme,uri.netloc,uri.path,uri.query) != ("http",server.expected_host,"/",""):
                    result["navigation_denials"].append({"scheme":uri.scheme,"path":uri.path})
                    decision.ignore()
                    return True
            elif kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
                decision.ignore()
                return True
            elif kind == WebKit2.PolicyDecisionType.RESPONSE:
                response = decision.get_response()
                headers = response.get_http_headers()
                if (headers and headers.get_one("Content-Disposition")) or not decision.is_mime_type_supported():
                    decision.ignore()
                    return True
            return False

        def read_done(_view, task, _data):
            try:
                result["renderer"] = json.loads(view.evaluate_javascript_finish(task).to_string())
                view.get_snapshot(WebKit2.SnapshotRegion.VISIBLE, WebKit2.SnapshotOptions.NONE, None, snapshot_done, None)
            except Exception as error:
                result["error"] = str(error)
                finish("read-failed")

        def snapshot_done(_view, task, _data):
            try:
                surface = view.get_snapshot_finish(task)
                surface.write_to_png(str(output / "actual-ui.png"))
                result["screenshot"] = "actual-ui.png"
            except Exception as error:
                result["snapshot_error"] = str(error)
            finish("self-test-complete")

        def inspect():
            # Exercise actual registered tab handlers; no business logic replaced.
            probe = """
            window.__dlaPoc.nav_checks = [];
            for (const name of ['discover','library','settings','history','queue']) {
              document.getElementById(name+'-view').click();
              window.__dlaPoc.nav_checks.push({name, selected:document.getElementById(name+'-view').getAttribute('aria-pressed') === 'true',title:document.getElementById('workspace-title').textContent});
            }
            """
            view.evaluate_javascript(probe, -1, None, None, None, None, None)
            GLib.timeout_add(250, lambda: (view.evaluate_javascript(READ_STATE, -1, None, None, None, read_done, None), False)[1])
            return False

        def load_changed(_view, event):
            if event == WebKit2.LoadEvent.FINISHED and not result.get("loaded"):
                result["loaded"] = True
                GLib.timeout_add(1600, inspect)

        try:
            if not Gtk.init_check([])[0]:
                raise RuntimeError("GTK display unavailable")
            context = WebKit2.WebContext.new_ephemeral()
            context.set_sandbox_enabled(True)
            manager = WebKit2.UserContentManager.new()
            manager.add_script(WebKit2.UserScript.new(OBSERVER, WebKit2.UserContentInjectedFrames.TOP_FRAME,
                                                     WebKit2.UserScriptInjectionTime.START, None, None))
            view = WebKit2.WebView(web_context=context, user_content_manager=manager)
            settings = view.get_settings()
            settings.set_enable_developer_extras(False)
            settings.set_allow_file_access_from_file_urls(False)
            settings.set_allow_universal_access_from_file_urls(False)
            view.connect("decide-policy", policy)
            view.connect("create", lambda *_args: None)
            view.connect("permission-request", lambda _v, req: (req.deny(), True)[1])
            view.connect("run-file-chooser", lambda _v, req: (req.cancel(), True)[1])
            context.connect("download-started", lambda _c, req: req.cancel())
            view.connect("load-changed", load_changed)
            view.connect("resource-load-started", lambda _v, _r, req: result["requested_resources"].append(urlsplit(req.get_uri()).path))
            view.connect("web-process-terminated", lambda *_args: finish("web-process-terminated"))
            window = Gtk.Window(title="DLA — isolated actual UI proof")
            window.set_default_size(1440, 940)
            window.add(view)
            window.connect("delete-event", lambda *_args: (finish("user-closed"),True)[1])
            window.show_all()
            result["window_visible"] = window.get_visible()
            result["sandbox_enabled"] = context.get_sandbox_enabled()
            result["ephemeral"] = context.is_ephemeral()
            view.load_uri(server.expected_origin + "/#token=" + server.token)
            timeout_source = GLib.timeout_add_seconds(15, lambda: finish("timeout"))
            Gtk.main()
        except Exception as error:
            result["error"] = str(error)
            finish("exception")
        finally:
            if timeout_source:
                GLib.source_remove(timeout_source)
            result["database_jobs_count"] = len(engine.jobs())
            server.shutdown()
            server.server_close()
            thread.join(3)
            engine.close()
            result["server_thread_stopped"] = not thread.is_alive()
            result["engine_thread_stopped"] = not engine.thread.is_alive()
            result["server_socket_closed"] = server.socket.fileno() == -1
            result["window_destroyed"] = window is None or not window.get_visible()
    result["temporary_database_removed"] = not Path(temporary).exists()
    state = result.get("renderer", {})
    requests = {(item["path"],item["status"]) for item in state.get("fetches",[])}
    result["passed"] = all((result.get("finish_reason") == "self-test-complete",result.get("window_visible"),result.get("sandbox_enabled"),
                            result.get("ephemeral"),state.get("ready_state") == "complete",state.get("errors") == [],
                            state.get("connection") == "Conectado al servidor local",not state.get("connection_error",True),
                            state.get("privileged_bridge_absent"),state.get("credentials_removed_from_fragment"),state.get("preferences_enabled"),
                            state.get("stylesheet_loaded"),len(state.get("nav_checks",[])) == 5,
                            all(item["selected"] for item in state.get("nav_checks",[])),
                            all((route,200) in requests for route in ("/api/health","/api/jobs","/api/preferences","/api/batches")),
                            result["database_jobs_count"] == 0,result["server_thread_stopped"],result["engine_thread_stopped"],
                            result["server_socket_closed"],result["window_destroyed"],result["temporary_database_removed"]))
    result["elapsed_seconds"] = round(time.monotonic() - started,3)
    (output / "actual-ui-result.json").write_text(json.dumps(result,indent=2) + "\n")
    print(json.dumps({"passed":result["passed"],"finish_reason":result["finish_reason"],"output":str(output / "actual-ui-result.json")}))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
