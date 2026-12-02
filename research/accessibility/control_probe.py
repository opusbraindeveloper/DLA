#!/usr/bin/python3
"""Compare real keyboard-driven minimal HTML and actual DLA events."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
import gi
gi.require_version("Atspi","2.0")
gi.require_version("Gdk","3.0")
from gi.repository import Atspi, GLib

HERE=Path(__file__).resolve().parent
control=Path(sys.argv[1])
prefix=os.environ.get("DLA_CONTROL_PREFIX","control-")
early_webviews=os.environ.get("DLA_CONTROL_EARLY_WEBVIEWS")=="1"
normal_keywatch=os.environ.get("DLA_CONTROL_KEYWATCH")=="1"
no_web_traversal=os.environ.get("DLA_CONTROL_NO_WEB_TRAVERSAL")=="1"
keyboard_only=os.environ.get("DLA_CONTROL_KEYBOARD_ONLY")=="1"
title_product=os.environ.get("DLA_CONTROL_TITLE_PRODUCT")=="1"
title_focus=title_product or os.environ.get("DLA_CONTROL_TITLE_FOCUS")=="1"
result={"events":[],"utterances":[],"steps":[],"dom_steps":[],"prefix":prefix,"manual_presentation_calls":0}
ui=monitor=log=monitor_log=None

def pump(seconds):
    until=time.monotonic()+seconds
    context=GLib.MainContext.default()
    while time.monotonic()<until:
        while context.pending():
            context.iteration(False)
        time.sleep(.01)

def owned(pid):
    while pid>1:
        if pid in {os.getpid(),ui.pid if ui else -1}:
            return True
        try:
            pid=int(Path(f"/proc/{pid}/stat").read_text().rsplit(")",1)[1].split()[1])
        except (OSError,ValueError):
            return False
    return False

def apps():
    desktop=Atspi.get_desktop(0)
    found=[desktop.get_child_at_index(i) for i in range(desktop.get_child_count())]
    for app in found:
        if not owned(app.get_process_id()):
            raise RuntimeError("Unexpected process on owned accessibility bus")
    return found

def snapshot():
    records=[]
    def visit(obj,depth=0):
        if depth>22 or len(records)>900:
            return
        records.append({"name":obj.get_name(),"role":obj.get_role_name(),"focused":obj.get_state_set().contains(Atspi.StateType.FOCUSED),"required":obj.get_state_set().contains(Atspi.StateType.REQUIRED)})
        for i in range(obj.get_child_count()):
            visit(obj.get_child_at_index(i),depth+1)
    for app in apps():
        visit(app)
    return records

def wait_for(name,timeout=20):
    until=time.monotonic()+timeout
    while not (control/name).exists() and time.monotonic()<until:
        pump(.1)
    if not (control/name).exists():
        raise RuntimeError("Timed out waiting for "+name)

def command(payload,seconds=.6):
    reply=control/"reply.json"
    reply.unlink(missing_ok=True)
    (control/"command.json").write_text(json.dumps(payload))
    wait_for("reply.json",5)
    value=json.loads(reply.read_text())["value"]
    pump(seconds)
    return value

def read_state(name):
    js="JSON.stringify({active:document.activeElement.id,hasFocus:document.hasFocus(),dialogOpen:document.getElementById('create-dialog')?.open,settingsVisible:document.getElementById('settings-panel')?.hidden===false,sourceRequired:document.getElementById('source')?.required,events:window.probeEvents||window.controlEvents||[]})"
    return json.loads(command({"view":name,"js":js},.15))

try:
    pump(.4)
    result["initial_app_count"]=len(apps())
    if result["initial_app_count"]:
        raise RuntimeError("Private desktop not initially empty")
    log=open(HERE/(prefix+"fixture.log"),"w")
    ui=subprocess.Popen(["/usr/bin/python3",str(HERE/"control_ui.py"),str(control)],stdout=log,stderr=log)
    wait_for("native-ready")
    result["pre_orca_tree"]=snapshot()
    result["ownership_verified_before_orca"]=True
    if not early_webviews:
        result["web_tree_traversed_before_registration"]=False
    if early_webviews:
        command({"create":True})
        wait_for("minimal-ready")
        wait_for("dla-ready")
        pump(2)
        command({"select":"dla"})
        if no_web_traversal:
            apps()  # Application PIDs only; no web content/descendant traversal.
            result["web_tree_traversed_before_registration"]=False
        else:
            result["early_webview_tree"]=snapshot()
            result["web_tree_traversed_before_registration"]=True
    from orca import debug,event_manager,orca,orca_modifier_manager,settings_manager,speech,orca_state
    debug.debugLevel=debug.LEVEL_INFO
    debug.debugFile=open(HERE/(prefix+"orca-debug.log"),"w")
    manager=settings_manager.getManager()
    manager.activate(str(control/"orca-prefs"),{"enableSpeech":True,"enableBraille":False,"enableSound":False,"enableMouseReview":False,"orcaModifierKeys":[],"speechFactoryModules":[]})
    speech.init=lambda:None
    modifiers=orca_modifier_manager.getManager()
    modifiers.refresh_orca_modifiers=lambda *a,**k:None
    modifiers.unset_orca_modifiers=lambda *a,**k:None
    if normal_keywatch:
        display=os.environ.get("DISPLAY")
        if not display or display==":0" or display!=os.environ.get("DLA_PROBE_NESTED_DISPLAY"):
            raise RuntimeError("Normal keyboard watcher requires explicitly owned nested DISPLAY")
        apps()  # Repeat ownership verification immediately before activation.
        result["keyboard_watcher_scope"]="Normal installed Orca watcher on owned nested DISPLAY/private AT-SPI bus only"
        result["keyboard_watcher_display"]=display
    else:
        event_manager.getManager().activate=lambda:setattr(event_manager.getManager(),"_active",True)
    original=speech._speak
    def capture(text,acss,interrupt):
        result["utterances"].append({"step":result.get("step","startup"),"text":text})
        return original(text,acss,interrupt)
    speech._speak=capture
    def on_event(event):
        if not owned(event.source.get_application().get_process_id()):
            raise RuntimeError("Unexpected event process")
        result["events"].append({"step":result.get("step","startup"),"type":event.type,
            "detail1":event.detail1,"name":event.source.get_name(),"role":event.source.get_role_name()})
    listener=Atspi.EventListener.new(on_event)
    result["registrations"]={name:listener.register(name) for name in ("object:state-changed:focused","focus:","window:activate")}
    monitor_log=open(HERE/(prefix+"raw-state-signals.log"),"w")
    monitor=subprocess.Popen(["dbus-monitor","--address",os.environ["AT_SPI_BUS_ADDRESS"],
        "type='signal',interface='org.a11y.atspi.Event.Object',member='StateChanged'",
        "type='signal',interface='org.a11y.atspi.Event.Focus'"],stdout=monitor_log,stderr=monitor_log)
    orca.init()
    pump(.5)
    result["listeners_registered_before_webviews"]=not early_webviews
    result["orca_focused_listener_count"]=event_manager.getManager()._scriptListenerCounts.get("object:state-changed:focused")
    if not early_webviews:
        command({"create":True})
        wait_for("minimal-ready")
        wait_for("dla-ready")
        pump(2)
    # Reading actual accessible objects activates accessibility before key tests.
    result["loaded_tree"]=snapshot()
    result["step"]="native-baseline"
    command({"activate":True})
    # Exact original DOM steps, before any native WebKit keyboard warm-up.
    # A separate clean keyboard-only case avoids retaining their caret context.
    if not keyboard_only:
        command({"select":"dla"})
        snapshot()
        for step,js in [
            ("discover","document.getElementById('discover-view').focus(); document.activeElement.id"),
            ("open-project","document.getElementById('new-job').focus(); document.activeElement.id"),
            ("dialog-source","document.getElementById('new-job').click(); document.getElementById('source').focus(); document.activeElement.id"),
            ("dialog-close","document.querySelector('#create-dialog .close-dialog').click(); document.activeElement.id"),
            ("settings","document.getElementById('settings-view').click(); document.getElementById('settings-language').focus(); document.activeElement.id"),
        ]:
            result["step"]="dom-"+step
            before=len(result["utterances"])
            command({"view":"dla","js":js})
            focused=[obj for obj in snapshot() if obj["focused"]]
            pump(.2)
            result["dom_steps"].append({"step":step,"state":read_state("dla"),"atspi_focused":focused,"utterances":result["utterances"][before:],"orca_queue_size":event_manager.getManager()._eventQueue.qsize()})
        command({"view":"dla","js":"document.getElementById('discover-view').click(); document.activeElement.blur(); 'reset discovery'"})
    result["keyboard_only_flow"]=keyboard_only
    for name in ("minimal","dla"):
        result["step"]=name+"-select"
        command({"select":name})
        if name=="dla":
            command({"view":name,"js":"window.controlEvents=[]; for(const type of ['keydown','keyup','focusin','focusout']) document.addEventListener(type,e=>controlEvents.push({type,id:e.target.id,key:e.key||'',trusted:e.isTrusted}),true); 'observer installed'"})
        # Native Tab progression only; no DOM focus() calls in this test.
        for number in range(1,7):
            result["step"]=f"{name}-tab-{number}"
            before=len(result["utterances"])
            command({"key":"Tab"})
            state=read_state(name)
            focused=[o for o in snapshot() if o["focused"]]
            pump(.2)
            result["steps"].append({"step":result["step"],"state":state,"atspi_focused":focused,
                "utterances":result["utterances"][before:],"orca_queue_size":event_manager.getManager()._eventQueue.qsize()})
    def flow_key(step,key,modifiers=()):
        result["step"]=step
        before=len(result["utterances"])
        command({"key":key,"modifiers":list(modifiers)},.8)
        state=read_state("dla")
        focused=[obj for obj in snapshot() if obj["focused"]]
        pump(.2)
        result.setdefault("flow_steps",[]).append({"step":step,"key":key,"modifiers":list(modifiers),"state":state,"atspi_focused":focused,"utterances":result["utterances"][before:]})
        return state
    state=read_state("dla")
    for number in range(1,7):
        if state["active"]=="new-job":
            break
        state=flow_key("flow-to-new-"+str(number),"Tab")
    if state["active"]!="new-job":
        raise RuntimeError("Native Tab did not reach new project within bounded steps")
    opened=flow_key("flow-open-dialog","space")
    source_step=next(s for s in result["flow_steps"] if s["step"]=="flow-open-dialog")
    source_utterances=list(source_step["utterances"])
    source_state=opened
    if title_focus:
        for number in range(1,5):
            if source_state["active"]=="source":
                break
            source_state=flow_key("flow-title-to-source-"+str(number),"Tab")
            source_utterances.extend(result["flow_steps"][-1]["utterances"])
        source_step=result["flow_steps"][-1]
    elif normal_keywatch and not any("Enlaces HTTP/HTTPS" in u["text"] for u in source_utterances):
        flow_key("flow-source-previous","Tab",("Shift_L",))
        flow_key("flow-source-return","Tab")
        source_utterances.extend(result["flow_steps"][-1]["utterances"])
    closed=flow_key("flow-escape-dialog","Escape")
    settings=flow_key("flow-back-to-settings","Tab",("Shift_L",))
    if settings["active"]!="settings-view":
        raise RuntimeError("Shift+Tab did not return to settings navigation")
    flow_key("flow-activate-settings","space")
    language=read_state("dla")
    for number in range(1,7):
        if language["active"]=="settings-language":
            break
        language=flow_key("flow-to-language-"+str(number),"Tab")
    result["flow_checks"]={"dialog_opened_with_space":opened.get("dialogOpen") is True,
        "required_source_focused":source_state["active"]=="source" and source_state.get("sourceRequired") is True,
        "source_automatically_announced":any("Enlaces HTTP/HTTPS" in u["text"] for u in source_utterances),
        "escape_closed_dialog":closed.get("dialogOpen") is False,
        "escape_restored_opener":closed["active"]=="new-job",
        "settings_language_reached_by_tab":language["active"]=="settings-language" and language.get("settingsVisible") is True}
    if title_focus:
        result["flow_checks"].update(
            initial_dialog_title_focused=opened["active"]=="create-title" and any(obj["focused"] and obj["role"]=="heading" for obj in next(step for step in result["flow_steps"] if step["step"]=="flow-open-dialog")["atspi_focused"]),
            source_atspi_required=any(obj["focused"] and obj["role"]=="entry" and obj["required"] for obj in source_step["atspi_focused"]),
            source_required_automatically_announced=any("requerido" in u["text"].lower() or "required" in u["text"].lower() for u in source_utterances),
            source_help_automatically_announced=any("Hasta 50 enlaces por lote" in u["text"] for u in source_utterances))
    result["audio_server_absent"]=speech._speechserver is None
    result["input_device_absent"]=orca_state.device is None
    result["normal_nested_keyboard_watcher_active"]=normal_keywatch and orca_state.device is not None
    result["minimal_dom_keydowns"]=max((sum(e["type"]=="keydown" for e in s["state"]["events"]) for s in result["steps"] if s["step"].startswith("minimal")),default=0)
    result["minimal_automatic_utterances"]=[u for u in result["utterances"] if u["step"].startswith("minimal-tab")]
    result["dla_automatic_utterances"]=[u for u in result["utterances"] if u["step"].startswith("dla-tab")]
    result["passed"]=bool(result["minimal_automatic_utterances"] and result["dla_automatic_utterances"] and all(result["flow_checks"].values()))
    GLib.timeout_add(20,lambda:(orca.shutdown(),False)[1])
    Atspi.event_main()
except Exception as error:
    result.update(error=str(error),passed=False)
    import traceback
    traceback.print_exc()
finally:
    if ui:
        (control/"command.json").write_text('{"quit":true}')
        try:
            ui.wait(timeout=6)
        except subprocess.TimeoutExpired:
            ui.terminate()
            ui.wait(timeout=4)
        result["fixture_stopped"]=ui.poll() is not None
    if monitor:
        monitor.terminate()
        monitor.wait(timeout=3)
        result["raw_monitor_stopped"]=monitor.poll() is not None
    for stream in (log,monitor_log):
        if stream:
            stream.close()
    if (control/"cleanup.json").exists():
        result["fixture_cleanup"]=json.loads((control/"cleanup.json").read_text())
    if (control/"static-experiment.json").exists():
        result["static_asset_experiment"]=json.loads((control/"static-experiment.json").read_text())
        if title_product:
            metadata=result["static_asset_experiment"]
            result["variant_mode"]="actual_product"
            result["served_product_asset_hashes_match"]=metadata.get("served_hashes_match_product") is True
            if not all(metadata.get(key) is True for key in ("served_hashes_match_product","product_assets_unchanged","server_uses_product_static_directory")):
                result.update(passed=False,error="Actual-product static asset verification failed")
    (control/"result.json").write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n")
raise SystemExit(0 if result.get("passed") else 1)
