"""Short-lived authorization for one local browser-managed report transfer."""
import hmac
import re
import secrets
import threading
import time


COOKIE = 'dla-report'
TTL = 60
LIMIT = 64
CONTENT_TYPE = 'application/x-ndjson'
ATTACHMENT = 'attachment; filename="dla-batch.jsonl"'
SUPPORT_CONTENT_TYPE = 'application/json'
SUPPORT_ATTACHMENT = 'attachment; filename="dla-support.json"'
SUPPORT_REPORT = object()
_SUPPORT_PREFIX = '/exports/support/'
_PATH = re.compile(r'/exports/(?:support/)?([0-9a-f]{48})')


def report_ticket(path):
    match = _PATH.fullmatch(path)
    return match[1] if match else None


def is_report_download(uri, origin):
    return isinstance(uri, str) and uri.startswith(origin) and report_ticket(uri[len(origin):]) is not None


def report_headers(path):
    if path.startswith(_SUPPORT_PREFIX):
        return SUPPORT_CONTENT_TYPE, SUPPORT_ATTACHMENT
    return CONTENT_TYPE, ATTACHMENT


def report_cookie(headers):
    values = []
    for header in headers:
        for field in header.split(';'):
            key, separator, value = field.strip().partition('=')
            if key == COOKIE and separator:
                values.append(value)
    if len(values) == 1 and re.fullmatch(r'[0-9a-f]{48}', values[0]):
        return values[0]
    return None


class ReportDownloads:
    def __init__(self):
        self._lock = threading.Lock()
        self._pending = {}

    def issue(self, report):
        with self._lock:
            now = time.monotonic()
            self._pending = {ticket: entry for ticket, entry in self._pending.items() if entry[2] > now}
            if len(self._pending) >= LIMIT:
                return None
            ticket, secret = secrets.token_hex(24), secrets.token_hex(24)
            self._pending[ticket] = report, secret, now + TTL
        path = (_SUPPORT_PREFIX if report is SUPPORT_REPORT else '/exports/') + ticket
        return path, f'{COOKIE}={secret}; Path={path}; Max-Age={TTL}; HttpOnly; SameSite=Strict'

    def take(self, ticket, cookie, *, support=False):
        with self._lock:
            entry = self._pending.get(ticket)
            if entry is None:
                return None
            report, secret, deadline = entry
            if deadline <= time.monotonic():
                del self._pending[ticket]
                return None
            if (report is SUPPORT_REPORT) != support:
                return None
            if cookie is None or not hmac.compare_digest(cookie, secret):
                return None
            del self._pending[ticket]
            return report
