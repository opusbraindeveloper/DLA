"""Observe the actual frozen UI on an owned nested display/private AT-SPI bus.

Uses existing source-research nested-X lifecycle helper; never injects input on
the host display. No application test hook or privileged bridge is introduced.
"""
import argparse
import hashlib
import json
import os
import re
import secrets
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time


def accessible_record(obj, text_api):
    record = {"name": obj.get_name(), "role": obj.get_role_name()}
    if "Text" in obj.get_interfaces():
        text = obj.get_text_iface()
        record["text"] = text_api.get_text(text, 0, min(text_api.get_character_count(text), 4096))
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--inside", action="store_true")
    parser.add_argument("--resume-fixture", action="store_true", help="Opt-in bounded public GitHub partial recovery in private XDG data")
    parser.add_argument("--runtime-inventory", action="store_true", help="Snapshot executable mappings of this owned application and its descendants")
    parser.add_argument("--media-fixture", action="store_true", help="Opt-in public MDN media selection/transfer via native UI in private XDG data")
    parser.add_argument("--hls-fixture", action="store_true", help="Opt-in full public HLS selection/transfer in the isolated native UI")
    parser.add_argument("--hls-crash-fixture", action="store_true", help="SIGKILL and reopen the owned frozen app during public HLS transfer")
    parser.add_argument("--hls-discontinuous-fixture", action="store_true", help="Public Boxee seven-timeline VOD through native controls")
    parser.add_argument("--hls-pair-fixture", action="store_true", help="Public Angel One split HLS pair through native controls")
    args = parser.parse_args()
    if args.hls_pair_fixture:
        args.hls_fixture=True
        if args.hls_discontinuous_fixture:
            parser.error("Pair and discontinuous single-format fixtures are separate")
    if args.hls_discontinuous_fixture:
        args.hls_fixture=True
    if args.hls_crash_fixture:args.hls_fixture=True
    if args.hls_fixture:args.media_fixture=True
    if args.media_fixture and args.resume_fixture:
        parser.error('Run media and prepared GitHub fixtures separately')
    args.output_dir.mkdir(parents=True, exist_ok=True)
    if not args.inside:
        sys.path.insert(0, str(args.source_root.resolve() / "research/accessibility"))
        from nested_x import NestedXServer
        # AT-SPI/WebKit create Unix sockets; long workspace paths exceed 108 bytes.
        # Only ephemeral GUI fixture data goes here; builds/dependencies stay in work.
        with tempfile.TemporaryDirectory(prefix="dla-package-ui-") as temporary:
            private = Path(temporary)
            for name in ("config", "cache", "data", "runtime"):
                (private / name).mkdir(mode=0o700)
            bus_config = private / "bus.conf"
            bus_address = "unix:abstract=dla-native-package-" + secrets.token_hex(12)
            bus_config.write_text('<busconfig><type>session</type><listen>' + bus_address + '</listen><auth>EXTERNAL</auth><policy context="default"><allow own="*"/><allow send_destination="*"/><allow receive_sender="*"/></policy></busconfig>')
            with NestedXServer(temporary, args.output_dir / "xephyr.log") as nested:
                environment = dict(nested.env, XDG_CONFIG_HOME=str(Path(temporary) / "config"),
                                   XDG_CACHE_HOME=str(Path(temporary) / "cache"),
                                   XDG_DATA_HOME=str(Path(temporary) / "data"),
                                   XDG_RUNTIME_DIR=str(private / "runtime"), GSETTINGS_BACKEND="memory",
                                   GTK_MODULES="gail:atk-bridge", NO_AT_BRIDGE="0", GTK_A11Y="always",
                                   WEBKIT_DISABLE_DMABUF_RENDERER="1")
                bus = subprocess.Popen(["dbus-daemon", "--nofork", "--config-file=" + str(bus_config), "--print-address=1"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                address = bus.stdout.readline().strip()
                assert address.startswith(bus_address)
                environment.update(DBUS_SESSION_BUS_ADDRESS=address, AT_SPI_BUS_ADDRESS=address)
                launcher_log = (args.output_dir / "a11y-launcher.log").open("w")
                launcher = subprocess.Popen(["/usr/libexec/at-spi-bus-launcher", "--launch-immediately", "--a11y=1", "--screen-reader=1"],
                                            env=environment, stdout=launcher_log, stderr=launcher_log, start_new_session=True)
                import gi
                from gi.repository import Gio
                connection = Gio.DBusConnection.new_for_address_sync(address, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
                for attempt in range(40):
                    try:
                        reply = connection.call_sync("org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus", "GetAddress", None, None, Gio.DBusCallFlags.NONE, 1000, None)
                        environment["AT_SPI_BUS_ADDRESS"] = reply.unpack()[0]
                        break
                    except Exception:
                        if attempt == 39:
                            raise
                        time.sleep(.1)
                connection.close_sync(None)
                registry_log = (args.output_dir / "registry.log").open("w")
                registry = subprocess.Popen(["/usr/libexec/at-spi2-registryd"], env=environment,
                                            stdout=registry_log, stderr=registry_log)
                call = ["/usr/bin/python3", str(Path(__file__).resolve()),
                        "--inside", "--binary", str(args.binary.resolve()), "--source-root", str(args.source_root.resolve()),
                        "--work-dir", str(args.work_dir.resolve()), "--output-dir", str(args.output_dir.resolve())]
                if args.resume_fixture:
                    call.append("--resume-fixture")
                if args.runtime_inventory:
                    call.append("--runtime-inventory")
                if args.media_fixture:
                    call.append("--media-fixture")
                if args.hls_fixture:
                    call.append("--hls-fixture")
                if args.hls_discontinuous_fixture:
                    call.append("--hls-discontinuous-fixture")
                if args.hls_pair_fixture:
                    call.append("--hls-pair-fixture")
                if args.hls_crash_fixture:
                    call.append("--hls-crash-fixture")
                try:
                    with (args.output_dir / "rendered-ui.log").open("w") as log:
                        completed = subprocess.run(call, env=environment, stdout=log, stderr=subprocess.STDOUT, timeout=300 if args.hls_fixture else 80)
                finally:
                    if registry.poll() is None:
                        registry.terminate()
                        registry.wait(timeout=5)
                    registry_log.close()
                    if launcher.poll() is None:
                        os.killpg(launcher.pid, signal.SIGTERM)
                        launcher.wait(timeout=5)
                    launcher_log.close()
                    bus.terminate()
                    bus.communicate(timeout=5)
            evidence_path = args.output_dir / "rendered-ui.json"
            evidence = (json.loads(evidence_path.read_text()) if evidence_path.is_file()
                        else {"passed": False, "failure": "inner_probe_did_not_write_result"})
            evidence["probe_exit_code"] = completed.returncode
            evidence["passed"] = evidence["passed"] and completed.returncode == 0
            evidence["nested_server_stopped"] = nested.process.poll() is not None
            evidence["nested_socket_removed"] = nested.socket_removed
        evidence["temporary_data_removed"] = not Path(temporary).exists()
        (args.output_dir / "rendered-ui.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps({k: v for k, v in evidence.items() if k not in {"tree", "library_tree", "settings_tree_before", "settings_tree_after", "nested_window_tree", "rendered_names"}}, ensure_ascii=False))
        return 0 if evidence["passed"] else 1

    if os.environ.get("DISPLAY") in {None, ":0"} or os.environ.get("DISPLAY") != os.environ.get("DLA_PROBE_NESTED_DISPLAY"):
        raise RuntimeError("Owned nested display is required")
    import gi
    gi.require_version("Atspi", "2.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Atspi, GLib, Gdk
    result = {"passed": False, "binary_sha256": hashlib.sha256(args.binary.read_bytes()).hexdigest()}
    child = None
    flow_completed = False

    def verified_apps():
        def owned(pid):
            seen = set()
            while pid > 0 and pid not in seen:
                if pid == os.getpid() or child is not None and pid == child.pid:
                    return True
                seen.add(pid)
                try:
                    raw = (Path('/proc') / str(pid) / 'stat').read_text()
                    pid = int(raw[raw.rfind(')') + 2:].split()[1])
                except (OSError, ValueError, IndexError):
                    return False
            return False
        desktop = Atspi.get_desktop(0)
        applications = [desktop.get_child_at_index(i) for i in range(desktop.get_child_count())]
        for app in applications:
            if not owned(app.get_process_id()):
                raise RuntimeError('Unexpected application on isolated accessibility bus')
        return applications

    fixture = None
    if args.resume_fixture:
        sys.path.insert(0, str(args.source_root.resolve()))
        from resume_fixture import prepare
        try:
            fixture = prepare(os.environ["XDG_DATA_HOME"])
        except Exception as exc:
            result["fixture_preparation_failure"] = type(exc).__name__
            result["fixture_failure_code"] = getattr(getattr(exc, "diagnostic", None), "code", None)
            result["fixture_state"] = getattr(exc, "fixture_state", None)
            (args.output_dir / "rendered-ui.json").write_text(json.dumps(result, indent=2) + "\n")
            raise
        result["resume_fixture"] = fixture
    verified_apps()  # Check ownership before reading any accessible content.
    child = subprocess.Popen([str(args.binary.resolve())], env=dict(os.environ, PYTHONPATH="", PYTHONHOME="", PYTHONNOUSERSITE="1"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    result['accessibility_application_ownership_checked'] = True

    def pump(seconds):
        until = time.monotonic() + seconds
        context = GLib.MainContext.default()
        while time.monotonic() < until:
            while context.pending():
                context.iteration(False)
            time.sleep(.01)

    def snapshot():
        records = []
        def visit(obj, depth=0):
            if obj is None or depth > 22 or len(records) > 800:
                return
            records.append(accessible_record(obj, Atspi.Text))
            for i in range(obj.get_child_count()):
                visit(obj.get_child_at_index(i), depth + 1)
        for app in verified_apps():
            visit(app)
        return records

    def find_control(name, prefix=False, interface=None, role=None):
        def visit(obj, depth=0):
            if obj is None or depth > 22:
                return None
            if ((obj.get_name() == name or prefix and obj.get_name().startswith(name))
                    and (interface is None or interface in obj.get_interfaces())
                    and (role is None or obj.get_role_name() == role)):
                return obj
            for index in range(obj.get_child_count()):
                found = visit(obj.get_child_at_index(index), depth + 1)
                if found is not None:
                    return found
            return None
        for app in verified_apps():
            found = visit(app)
            if found is not None:
                return found
        return None

    def screenshot(filename):
        root = Gdk.get_default_root_window()
        image = Gdk.pixbuf_get_from_window(root, 0, 0, root.get_width(), root.get_height())
        image.savev(str(args.output_dir / filename), "png", [], [])

    from native_concat_checkpoint import OwnedConcatCheckpoint
    concat_checkpoint=OwnedConcatCheckpoint(lambda:child.pid if child.poll() is None else None,args.binary,pump,operation="pair" if args.hls_pair_fixture else "concat")

    def crash_and_reopen():
        nonlocal child
        assert child.poll() is None and os.getpgid(child.pid)==child.pid
        previous_pid=child.pid
        os.killpg(child.pid,signal.SIGKILL)
        child.communicate(timeout=10)
        assert child.returncode==-signal.SIGKILL
        concat_evidence=concat_checkpoint.verify_dead() if concat_checkpoint.handle is not None else {}
        for _ in range(50):
            pump(.1)
            if Atspi.get_desktop(0).get_child_count()==0:break
        assert Atspi.get_desktop(0).get_child_count()==0,'Old accessibility application did not disappear'
        child = subprocess.Popen([str(args.binary.resolve())], env=dict(os.environ, PYTHONPATH="", PYTHONHOME="", PYTHONNOUSERSITE="1"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        for _ in range(100):
            pump(.15)
            if child.poll() is not None:raise AssertionError('Frozen app failed to reopen')
            if find_control('Ajustes'):break
        assert find_control('Ajustes'),'Reopened UI did not appear'
        return {'exit_code':-signal.SIGKILL,'previous_pid':previous_pid,'reopened_pid':child.pid,
                'same_binary_and_private_data':True,'old_accessibility_application_removed':True,**concat_evidence}

    try:
        for _ in range(100):
            pump(.15)
            if child.poll() is not None:
                raise RuntimeError("Frozen desktop exited before rendering")
            tree = snapshot()
            names = {entry["name"] for entry in tree}
            if "Settings" in names and "Open project" in names:
                result["fresh_default_english_observed"] = True
                # Prepared transfer fixtures can initially open Downloads.
                assert find_control("Discover").get_action_iface().do_action(0)
                pump(.3)
                names = {entry["name"] for entry in snapshot()}
                result["simple_heading_observed"] = "DownLoad Anything" in names
                assert result["simple_heading_observed"], "Fresh native heading differs from product copy"
                pump(.3)
                screenshot("frozen-discover-en.png")
                result["fresh_english_screenshot"] = "frozen-discover-en.png"
                # The existing bilingual/media flow explicitly switches to Spanish.
                assert find_control("Settings").get_action_iface().do_action(0)
                pump(.5)
                language = find_control("Interface language")
                assert language is not None and language.get_component_iface().grab_focus()
                sys.path.insert(0, str(args.source_root.resolve() / "research/accessibility"))
                from nested_x import press_nested_key
                press_nested_key("Home")
                pump(.2)
                assert find_control("Save preferences").get_action_iface().do_action(0)
                pump(.5)
                assert find_control("Descubrir").get_action_iface().do_action(0)
                pump(.3)
                tree = snapshot()
                names = {entry["name"] for entry in tree}
            if "Ajustes" in names and any("proyecto" in name.lower() for name in names):
                break
        mapped = (Path("/proc") / str(child.pid) / "maps").read_text()
        result["bundled_python_loaded"] = any(str(args.binary.resolve().parent) in line and "libpython3.12" in line for line in mapped.splitlines())
        result["tree"] = tree
        result["rendered_names"] = sorted(names)
        result["roles"] = sorted({entry["role"] for entry in tree})
        result["nested_window_tree"] = subprocess.run(["/usr/bin/xwininfo", "-root", "-tree"], capture_output=True, text=True, check=True).stdout
        result["document_web_observed"] = any(entry["role"] == "document web" for entry in tree)
        result["spanish_i18n_controls_observed"] = {name: name in names for name in ("Descubrir", "Ajustes", "Abrir proyecto")}
        pump(.5)
        screenshot("frozen-desktop.png")
        result["screenshot"] = "frozen-desktop.png"
        result["passed"] = result["bundled_python_loaded"] and result["document_web_observed"] and all(result["spanish_i18n_controls_observed"].values())
        if args.media_fixture:
            sys.path.insert(0, str(args.source_root.resolve() / 'research/accessibility'))
            from nested_x import focus_owned_nested_window
            windows = re.findall(r'(0x[0-9a-f]+) "DLA":', result['nested_window_tree'])
            assert len(windows) == 1, 'Expected one owned native DLA window'
            owner = subprocess.run(['/usr/bin/xprop', '-id', windows[0], '_NET_WM_PID'],
                                   capture_output=True, text=True, check=True).stdout
            assert owner.strip().endswith('= ' + str(child.pid)), 'Native window PID does not match fixture'
            focus_owned_nested_window(int(windows[0], 16))
            from native_media_fixture import run_flow
            result['native_media'] = run_flow(find_control, pump, snapshot, screenshot,
                                             Path(os.environ['XDG_DATA_HOME']), hls=args.hls_fixture, paired=args.hls_pair_fixture, discontinuous=args.hls_discontinuous_fixture, restart=crash_and_reopen if args.hls_crash_fixture else None,
                                             concat_checkpoint=concat_checkpoint.observe if (args.hls_discontinuous_fixture or args.hls_pair_fixture) and args.hls_crash_fixture else None)
            result['passed'] = result['passed'] and result['native_media']['passed']
        if fixture:
            from resume_fixture import verify
            until = time.monotonic() + 20
            while time.monotonic() < until:
                with sqlite3.connect(Path(os.environ["XDG_DATA_HOME"]) / "dla/tasks.db") as connection:
                    recovered = verify(connection, fixture)
                if recovered["completed"]:
                    break
                pump(.1)
            result["partial_recovery"] = recovered
            result["passed"] = result["passed"] and all(
                recovered[key] for key in ("completed", "source_verification", "exact_publisher_hash", "only_selected_published"))
            assert result["passed"], "Frozen public partial recovery did not complete exactly"
            assert find_control("Biblioteca", prefix=True).get_action_iface().do_action(0)
            until = time.monotonic() + 5
            while time.monotonic() < until:
                pump(.1)
                result["library_tree"] = snapshot()
                if any(row["name"] == fixture["job_name"] for row in result["library_tree"]):
                    break
            assert any(row["name"] == fixture["job_name"] for row in result["library_tree"])
            assert any("GitHub Releases" in row["name"] or "GitHub Releases" in row.get("text", "")
                       for row in result["library_tree"])
            screenshot("frozen-recovered-library.png")
        assert find_control("Ajustes").get_action_iface().do_action(0)
        pump(.8)
        result["settings_tree_before"] = snapshot()
        language = find_control("Idioma de la interfaz")
        assert language is not None, "Actual settings language control not exposed"
        assert language.get_component_iface().grab_focus()
        sys.path.insert(0, str(args.source_root.resolve() / "research/accessibility"))
        from nested_x import press_nested_key
        press_nested_key("End")
        pump(.2)
        assert find_control("Guardar preferencias").get_action_iface().do_action(0)
        pump(1)
        with sqlite3.connect(Path(os.environ["XDG_DATA_HOME"]) / "dla/tasks.db") as connection:
            result["saved_locale"] = json.loads(connection.execute("SELECT value FROM preferences WHERE key='locale'").fetchone()[0])
            result["expected_job_count_preserved"] = connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == (1 if fixture or args.media_fixture else 0)
            result["database_integrity"] = connection.execute("PRAGMA integrity_check").fetchone()[0]
        result["settings_tree_after"] = snapshot()
        english_names = {entry["name"] for entry in result["settings_tree_after"]}
        result["english_settings_rendered"] = "Settings" in english_names and "Save preferences" in english_names
        result["authenticated_preferences_write"] = result["saved_locale"] == "en" and result["english_settings_rendered"]
        result["passed"] = result["passed"] and result["authenticated_preferences_write"] and result["expected_job_count_preserved"]
        screenshot("frozen-settings-en.png")
        if args.runtime_inventory:
            from runtime_inventory import capture
            runtime = capture(child.pid, args.binary.resolve().parent)
            (args.output_dir / 'runtime-inventory.json').write_text(json.dumps(runtime, indent=2) + '\n')
            result['runtime_inventory_recorded'] = True
        flow_completed = True
    finally:
        concat_checkpoint.close()
        if child.poll() is None:
            child.send_signal(signal.SIGTERM)
        stdout, stderr = child.communicate(timeout=15)
        result.update(exit_code=child.returncode, stderr=stderr)
        result["passed"] = result["passed"] and flow_completed and child.returncode == 0
        (args.output_dir / "rendered-ui.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
