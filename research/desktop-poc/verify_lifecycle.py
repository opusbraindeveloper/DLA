#!/usr/bin/env python3
"""Linux /proc observation of this fixture's own descendant cleanup only."""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path


def process_table():
    table = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            raw = stat.read_text()
            tail = raw[raw.rfind(")") + 2:].split()
            table[int(stat.parent.name)] = {
                "name": raw[raw.find("(") + 1:raw.rfind(")")],
                "state": tail[0], "ppid": int(tail[1]), "start_ticks": tail[19]}
        except (OSError, ValueError, IndexError):
            pass
    return table


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--actual-ui", action="store_true")
    mode.add_argument("--native-workflow", action="store_true")
    mode.add_argument("--native-resume", action="store_true")
    mode.add_argument("--native-dialogs", action="store_true")
    args = parser.parse_args()
    directory = Path(__file__).resolve().parent
    script = "dla_ui_poc.py" if args.actual_ui else "desktop_poc.py"
    script_path = directory / script
    output_name = "actual-ui-lifecycle.json" if args.actual_ui else "lifecycle.json"
    if args.native_workflow or args.native_resume:
        script_path = directory.parents[1] / "tests" / ("native_ui.py" if args.native_workflow else "native_resume.py")
        output_name = "native-workflow-lifecycle.json" if args.native_workflow else "native-resume-lifecycle.json"
    if args.native_dialogs:
        script_path = directory.parents[1] / "tests/native_dialogs.py"
        output_name = "native-dialog-lifecycle.json"
    child = subprocess.Popen([sys.executable, str(script_path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    observed = {}
    while child.poll() is None:
        table = process_table()
        owned = {child.pid}
        for _ in range(8):
            found = {pid for pid, data in table.items() if data["ppid"] in owned}
            if found <= owned:
                break
            owned |= found
        for pid in owned - {child.pid}:
            if pid in table:
                observed[pid] = table[pid]
        time.sleep(0.05)
    stdout, stderr = child.communicate(timeout=2)
    deadline = time.monotonic() + 2
    remaining = []
    while True:
        table = process_table()
        remaining = [pid for pid, data in observed.items() if pid in table and table[pid]["start_ticks"] == data["start_ticks"] and table[pid]["state"] != "Z"]
        if not remaining or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    evidence = {"scope": "Linux /proc descendants observed during this isolated invocation", "exit_code": child.returncode,
                "observed_descendants": observed, "live_descendants_after_exit": remaining,
                "fixture_stdout": stdout.strip(), "fixture_stderr": stderr.strip(),
                "passed": child.returncode == 0 and bool(observed) and not remaining}
    output = directory / output_name
    output.write_text(json.dumps(evidence, indent=2) + "\n")
    print(json.dumps({"passed":evidence["passed"], "observed_descendants":len(observed), "output":str(output)}))
    return 0 if evidence["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
