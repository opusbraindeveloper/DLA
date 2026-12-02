import base64
from io import BytesIO, StringIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from drive_downloader.http_transport import HTTPPolicyError, PinnedHTTPClient
from drive_downloader.media_dash_fetch_worker import fetch_resource, main
from drive_downloader.media_dash_sidx import MAX_BODY_BYTES, MAX_INTEGER


class FakeResponse:
    def __init__(self, status=200, body=b'data', headers=None,
                 url='https://cdn.example/media'):
        self.status_code = status
        self.body = body
        self.headers = headers or {}
        self.url = url
        self.closed = False
        self.read_calls = 0

    def iter_content(self, size):
        self.read_calls += 1
        for index in range(0, len(self.body), max(1, size)):
            yield self.body[index:index + size]

    def close(self):
        self.closed = True


class FakeClient:
    def __init__(self, response=None):
        self.response = response or FakeResponse()
        self.open_args = None

    def validate_url(self, url):
        if not isinstance(url, str) or not url.startswith('https://'):
            raise HTTPPolicyError('bad URL')
        return url

    def open(self, url, headers=None):
        self.open_args = (url, headers)
        return self.response


class DASHFetchWorkerTests(unittest.TestCase):
    def test_manifest_success_and_strong_etag(self):
        client = FakeClient(FakeResponse(headers={
            'Content-Length': '4', 'Content-Encoding': 'identity', 'ETag': '"tag"'}))
        result = fetch_resource('https://origin.example/a.mpd', client=client)
        self.assertEqual(result, {'ok': True, 'url': 'https://cdn.example/media',
                                  'body': base64.b64encode(b'data').decode(),
                                  'total': 4, 'etag': '"tag"'})
        self.assertEqual(client.open_args[1], {'Accept-Encoding': 'identity'})
        self.assertTrue(client.response.closed)

    def test_range_success_and_exact_headers(self):
        client = FakeClient(FakeResponse(status=206, body=b'abc', headers={
            'Content-Range': 'bytes 10-12/100', 'Content-Length': '3', 'ETag': 'W/"weak"'}))
        result = fetch_resource('https://origin.example/a.mp4', offset=10, length=3, client=client)
        self.assertEqual(result, {'ok': True, 'url': 'https://cdn.example/media',
                                  'body': base64.b64encode(b'abc').decode(),
                                  'total': 100, 'etag': None})
        self.assertEqual(client.open_args[1], {'Accept-Encoding': 'identity', 'Range': 'bytes=10-12'})

    def test_range_rejects_ignored_range_and_bad_content_range(self):
        responses = [FakeResponse(status=200),
                     FakeResponse(status=206, headers={'Content-Range': 'bytes 11-13/100'}),
                     FakeResponse(status=206, headers={'Content-Range': 'bytes 10-12/*'}),
                     FakeResponse(status=206, headers={'Content-Range': 'bytes 10-12/12'})]
        for response in responses:
            with self.subTest(status=response.status_code, headers=response.headers):
                result = fetch_resource('https://origin.example/a', offset=10, length=3,
                                        client=FakeClient(response))
                self.assertEqual(result, {'ok': False, 'code': 'dash_resource_range_mismatch'})
                self.assertTrue(response.closed)

    def test_range_rejects_short_long_and_declared_length_mismatch(self):
        responses = [FakeResponse(status=206, body=b'ab', headers={'Content-Range': 'bytes 0-2/10'}),
                     FakeResponse(status=206, body=b'abcd', headers={'Content-Range': 'bytes 0-2/10'}),
                     FakeResponse(status=206, body=b'abc', headers={'Content-Range': 'bytes 0-2/10',
                                                                      'Content-Length': '2'})]
        for response in responses:
            with self.subTest(headers=response.headers, body=response.body):
                result = fetch_resource('https://origin.example/a', offset=0, length=3,
                                        client=FakeClient(response))
                self.assertEqual(result, {'ok': False, 'code': 'dash_resource_range_mismatch'})

    def test_rejects_encoded_content_and_length_errors(self):
        cases = [({'Content-Encoding': 'gzip'}, b'data', 'dash_resource_encoding'),
                 ({'Content-Length': 'bad'}, b'data', 'dash_resource_length_invalid'),
                 ({'Content-Length': str(MAX_BODY_BYTES + 1)}, b'', 'dash_resource_limit'),
                 ({'Content-Length': '5'}, b'data', 'dash_resource_length_invalid')]
        for headers, body, code in cases:
            response = FakeResponse(body=body, headers=headers)
            result = fetch_resource('https://origin.example/a', client=FakeClient(response))
            self.assertEqual(result, {'ok': False, 'code': code})
            self.assertTrue(response.closed)

    def test_manifest_body_limit_without_content_length(self):
        class Chunked(FakeResponse):
            def iter_content(self, size):
                yield b'x' * (MAX_BODY_BYTES + 1)
        response = Chunked(headers={})
        result = fetch_resource('https://origin.example/a', client=FakeClient(response))
        self.assertEqual(result, {'ok': False, 'code': 'dash_resource_limit'})
        self.assertTrue(response.closed)

    def test_retryable_statuses_preserve_bounded_retry_after(self):
        for status in (403, 410, 429, 500, 502, 503, 504):
            response = FakeResponse(status=status, headers={'Retry-After': '120'})
            result = fetch_resource('https://origin.example/a', client=FakeClient(response))
            self.assertEqual(result, {'ok': False, 'code': 'dash_resource_http_retry',
                                      'status': status, 'retry_after': 120})
            self.assertTrue(response.closed)
            self.assertEqual(response.read_calls, 0)

    def test_other_statuses_and_policy_errors_are_sanitized(self):
        response = FakeResponse(status=404, body=b'SECRET')
        self.assertEqual(fetch_resource('https://origin.example/a', client=FakeClient(response)),
                         {'ok': False, 'code': 'dash_resource_http_status'})
        self.assertTrue(response.closed)
        self.assertEqual(fetch_resource('http://127.0.0.1/private', client=FakeClient()),
                         {'ok': False, 'code': 'media_network_policy_rejected'})
        class BrokenClient(FakeClient):
            def open(self, url, headers=None):
                raise RuntimeError('SECRET')
        self.assertEqual(fetch_resource('https://origin.example/a', client=BrokenClient()),
                         {'ok': False, 'code': 'dash_resource_fetch_failed'})

    def test_request_ranges_and_final_url_bounds(self):
        for offset, length in ((True, 1), (0, False), (-1, 1), (0, 0),
                               (0, MAX_BODY_BYTES + 1), (MAX_INTEGER, 1), (0, None)):
            with self.subTest(offset=offset, length=length):
                self.assertEqual(fetch_resource('https://origin.example/a', offset=offset,
                                                length=length, client=FakeClient()),
                                 {'ok': False, 'code': 'dash_resource_request_invalid'})
        response = FakeResponse(url='file:///SECRET')
        result = fetch_resource('https://origin.example/a', client=FakeClient(response))
        self.assertEqual(result, {'ok': False, 'code': 'media_network_policy_rejected'})
        self.assertTrue(response.closed)

    def test_main_requires_exact_utf8_json_schema(self):
        valid = {'schema_version': 1, 'url': 'https://origin.example/a', 'offset': None, 'length': None}
        payloads = [json.dumps({**valid, 'extra': 1}).encode(),
                    json.dumps({**valid, 'schema_version': True}).encode(),
                    json.dumps(valid).encode('utf-16'),
                    b'{"schema_version":1,"schema_version":1,"url":"https://x/","offset":null,"length":null}',
                    b'x' * 65537]
        for payload in payloads:
            with self.subTest(prefix=payload[:40]):
                result = self._run_main(payload)
                self.assertEqual(result, {'ok': False, 'code': 'dash_resource_request_invalid'})

    def test_real_pinned_client_loopback_manifest_and_range(self):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_GET(self):
                if self.path != '/media':
                    self.send_error(404)
                    return
                range_header = self.headers.get('Range')
                if range_header is None:
                    body = b'mpd-body'
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(body)))
                    self.send_header('ETag', '"loopback"')
                elif range_header == 'bytes=2-5':
                    body = b'2345'
                    self.send_response(206)
                    self.send_header('Content-Range', 'bytes 2-5/10')
                    self.send_header('Content-Length', str(len(body)))
                    self.send_header('ETag', '"loopback"')
                else:
                    self.send_error(416)
                    return
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            client = PinnedHTTPClient(allow_private=True, allowed_ports=(port,),
                                      connect_timeout=2, read_timeout=2)
            url = f'http://127.0.0.1:{port}/media'
            manifest = fetch_resource(url, client=client)
            ranged = fetch_resource(url, offset=2, length=4, client=client)
            self.assertEqual(manifest, {'ok': True, 'url': url,
                'body': base64.b64encode(b'mpd-body').decode(), 'total': 8,
                'etag': '"loopback"'})
            self.assertEqual(ranged, {'ok': True, 'url': url,
                'body': base64.b64encode(b'2345').decode(), 'total': 10,
                'etag': '"loopback"'})
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    @staticmethod
    def _run_main(payload):
        class Input:
            buffer = BytesIO(payload)
        stdout = StringIO()
        with patch('sys.flags', SimpleNamespace(isolated=True)), \
                patch('sys.stdin', Input()), patch('sys.stdout', stdout):
            main()
        return json.loads(stdout.getvalue())


if __name__ == '__main__':
    unittest.main()
