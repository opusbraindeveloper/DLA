"""Revalidate saved segment bytes against a newly resolved remote resource.

Completed resources are streamed and hashed again, not rewritten. A partial
resource verifies its saved prefix before adopting the new response validator.
This costs network traffic but does not equate validators from different URLs.
"""
import hashlib
import re
import requests

from .errors import AppError
from .media_hls import HLSPlanError
from .media_manifest_worker import retry_delay
from .media_process import WorkerError
from .media_segments import SegmentProvider, iter_segment_body
from .provider import ProviderTemporaryError


def verify_remote_segment(row, resource, client, *, cancel_event=None, on_bytes=None):
    provider = SegmentProvider(row['source_id'], resource, client)
    etag, _ = verify_segment_bytes(row, provider, cancel_event=cancel_event, on_bytes=on_bytes)
    return etag


def verify_segment_bytes(row, provider, *, cancel_event=None, on_bytes=None):
    """Compare a saved full resource or prefix through a pre-bound transport."""
    resource = provider.resource
    count = row['bytes']
    complete = row['state']=='completed'
    expected = row['local_hash'] if complete else row['prefix_hash']
    if type(count) is not int or count < 0:
        raise HLSPlanError('hls_inventory_incomplete')
    if not count and not complete:
        return None, None
    if not isinstance(expected,str) or not re.fullmatch(r'[0-9a-f]{64}',expected):
        raise HLSPlanError('hls_inventory_incomplete')
    def check():
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
    check()
    with provider.open_file(row['source_id']) as response:
        if response.status_code in (429,500,502,503,504):
            raise ProviderTemporaryError(AppError('media_failed'),retry_after=max(30,retry_delay(response.headers)))
        if response.status_code not in (200,206):
            raise HLSPlanError('hls_resource_revalidation_failed')
        if response.headers.get('Content-Encoding','identity').lower() not in ('identity',''):
            raise HLSPlanError('hls_resource_revalidation_failed')
        length=response.headers.get('Content-Length')
        if length is not None and (not re.fullmatch(r'[0-9]{1,19}',length)
                or (row['size'] is not None and int(length)!=row['size'])):
            raise HLSPlanError('hls_resource_changed')
        # A 206 without a requested range is only valid for a bounded resource,
        # whose coordinates and length SegmentProvider has already validated.
        if response.status_code==206 and resource.length is None:
            raise HLSPlanError('hls_resource_revalidation_failed')
        digest=hashlib.sha256();received=0
        # A prefix read never needs the suffix. For a complete resource one
        # extra byte is enough to reject an overlong unframed response.
        for chunk in iter_segment_body(response, 256*1024, count + int(complete)):
            check()
            if on_bytes is not None:on_bytes(len(chunk))
            remaining=count-received
            if complete and len(chunk)>remaining:
                raise HLSPlanError('hls_resource_changed')
            selected=chunk[:remaining]
            digest.update(selected);received+=len(selected)
            if not complete and received==count:break
        check()
        if received!=count:
            raise requests.ConnectionError('Incomplete remote segment verification')
        if digest.hexdigest()!=expected:raise HLSPlanError('hls_resource_changed')
        origin = getattr(response, 'response', response)
        return response.headers.get('ETag'), getattr(origin, 'url', None)
