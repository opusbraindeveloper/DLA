"""Ephemeral HLS resource adapter for the existing durable file writer.

A byte-range resource is exposed to the writer as a complete virtual file.
Absolute HTTP ranges are validated before translating response coordinates.
No URLs or provider credentials are persisted by this adapter.
"""
import re

import requests
from requests.structures import CaseInsensitiveDict

from .errors import AppError
from .http_transport import HTTPPolicyError, StreamingResponse, validate_url
from .media_hls import HLSResource, MAX_INTEGER


class SegmentReferenceExpired(Exception):
    """A resource refusal may be a stale signed URL; never implies permission."""
    def __init__(self, retry_after):
        super().__init__('media_reference_expired')
        self.retry_after = retry_after


def check_reference_response(response):
    if response.status_code in (403, 410):
        from .media_manifest_worker import retry_delay
        try:
            delay = max(30, retry_delay(response.headers))
        finally:
            response.close()
        raise SegmentReferenceExpired(delay)
    return response


class SegmentResponse:
    def __init__(self, response, *, status=None, headers=None, expected=None):
        self.response = response
        self.status_code = status if status is not None else response.status_code
        self.headers = CaseInsensitiveDict(headers if headers is not None else response.headers)
        self.expected = expected

    def iter_content(self, chunk_size=8192, *, limit=None):
        expected_read = self.expected
        if limit is not None and expected_read is not None:
            expected_read = min(limit, expected_read)
        received = 0
        if self.response is not None:
            for chunk in iter_segment_body(self.response, chunk_size, limit):
                received += len(chunk)
                if self.expected is not None and received > self.expected:
                    raise AppError('transfer_excess_size')
                yield chunk
        if expected_read is not None and received != expected_read:
            raise requests.ConnectionError('Incomplete media segment')

    def close(self):
        if self.response is not None:
            self.response.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def iter_segment_body(response, chunk_size, limit=None):
    if limit is None:
        return response.iter_content(chunk_size)
    if isinstance(response, (StreamingResponse, SegmentResponse)):
        return response.iter_content(chunk_size, limit=limit)
    return response.iter_content(min(chunk_size, limit)) if limit else iter(())


class SegmentProvider:
    """One selected segment or initialization resource, held only in memory."""
    def __init__(self, identifier, resource, client):
        if not isinstance(identifier, str) or not identifier or not isinstance(resource, HLSResource):
            raise ValueError('Invalid media segment binding')
        self.identifier, self.resource, self.client = identifier, resource, client
        self.url = validate_url(resource.url)
        if (resource.offset is None) != (resource.length is None):
            raise ValueError('Invalid media segment range')
        if resource.length is not None and (
                type(resource.offset) is not int or type(resource.length) is not int
                or resource.offset < 0 or resource.length <= 0
                or resource.offset + resource.length > MAX_INTEGER):
            raise ValueError('Invalid media segment range')

    def open_file(self, identifier, resource_key=None, headers=None):
        if identifier != self.identifier or resource_key is not None:
            raise AppError('provider_transfer_reference_invalid')
        outgoing = {}
        for key, value in (headers or {}).items():
            if not isinstance(key, str) or key.lower() not in {'range','if-range','accept-encoding'}:
                raise HTTPPolicyError('Unsupported media segment header')
            name = {'range':'Range','if-range':'If-Range','accept-encoding':'Accept-Encoding'}[key.lower()]
            if name in outgoing:
                raise HTTPPolicyError('Duplicate media segment header')
            outgoing[name] = value
        if self.resource.length is None:
            return check_reference_response(self.client.open(self.url, headers=outgoing))
        offset = 0
        if 'Range' in outgoing:
            value = outgoing['Range']
            match = re.fullmatch(r'bytes=([0-9]{1,19})-', value) if isinstance(value, str) else None
            if not match:
                raise HTTPPolicyError('Unsupported media segment range')
            offset = int(match[1])
        length = self.resource.length
        if offset >= length:
            # Same recovery signal as an origin's unsatisfiable range: the
            # shared writer resets its owned partial and retries from zero.
            return SegmentResponse(None, status=416, headers={})
        start = self.resource.offset + offset
        end = self.resource.offset + length - 1
        outgoing['Range'] = f'bytes={start}-{end}'
        outgoing['Accept-Encoding'] = 'identity'
        response = check_reference_response(self.client.open(self.url, headers=outgoing))
        try:
            if response.status_code == 200:
                if offset and 'If-Range' in outgoing:
                    # A changed validator can cause a full-resource response.
                    # Never pass that unrelated prefix to the segment writer.
                    response.close()
                    return SegmentResponse(None, status=416, headers={})
                raise AppError('transfer_range_mismatch')
            if response.status_code != 206:
                return response  # Retry-After and HTTP diagnostics stay intact.
            match = re.fullmatch(r'bytes ([0-9]{1,19})-([0-9]{1,19})/([0-9]{1,19})',
                                 response.headers.get('Content-Range', ''))
            if not match:
                raise AppError('transfer_content_range_invalid')
            remote_start, remote_end, total = map(int, match.groups())
            if remote_start != start or remote_end != end or end >= total or total > MAX_INTEGER:
                raise AppError('transfer_range_mismatch')
            declared = response.headers.get('Content-Length')
            expected = length - offset
            if declared is not None and (not re.fullmatch(r'[0-9]{1,19}', declared)
                                         or int(declared) != expected):
                raise AppError('transfer_length_invalid')
            if response.headers.get('Content-Encoding', 'identity').lower() not in ('identity',''):
                raise AppError('transfer_compressed_range')
            translated = CaseInsensitiveDict(response.headers)
            translated['Content-Range'] = f'bytes {offset}-{length-1}/{length}'
            translated['Content-Length'] = str(expected)
            return SegmentResponse(response, headers=translated, expected=expected)
        except BaseException:
            response.close()
            raise
