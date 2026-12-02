"""Observe the actual installed DASH FFmpeg worker with a test-owned pidfd."""
import os
from pathlib import Path
import signal
import sys
import time


def observe(app, binary, finished):
    packaging = Path(__file__).resolve().parents[2] / 'packaging/native-linux'
    sys.path.insert(0, str(packaging))
    try:
        from runtime_inventory import capture
    finally:
        sys.path.pop(0)

    proc = Path('/proc') / str(app.pid)
    executable = binary.parent / '_internal/drive_downloader/backends/ffmpeg-linux-x86_64/ffmpeg'
    deadline = time.monotonic() + 100
    next_state_check = 0
    while time.monotonic() < deadline and app.poll() is None:
        children = set()
        for task in (proc / 'task').iterdir():
            try:
                children.update((task / 'children').read_text().split())
            except FileNotFoundError:
                continue
        for pid in sorted(children, key=int):
            child = Path('/proc') / pid
            try:
                handle = os.pidfd_open(int(pid))
            except ProcessLookupError:
                continue
            try:
                fields = (child / 'stat').read_text().rsplit(')', 1)[1].split()
                if int(fields[1]) != app.pid or (child / 'exe').readlink() != executable:
                    continue
                maps = (child / 'maps').read_text()
                if 'libavcodec.so' not in maps or 'libavformat.so' not in maps:
                    continue
                signal.pidfd_send_signal(handle, signal.SIGSTOP)
                try:
                    stop_deadline = time.monotonic() + 1
                    while time.monotonic() < stop_deadline:
                        state = (child / 'stat').read_text().rsplit(')', 1)[1].split()[0]
                        if state == 'T':
                            snapshot = capture(app.pid, binary.parent)
                            target = executable.relative_to(binary.parent).as_posix()
                            if not any(row['scope'] == 'bundled' and row['path'] == target
                                       and int(pid) in row['processes'] for row in snapshot['files']):
                                raise RuntimeError('The owned FFmpeg worker was missing from the snapshot')
                            snapshot.update(workflow='Executable file mappings observed during the installed DASH A/V workflow',
                                            ffmpeg_worker_pid=int(pid))
                            return snapshot
                        if state == 'Z':
                            break
                        time.sleep(.005)
                finally:
                    try:
                        signal.pidfd_send_signal(handle, signal.SIGCONT)
                    except ProcessLookupError:
                        pass
            except (FileNotFoundError, ProcessLookupError):
                continue
            finally:
                os.close(handle)
        now = time.monotonic()
        if now >= next_state_check:
            if finished():
                break
            next_state_check = now + .1
        time.sleep(.003)
    raise RuntimeError('No live installed DASH FFmpeg worker observed before completion')
