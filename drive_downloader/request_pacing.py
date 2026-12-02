"""Process-wide request pacing for validated HTTP hostnames."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timezone
from email.utils import parsedate_to_datetime
import math
import os
import re
from threading import Lock
import time

import requests

from .errors import AppError


class HTTPHostDeferred(requests.Timeout):
    """A previously throttled host is still waiting for its Retry-After deadline."""
    def __init__(self, retry_after):
        self.retry_after = retry_after
        self.diagnostic = AppError('transfer_http_host_cooldown')
        super().__init__(str(self.diagnostic))


class HTTPRedirectDelay(ValueError):
    """The server's follow-up delay exceeds the bounded redirect window."""
    def __init__(self):
        self.diagnostic = AppError('transfer_http_redirect_delay')
        super().__init__(str(self.diagnostic))


def retry_after_delay(value):
    if not isinstance(value, str) or len(value) > 128:
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return float(int(value))
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, date.timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        return None


class HostPacer:
    def __init__(self, *, interval=0.1, wait_limit=3, max_hosts=4096, clock=time.monotonic, sleep=time.sleep):
        self.interval = interval
        self.wait_limit = wait_limit
        self.max_hosts = max_hosts
        self.clock = clock
        self.sleep = sleep
        self._next = {}
        self._server_until = {}
        self._lock = Lock()

    def wait(self, hostname, check=None):
        deadline = self.clock() + self.wait_limit
        while True:
            if check is not None:
                check()
            with self._lock:
                now = self.clock()
                server_until = self._server_until.get(hostname, now)
                if server_until > deadline:
                    raise HTTPHostDeferred(server_until - now)
                delay = max(self._next.get(hostname, now), server_until) - now
                if now < deadline and delay <= 0:
                    if hostname not in self._next and len(self._next) >= self.max_hosts:
                        # Keep all active reservations, including those for other hosts.
                        self._expire(now)
                        if len(self._next) >= self.max_hosts:
                            raise requests.Timeout('HTTP host pacing capacity reached')
                    self._next[hostname] = now + self.interval
                    return
            if now >= deadline:
                raise requests.Timeout('HTTP host pacing wait expired')
            self.sleep(min(delay, deadline - now, 0.05))

    def _expire(self, now):
        self._next = {host: when for host, when in self._next.items() if when > now}
        self._server_until = {host: when for host, when in self._server_until.items() if when > now}

    def defer(self, hostname, delay):
        with self._lock:
            now = self.clock()
            if hostname not in self._server_until and len(self._server_until) >= self.max_hosts:
                self._expire(now)
                if len(self._server_until) >= self.max_hosts:
                    raise requests.Timeout('HTTP cooldown capacity reached')
            self._server_until[hostname] = max(self._server_until.get(hostname, now), now + delay)

    def wait_for_redirect(self, delay, check=None):
        if delay > 30:
            raise HTTPRedirectDelay()
        ready = self.clock() + delay
        while True:
            if check is not None:
                check()
            remaining = ready - self.clock()
            if remaining <= 0:
                return
            self.sleep(min(remaining, 0.05))


_PACER = HostPacer()
_CHECK = ContextVar('request_cancellation_check', default=None)
_REQUEST_FD = '_DLA_REQUEST_PACING_WRITE'
_REPLY_FD = '_DLA_REQUEST_PACING_READ'
_HOST = re.compile(rb'[A-Za-z0-9:.-]{1,253}\n')
_COOLDOWN = re.compile(rb'([0-9]{1,132}) ([A-Za-z0-9:.-]{1,253})\n')
MAX_PACING_FRAME_BYTES = 387
_WORKER_LOCK = Lock()


class WorkerPacingChannel:
    """Two owned pipes let one supervised worker use the parent's pacer."""
    def __init__(self):
        self.request, self.worker_write = os.pipe()
        try:
            self.worker_read, self.reply = os.pipe()
        except BaseException:
            os.close(self.request)
            os.close(self.worker_write)
            raise

    @property
    def worker_fds(self):
        return self.worker_write, self.worker_read

    @property
    def worker_env(self):
        return {_REQUEST_FD: str(self.worker_write), _REPLY_FD: str(self.worker_read)}

    def close_worker_fds(self):
        for name in ('worker_write', 'worker_read'):
            fd = getattr(self, name)
            if fd is not None:
                os.close(fd)
                setattr(self, name, None)

    def grant(self, request, check):
        reported = _COOLDOWN.fullmatch(request)
        if reported:
            _PACER.defer(reported[2].decode('ascii'), int(reported[1]) / 1000)
            os.write(self.reply, b'1')
            return
        if not _HOST.fullmatch(request):
            raise ValueError('Invalid request pacing frame')

        def checkpoint():
            check()
            cancellation = _CHECK.get()
            if cancellation is not None:
                cancellation()

        permit = b'1'
        try:
            _PACER.wait(request[:-1].decode('ascii'), checkpoint)
        except HTTPHostDeferred:
            # The supervisor can requeue without counting this as a worker failure.
            raise
        except requests.Timeout:
            permit = b'0'
        os.write(self.reply, permit)

    def close(self):
        self.close_worker_fds()
        os.close(self.request)
        os.close(self.reply)


@contextmanager
def request_cancellation_check(check):
    token = _CHECK.set(check)
    try:
        yield
    finally:
        _CHECK.reset(token)


def check_request_cancellation():
    check = _CHECK.get()
    if check is not None:
        check()


def wait_for_http_host(hostname):
    check = _CHECK.get()
    if check is not None:
        check()
    if not _send_frame(hostname, b''):
        _PACER.wait(hostname, check)


def observe_http_retry(hostname, status, value):
    if status in (429, 503):
        delay = retry_after_delay(value)
        if delay:
            frame_prefix = str(math.ceil(delay * 1000)).encode('ascii') + b' '
            if not _send_frame(hostname, frame_prefix):
                _PACER.defer(hostname, delay)
            return delay
    return None


def wait_for_redirect_retry(value):
    delay = retry_after_delay(value)
    if delay:
        _PACER.wait_for_redirect(delay, _CHECK.get())


def _send_frame(hostname, prefix):
    writer = os.environ.get(_REQUEST_FD)
    reader = os.environ.get(_REPLY_FD)
    if writer is None and reader is None:
        return False
    try:
        write_fd, read_fd = int(writer), int(reader)
        if min(write_fd, read_fd) < 3 or write_fd == read_fd:
            raise ValueError()
        name = hostname.encode('ascii') + b'\n'
        frame = prefix + name
        if not _HOST.fullmatch(name) or len(frame) > MAX_PACING_FRAME_BYTES:
            raise ValueError()
        with _WORKER_LOCK:
            if os.write(write_fd, frame) != len(frame):
                raise ValueError()
            permit = os.read(read_fd, 1)
    except (OSError, TypeError, ValueError):
        raise requests.ConnectionError('HTTP request pacing channel failed') from None
    if permit == b'0':
        raise requests.Timeout('HTTP host pacing wait expired')
    if permit != b'1':
        raise requests.ConnectionError('HTTP request pacing channel closed')
    return True
