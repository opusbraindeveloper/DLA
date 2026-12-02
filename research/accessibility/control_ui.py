#!/usr/bin/python3
"""Minimal HTML and actual DLA, created only after listener registration."""
import json
import hashlib
import os
import secrets
import shutil
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path
import gi
gi.require_version("Gtk","3.0")
gi.require_version("GdkX11","3.0")
gi.require_version("WebKit2","4.1")
from gi.repository import GdkX11, GLib, Gtk, WebKit2
from nested_x import focus_owned_nested_window, press_nested_key

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from drive_downloader.engine import Engine
from drive_downloader.server import LocalServer

HTML = '''<!doctype html><html lang="en"><title>Minimal focus control</title>
<h1>Minimal focus control</h1><button id="first">First control</button>
<label for="second">Second control</label><input id="second">
<button id="third">Third control</button><script>
window.probeEvents=[];
for(const type of ['keydown','keyup','focusin','focusout'])
 document.addEventListener(type,e=>probeEvents.push({type,id:e.target.id,key:e.key||'',trusted:e.isTrusted}),true);
</script></html>'''
OBSERVER = """window.controlEvents=[]; for(const type of ['keydown','keyup','focusin','focusout']) document.addEventListener(type,e=>controlEvents.push({type,id:e.target.id,key:e.key||'',trusted:e.isTrusted}),true);"""
control = Path(sys.argv[1])
GLib.set_prgname("dla-keyboard-control")
Gtk.init([])
window = Gtk.Window(title="Owned keyboard accessibility control")
window.set_default_size(1200,820)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
native = Gtk.Button(label="Native keyboard baseline")
box.pack_start(native,False,False,0)
notebook = Gtk.Notebook()
box.pack_start(notebook,True,True,0)
window.add(box)
window.show_all()
(control / "native-ready").touch()
views = {}
server = engine = thread = None
temporary_context = tempfile.TemporaryDirectory(prefix="dla-control-engine-")
temporary = temporary_context.name

def poll():
    global server,engine,thread
    path = control / "command.json"
    if not path.exists():
        return True
    item = json.loads(path.read_text())
    path.unlink()
    reply = control / "reply.json"
    if item.get("quit"):
        Gtk.main_quit()
        return False
    if item.get("create"):
        static_dir = ROOT/"drive_downloader/static"
        if os.environ.get("DLA_CONTROL_TITLE_FOCUS")=="1":
            original = static_dir
            static_dir = Path(temporary)/"static-clone"
            shutil.copytree(original,static_dir)
            replacements = {
                "index.html":('<h2 id="create-title">','<h2 id="create-title" tabindex="-1">'),
                "app.js":("$('create-dialog').showModal(); $('source').focus();","$('create-dialog').showModal(); $('create-title').focus();")}
            evidence={"temporary_clone_only":True,"changes":{},"original_sha256":{}}
            for name,(before,after) in replacements.items():
                text=(static_dir/name).read_text()
                if text.count(before)!=1:
                    raise RuntimeError("Static clone experiment match is not unique: "+name)
                evidence["original_sha256"][name]=hashlib.sha256((original/name).read_bytes()).hexdigest()
                (static_dir/name).write_text(text.replace(before,after))
                evidence["changes"][name]={"before":before,"after":after,"clone_sha256":hashlib.sha256((static_dir/name).read_bytes()).hexdigest()}
            (control/"static-experiment.json").write_text(json.dumps(evidence,indent=2))
        engine = Engine(Path(temporary)/"fixture.sqlite",notifications=False)
        server = LocalServer(0,engine,secrets.token_urlsafe(32),static_dir=static_dir)
        thread = threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        engine.start()
        if os.environ.get("DLA_CONTROL_TITLE_PRODUCT")=="1":
            names=("index.html","app.js","style.css","i18n.js","brand.svg")
            originals={name:hashlib.sha256((static_dir/name).read_bytes()).hexdigest() for name in names}
            served={}
            for name in names:
                route="/index.html" if name=="index.html" else "/static/"+name
                with urllib.request.urlopen(server.expected_origin+route,timeout=3) as response:
                    served[name]=hashlib.sha256(response.read()).hexdigest()
            evidence={"variant_mode":"actual_product","temporary_clone_only":False,
                "static_asset_mutations":[],"original_sha256":originals,"served_sha256":served,
                "served_hashes_match_product":originals==served,
                "server_uses_product_static_directory":server.static_dir.resolve()==(ROOT/"drive_downloader/static").resolve()}
            (control/"static-experiment.json").write_text(json.dumps(evidence,indent=2))
        for name in ("minimal","dla"):
            context = WebKit2.WebContext.new_ephemeral()
            context.set_sandbox_enabled(True)
            view = WebKit2.WebView(web_context=context)
            views[name] = view
            view.get_settings().set_allow_file_access_from_file_urls(False)
            view.connect("run-file-chooser",lambda _v,req:(req.cancel(),True)[1])
            view.connect("permission-request",lambda _v,req:(req.deny(),True)[1])
            view.connect("create",lambda *_:None)
            context.connect("download-started",lambda _c,req:req.cancel())
            view.connect("load-changed",lambda _v,event,n=name:(control/(n+"-ready")).touch() if event==WebKit2.LoadEvent.FINISHED else None)
            notebook.append_page(view,Gtk.Label(label=name))
            view.show()
            if name=="minimal":
                view.load_html(HTML,"http://minimal.invalid/")
            else:
                view.load_uri(server.expected_origin+"/#token="+server.token)
        notebook.set_current_page(0)
        reply.write_text(json.dumps({"value":"webviews created after listeners"}))
        return True
    if item.get("activate"):
        window.present()
        focus_owned_nested_window(GdkX11.X11Window.get_xid(window.get_window()))
        native.grab_focus()
        reply.write_text(json.dumps({"value":"native baseline focused"}))
        return True
    if "select" in item:
        notebook.set_current_page(0 if item["select"]=="minimal" else 1)
        views[item["select"]].grab_focus()
        reply.write_text(json.dumps({"value":"view selected"}))
        return True
    if "key" in item:
        press_nested_key(item["key"],tuple(item.get("modifiers",[])))
        reply.write_text(json.dumps({"value":"nested key sent"}))
        return True
    if "js" in item:
        def done(view,result,_data):
            try:
                value=view.evaluate_javascript_finish(result).to_string()
            except Exception as error:
                value=str(error)
            reply.write_text(json.dumps({"value":value}))
        views[item["view"]].evaluate_javascript(item["js"],-1,None,None,None,done,None)
        return True
    raise ValueError("Unknown fixture command")

GLib.timeout_add(80,poll)
GLib.timeout_add_seconds(110,lambda:(Gtk.main_quit(),False)[1])
Gtk.main()
window.destroy()
cleanup={"window_destroyed":not window.get_visible()}
if server:
    cleanup["jobs"]=len(engine.jobs())
    server.shutdown()
    server.server_close()
    thread.join(3)
    engine.close()
    cleanup.update(server_stopped=not thread.is_alive(),engine_stopped=not engine.thread.is_alive(),socket_closed=server.socket.fileno()==-1)
if (control/"static-experiment.json").exists():
    evidence=json.loads((control/"static-experiment.json").read_text())
    evidence["product_assets_unchanged"]=all(hashlib.sha256((ROOT/"drive_downloader/static"/name).read_bytes()).hexdigest()==digest for name,digest in evidence["original_sha256"].items())
    (control/"static-experiment.json").write_text(json.dumps(evidence,indent=2))
temporary_context.cleanup()
cleanup["temporary_database_removed"]=not Path(temporary).exists()
(control/"cleanup.json").write_text(json.dumps(cleanup))
