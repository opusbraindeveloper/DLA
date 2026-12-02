"""Explicit loopback mapping for GitHub API integration; never calls GitHub.

The production adapter and real pinned streaming transport run unchanged. Only
api.github.com request destinations are translated to this fixture's HTTP
server; this mapping is test evidence, not public TLS or GitHub certification.
"""
import hashlib
import json
import re
import socket
import time
from urllib.parse import urlsplit

from drive_downloader.http_transport import HTTPPolicyError, PinnedHTTPClient, validate_url
from tests.test_engine import PAYLOAD, TransferHandler, TransferServer


SOURCE = 'https://github.com/owner/repo/releases/latest'
TAG_SOURCE = 'https://github.com/owner/repo/releases/tag/v1'


class GitHubFixtureServer(TransferServer):
    def __init__(self):
        super().__init__()
        self.RequestHandlerClass = GitHubFixtureHandler
        self.api_requests = []
        self.github_status = 200
        self.github_retry_after = '120'
        self.github_reset = str(int(time.time()) + 600)
        self.github_binary_status = {}
        self.assets = [
            {'id': ident, 'name': name, 'state': 'uploaded', 'size': len(PAYLOAD),
             'digest': 'sha256:' + hashlib.sha256(PAYLOAD).hexdigest()}
            for ident, name in ((101, 'a.txt'), (102, 'b.bin'))
        ]
        self.payloads.update({'101': PAYLOAD, '102': PAYLOAD})

    @property
    def origin(self):
        return f'http://127.0.0.1:{self.server_port}'


class GitHubFixtureHandler(TransferHandler):
    def _json(self, data, status=200, extra_headers=None):
        body = json.dumps(data).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if not path.startswith('/repos/'):
            return super().do_GET()
        server = self.server
        with server.lock:
            server.api_requests.append((self.path, dict(self.headers)))
        binary = re.fullmatch(r'/repos/[^/]+/[^/]+/releases/assets/(101|102)', path)
        if binary:
            ident = binary[1]
            status = server.github_binary_status.get(ident, 302)
            if status != 302:
                return self._json({'message': 'fixture refusal'}, status,
                                  {'Retry-After': server.github_retry_after,
                                   'X-RateLimit-Reset': server.github_reset})
            self.send_response(302)
            self.send_header('Location', '/file?id=' + ident)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if server.github_status != 200:
            return self._json({'message': 'fixture quota'}, server.github_status,
                              {'Retry-After': server.github_retry_after,
                               'X-RateLimit-Reset': server.github_reset})
        if re.fullmatch(r'/repos/[^/]+/[^/]+/releases/(?:latest|tags/[^/]+)', path):
            return self._json({'id': 7, 'tag_name': 'v1', 'name': 'Fixture release', 'draft': False})
        if re.fullmatch(r'/repos/[^/]+/[^/]+/releases/7/assets', path):
            return self._json(server.assets)
        return self._json({'message': 'fixture path not found'}, 404)


class GitHubFixtureClient:
    """Translate only validated GitHub API URLs; retain real local transport."""
    def __init__(self, server):
        self.server = server
        # Keep API throttling distinct from unrelated direct HTTP on the same test socket.
        self.api_origin = f'http://api.github.test:{server.server_port}'
        self.pinned = PinnedHTTPClient(allow_private=True,
                                       allowed_ports=(server.server_port,),
                                       connect_timeout=2, read_timeout=4,
                                       resolver=self._resolve)

    def _resolve(self, host, port, **options):
        if host not in ('api.github.test', '127.0.0.1') or port != self.server.server_port:
            raise OSError('Fixture forbids external name resolution')
        return socket.getaddrinfo('127.0.0.1', port, **options)

    def validate_url(self, url):
        if isinstance(url, str) and url.startswith(self.server.origin + '/'):
            return self.pinned.validate_url(url)
        return validate_url(url)

    def open(self, url, headers=None):
        parsed = urlsplit(self.validate_url(url))
        if parsed.scheme == 'https' and parsed.netloc == 'api.github.com':
            target = self.api_origin + parsed.path
            if parsed.query:
                target += '?' + parsed.query
            return self.pinned.open(target, headers=headers)
        if parsed.scheme == 'http' and parsed.netloc == urlsplit(self.server.origin).netloc:
            return self.pinned.open(url, headers=headers)
        raise HTTPPolicyError('Fixture forbids external network access')
