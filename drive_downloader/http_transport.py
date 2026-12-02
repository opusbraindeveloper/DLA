"""Streaming GET transport with a public-network gate and pinned DNS answers.

No requests Session, proxy settings, cookies or ambient credentials are used.
The private-address/port overrides exist for isolated test servers; production
callers must retain the defaults.
"""
from concurrent.futures import Future, wait
import http.client
import ipaddress
import math
import re
import socket
import ssl
from threading import Lock, Thread
import time
from urllib.parse import parse_qsl, quote, urljoin, urlsplit, urlunsplit

import requests
from requests.structures import CaseInsensitiveDict

from .errors import AppError
from .request_pacing import (check_request_cancellation, observe_http_retry,
                             wait_for_http_host, wait_for_redirect_retry)


class HTTPPolicyError(ValueError):
    """Permanent URL, redirect or request-policy violation (never includes URLs)."""


class HTTPResolutionTimeout(requests.Timeout):
    def __init__(self, code):
        self.diagnostic = AppError(code)
        super().__init__(str(self.diagnostic))


class _DNSLookups:
    """Share only in-flight native lookups and bound uncancellable OS calls."""

    def __init__(self, limit=8):
        self.limit = limit
        self._lock = Lock()
        self._pending = {}

    def _run(self, key, future, resolver, hostname, port):
        try:
            answers = resolver(hostname, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        except BaseException as error:
            with self._lock:
                del self._pending[key]
            future.set_exception(error)
        else:
            with self._lock:
                del self._pending[key]
            future.set_result(answers)

    def resolve(self, resolver, hostname, port, timeout):
        deadline = time.monotonic() + timeout
        check_request_cancellation()
        key = id(resolver), hostname, port
        with self._lock:
            future = self._pending.get(key)
            if future is None:
                if len(self._pending) >= self.limit:
                    raise HTTPResolutionTimeout('transfer_http_dns_busy')
                future = self._pending[key] = Future()
                worker = Thread(target=self._run, args=(key, future, resolver, hostname, port),
                                name='dla-dns', daemon=True)
                try:
                    worker.start()
                except RuntimeError:
                    del self._pending[key]
                    raise HTTPResolutionTimeout('transfer_http_dns_busy') from None
        while True:
            check_request_cancellation()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HTTPResolutionTimeout('transfer_http_dns_timeout')
            if wait((future,), timeout=min(remaining, 0.05)).done:
                check_request_cancellation()
                if time.monotonic() >= deadline:
                    raise HTTPResolutionTimeout('transfer_http_dns_timeout')
                return future.result()


_DNS = _DNSLookups()


def resolve_tcp(hostname, port, timeout=5, *, resolver=None):
    try:
        return _DNS.resolve(resolver if resolver is not None else socket.getaddrinfo,
                            hostname, port, timeout)
    except HTTPResolutionTimeout:
        raise
    except TimeoutError:
        raise HTTPResolutionTimeout('transfer_http_dns_timeout') from None


_STRONG_ETAG = re.compile(r'"[!#-~\xA0-\xFF]*"')


def strong_etag(value):
    """Return a bounded strong entity tag usable in an If-Range header."""
    if isinstance(value, str) and len(value) <= 1024 and _STRONG_ETAG.fullmatch(value):
        return value
    return None


def validate_url(url, *, allowed_ports=(80, 443)):
    """Return a normalized HTTP(S) URL without resolving or contacting its host."""
    if (not isinstance(url, str) or not url or len(url) > 16384
            or any(ord(c) <= 32 or 127 <= ord(c) <= 159 for c in url)
            or re.search(r"%(?![0-9a-fA-F]{2})", url)
            or "\\" in url or "#" in url):
        raise HTTPPolicyError("Invalid HTTP URL")
    try:
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise ValueError()
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise ValueError()
        hostname = parsed.hostname
        if not hostname or "%" in hostname:
            raise ValueError()
        if parsed.netloc.startswith("[") and not re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?", parsed.netloc):
            raise ValueError()
        port = parsed.port
        if parsed.netloc.endswith(":"):
            raise ValueError()
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            hostname = hostname.encode("idna").decode("ascii").lower().rstrip(".")
            if (len(hostname) > 253 or not hostname
                    or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                           for label in hostname.split("."))):
                raise ValueError()
        else:
            hostname = address.compressed
        scheme = parsed.scheme.lower()
        effective_port = port if port is not None else (443 if scheme == "https" else 80)
        if effective_port not in allowed_ports:
            raise ValueError()
        authority = "[" + hostname + "]" if ":" in hostname else hostname
        if port is not None:
            authority += ":" + str(port)
        # Preserve existing escapes and signed query bytes; quote Unicode only.
        path = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
        query = quote(parsed.query, safe="/%?:@!$&'()*+,;=-._~")
        return urlunsplit((scheme, authority, path, query, ""))
    except (ValueError, UnicodeError):
        raise HTTPPolicyError("Invalid HTTP URL or disallowed port") from None


def _request_headers(headers, *, youtube_player=False):
    result = {"Accept-Encoding": "identity"}
    names = {"range": "Range", "if-range": "If-Range", "if-match": "If-Match", "accept-encoding": "Accept-Encoding",
             "accept": "Accept", "user-agent": "User-Agent",
             "x-github-api-version": "X-GitHub-Api-Version"}
    if youtube_player:
        names.update({'x-youtube-client-name': 'X-YouTube-Client-Name',
                      'x-youtube-client-version': 'X-YouTube-Client-Version',
                      'x-goog-visitor-id': 'X-Goog-Visitor-Id'})
    for name, value in (headers or {}).items():
        if not isinstance(name, str) or name.lower() not in names:
            raise HTTPPolicyError("Request header is not allowed")
        if (not isinstance(value, str) or len(value) > 8192
                or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise HTTPPolicyError("Invalid request header value")
        try:
            value.encode("latin-1")
        except UnicodeError:
            raise HTTPPolicyError("Invalid request header value") from None
        result[names[name.lower()]] = value
    return result


class _PinnedConnection(http.client.HTTPConnection):
    def __init__(self, hostname, port, address, *, tls, connect_timeout, read_timeout):
        super().__init__(hostname, port, timeout=connect_timeout)
        self._address = address
        self._tls = tls
        self._read_timeout = read_timeout

    def connect(self):
        family, sockaddr = self._address
        sock = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        try:
            sock.settimeout(self.timeout)
            # Numeric sockaddr from the validated snapshot: no second DNS lookup.
            sock.connect(sockaddr)
            if self._tls:
                context = ssl.create_default_context()
                sock = context.wrap_socket(sock, server_hostname=self.host)
            sock.settimeout(self._read_timeout)
            self.sock = sock
        except BaseException:
            sock.close()
            raise


class StreamingResponse:
    """Small requests-like response; each read is capped at one MiB."""

    def __init__(self, response, connection):
        self._response = response
        self._connection = connection
        self.status_code = response.status
        self.headers = CaseInsensitiveDict(response.getheaders())
        self._expected = response.length
        self._received = 0
        self._closed = False
        lengths = response.headers.get_all("Content-Length", [])
        if (any(not re.fullmatch(r"[0-9]+", value.strip()) for value in lengths)
                or len({value.strip() for value in lengths}) > 1
                or (lengths and response.headers.get("Transfer-Encoding"))):
            self.close()
            raise requests.ConnectionError("Invalid HTTP response framing")
        encoding = response.headers.get("Transfer-Encoding", "").lower().strip()
        if encoding and encoding != "chunked":
            self.close()
            raise requests.ConnectionError("Unsupported HTTP response framing")

    def iter_content(self, chunk_size=8192, *, limit=None):
        if not isinstance(chunk_size, int) or isinstance(chunk_size, bool) or chunk_size <= 0:
            raise ValueError("chunk_size must be a positive integer")
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("limit must be a nonnegative integer")
        chunk_size = min(chunk_size, 1024 * 1024)
        while not self._closed and (limit is None or limit > 0):
            try:
                chunk = self._response.read(chunk_size if limit is None else min(chunk_size, limit))
            except (socket.timeout, TimeoutError):
                self.close()
                raise requests.Timeout("HTTP body read timed out") from None
            except (OSError, http.client.HTTPException):
                self.close()
                raise requests.ConnectionError("Incomplete or invalid HTTP body") from None
            if not chunk:
                if self._expected is not None and self._received != self._expected:
                    self.close()
                    raise requests.ConnectionError("Incomplete HTTP body")
                self.close()
                break
            self._received += len(chunk)
            if limit is not None:
                limit -= len(chunk)
            yield chunk

    def raise_for_status(self):
        if 400 <= self.status_code < 600:
            raise requests.HTTPError("HTTP " + str(self.status_code), response=self)

    def close(self):
        if not self._closed:
            self._closed = True
            try:
                self._response.close()
            finally:
                self._connection.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class PinnedHTTPClient:
    """Stateless public GET client. Redirect destinations get a fresh DNS gate.

    DNS wait, connect/TLS and individual body reads have separate deadlines.
    These are not total request or total download time limits.
    """

    def __init__(self, *, connect_timeout=10, read_timeout=30, dns_timeout=5, max_redirects=5,
                 allow_private=False, allowed_ports=(80, 443), resolver=None):
        if any(not math.isfinite(value) or value <= 0 for value in (connect_timeout, read_timeout, dns_timeout)):
            raise ValueError("HTTP timeouts must be positive and finite")
        if not isinstance(max_redirects, int) or max_redirects < 0:
            raise ValueError("Invalid redirect limit")
        if not isinstance(allow_private, bool):
            raise ValueError("allow_private must be an explicit boolean")
        allowed_ports = tuple(allowed_ports)
        if any(not isinstance(port, int) or not 1 <= port <= 65535 for port in allowed_ports):
            raise ValueError("Invalid allowed ports")
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.dns_timeout = dns_timeout
        self.max_redirects = max_redirects
        self.allow_private = allow_private
        self.allowed_ports = tuple(allowed_ports)
        self._resolver = resolver or socket.getaddrinfo

    def validate_url(self, url):
        return validate_url(url, allowed_ports=self.allowed_ports)

    def _resolve(self, hostname, port):
        try:
            answers = resolve_tcp(hostname, port, self.dns_timeout, resolver=self._resolver)
        except HTTPResolutionTimeout:
            raise
        except OSError:
            raise requests.ConnectionError("HTTP host resolution failed") from None
        if not answers:
            raise requests.ConnectionError("HTTP host resolution returned no addresses")
        addresses = []
        for family, socktype, protocol, _, sockaddr in answers:
            try:
                if family not in (socket.AF_INET, socket.AF_INET6):
                    raise ValueError()
                address = ipaddress.ip_address(sockaddr[0])
                if (address.version == 4) != (family == socket.AF_INET):
                    raise ValueError()
                mapped = getattr(address, "ipv4_mapped", None)
                public = (mapped or address)
                if address.is_multicast or address.is_unspecified:
                    raise ValueError()
                if not self.allow_private and (not public.is_global or public.is_reserved
                        or public.is_multicast or public.is_unspecified or public.is_loopback
                        or public.is_link_local):
                    raise ValueError()
                if socktype != socket.SOCK_STREAM or protocol not in (0, socket.IPPROTO_TCP):
                    raise ValueError()
                # Reconstruct the sockaddr: never trust resolver-supplied port/scope.
                numeric = (str(address), port) if family == socket.AF_INET else (str(address), port, 0, 0)
                addresses.append((family, numeric))
            except (ValueError, TypeError, IndexError):
                raise HTTPPolicyError("HTTP destination is not an allowed public address") from None
        # One validated numeric address per attempt bounds connect time. The engine
        # may retry a failed connection, obtaining a newly validated DNS snapshot.
        return addresses[0]

    def open(self, url, headers=None, *, redirect_policy=None):
        return self._open(self.validate_url(url), _request_headers(headers), redirect_policy=redirect_policy)

    def post_youtube_player(self, url, body, headers=None):
        current = self.validate_url(url)
        parsed = urlsplit(current)
        try:
            query = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
        except ValueError:
            raise HTTPPolicyError('Invalid YouTube player query') from None
        if (parsed.scheme != 'https' or parsed.hostname != 'www.youtube.com' or parsed.port not in (None, 443)
                or parsed.path != '/youtubei/v1/player'
                or len({key for key, _ in query}) != len(query)
                or any(not (key == 'prettyPrint' and value == 'false'
                            or key == 'key' and re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', value)) for key, value in query)
                or not isinstance(body, bytes) or not 0 < len(body) <= 32768):
            raise HTTPPolicyError('Invalid YouTube player request')
        outgoing = _request_headers(headers, youtube_player=True)
        outgoing['Content-Type'] = 'application/json'
        outgoing['Origin'] = 'https://www.youtube.com'
        return self._open(current, outgoing, payload=body)

    def _open(self, current, request_headers, *, redirect_policy=None, payload=None):
        origin_host = urlsplit(current).hostname
        for hop in range(self.max_redirects + 1):
            parsed = urlsplit(current)
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            address = self._resolve(parsed.hostname, port)
            wait_for_http_host(parsed.hostname)
            connection = _PinnedConnection(parsed.hostname, port, address,
                tls=parsed.scheme == "https", connect_timeout=self.connect_timeout,
                read_timeout=self.read_timeout)
            try:
                target = parsed.path + (("?" + parsed.query) if parsed.query else "")
                if payload is None:
                    connection.request('GET', target, headers=request_headers)
                else:
                    connection.request('POST', target, body=payload, headers=request_headers)
                response = StreamingResponse(connection.getresponse(), connection)
            except (socket.timeout, TimeoutError):
                connection.close()
                raise requests.Timeout("HTTP connection timed out") from None
            except (OSError, http.client.HTTPException, UnicodeError):
                connection.close()
                raise requests.ConnectionError("HTTP connection failed") from None
            if response.status_code not in (301, 302, 303, 307, 308):
                response.url = current
                try:
                    delay = observe_http_retry(parsed.hostname, response.status_code, response.headers.get('Retry-After'))
                except BaseException:
                    response.close()
                    raise
                if parsed.hostname != origin_host and delay is not None:
                    response.redirect_host_retry_after = delay
                return response
            if payload is not None:
                response.close()
                raise HTTPPolicyError('YouTube player redirects are not allowed')
            # A trailing empty fragment has no URL or request content.
            location = response.headers.get("Location", "").removesuffix("#")
            retry_after = response.headers.get('Retry-After')
            response.close()
            if not location or hop == self.max_redirects:
                raise HTTPPolicyError("HTTP redirect is missing or redirect limit exceeded")
            # Validate before urljoin: it can otherwise strip hostile controls.
            if (any(ord(c) <= 32 or 127 <= ord(c) <= 159 for c in location)
                    or "\\" in location or "#" in location):
                raise HTTPPolicyError("Invalid HTTP redirect")
            try:
                following = self.validate_url(urljoin(current, location))
            except ValueError:
                raise HTTPPolicyError("Invalid HTTP redirect") from None
            if parsed.scheme == "https" and urlsplit(following).scheme != "https":
                raise HTTPPolicyError("HTTPS redirect downgrade is forbidden")
            if redirect_policy is not None:
                redirect_policy(following)
            wait_for_redirect_retry(retry_after)
            current = following
