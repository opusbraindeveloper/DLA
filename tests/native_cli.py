"""Bounded native CLI startup/SIGTERM smoke with an isolated empty database."""
import json
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def main():
    with tempfile.TemporaryDirectory(prefix="dla-native-cli-") as temporary:
        data = Path(temporary) / "data"
        child = subprocess.Popen([sys.executable, "-m", "drive_downloader", "desktop",
                                  "--data-dir", str(data)], cwd=ROOT,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not (data / "tasks.db").exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(.05)
            assert (data / "tasks.db").exists(), "Native CLI did not create fixture database"
            time.sleep(1)
            assert child.poll() is None, "Native CLI exited before SIGTERM"
            child.send_signal(signal.SIGTERM)
            stdout, stderr = child.communicate(timeout=15)
            with sqlite3.connect(data / "tasks.db") as connection:
                empty = connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
            result = {"cli_native_start": True, "sigterm_clean_exit": child.returncode == 0,
                      "empty_database_preserved": empty, "exit_code": child.returncode,
                      "stderr_present": bool(stderr)}
            result["passed"] = result["sigterm_clean_exit"] and empty
            (ROOT / "research/desktop-poc/native-cli-result.json").write_text(json.dumps(result, indent=2) + "\n")
            print(json.dumps(result))
            return 0 if result["passed"] else 1
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)

if __name__ == "__main__":
    raise SystemExit(main())
