#!/usr/bin/python3
"""Actual DLA in a disposable engine; accepts only local test DOM commands."""
import json
import os
import secrets
import sys
import tempfile
import threading
from pathlib import Path

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, WebKit2

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from drive_downloader.engine import Engine
from drive_downloader.server import LocalServer

control = Path(sys.argv[1])
GLib.set_prgname("dla-a11y-fixture")
with tempfile.TemporaryDirectory(prefix="dla-a11y-engine-") as temporary:
    engine = Engine(Path(temporary) / "fixture.sqlite", notifications=False)
    server = LocalServer(0, engine, secrets.token_urlsafe(32))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    engine.start()
    Gtk.init([])
    context = WebKit2.WebContext.new_ephemeral()
    context.set_sandbox_enabled(True)
    view = WebKit2.WebView(web_context=context)
    view.get_settings().set_allow_file_access_from_file_urls(False)
    view.get_settings().set_allow_universal_access_from_file_urls(False)
    view.connect("permission-request", lambda _v, req: (req.deny(), True)[1])
    view.connect("run-file-chooser", lambda _v, req: (req.cancel(), True)[1])
    view.connect("create", lambda *_: None)
    context.connect("download-started", lambda _c, req: req.cancel())
    window = Gtk.Window(title="DLA isolated accessibility fixture")
    window.set_default_size(1440, 940)
    window.set_accept_focus(False)
    native_diagnostic = None
    if os.environ.get("DLA_PROBE_NESTED_DISPLAY"):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        native_diagnostic = Gtk.Button(label="Native focus diagnostic (fixture wrapper)")
        box.pack_start(native_diagnostic,False,False,0)
        box.pack_start(view,True,True,0)
        window.add(box)
    else:
        window.add(view)
    window.show_all()
    view.connect("load-changed", lambda _v, event: (control / "loaded").touch() if event == WebKit2.LoadEvent.FINISHED else None)
    view.load_uri(server.expected_origin + "/#token=" + server.token)

    def poll():
        command = control / "command.json"
        if not command.exists():
            return True
        item = json.loads(command.read_text())
        command.unlink()
        if item.get("quit"):
            Gtk.main_quit()
            return False
        if item.get("activate_fixture"):
            window.set_accept_focus(True)
            window.present()
            view.grab_focus()
            # Target only this owned native window; no synthetic key input.
            window.get_window().focus(Gdk.CURRENT_TIME)
            if os.environ.get("DLA_PROBE_NESTED_DISPLAY"):
                gi.require_version("GdkX11","3.0")
                from gi.repository import GdkX11
                from nested_x import focus_owned_nested_window
                focus_owned_nested_window(GdkX11.X11Window.get_xid(window.get_window()))
            (control / "reply.json").write_text(json.dumps({"value":"fixture activation requested"}))
            return True
        if item.get("native_state"):
            (control / "reply.json").write_text(json.dumps({"value":{
                "window_active":window.is_active(),"toplevel_focus":window.has_toplevel_focus(),
                "view_has_focus":view.has_focus(),"view_is_focus":view.is_focus()}}))
            return True
        if item.get("reload_fixture"):
            view.reload()
            (control / "reply.json").write_text(json.dumps({"value":"fixture reload requested"}))
            return True
        if item.get("nested_key"):
            from nested_x import press_nested_key
            press_nested_key(item["nested_key"],tuple(item.get("modifiers",[])))
            (control / "reply.json").write_text(json.dumps({"value":"owned nested key sent"}))
            return True
        if item.get("native_focus_diagnostic"):
            native_diagnostic.grab_focus()
            (control / "reply.json").write_text(json.dumps({"value":"native fixture button focused"}))
            return True
        def done(_view, result, _data):
            try:
                value = view.evaluate_javascript_finish(result).to_string()
            except Exception as error:
                value = str(error)
            (control / "reply.json").write_text(json.dumps({"value": value}))
        view.evaluate_javascript(item["js"], -1, None, None, None, done, None)
        return True

    GLib.timeout_add(100, poll)
    GLib.timeout_add_seconds(90, lambda: (Gtk.main_quit(), False)[1])
    Gtk.main()
    view.stop_loading()
    window.destroy()
    jobs_count = len(engine.jobs())
    server.shutdown()
    server.server_close()
    thread.join(3)
    engine.close()
    cleanup = {"jobs":jobs_count,"engine_stopped":not engine.thread.is_alive(),
        "server_stopped":not thread.is_alive(),"window_destroyed":not window.get_visible(),
        "server_socket_closed":server.socket.fileno() == -1}
cleanup["temporary_database_removed"] = not Path(temporary).exists()
(control / "cleanup.json").write_text(json.dumps(cleanup))
