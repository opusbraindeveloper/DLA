"""Exercise the actual frozen entry, native subprocesses and SIGTERM cleanup.

Runs on a graphical Linux host. All data/cache/config goes into a temporary
directory under --work-dir. No jobs are created or external transfers started.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import tempfile
import time


def processes():
    result = {}
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            # Parenthesis may occur inside the process name.
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            result[int(entry.name)] = {"parent": int(fields[1]), "state": fields[0],
                                      "start": fields[19],
                                      "exe": str((entry / "exe").resolve()),
                                      "cmdline": (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")}
        except (OSError, ValueError, IndexError):
            continue
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    work = args.work_dir.resolve(strict=True)
    help_result = subprocess.run([str(binary), "--help"], capture_output=True, text=True, timeout=10)
    assert help_result.returncode == 0 and "--data-dir" in help_result.stdout
    result = {"help_exit": help_result.returncode, "help": help_result.stdout,
              "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
              "default_desktop": False, "passed": False}
    observed = {}
    with tempfile.TemporaryDirectory(prefix="desktop-smoke-", dir=work) as temporary:
        temporary = Path(temporary)
        environment = dict(os.environ, XDG_DATA_HOME=str(temporary / "data"),
                           XDG_CONFIG_HOME=str(temporary / "config"), XDG_CACHE_HOME=str(temporary / "cache"),
                           PYTHONPATH="", PYTHONHOME="", PYTHONNOUSERSITE="1")
        child = subprocess.Popen([str(binary)], cwd=temporary, env=environment,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 12
            database = temporary / "data/dla/tasks.db"
            while time.monotonic() < deadline and child.poll() is None:
                snapshot = processes()
                parents = {child.pid, *observed}
                for pid, detail in snapshot.items():
                    if pid != child.pid and detail["parent"] in parents:
                        observed[pid] = detail
                if database.exists() and any("WebKitWebProcess" in d["exe"] for d in observed.values()):
                    time.sleep(1)
                    break
                time.sleep(.1)
            result["default_desktop"] = database.exists() and child.poll() is None
            assert result["default_desktop"], "No-argument entry failed to start native desktop"
            maps = (Path("/proc") / str(child.pid) / "maps").read_text()
            loaded = sorted({line.split()[-1] for line in maps.splitlines() if "/" in line.split()[-1]})
            result["mapped_files"] = loaded
            result["bundled_python_loaded"] = any(str(binary.parent) in p and "libpython3.12" in p for p in loaded)
            result["observed_descendants"] = observed
            result["webkit_process_observed"] = any("WebKitWebProcess" in d["exe"] for d in observed.values())
            result["external_webkit_helpers"] = sorted({d["exe"] for d in observed.values() if "WebKit" in d["exe"]})
            child.send_signal(signal.SIGTERM)
            stdout, stderr = child.communicate(timeout=20)
            result.update(exit_code=child.returncode, stdout=stdout, stderr=stderr)
            with sqlite3.connect(database) as connection:
                result["empty_database_preserved"] = connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
                result["database_integrity"] = connection.execute("PRAGMA integrity_check").fetchone()[0]
            deadline = time.monotonic() + 5
            while True:
                snapshot = processes()
                live = {pid: snapshot[pid] for pid, old in observed.items()
                        if pid in snapshot and snapshot[pid]["start"] == old["start"] and snapshot[pid]["state"] != "Z"}
                if not live or time.monotonic() > deadline:
                    break
                time.sleep(.1)
            result["live_observed_descendants_after_exit"] = live
            result["passed"] = (result["bundled_python_loaded"] and result["webkit_process_observed"]
                                and child.returncode == 0 and result["empty_database_preserved"]
                                and result["database_integrity"] == "ok" and not live)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)
            for pid, old in observed.items():
                snapshot = processes()
                if pid in snapshot and snapshot[pid]["start"] == old["start"] and snapshot[pid]["state"] != "Z":
                    os.kill(pid, signal.SIGTERM)
    result["temporary_data_removed"] = not temporary.exists()
    args.result.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({key: value for key, value in result.items()
                      if key not in {"mapped_files", "observed_descendants", "help"}}, indent=2))
    return 0 if result["passed"] and result["temporary_data_removed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
