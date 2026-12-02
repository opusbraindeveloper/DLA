#!/usr/bin/env python3
"""Isolated GTK/WebKit desktop feasibility fixture; never starts the DLA engine.

Uses installed PyGObject + GTK3 + WebKit2 4.1. No JS/Python bridge. The random
session secret exists only in memory and is never written into evidence.
"""
import argparse
import hmac
import json
import secrets
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import GLib, Gtk, WebKit2  # noqa: E402


class Fixture:
    def __init__(self):
        self.token = secrets.token_urlsafe(32)
        self.nonce = secrets.token_urlsafe(24)
        self.events = []
        self.renderer = None
        self.on_report = None
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass  # Never log authentication headers or session HTML.

            def respond(self, status, body=b"", content_type="application/json", extra=None):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'nonce-" + fixture.nonce + "'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def authenticated(self):
                if self.headers.get("Host") != fixture.authority:
                    self.respond(421)
                    return False
                if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + fixture.token):
                    self.respond(401)
                    return False
                origin = self.headers.get("Origin")
                if origin and origin != fixture.base:
                    self.respond(403)
                    return False
                return True

            def do_GET(self):
                if not self.authenticated():
                    return
                fixture.events.append({"method": "GET", "path": self.path})
                if self.path == "/":
                    script = """
                    (async () => {
                      const headers = {Authorization: 'Bearer ' + TOKEN};
                      const r = await fetch('/api/fixture', {headers, cache:'no-store'});
                      const data = await r.json();
                      const denied = await fetch('/api/fixture', {cache:'no-store'});
                      document.querySelector('#status').textContent =
                        `Authenticated API: ${r.status}; fixture: ${data.fixture}; missing token: ${denied.status}`;
                      const evidence = {authenticated_status:r.status, fixture:data.fixture,
                        unauthenticated_status:denied.status,
                        privileged_bridge_absent: typeof window.pywebview === 'undefined' &&
                          typeof window.__TAURI__ === 'undefined' && typeof window.require === 'undefined',
                        rendered_text:document.querySelector('#status').textContent};
                      await fetch('/evidence', {method:'POST', headers:{...headers,'Content-Type':'application/json'}, body:JSON.stringify(evidence)});
                    })().catch(e => {document.querySelector('#status').textContent = String(e)});
                    """.replace("TOKEN", json.dumps(fixture.token))
                    page = ('<!doctype html><meta charset="utf-8"><title>DLA desktop feasibility</title>'
                            '<h1>DLA desktop feasibility fixture</h1><p>Isolated local fixture. No live downloads.</p>'
                            '<p id="status">Loading authenticated API…</p><script nonce="' + fixture.nonce + '">' + script + '</script>')
                    self.respond(200, page.encode(), "text/html; charset=utf-8")
                elif self.path == "/api/fixture":
                    self.respond(200, b'{"fixture":"isolated-desktop-poc"}')
                elif self.path == "/download":
                    self.respond(200, b"fixture only\n", "application/octet-stream", {"Content-Disposition": 'attachment; filename="fixture.txt"'})
                else:
                    self.respond(404)

            def do_POST(self):
                if not self.authenticated():
                    return
                length = int(self.headers.get("Content-Length", "0"))
                if self.path != "/evidence" or not 0 < length < 4096:
                    self.respond(400)
                    return
                fixture.renderer = json.loads(self.rfile.read(length))
                self.respond(200, b"{}")
                if fixture.on_report:
                    GLib.idle_add(fixture.on_report)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.authority = "127.0.0.1:" + str(self.server.server_port)
        self.base = "http://" + self.authority
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("result.json"))
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    result = {"fixture_only": True, "dependencies_added": [], "events": [], "renderer": None}
    start = time.monotonic()
    fixture = Fixture()
    fixture.start()
    window = None
    context = None
    view = None
    completed = False
    stage = False
    timeout_source = None
    result["versions"] = {"gtk": ".".join(str(v) for v in (Gtk.get_major_version(), Gtk.get_minor_version(), Gtk.get_micro_version())),
                          "webkit": ".".join(str(v) for v in (WebKit2.get_major_version(), WebKit2.get_minor_version(), WebKit2.get_micro_version()))}

    def request(path, **headers):
        req = urllib.request.Request(fixture.base + path, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=2) as response:
                return response.status
        except urllib.error.HTTPError as error:
            return error.code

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
        if kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
            result["events"].append("popup_denied")
            decision.ignore()
            return True
        if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
            uri = decision.get_navigation_action().get_request().get_uri()
            parsed = urlsplit(uri)
            allowed = uri == fixture.base + "/" or (stage and uri == fixture.base + "/download")
            if not allowed:
                result["events"].append("navigation_denied:" + parsed.scheme + ":" + (parsed.path or "/"))
                decision.ignore()
                return True
        if kind == WebKit2.PolicyDecisionType.RESPONSE:
            uri = decision.get_response().get_uri()
            if uri == fixture.base + "/download":
                result["events"].append("download_response_denied")
                decision.ignore()
                return True
        return False

    def create(*_args):
        result["events"].append("popup_denied")
        return None

    def download(_context, item):
        result["events"].append("download_cancelled")
        item.cancel()

    def authenticated_load(path):
        req = WebKit2.URIRequest.new(fixture.base + path)
        req.get_http_headers().replace("Authorization", "Bearer " + fixture.token)
        view.load_request(req)

    def security_tests():
        nonlocal stage
        if stage:
            return False
        stage = True
        result["renderer"] = fixture.renderer
        # Real WebKit JS popup attempt, native navigation policies, attachment response.
        view.evaluate_javascript("window.open('http://127.0.0.1:1/popup','_blank')", -1, None, None, None, None, None)
        GLib.timeout_add(250, lambda: (view.load_uri("http://127.0.0.1:1/outside"), False)[1])
        GLib.timeout_add(500, lambda: (view.load_uri("file:///dla-fixture-forbidden"), False)[1])
        GLib.timeout_add(750, lambda: (authenticated_load("/download"), False)[1])
        GLib.timeout_add(1800, lambda: finish("self-test-complete"))
        return False

    try:
        result["http_preflight"] = {
            "missing_token": request("/api/fixture"),
            "valid_token": request("/api/fixture", Authorization="Bearer " + fixture.token),
            "foreign_origin": request("/api/fixture", Authorization="Bearer " + fixture.token, Origin="http://127.0.0.1:1"),
            "foreign_host": request("/api/fixture", Authorization="Bearer " + fixture.token, Host="fixture.invalid")}
        if not Gtk.init_check([])[0]:
            raise RuntimeError("GTK cannot connect to display; actual renderer not verified")
        context = WebKit2.WebContext.new_ephemeral()
        context.set_sandbox_enabled(True)
        context.connect("download-started", download)
        view = WebKit2.WebView.new_with_context(context)
        settings = view.get_settings()
        settings.set_enable_developer_extras(False)
        settings.set_allow_file_access_from_file_urls(False)
        settings.set_allow_universal_access_from_file_urls(False)
        # Enable automatic popup attempts so the self-test reaches host denial.
        settings.set_javascript_can_open_windows_automatically(True)
        result["sandbox_enabled"] = context.get_sandbox_enabled()
        result["ephemeral"] = context.is_ephemeral()
        view.connect("decide-policy", policy)
        view.connect("create", create)
        view.connect("permission-request", lambda _v, req: (req.deny(), True)[1])
        view.connect("run-file-chooser", lambda _v, req: (req.cancel(), True)[1])
        view.connect("context-menu", lambda *_args: True)
        view.connect("web-process-terminated", lambda _v, reason: finish("web-process-terminated:" + str(reason)))
        window = Gtk.Window(title="DLA desktop feasibility — isolated fixture")
        window.set_default_size(800, 400)
        window.add(view)
        window.connect("delete-event", lambda *_args: (finish("user-closed"), True)[1])
        fixture.on_report = security_tests
        window.show_all()
        result["window_visible"] = window.get_visible()
        authenticated_load("/")
        timeout_source = GLib.timeout_add_seconds(15, lambda: finish("timeout"))
        Gtk.main()
    except Exception as error:
        result["error"] = str(error)
        finish("exception")
    finally:
        if timeout_source:
            GLib.source_remove(timeout_source)
        fixture.close()
        result["server_thread_stopped"] = not fixture.thread.is_alive()
        result["window_destroyed"] = window is None or not window.get_visible()
        result["server_socket_closed"] = fixture.server.socket.fileno() == -1
        result["http_events"] = fixture.events
        result["elapsed_seconds"] = round(time.monotonic() - start, 3)
        events = result["events"]
        renderer = result.get("renderer") or {}
        result["passed"] = all((
            result.get("finish_reason") == "self-test-complete",
            result.get("sandbox_enabled"), result.get("ephemeral"), result.get("window_visible"),
            renderer.get("authenticated_status") == 200,
            renderer.get("unauthenticated_status") == 401,
            renderer.get("fixture") == "isolated-desktop-poc",
            renderer.get("privileged_bridge_absent"),
            "popup_denied" in events,
            "navigation_denied:http:/outside" in events,
            "navigation_denied:file:/dla-fixture-forbidden" in events,
            "download_response_denied" in events,
            result["server_thread_stopped"], result["server_socket_closed"], result["window_destroyed"],
            result["http_preflight"] == {"missing_token":401,"valid_token":200,"foreign_origin":403,"foreign_host":421},
        ))
        args.output.write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps({"passed":result["passed"], "finish_reason":result["finish_reason"], "output":str(args.output)}))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
