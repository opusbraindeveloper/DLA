"""Bind indexed DASH byte reads to the identity used to calculate their offsets.

Only transport coordinates are adapted to the shared segment writer. DASH
Period/timing data stays in its original plan and is never converted to HLS.
"""
import re

from .http_transport import validate_url
from .media_dash import DASHPlanError, DASHResource, MAX_INTEGER
from .media_dash_fetch import DASHIndexIdentity
from .media_dash_fetch_worker import _strong_etag
from .media_hls import HLSResource
from .media_segments import SegmentProvider


class DASHSourceChanged(DASHPlanError):
    """Caller must refresh the index and invalidate dependent partial resources."""
    def __init__(self):
        super().__init__('dash_index_source_changed')


class VerifiedDASHClient:
    """Keep a revalidated segment pinned to the response that proved its prefix."""
    def __init__(self, client, validator, response_url):
        self.client, self.validator, self.response_url = client, validator, response_url

    def open(self, url, headers=None):
        outgoing = dict(headers or {})
        if 'If-Range' in outgoing and outgoing['If-Range'] != self.validator:
            raise DASHPlanError('dash_resource_changed')
        outgoing['If-Match'] = self.validator
        response = self.client.open(url, headers=outgoing)
        if (response.status_code in (412, 416) or
                (response.status_code in (200, 206) and
                 (response.headers.get('ETag') != self.validator or
                  response.url != self.response_url))):
            response.close()
            raise DASHPlanError('dash_resource_changed')
        return response


class _IndexedClient:
    def __init__(self, client, identity):
        self.client, self.identity = client, identity

    def open(self, url, headers=None):
        identity = self.identity
        if url != identity.final_url:
            raise DASHSourceChanged()
        outgoing = dict(headers or {})
        # Never override the validator attached to a recovered partial silently.
        if 'If-Range' in outgoing and outgoing['If-Range'] != identity.etag:
            raise DASHSourceChanged()
        outgoing['If-Match'] = identity.etag
        response = self.client.open(url, headers=outgoing)
        try:
            if response.status_code == 412:
                raise DASHSourceChanged()
            if response.status_code not in (200, 206):
                return response  # Existing writer owns retry/status handling.
            if response.url != identity.final_url or response.headers.get('ETag') != identity.etag:
                raise DASHSourceChanged()
            match = re.fullmatch(r'bytes [0-9]{1,19}-[0-9]{1,19}/([0-9]{1,19})',
                                 response.headers.get('Content-Range', ''))
            if response.status_code != 206 or not match or int(match[1]) != identity.total:
                raise DASHSourceChanged()
            return response
        except BaseException:
            response.close()
            raise


def indexed_segment_provider(identifier, resource, identity, client):
    """Adapt an index-bound init/media range; no new writer or persisted URL.

A missing strong validator cannot bind separate index/media requests to one
version. That case needs a future whole-object snapshot path, not size equality.
Separate initialization URLs must use their own independent resource identity.
"""
    if not isinstance(resource, DASHResource) or not isinstance(identity, DASHIndexIdentity):
        raise DASHPlanError('dash_index_binding_invalid')
    if (type(identity.total) is not int or not 0 < identity.total <= MAX_INTEGER
            or not isinstance(identity.requested, DASHResource)
            or type(identity.requested.offset) is not int or identity.requested.offset < 0
            or type(identity.requested.length) is not int or identity.requested.length <= 0
            or identity.requested.offset + identity.requested.length > identity.total):
        raise DASHPlanError('dash_index_binding_invalid')
    if identity.etag is None or _strong_etag(identity.etag) != identity.etag:
        raise DASHPlanError('dash_index_validator_required')
    if validate_url(identity.final_url) != resource.url:
        raise DASHPlanError('dash_index_binding_invalid')
    if (type(resource.offset) is not int or type(resource.length) is not int
            or resource.offset < 0 or resource.length <= 0
            or resource.offset + resource.length > identity.total):
        raise DASHPlanError('dash_index_extent_mismatch')
    coordinates = HLSResource(resource.url, resource.offset, resource.length)
    return SegmentProvider(identifier, coordinates, _IndexedClient(client, identity))
