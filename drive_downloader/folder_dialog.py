"""Bound the lifetime of a local folder dialog to its owning server."""
import subprocess
from threading import Lock


class FolderDialogProcess:
    def __init__(self):
        self._lock = Lock()
        self._closed = False
        self._process = None

    def run(self, command, payload, *, creationflags=0):
        with self._lock:
            if self._closed or self._process is not None:
                raise RuntimeError('Folder dialog unavailable')
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, creationflags=creationflags)
            self._process = process
        try:
            try:
                output, _ = process.communicate(payload, timeout=290)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=5)
                raise
            if process.returncode:
                raise RuntimeError('Folder dialog failed')
            return output
        finally:
            try:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
            finally:
                with self._lock:
                    self._process = None

    def close(self):
        with self._lock:
            self._closed = True
            process = self._process
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
