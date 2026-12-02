"""Bounded metadata requests for the forthcoming supervised media extractor.

This is not a download backend. The caller must supervise total execution time;
the HTTP client's DNS and per-read deadlines are not a whole-operation deadline.
An instance belongs to one extraction and must not be shared between threads.
"""
from dataclasses import dataclass
import json

import requests

from .http_transport import HTTPPolicyError, PinnedHTTPClient
from .youtube_source import VIDEO_ID


@dataclass(frozen=True)
class MetadataResponse:
    url: str
    status: int
    headers: dict
    body: bytes


class MediaMetadataTransport:
    """Public pinned DNS and bounded metadata for one extraction.

    Limits bound metadata allocation across one extraction. Test clients can be
    injected explicitly; application construction must use the production default.
    """

    def __init__(self, client=None, *, max_requests=64, max_body=2 * 1024 * 1024,
                 max_total=8 * 1024 * 1024, youtube_id=None):
        if any(type(value) is not int or value <= 0
               for value in (max_requests, max_body, max_total)):
            raise ValueError('Metadata limits must be positive integers')
        self.client = client if client is not None else PinnedHTTPClient()
        if youtube_id is not None and (not isinstance(youtube_id, str) or not VIDEO_ID.fullmatch(youtube_id)):
            raise ValueError('Invalid YouTube video ID')
        self.youtube_id = youtube_id
        self.max_requests, self.max_body, self.max_total = max_requests, max_body, max_total
        self.request_count = self.received_bytes = 0

    def open(self, url, *, method='GET', headers=None, data=None, proxies=None,
             extensions=None):
        player = method == 'POST' and self.youtube_id is not None
        if proxies or extensions or (not player and (method != 'GET' or data is not None)):
            raise HTTPPolicyError('Unsupported media metadata request')
        # Deliberately omit extractor presentation headers, particularly Referer:
        # forwarding a signed page URL across origins would disclose credentials.
        # Unknown headers are rejected, never silently granted transport authority.
        omitted = {'accept-language', 'sec-fetch-mode', 'referer', 'accept-encoding'}
        allowed = {'accept', 'user-agent'}
        if player:
            if not isinstance(data, bytes) or not 0 < len(data) <= 32768:
                raise HTTPPolicyError('Invalid YouTube player body')
            try:
                payload = json.loads(data)
            except (ValueError, UnicodeError, RecursionError):
                raise HTTPPolicyError('Invalid YouTube player body') from None
            if (not isinstance(payload, dict) or payload.get('videoId') != self.youtube_id
                    or not isinstance(payload.get('context'), dict)
                    or set(payload) - {'videoId', 'context', 'params', 'playbackContext', 'contentCheckOk', 'racyCheckOk'}):
                raise HTTPPolicyError('Invalid YouTube player body')
            omitted |= {'origin', 'content-type'}  # The pinned client supplies both.
            allowed |= {'x-youtube-client-name', 'x-youtube-client-version', 'x-goog-visitor-id'}
        outgoing = {'Accept-Encoding': 'identity'}
        for key, value in (headers or {}).items():
            if not isinstance(key, str) or key.lower() not in allowed | omitted:
                raise HTTPPolicyError('Unsupported media metadata header')
            if key.lower() in allowed:
                outgoing[key] = value
        if self.request_count >= self.max_requests or self.received_bytes >= self.max_total:
            raise HTTPPolicyError('Media metadata budget exhausted')
        self.request_count += 1
        try:
            request = self.client.post_youtube_player(url, data, outgoing) if player else self.client.open(url, outgoing)
            with request as response:
                if response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
                    raise HTTPPolicyError('Compressed media metadata is unsupported')
                length = response.headers.get('Content-Length')
                remaining = min(self.max_body, self.max_total - self.received_bytes)
                if length is not None and (not length.isascii() or not length.isdecimal()
                                           or len(length) > 20 or int(length) > remaining):
                    raise HTTPPolicyError('Media metadata body exceeds budget')
                body = bytearray()
                for chunk in response.iter_content(16384):
                    self.received_bytes += len(chunk)
                    if len(body) + len(chunk) > self.max_body or self.received_bytes > self.max_total:
                        raise HTTPPolicyError('Media metadata body exceeds budget')
                    body.extend(chunk)
                # No Set-Cookie, authentication challenges or redirect targets
                # enter the extractor's response. Redirects were already gated.
                safe_headers = {key: value for key, value in response.headers.items()
                                if key.lower() in {'content-type', 'content-length',
                                                   'etag', 'last-modified', 'retry-after'}}
                return MetadataResponse(response.url, response.status_code, safe_headers, bytes(body))
        except requests.RequestException:
            raise requests.ConnectionError('Media metadata request failed') from None
