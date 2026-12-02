"""Read-only, bounded HTTP capability for an isolated gallery renderer."""
from base64 import b64encode
from time import monotonic

from requests import RequestException, Timeout

from .http_transport import HTTPPolicyError
from .request_pacing import request_cancellation_check


REQUEST_LIMIT = 48
RESPONSE_LIMIT = 1024 * 1024
REVIEW_LIMIT = 6 * 1024 * 1024
RESPONSE_HEADERS = ('Content-Type', 'Access-Control-Allow-Origin', 'Cross-Origin-Resource-Policy',
                    'Content-Security-Policy', 'X-Content-Type-Options')
CONTENT_TYPES = {
    'document': {'text/html', 'application/xhtml+xml'},
    'script': {'application/javascript', 'text/javascript', 'application/ecmascript', 'text/ecmascript'},
    'stylesheet': {'text/css'},
    'fetch': {'application/json', 'text/plain', 'text/html', 'text/xml', 'application/xml'},
}


def _allowed_mime(kind, mime):
    if kind == 'image':
        return mime.startswith('image/')
    if kind == 'media':
        return mime.startswith(('audio/', 'video/'))
    if kind in ('xhr', 'fetch'):
        return mime.startswith(('image/', 'audio/', 'video/')) or mime.endswith('+json') or mime in CONTENT_TYPES['fetch']
    return mime in CONTENT_TYPES.get(kind, ())


class RenderHTTP:
    def __init__(self, client, deadline):
        self.client = client
        self.deadline = deadline
        self.remaining = REVIEW_LIMIT
        self.requests = 0
        self.limited = False

    def _check_time(self):
        if monotonic() >= self.deadline:
            self.limited = True
            raise Timeout('Review deadline reached')

    @staticmethod
    def _no_redirect(_destination):
        raise HTTPPolicyError('Browser subresource redirect requires a new browser request')

    def fetch(self, method, kind, url):
        if method != 'GET' or not isinstance(kind, str) or kind not in (*CONTENT_TYPES, 'image', 'media', 'xhr'):
            return None
        if self.requests >= REQUEST_LIMIT or self.remaining <= 0:
            self.limited = True
            return None
        try:
            self._check_time()
            url = self.client.validate_url(url)
            self.requests += 1
            with request_cancellation_check(self._check_time), \
                    self.client.open(url, redirect_policy=self._no_redirect) as response:
                mime = response.headers.get('Content-Type', '').partition(';')[0].strip().lower()
                if (response.status_code != 200 or not _allowed_mime(kind, mime)
                        or response.headers.get('Content-Encoding', 'identity').strip().lower() != 'identity'):
                    return None
                budget = min(self.remaining, RESPONSE_LIMIT)
                chunks = []
                for chunk in response.iter_content(16384, limit=budget + 1):
                    self.remaining -= len(chunk)
                    self._check_time()
                    chunks.append(chunk)
                body = b''.join(chunks)
                if len(body) > budget:
                    self.limited = True
                    if mime.startswith(('image/', 'audio/', 'video/')):
                        return {'mime': mime, 'body': None}
                    return None
                headers = {name: value for name in RESPONSE_HEADERS if (value := response.headers.get(name))}
                return {'mime': mime, 'headers': headers, 'body': b64encode(body).decode('ascii')}
        except (HTTPPolicyError, RequestException):
            self.limited = True
            return None
