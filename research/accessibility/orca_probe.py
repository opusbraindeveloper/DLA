#!/usr/bin/python3
"""Real AT-SPI events and installed Orca speech pipeline, with no device input."""
import json
import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

import gi
gi.require_version("Atspi", "2.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Atspi, GLib

HERE = Path(__file__).resolve().parent
control = Path(sys.argv[1])
native_focus = os.environ.get("DLA_PROBE_NATIVE_FOCUS") == "1"
prefix = "xephyr-" if os.environ.get("DLA_PROBE_NESTED_DISPLAY") else "native-" if native_focus else ""
result = {"events":[],"utterances":[],"dom_commands":[],"tree":[],"presentations":[]}
ui = None
ui_log = None

def pump(seconds):
    until = time.monotonic() + seconds
    context = GLib.MainContext.default()
    while time.monotonic() < until:
        while context.pending():
            context.iteration(False)
        time.sleep(.02)

def apps():
    desktop = Atspi.get_desktop(0)
    return [desktop.get_child_at_index(i) for i in range(desktop.get_child_count())]

def belongs_to_fixture(pid):
    while pid > 1:
        if pid in {ui.pid if ui else -1, os.getpid()}:
            return True
        try:
            pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")",1)[1].split()[1])
        except (OSError,ValueError):
            return False
    return False

def verified_apps():
    found = apps()
    # Verify ownership before reading names or descendant content.
    for app in found:
        if not belongs_to_fixture(app.get_process_id()):
            raise RuntimeError("Unexpected application on private accessibility bus")
    return found

def snapshot():
    records = []
    def walk(obj, depth=0):
        if depth > 18 or len(records) > 600:
            return
        records.append({"name":obj.get_name(),"role":obj.get_role_name(),"depth":depth,
                        "focused":obj.get_state_set().contains(Atspi.StateType.FOCUSED)})
        for index in range(obj.get_child_count()):
            walk(obj.get_child_at_index(index),depth+1)
    for app in verified_apps():
        walk(app)
    return records

def command(js=None, activate_fixture=False, native_state=False, reload_fixture=False,nested_key=None,native_focus_diagnostic=False):
    reply = control / "reply.json"
    reply.unlink(missing_ok=True)
    payload = ({"activate_fixture":True} if activate_fixture else {"native_state":True} if native_state
               else {"reload_fixture":True} if reload_fixture else {"nested_key":nested_key} if nested_key
               else {"native_focus_diagnostic":True} if native_focus_diagnostic else {"js":js})
    (control / "command.json").write_text(json.dumps(payload))
    deadline = time.monotonic()+5
    while not reply.exists() and time.monotonic()<deadline:
        pump(.1)
    if not reply.exists():
        raise RuntimeError("Fixture DOM command timed out")
    result["dom_commands"].append(json.loads(reply.read_text()))
    pump(1)

try:
    pump(.5)
    result["private_bus_initial_application_count"] = len(apps())
    if result["private_bus_initial_application_count"]:
        raise RuntimeError("Private accessibility desktop was not empty")
    ui_log = open(HERE / (prefix + "fixture.log"),"w")
    ui = subprocess.Popen(["/usr/bin/python3",str(HERE / "fixture_ui.py"),str(control)],stdout=ui_log,stderr=ui_log)
    deadline = time.monotonic()+20
    while not (control / "loaded").exists() and time.monotonic()<deadline:
        pump(.2)
    if not (control / "loaded").exists():
        raise RuntimeError("Actual DLA UI did not load")
    pump(2)
    result["pre_orca_tree"] = snapshot()
    if not any(node["role"] == "document web" for node in result["pre_orca_tree"]):
        raise RuntimeError("No actual WebKit document on private AT-SPI bus")
    result["fixture_ownership_verified_before_orca"] = True

    from orca import debug, event_manager, orca, orca_modifier_manager, settings_manager, speech, script_manager
    from orca import orca_platform
    result["versions"] = {"orca":orca_platform.version,"atspi":list(Atspi.get_version())}
    root = HERE.parents[1]
    result["asset_sha256"] = {name:hashlib.sha256((root / "drive_downloader/static" / name).read_bytes()).hexdigest()
                              for name in ("index.html","app.js","style.css","i18n.js")}
    debug.debugLevel = debug.LEVEL_INFO
    debug.debugFile = open(HERE / (prefix + "orca-debug.log"),"w")
    manager = settings_manager.getManager()
    manager.activate(str(control / "orca-prefs"), {"enableSpeech":True,"enableBraille":False,
        "enableSound":False,"enableMouseReview":False,"orcaModifierKeys":[],"speechFactoryModules":[]})
    # Instrument only I/O boundaries. Installed event handlers, WebKit script,
    # accessible names, speech generation and speech._speak remain real.
    speech.init = lambda: None
    modifier = orca_modifier_manager.getManager()
    modifier.refresh_orca_modifiers = lambda *args, **kwargs: None
    modifier.unset_orca_modifiers = lambda *args, **kwargs: None
    events = event_manager.getManager()
    events.activate = lambda: setattr(events,"_active",True)
    original_speak = speech._speak
    def capture(text, acss, interrupt):
        result["utterances"].append({"text":text,"step":result.get("step","startup")})
        return original_speak(text,acss,interrupt)
    speech._speak = capture

    def on_focus(event):
        if "focused" not in event.type and not event.type.startswith("focus"):
            return
        app = event.source.get_application()
        if not belongs_to_fixture(app.get_process_id()):
            raise RuntimeError("Unexpected focus source")
        result["events"].append({"type":event.type,"detail1":event.detail1,
            "name":event.source.get_name(),"role":event.source.get_role_name(),"step":result.get("step","startup")})
    listener = Atspi.EventListener.new(on_focus)
    result["listener_registrations"] = {
        name:listener.register(name) for name in ("object:state-changed","focus:")}
    orca.init()
    pump(1)
    if native_focus:
        if prefix == "xephyr-":
            result["step"] = "reload-after-listener-registration"
            command(reload_fixture=True)
            pump(2)
        result["step"] = "activate-fixture"
        command(activate_fixture=True)
        command(native_state=True)
        result["native_state"] = result["dom_commands"][-1]["value"]
        if prefix == "xephyr-":
            result["step"] = "native-gtk-diagnostic"
            command(native_focus_diagnostic=True)
            result["step"] = "native-tab"
            command(nested_key="Tab")
            command(js="JSON.stringify({active:document.activeElement.id,documentHasFocus:document.hasFocus()})")
            result["after_nested_tab"] = result["dom_commands"][-1]["value"]
            result["nested_native_key_tested"] = "Tab through XTest on owned nested server"
    def present_focused(before):
        def find(obj):
            for i in range(obj.get_child_count()):
                found = find(obj.get_child_at_index(i))
                if found:
                    return found
            if obj.get_state_set().contains(Atspi.StateType.FOCUSED):
                return obj
            return None
        focused = next((found for app in verified_apps() if (found := find(app))),None)
        if focused is None:
            raise RuntimeError("No AT-SPI focused object after DOM command")
        script = script_manager.getManager().getScript(focused.get_application(),focused)
        if not native_focus:
            script.presentObject(focused)
        pump(.2)
        result["presentations"].append({"step":result["step"],"name":focused.get_name(),
            "role":focused.get_role_name(),"script":type(script).__module__,
            "utterances":result["utterances"][before:]})
    for step, js in [
        ("discover", "document.getElementById('discover-view').focus(); document.activeElement.id"),
        ("open-project", "document.getElementById('new-job').focus(); document.activeElement.id"),
        ("dialog-source", "document.getElementById('new-job').click(); document.getElementById('source').focus(); document.activeElement.id"),
        ("dialog-close", "document.querySelector('#create-dialog .close-dialog').click(); document.activeElement.id"),
        ("settings", "document.getElementById('settings-view').click(); document.getElementById('settings-language').focus(); document.activeElement.id"),
    ]:
        result["step"] = step
        before = len(result["utterances"])
        command(js)
        present_focused(before)
    result["tree"] = snapshot()
    result["orca_script_modules"] = sorted({p["script"] for p in result["presentations"]})
    result["focus_events_observed"] = len(result["events"])
    ui_steps = {"discover","open-project","dialog-source","dialog-close","settings"}
    result["web_ui_focus_events_observed"] = sum(e["step"] in ui_steps for e in result["events"])
    result["diagnostic_focus_events_observed"] = sum(e["step"] not in ui_steps for e in result["events"])
    result["native_window_activation_announced"] = any("DLA isolated accessibility fixture" in u["text"] for u in result["utterances"])
    result["native_gtk_diagnostic_announced"] = any("Native focus diagnostic (fixture wrapper)" in u["text"] for u in result["utterances"])
    result["keyboard_navigation_tested"] = False
    result["native_fixture_activation_requested"] = native_focus
    result["presentation_trigger"] = "Real AT-SPI focus events from DOM focus in activated fixture; no presentObject calls or synthetic events" if native_focus else "Harness calls installed Orca presentObject on polled real AT-SPI focused objects; no synthetic events"
    result["passed"] = (len(result["presentations"]) == 5 and all(p["utterances"] for p in result["presentations"])
                         and (not native_focus or result["web_ui_focus_events_observed"] > 0))
    result["orca_initialized"] = orca._initialized
    result["real_speech_server_absent"] = speech._speechserver is None
    result["global_input_device_absent"] = __import__('orca.orca_state',fromlist=['device']).device is None
    # Enter the real Atspi loop briefly so shutdown has an actual loop to stop.
    GLib.timeout_add(20, lambda: (orca.shutdown(),False)[1])
    Atspi.event_main()
except Exception as error:
    result.update(error=str(error),passed=False)
    import traceback
    traceback.print_exc()
finally:
    if ui:
        (control / "command.json").write_text('{"quit":true}')
        try:
            ui.wait(timeout=6)
        except subprocess.TimeoutExpired:
            ui.terminate()
            ui.wait(timeout=4)
        result["fixture_process_stopped"] = ui.poll() is not None
    if ui_log:
        ui_log.close()
    if (control / "cleanup.json").exists():
        result["fixture_cleanup"] = json.loads((control / "cleanup.json").read_text())
    (control / "result.json").write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n")
raise SystemExit(0 if result.get("passed") else 1)
