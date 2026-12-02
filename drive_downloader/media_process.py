"""Bounded POSIX worker supervision, not an operating-system security sandbox."""

import math
import json
import os
import selectors
import signal
import subprocess
import time
import sys
from pathlib import Path
from collections.abc import Mapping
from .request_pacing import HTTPHostDeferred, MAX_PACING_FRAME_BYTES, WorkerPacingChannel


class WorkerError(Exception):
    """A sanitized, stable failure code; never includes worker-controlled data."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def run_worker(argv, payload: bytes, *, timeout=30, cancel_event=None,
               max_output=2 * 1024 * 1024, env=None, pass_fds=(), stdout_handler=None,
               memory_limit_bytes=None, pace_http=False) -> bytes:
    """Run a fixed, application-owned argv with bounded input and combined output.

    The executable path must be absolute. Callers must never construct argv from
    provider strings. An explicit env is
    the caller's safe environment, replacing ambient state. This supervisor does
    not prevent filesystem/network access or descendants escaping the session.
    On Linux the direct worker arms SIGKILL on parent death before exec.
    stdout_handler optionally consumes bounded chunks without accumulating stdout;
    the combined output byte limit, deadline and cancellation still apply.
    memory_limit_bytes optionally sets a Linux per-process RLIMIT_AS hard cap
    before exec. It limits virtual address space, not aggregate descendant RSS.
    Other platforms reject this option rather than silently ignoring it.
    Non-POSIX supervision remains unsupported pending platform integration.
    pass_fds contains only application-owned descriptors for local processors;
    pace_http gives a network worker two dedicated descriptors for host permits.
    """
    if os.name != 'posix':
        raise WorkerError('unsupported_platform')
    try:
        valid_timeout = (not isinstance(timeout, bool)
                         and isinstance(timeout, (int, float))
                         and math.isfinite(timeout) and timeout > 0)
    except OverflowError:
        valid_timeout = False
    if (not isinstance(argv, (list, tuple)) or not argv
            or any(not isinstance(arg, str) or '\0' in arg for arg in argv)
            or not argv[0] or not os.path.isabs(argv[0]) or not isinstance(payload, bytes)
            or not valid_timeout
            or isinstance(max_output, bool) or not isinstance(max_output, int)
            or max_output <= 0
            or type(pace_http) is not bool
            or (cancel_event is not None and not callable(getattr(cancel_event, 'is_set', None)))
            or not isinstance(pass_fds, (list, tuple))
            or any(type(fd) is not int or fd < 3 for fd in pass_fds)
            or len(set(pass_fds)) != len(pass_fds)
            or (stdout_handler is not None and not callable(stdout_handler))):
        raise WorkerError('invalid_argument')
    if memory_limit_bytes is not None:
        if type(memory_limit_bytes) is not int or not 1 <= memory_limit_bytes <= 2**63-1:
            raise WorkerError('invalid_argument')
        if not sys.platform.startswith('linux'):
            raise WorkerError('resource_limits_unsupported')
    if len(payload) > 64 * 1024:
        raise WorkerError('input_limit')
    if env is None:
        worker_env = {'PATH': os.defpath, 'LANG': 'C.UTF-8'}
    elif (not isinstance(env, Mapping)
          or any(not isinstance(key, str) or not key or '=' in key or '\0' in key
                 or not isinstance(value, str) or '\0' in value
                 for key, value in env.items())):
        raise WorkerError('invalid_argument')
    else:
        worker_env = dict(env)
    deadline = time.monotonic() + timeout
    if cancel_event is not None and cancel_event.is_set():
        raise WorkerError('cancelled')
    try:
        selector = selectors.DefaultSelector()
    except OSError:
        raise WorkerError('io_failed') from None
    linux = sys.platform.startswith('linux')
    if linux and (not os.path.isfile(argv[0]) or not os.access(argv[0], os.X_OK)):
        selector.close()
        raise WorkerError('start_failed')
    pacing = None
    try:
        if pace_http:
            pacing = WorkerPacingChannel()
            worker_env.update(pacing.worker_env)
            pass_fds = (*pass_fds, *pacing.worker_fds)
        guarded = argv
        if linux:
            executable = str(Path(sys.executable).absolute())
            prefix = ([executable, '--media-exec-guard'] if getattr(sys, 'frozen', False) else
                      [executable, '-I', '-S', str(Path(__file__).with_name('media_exec_guard.py'))])
            guarded = [*prefix, str(os.getpid()), *argv]
            worker_env = {**worker_env, '_DLA_EXEC_ENV_JSON': json.dumps(worker_env, separators=(',', ':')),
                          '_DLA_EXEC_MEMORY_LIMIT': '' if memory_limit_bytes is None else str(memory_limit_bytes)}
        process = subprocess.Popen(guarded, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=worker_env,
                                   start_new_session=True, close_fds=True, pass_fds=tuple(pass_fds))
    except (OSError, ValueError):
        if pacing is not None:
            pacing.close()
        selector.close()
        raise WorkerError('start_failed') from None

    output = bytearray()
    total = 0
    sent = 0

    def close_pipe(pipe):
        selector.unregister(pipe)
        pipe.close()

    def check_deadline():
        if cancel_event is not None and cancel_event.is_set():
            raise WorkerError('cancelled')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkerError('timeout')
        return remaining

    try:
        if pacing is not None:
            pacing.close_worker_fds()
            os.set_blocking(pacing.request, False)
            os.set_blocking(pacing.reply, False)
            selector.register(pacing.request, selectors.EVENT_READ)
        for pipe in (process.stdout, process.stderr):
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, selectors.EVENT_READ)
        if payload:
            os.set_blocking(process.stdin.fileno(), False)
            selector.register(process.stdin, selectors.EVENT_WRITE)
        else:
            process.stdin.close()
        while selector.get_map() or process.poll() is None:
            for key, _ in selector.select(min(check_deadline(), 0.05)):
                pipe = key.fileobj
                if pacing is not None and pipe == pacing.request:
                    try:
                        frame = os.read(pipe, MAX_PACING_FRAME_BYTES + 1)
                    except BlockingIOError:
                        continue
                    if frame:
                        try:
                            pacing.grant(frame, check_deadline)
                        except ValueError:
                            raise WorkerError('invalid_pacing_frame') from None
                    else:
                        selector.unregister(pipe)
                elif pipe is process.stdin:
                    try:
                        sent += os.write(pipe.fileno(), payload[sent:])
                    except BrokenPipeError:
                        close_pipe(pipe)
                        continue
                    except BlockingIOError:
                        continue
                    if sent == len(payload):
                        close_pipe(pipe)
                else:
                    try:
                        chunk = os.read(pipe.fileno(), min(65536, max_output - total + 1))
                    except BlockingIOError:
                        continue
                    if not chunk:
                        close_pipe(pipe)
                        continue
                    total += len(chunk)
                    if total > max_output:
                        raise WorkerError('output_limit')
                    if pipe is process.stdout:
                        if stdout_handler is None:
                            output.extend(chunk)
                        else:
                            stdout_handler(chunk)
        if process.returncode != 0:
            raise WorkerError('worker_failed')
        return bytes(output)
    except HTTPHostDeferred:
        raise
    except OSError:
        raise WorkerError('io_failed') from None
    finally:
        # Kill the session group even when the direct child already exited:
        # descendants can otherwise outlive it while holding inherited pipes.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        finally:
            for pipe in (process.stdin, process.stdout, process.stderr):
                pipe.close()
            selector.close()
            if pacing is not None:
                pacing.close()
            process.wait()
