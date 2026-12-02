#!/usr/bin/python3
"""Private bus orchestration. Never inspect the user's accessibility bus."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from nested_x import NestedXServer

HERE = Path(__file__).resolve().parent

def main():
    title_focus = "--title-focus" in sys.argv
    title_product = "--title-focus-product" in sys.argv
    title_flow = title_focus or title_product
    if title_focus and title_product:
        raise ValueError("Choose clone or actual-product title focus, not both")
    use_control = title_flow or "--control" in sys.argv
    listeners_after = use_control and "--listeners-after" in sys.argv
    nested_keywatch = title_flow or use_control and "--nested-keywatch" in sys.argv
    no_web_traversal = use_control and "--no-web-traversal" in sys.argv
    keyboard_only = title_flow or use_control and "--keyboard-only" in sys.argv
    use_nested = use_control or "--xephyr" in sys.argv
    native_focus = use_nested or "--activate-fixture" in sys.argv
    prefix = ("control-title-product-" if title_product else "control-title-focus-" if title_focus else "control-late-clean-" if no_web_traversal and keyboard_only else "control-early-clean-" if nested_keywatch and keyboard_only else "control-full-" if nested_keywatch else "control-after-" if listeners_after else "control-before-") if use_control else "xephyr-" if use_nested else "native-" if native_focus else ""
    if title_flow and listeners_after:
        raise ValueError("Title-focus experiment requires listeners before WebViews")
    result = {"mode":"instrumented Orca event/presentation probe", "audio_enabled":False,
              "global_keyboard_input":False, "global_settings_changed":False}
    with tempfile.TemporaryDirectory(prefix="dla-private-a11y-") as directory:
        private = Path(directory)
        for name in ("config","data","cache","runtime","control"):
            (private / name).mkdir(mode=0o700)
        # No service directories: org.a11y.Bus cannot auto-start and publish an
        # X11 root property or change the user's accessibility status.
        config = private / "bus.conf"
        config.write_text('<busconfig><type>session</type><listen>unix:path=' + str(private / 'bus') + '</listen><auth>EXTERNAL</auth><policy context="default"><allow own="*"/><allow send_destination="*"/><allow receive_sender="*"/></policy></busconfig>')
        env = dict(os.environ, DISPLAY=":0", XDG_CONFIG_HOME=str(private / "config"),
                   XDG_DATA_HOME=str(private / "data"), XDG_CACHE_HOME=str(private / "cache"),
                   XDG_RUNTIME_DIR=str(private / "runtime"), GSETTINGS_BACKEND="memory",
                   GTK_MODULES="gail:atk-bridge", NO_AT_BRIDGE="0", GTK_A11Y="always")
        env["DLA_PROBE_NATIVE_FOCUS"] = "1" if native_focus else "0"
        if use_control:
            env["DLA_CONTROL_EARLY_WEBVIEWS"] = "1" if listeners_after else "0"
            env["DLA_CONTROL_PREFIX"] = prefix
            env["DLA_CONTROL_KEYWATCH"] = "1" if nested_keywatch else "0"
            env["DLA_CONTROL_NO_WEB_TRAVERSAL"] = "1" if no_web_traversal else "0"
            env["DLA_CONTROL_KEYBOARD_ONLY"] = "1" if keyboard_only else "0"
            env["DLA_CONTROL_TITLE_FOCUS"] = "1" if title_focus else "0"
            env["DLA_CONTROL_TITLE_PRODUCT"] = "1" if title_product else "0"
        processes = []
        process_groups = []
        logs = []
        nested = None
        try:
            if use_nested:
                nested = NestedXServer(private,HERE / (prefix + "server.log"),env)
                nested.__enter__()
                env = nested.env
                result["nested_display"] = nested.display
                result["xephyr_no_host_grab"] = True
            bus = subprocess.Popen(["dbus-daemon","--nofork","--config-file=" + str(config),"--print-address=1"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            processes.append(bus)
            address = bus.stdout.readline().strip()
            if not address.startswith("unix:path=" + str(private / "bus")):
                raise RuntimeError("Private bus address verification failed")
            env.update(DBUS_SESSION_BUS_ADDRESS=address, AT_SPI_BUS_ADDRESS=address)
            if use_nested:
                # Installed launcher/status service is safe only on our owned
                # nested X root and private session bus; settings remain memory.
                launcher_log = open(HERE / (prefix + "a11y-launcher.log"),"w")
                logs.append(launcher_log)
                launcher = subprocess.Popen(["/usr/libexec/at-spi-bus-launcher",
                    "--launch-immediately","--a11y=1","--screen-reader=1"],env=env,
                    stdout=launcher_log,stderr=launcher_log,start_new_session=True)
                processes.append(launcher)
                process_groups.append(launcher.pid)
                from gi.repository import Gio, GLib
                connection = Gio.DBusConnection.new_for_address_sync(address,
                    Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,None,None)
                deadline = time.monotonic()+8
                while True:
                    try:
                        reply = connection.call_sync("org.a11y.Bus","/org/a11y/bus","org.a11y.Bus",
                            "GetAddress",None,None,Gio.DBusCallFlags.NONE,1000,None)
                        accessibility_address = reply.unpack()[0]
                        break
                    except Exception:
                        if time.monotonic()>deadline:
                            raise
                        time.sleep(.1)
                if accessibility_address == address:
                    raise RuntimeError("Installed launcher did not create a separate owned accessibility bus")
                env["AT_SPI_BUS_ADDRESS"] = accessibility_address
                result["installed_a11y_launcher"] = True
                status = connection.call_sync("org.a11y.Bus","/org/a11y/bus","org.freedesktop.DBus.Properties",
                    "GetAll",GLib.Variant("(s)",("org.a11y.Status",)),None,Gio.DBusCallFlags.NONE,1000,None)
                result["private_a11y_status"] = status.unpack()[0]
                connection.close_sync(None)
            log = open(HERE / (prefix + "registry.log"), "w")
            logs.append(log)
            registry = subprocess.Popen(["/usr/libexec/at-spi2-registryd"], env=env, stdout=log, stderr=log)
            processes.append(registry)
            probe_script = "control_probe.py" if use_control else "orca_probe.py"
            probe = subprocess.Popen(["/usr/bin/python3", str(HERE / probe_script),str(private / "control")],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,start_new_session=True)
            try:
                stdout, stderr = probe.communicate(timeout=95 if use_control else 75)
            except subprocess.TimeoutExpired:
                # Kill this owned process group, including its WebKit fixture.
                os.killpg(probe.pid, signal.SIGTERM)
                try:
                    stdout, stderr = probe.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(probe.pid, signal.SIGKILL)
                    stdout, stderr = probe.communicate()
                (HERE / (prefix + "probe.log")).write_text(stdout + stderr)
                raise RuntimeError("Private Orca probe timed out; owned process group stopped")
            (HERE / (prefix + "probe.log")).write_text(stdout + stderr)
            result.update(json.loads((private / "control" / "result.json").read_text()))
            result["exit_code"] = probe.returncode
        except Exception as error:
            result["error"] = str(error)
            result["passed"] = False
        finally:
            for process in reversed(processes):
                process.terminate()
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            for log in logs:
                log.close()
            for group in process_groups:
                try:
                    os.killpg(group,signal.SIGTERM)
                except ProcessLookupError:
                    pass
            result["owned_bus_processes_stopped"] = all(p.poll() is not None for p in processes)
            if nested:
                nested.__exit__(None,None,None)
                result["nested_server_stopped"] = nested.process is not None and nested.process.poll() is not None
                result["nested_socket_removed"] = nested.socket_removed
    result["private_runtime_removed"] = not private.exists()
    (HERE / (prefix + "orca-result.json")).write_text(json.dumps(result,ensure_ascii=False,indent=2) + "\n")
    keys = ("passed","error","flow_checks","normal_nested_keyboard_watcher_active","audio_server_absent","owned_bus_processes_stopped","nested_server_stopped","private_runtime_removed") if use_control else ("passed","error","focus_events_observed","web_ui_focus_events_observed","native_gtk_diagnostic_announced","presentations","global_input_device_absent","real_speech_server_absent","owned_bus_processes_stopped","private_runtime_removed")
    print(json.dumps({key:result.get(key) for key in keys},ensure_ascii=False,indent=2))
    return 0 if result.get("passed") else 1

if __name__ == "__main__":
    raise SystemExit(main())
