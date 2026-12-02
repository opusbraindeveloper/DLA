import io
import http.client
import socket
import ssl
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

import requests

from drive_downloader.http_transport import (
    HTTPPolicyError, HTTPResolutionTimeout, PinnedHTTPClient, StreamingResponse, _DNSLookups,
    _PinnedConnection, validate_url,
)
from drive_downloader.request_pacing import request_cancellation_check


def answer(ip, port=443):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)


def raw_response(body=b"", *, status=200, headers=None):
    fields = {"Content-Length": str(len(body))}
    fields.update(headers or {})
    wire = (f"HTTP/1.1 {status} test\r\n" + "".join(f"{k}: {v}\r\n" for k, v in fields.items())
            + "\r\n").encode() + body
    response = http.client.HTTPResponse(Mock(makefile=Mock(return_value=io.BytesIO(wire))))
    response.begin()
    return response


class URLTests(unittest.TestCase):
    def test_validation_is_pure_and_preserves_signed_query(self):
        with patch("socket.getaddrinfo", side_effect=AssertionError("DNS forbidden")):
            self.assertEqual(validate_url("HTTPS://Example.COM/a%2Fb?signature=x%2By&x=2"),
                             "https://example.com/a%2Fb?signature=x%2By&x=2")
            self.assertEqual(validate_url("https://example.com/é"), "https://example.com/%C3%A9")

    def test_malformed_urls_rejected_without_query_disclosure(self):
        urls = ["ftp://example.com/a", "//example.com/a", "https://user:pass@example.com/a",
                "https://example.com:8000/a", "https://example.com:/a", "https://[::1]suffix/a",
                "https://example.com/#fragment", "https://example.com/#", "https://example.com/\nx",
                "https://example.com/\tx", "https://example.com\\@other.test/a", "https://exa_mple.com/a",
                "https://bad..example/a", "https://[fe80::1%25eth0]/a", "https://%65xample.com/a",
                "https://example.com:65536/a", "https://[not-ip]/a", "https://example.com/%xx",
                "https://example.com/\x85"]
        for url in urls:
            with self.subTest(url=url), self.assertRaises(HTTPPolicyError) as caught:
                validate_url(url + "?signed=SECRET")
            self.assertNotIn("SECRET", str(caught.exception))


class AddressGateTests(unittest.TestCase):
    def test_private_override_requires_an_explicit_boolean(self):
        for value in ("false", "true", 1, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                PinnedHTTPClient(allow_private=value)

    def test_every_answer_must_be_public_before_any_connection(self):
        for blocked in ["127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
                        "192.0.2.1", "224.0.0.1", "240.0.0.1", "::1", "::", "ff02::1",
                        "fe80::1", "fd00::1", "2001:db8::1", "::ffff:127.0.0.1"]:
            client = PinnedHTTPClient(resolver=Mock(return_value=[answer("8.8.8.8"), answer(blocked)]))
            with self.subTest(blocked=blocked), patch("socket.socket") as sock:
                with self.assertRaises(HTTPPolicyError):
                    client.open("https://public.test/?signed=SECRET")
                sock.assert_not_called()

    def test_dns_snapshot_is_pinned_without_second_resolution(self):
        resolver = Mock(side_effect=[[answer("8.8.8.8")], [answer("127.0.0.1")]])
        sock = Mock()
        client = PinnedHTTPClient(resolver=resolver)
        # Calling connect directly avoids constructing a fake HTTP wire reader.
        with patch("socket.socket", return_value=sock), patch("socket.getaddrinfo", side_effect=AssertionError):
            address = client._resolve("public.test", 80)
            connection = _PinnedConnection("public.test", 80, address, tls=False,
                                           connect_timeout=3, read_timeout=7)
            connection.connect()
        resolver.assert_called_once_with("public.test", 80, type=socket.SOCK_STREAM,
                                         proto=socket.IPPROTO_TCP)
        sock.connect.assert_called_once_with(("8.8.8.8", 80))
        self.assertEqual(sock.settimeout.call_args_list[0].args, (3,))
        self.assertEqual(sock.settimeout.call_args_list[1].args, (7,))

    def test_tls_uses_default_verification_and_original_hostname(self):
        sock, tls_sock, context = Mock(), Mock(), Mock()
        context.wrap_socket.return_value = tls_sock
        connection = _PinnedConnection("original.example", 443, (socket.AF_INET, ("8.8.8.8", 443)),
                                       tls=True, connect_timeout=3, read_timeout=7)
        with patch("socket.socket", return_value=sock), patch("ssl.create_default_context", return_value=context) as factory:
            connection.connect()
        factory.assert_called_once_with()
        context.wrap_socket.assert_called_once_with(sock, server_hostname="original.example")
        tls_sock.settimeout.assert_called_once_with(7)
        default = ssl.create_default_context()
        self.assertEqual(default.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(default.check_hostname)

    def test_network_resolution_errors_are_retryable_and_sanitized(self):
        for error, expected in [(socket.gaierror("SECRET"), requests.ConnectionError),
                                (socket.timeout("SECRET"), requests.Timeout)]:
            client = PinnedHTTPClient(resolver=Mock(side_effect=error))
            with self.assertRaises(expected) as caught:
                client.open("https://example.com/?signed=SECRET")
            self.assertNotIn("SECRET", str(caught.exception))


class DNSWaitTests(unittest.TestCase):
    def test_stalled_resolution_bounds_wait_and_shares_its_slot_across_clients(self):
        entered, release = threading.Event(), threading.Event()
        def blocked(_host, _port, **_options):
            entered.set()
            if not release.wait(5):
                raise AssertionError('DNS fixture was not released')
            return [answer('8.8.8.8')]

        resolver = Mock(side_effect=blocked)
        first = PinnedHTTPClient(resolver=resolver, dns_timeout=0.10)
        second = PinnedHTTPClient(resolver=resolver, dns_timeout=0.10)
        with (patch('drive_downloader.http_transport._DNS', _DNSLookups(limit=1)),
              patch('drive_downloader.http_transport._PinnedConnection') as connection,
              ThreadPoolExecutor(max_workers=1) as callers):
            pending = callers.submit(first.open, 'https://slow.test/?signed=PRIVATE')
            try:
                self.assertTrue(entered.wait(2))
                start = time.monotonic()
                with self.assertRaises(HTTPResolutionTimeout) as second_failure:
                    second.open('https://slow.test/another')
                self.assertLess(time.monotonic() - start, 0.75)
                with self.assertRaises(HTTPResolutionTimeout) as first_failure:
                    pending.result(timeout=1)
                self.assertEqual(first_failure.exception.diagnostic.code, 'transfer_http_dns_timeout')
                self.assertEqual(second_failure.exception.diagnostic.code, 'transfer_http_dns_timeout')
                with self.assertRaises(HTTPResolutionTimeout) as full:
                    second.open('https://other.test/')
                self.assertEqual(full.exception.diagnostic.code, 'transfer_http_dns_busy')
                self.assertNotIn('PRIVATE', str(first_failure.exception))
                self.assertFalse(release.is_set())
            finally:
                release.set()
        resolver.assert_called_once()
        connection.assert_not_called()

    def test_pause_leaves_unrelated_resolution_available_and_late_answers_unused(self):
        class Paused(Exception):
            pass

        entered, release, pause = (threading.Event() for _ in range(3))

        def resolve(host, _port, **_options):
            if host == 'slow.test':
                entered.set()
                if not release.wait(5):
                    raise AssertionError('DNS fixture was not released')
                return [answer('127.0.0.1')]
            return [answer('8.8.8.8')]

        def check():
            if pause.is_set():
                raise Paused()

        client = PinnedHTTPClient(resolver=resolve)

        def open_slow():
            with request_cancellation_check(check):
                client.open('https://slow.test/')

        with (patch('drive_downloader.http_transport._DNS', _DNSLookups(limit=2)),
              patch('drive_downloader.http_transport._PinnedConnection') as connection,
              ThreadPoolExecutor(max_workers=1) as callers):
            pending = callers.submit(open_slow)
            try:
                self.assertTrue(entered.wait(2))
                pause.set()
                with self.assertRaises(Paused):
                    pending.result(timeout=1)
                self.assertEqual(client._resolve('healthy.test', 443), (socket.AF_INET, ('8.8.8.8', 443)))
                self.assertFalse(release.is_set())
            finally:
                release.set()
        connection.assert_not_called()

    def test_completion_releases_lookup_and_does_not_cache_addresses(self):
        resolver = Mock(side_effect=[[answer('8.8.8.8')], [answer('127.0.0.1')]])
        client = PinnedHTTPClient(resolver=resolver)
        self.assertEqual(client._resolve('public.test', 443), (socket.AF_INET, ('8.8.8.8', 443)))
        with self.assertRaises(HTTPPolicyError):
            client._resolve('public.test', 443)
        self.assertEqual(resolver.call_count, 2)


class RedirectAndHeaderTests(unittest.TestCase):
    def client(self, *responses):
        resolver = Mock(return_value=[answer("8.8.8.8")])
        connection = Mock()
        connection.getresponse.side_effect = responses
        return PinnedHTTPClient(resolver=resolver), connection, resolver

    def test_redirect_to_private_host_never_connects(self):
        resolver = Mock(side_effect=[[answer("8.8.8.8")], [answer("127.0.0.1")]])
        connection = Mock()
        connection.getresponse.return_value = raw_response(status=302,
            headers={"Location": "http://localhost/private?secret=SECRET"})
        with patch("drive_downloader.http_transport._PinnedConnection", return_value=connection) as factory:
            with self.assertRaises(HTTPPolicyError) as caught:
                PinnedHTTPClient(resolver=resolver).open("http://public.test/")
        self.assertEqual(factory.call_count, 1)
        connection.close.assert_called_once()
        self.assertNotIn("SECRET", str(caught.exception))

    def test_unsafe_redirects_and_redirect_limit_are_permanent(self):
        for location, maximum in [("http://public.test/a", 5), ("/again", 0),
                                  ("https://[broken/?signed=SECRET", 5), ("/bad\tpath", 5), ("/next#secret", 5),
                                  ("/next#secret#", 5), ("#", 5)]:
            client, connection, resolver = self.client(raw_response(status=302, headers={"Location": location}))
            client.max_redirects = maximum
            with self.subTest(location=location), patch("drive_downloader.http_transport._PinnedConnection", return_value=connection):
                with self.assertRaises(HTTPPolicyError) as caught:
                    client.open("https://public.test/?signed=SECRET")
            self.assertNotIn("SECRET", str(caught.exception))
            self.assertEqual(resolver.call_count, 1)

    def test_public_api_metadata_headers_are_validated_and_preserved(self):
        client, connection, resolver = self.client(raw_response(b"ok"))
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "DLA",
                   "X-GitHub-Api-Version": "2026-03-10"}
        with patch("drive_downloader.http_transport._PinnedConnection", return_value=connection):
            with client.open("https://api.github.com/repos/owner/repo/releases/latest", headers) as response:
                self.assertEqual(b"".join(response.iter_content()), b"ok")
        self.assertEqual(connection.request.call_args.kwargs["headers"], {"Accept-Encoding": "identity", **headers})
        for name in headers:
            with self.subTest(name=name), self.assertRaises(HTTPPolicyError):
                client.open("https://api.github.com/", {name: "valid\r\nAuthorization: secret"})

    def test_only_allowed_headers_cross_redirect_and_no_cookies_or_env(self):
        client, connection, resolver = self.client(
            raw_response(status=302, headers={"Location": "https://other.test/next", "Set-Cookie": "session=SECRET"}),
            raw_response(b"ok"))
        with patch.dict("os.environ", {"HTTPS_PROXY": "http://127.0.0.1:1", "HTTP_PROXY": "http://127.0.0.1:1"}), \
             patch("drive_downloader.http_transport._PinnedConnection", return_value=connection):
            with client.open("https://public.test/", {"range": "bytes=1-", "If-Range": '"etag"'}) as response:
                self.assertEqual(b"".join(response.iter_content()), b"ok")
        self.assertEqual(response.url, "https://other.test/next")
        self.assertEqual(resolver.call_count, 2)
        expected = {"Accept-Encoding": "identity", "Range": "bytes=1-", "If-Range": '"etag"'}
        for call in connection.request.call_args_list:
            self.assertEqual(call.kwargs["headers"], expected)
        for header in ["Authorization", "Cookie", "Host", "Proxy-Authorization", "Connection", "X-Other"]:
            with self.subTest(header=header), self.assertRaises(HTTPPolicyError):
                client.open("https://public.test/", {header: "SECRET"})
        with self.assertRaises(HTTPPolicyError):
            client.open("https://public.test/", {"Range": "bytes=1-\r\nCookie: SECRET"})


class StreamingTests(unittest.TestCase):
    def test_bounded_reads_and_case_insensitive_headers(self):
        raw = raw_response(b"a" * (2 * 1024 * 1024 + 5), headers={"ETag": '"one"'})
        response = StreamingResponse(raw, Mock())
        self.assertEqual(response.headers["etag"], '"one"')
        chunks = list(response.iter_content(10 * 1024 * 1024))
        self.assertEqual([len(chunk) for chunk in chunks], [1024 * 1024, 1024 * 1024, 5])
        self.assertTrue(response._closed)

    def test_truncated_content_length_and_chunked_body_are_retryable(self):
        chunked = http.client.HTTPResponse(Mock(makefile=Mock(return_value=io.BytesIO(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nabc"))))
        chunked.begin()
        for raw in [raw_response(b"abc", headers={"Content-Length": "12"}), chunked]:
            response = StreamingResponse(raw, Mock())
            with self.assertRaises(requests.ConnectionError):
                list(response.iter_content(2))
            self.assertTrue(response._closed)

    def test_malformed_or_ambiguous_framing_rejected_and_closed(self):
        for fields in [b"Content-Length: -1\r\n", b"Content-Length: SECRET\r\n",
                       b"Content-Length: 2\r\nContent-Length: 3\r\n",
                       b"Transfer-Encoding: chunked\r\nContent-Length: 2\r\n",
                       b"Transfer-Encoding: gzip\r\n"]:
            raw = http.client.HTTPResponse(Mock(makefile=Mock(return_value=io.BytesIO(
                b"HTTP/1.1 200 OK\r\n" + fields + b"\r\n"))))
            raw.begin()
            connection = Mock()
            with self.subTest(fields=fields), self.assertRaises(requests.ConnectionError) as caught:
                StreamingResponse(raw, connection)
            self.assertNotIn("SECRET", str(caught.exception))
            connection.close.assert_called_once()

    def test_read_timeout_and_status_error_hide_query(self):
        response = StreamingResponse(raw_response(status=503), Mock())
        with self.assertRaises(requests.HTTPError) as caught:
            response.raise_for_status()
        self.assertEqual(str(caught.exception), "HTTP 503")
        response._response.read = Mock(side_effect=socket.timeout("SECRET"))
        with self.assertRaises(requests.Timeout) as caught:
            list(response.iter_content(2))
        self.assertNotIn("SECRET", str(caught.exception))


class LoopbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = bytes(range(256)) * 4096
        cls.requests = []
        owner = cls

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.requests.append((self.path, dict(self.headers)))
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/data")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                start = int(self.headers.get("Range", "bytes=0-")[6:-1])
                body = owner.payload[start:]
                self.send_response(206 if start else 200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("ETag", '"stable"')
                if start:
                    self.send_header("Content-Range", f"bytes {start}-{len(owner.payload)-1}/{len(owner.payload)}")
                self.end_headers()
                for offset in range(0, len(body), 8192):
                    self.wfile.write(body[offset:offset+8192])

            def log_message(self, *args):
                pass

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def test_real_stream_range_and_redirect_require_explicit_test_capabilities(self):
        port = self.server.server_port
        url = f"http://127.0.0.1:{port}/data"
        with self.assertRaises(HTTPPolicyError):
            PinnedHTTPClient().open(url)
        with self.assertRaises(HTTPPolicyError):
            PinnedHTTPClient(allowed_ports=(port,)).open(url)
        client = PinnedHTTPClient(allow_private=True, allowed_ports=(port,))
        with client.open(url, {"Range": "bytes=123-", "If-Range": '"stable"'}) as response:
            self.assertEqual(response.status_code, 206)
            chunks = response.iter_content(4096)
            first = next(chunks)
            self.assertEqual(len(first), 4096)
            self.assertFalse(response._closed)
            self.assertEqual(first + b"".join(chunks), self.payload[123:])
        with client.open(f"http://127.0.0.1:{port}/redirect") as response:
            self.assertEqual(b"".join(response.iter_content(8192)), self.payload)
        self.assertEqual(self.requests[-1][1]["Host"], f"127.0.0.1:{port}")
        self.assertEqual(self.requests[-1][1]["Accept-Encoding"], "identity")
        self.assertNotIn("Cookie", self.requests[-1][1])
        self.assertNotIn("Authorization", self.requests[-1][1])


if __name__ == "__main__":
    unittest.main()
