"""Linux-only owned native concat/pair observation; no app/backend instrumentation."""
import os
from pathlib import Path
import select
import signal
import time


class OwnedConcatCheckpoint:
    def __init__(self,parent_pid,binary,pump,operation="concat"):
        assert operation in ("concat","pair")
        self.operation=operation
        self.parent_pid=parent_pid;self.pump=pump;self.handle=None;self.worker=None
        self.executable=(Path(binary).resolve().parent/'_internal/drive_downloader/backends/ffmpeg-linux-x86_64/ffmpeg').resolve()

    def observe(self):
        parent=self.parent_pid()
        if parent is None:return None
        candidates=set()
        try:
            for task in (Path('/proc')/str(parent)/'task').iterdir():
                try:candidates.update(int(pid) for pid in (task/'children').read_text().split())
                except (FileNotFoundError,ProcessLookupError):pass
        except (FileNotFoundError,ProcessLookupError):return None
        for pid in candidates:
            handle=None;stopping=False
            try:
                handle=os.pidfd_open(pid)
                proc=Path('/proc')/str(pid)
                fields=(proc/'stat').read_text().rsplit(')',1)[1].split()
                if int(fields[1])!=parent or (proc/'exe').resolve()!=self.executable:continue
                argv=(proc/'cmdline').read_bytes().decode().split('\0')
                pairs=[argv[i:i+2] for i in range(len(argv)-1)]
                matches=(['-f','concat'] in pairs if self.operation=='concat' else
                         ['-map','0:v:0'] in pairs and ['-map','1:a:0'] in pairs and ['-c','copy'] in pairs)
                if not matches:continue
                # pidfd prevents signaling a recycled PID. Stop only the verified
                # direct child, then collect a stable crash snapshot in the caller.
                signal.pidfd_send_signal(handle,signal.SIGSTOP);stopping=True
                deadline=time.monotonic()+1
                while time.monotonic()<deadline:
                    state=(proc/'stat').read_text().rsplit(')',1)[1].split()[0]
                    if state=='T':
                        self.handle=handle;handle=None;self.worker=pid
                        return {'worker_pid':pid,'parent_pid':parent,'bundled_executable_verified':True,
                                'operation':self.operation,'assembly_arguments_observed':True,
                                'concat_arguments_observed':self.operation=='concat','worker_stopped_for_snapshot':True}
                    if state=='Z':break
                    self.pump(.01)
                raise AssertionError('Owned assembly did not reach stopped state')
            except (FileNotFoundError,ProcessLookupError):pass
            finally:
                if handle is not None:
                    # Also handles a fixture failure after SIGSTOP. This is an
                    # owned child of the disposable test app, never an arbitrary PID.
                    if stopping:
                        try:signal.pidfd_send_signal(handle,signal.SIGKILL)
                        except ProcessLookupError:pass
                    os.close(handle)
        return None

    def verify_dead(self):
        assert self.handle is not None,'No owned assembly checkpoint'
        poll=select.poll();poll.register(self.handle,select.POLLIN)
        deadline=time.monotonic()+3
        while not poll.poll(0) and time.monotonic()<deadline:self.pump(.02)
        assert poll.poll(0),'Guard left assembly alive after native parent SIGKILL'
        os.close(self.handle);self.handle=None
        return {'observed_assembly_terminated_with_parent':True,
                'observed_concat_terminated_with_parent':self.operation=='concat','harness_killed_worker':False}

    def close(self):
        if self.handle is not None:
            try:signal.pidfd_send_signal(self.handle,signal.SIGKILL)
            except ProcessLookupError:pass
            finally:os.close(self.handle);self.handle=None
