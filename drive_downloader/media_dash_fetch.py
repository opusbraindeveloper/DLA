"""Supervised DASH metadata reads and bounded selected-track planning."""
import base64
import binascii
from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
import sys
import time

from .http_transport import validate_url
from .media_dash import DASHPlan, DASHPlanError, DASHResource, MAX_INTEGER, index_resource, plan_representation
from .media_dash_fetch_worker import MAX_BODY_BYTES, RETRY_STATUSES, _no_duplicate_keys, _strong_etag
from .media_process import WorkerError, run_worker

MAX_TRACK_BYTES = 8 * 1024 * 1024
MAX_TRACK_SEGMENTS = 10_000
MAX_TRACK_URL_BYTES = 8 * 1024 * 1024


class DASHFetchError(DASHPlanError):
    def __init__(self, code, *, status=None, retry_after=None):
        super().__init__(code)
        self.code, self.status, self.retry_after = code, status, retry_after

    @property
    def retryable(self):
        return self.code in ('dash_resource_http_retry', 'dash_resource_fetch_failed')

    @property
    def refresh_required(self):
        return self.status in (403, 410)


@dataclass(frozen=True)
class DASHFetchedResource:
    url: str = field(repr=False)
    body: bytes = field(repr=False)
    total: int | None
    etag: str | None = field(repr=False)


@dataclass(frozen=True)
class DASHIndexIdentity:
    requested: DASHResource
    final_url: str = field(repr=False)
    total: int
    etag: str | None = field(repr=False)
    body_sha256: str = field(repr=False)


@dataclass(frozen=True)
class DASHLoadedPlans:
    plans: tuple[DASHPlan, ...]
    indices: tuple[DASHIndexIdentity, ...]
    manifest_sha256: str = field(repr=False)


def _decode(raw, offset, length):
    try:
        response = json.loads(raw, object_pairs_hook=_no_duplicate_keys)
        if not isinstance(response, dict):
            raise ValueError()
        if response.get('ok') is False:
            if set(response) == {'ok', 'code', 'status', 'retry_after'} and response['code'] == 'dash_resource_http_retry':
                status, delay = response['status'], response['retry_after']
                if (type(status) is not int or status not in RETRY_STATUSES or
                        type(delay) not in (int, float) or not math.isfinite(delay) or not 0 <= delay <= 2**31 - 1):
                    raise ValueError()
                raise DASHFetchError('dash_resource_http_retry', status=status, retry_after=delay)
            codes = {'dash_resource_http_status', 'dash_resource_range_mismatch', 'dash_resource_length_invalid',
                     'dash_resource_encoding', 'dash_resource_limit', 'dash_resource_request_invalid',
                     'media_network_policy_rejected', 'dash_resource_fetch_failed'}
            if set(response) != {'ok', 'code'} or not isinstance(response['code'], str) or response['code'] not in codes:
                raise ValueError()
            raise DASHFetchError(response['code'], retry_after=30 if response['code'] == 'dash_resource_fetch_failed' else None)
        if set(response) != {'ok', 'url', 'body', 'total', 'etag'} or response['ok'] is not True:
            raise ValueError()
        url = validate_url(response['url'])
        encoded = response['body']
        if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_BODY_BYTES + 2) // 3):
            raise ValueError()
        body = base64.b64decode(encoded, validate=True)
        if len(body) > MAX_BODY_BYTES or (length is not None and len(body) != length):
            raise ValueError()
        total = response['total']
        if total is not None and (type(total) is not int or not 0 <= total <= MAX_INTEGER):
            raise ValueError()
        if length is not None:
            if total is None or total < offset + length:
                raise ValueError()
        elif total is not None and total != len(body):
            raise ValueError()
        etag = response['etag']
        if etag is not None and _strong_etag(etag) != etag:
            raise ValueError()
        return DASHFetchedResource(url, body, total, etag)
    except DASHFetchError:
        raise
    except (ValueError, TypeError, RecursionError, binascii.Error):
        raise DASHFetchError('dash_resource_worker_response_invalid') from None


def fetch_resource(url, *, offset=None, length=None, timeout=30, cancel_event=None, interpreter=None):
    """One killable HTTP operation, with URLs only in private supervisor pipes."""
    url = validate_url(url)
    if ((offset is None) != (length is None) or
            (offset is not None and (type(offset) is not int or offset < 0 or
             type(length) is not int or not 1 <= length <= MAX_BODY_BYTES or offset > MAX_INTEGER - length))):
        raise DASHFetchError('dash_resource_request_invalid')
    if getattr(sys, 'frozen', False):
        if interpreter is not None:
            raise DASHFetchError('dash_frozen_worker_unavailable')
        argv = [str(Path(sys.executable).absolute()), '--media-dash-fetch-worker']
    else:
        argv = [str(Path(interpreter or sys.executable).absolute()), '-I',
                str(Path(__file__).with_name('media_dash_fetch_worker.py').resolve())]
    payload = json.dumps({'schema_version': 1, 'url': url, 'offset': offset, 'length': length}).encode()
    raw = run_worker(argv, payload, timeout=timeout, cancel_event=cancel_event,
                     max_output=3 * 1024 * 1024, pace_http=True)
    return _decode(raw, offset, length)


def load_dash_plans(reference, *, timeout=30, cancel_event=None, interpreter=None):
    """Load one exact selected track's Period plans, never media/init bodies."""
    from .media_dash_reference import DASHMediaReference
    if not isinstance(reference, DASHMediaReference):
        raise DASHFetchError('dash_reference_invalid')
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise DASHFetchError('dash_timeout_invalid')
    deadline = time.monotonic() + timeout

    def remaining():
        if cancel_event is not None and cancel_event.is_set():
            raise WorkerError('cancelled')
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise WorkerError('timeout')
        return seconds

    manifest = fetch_resource(reference.url, timeout=remaining(), cancel_event=cancel_event, interpreter=interpreter)
    representations = reference.bind_manifest(manifest.body, response_url=manifest.url)
    received = len(manifest.body)
    plans, indices, cache = [], [], {}
    segment_count = url_bytes = 0
    for rep in representations:
        remaining()
        if rep.addressing.kind == 'SegmentBase':
            resource = index_resource(rep)
            if resource not in cache:
                if received + resource.length > MAX_TRACK_BYTES:
                    raise DASHFetchError('dash_track_metadata_limit')
                response = fetch_resource(resource.url, offset=resource.offset, length=resource.length,
                    timeout=remaining(), cancel_event=cancel_event, interpreter=interpreter)
                received += len(response.body)
                cache[resource] = response
                indices.append(DASHIndexIdentity(resource, response.url, response.total, response.etag,
                                                 hashlib.sha256(response.body).hexdigest()))
            response = cache[resource]
            plan = plan_representation(rep, index_body=response.body, index_url=response.url)
            for segment in plan.segments:
                for item in (segment.resource, segment.initialization):
                    if item and item.url == response.url and (item.offset is None or item.length is None or
                                                             item.offset + item.length > response.total):
                        raise DASHFetchError('dash_index_extent_mismatch')
        else:
            plan = plan_representation(rep)
        segment_count += len(plan.segments)
        initializations = {segment.initialization for segment in plan.segments if segment.initialization is not None}
        url_bytes += sum(len(segment.resource.url.encode('utf-8')) for segment in plan.segments)
        url_bytes += sum(len(item.url.encode('utf-8')) for item in initializations)
        if segment_count > MAX_TRACK_SEGMENTS or url_bytes > MAX_TRACK_URL_BYTES:
            raise DASHFetchError('dash_track_plan_limit')
        plans.append(plan)
    remaining()
    return DASHLoadedPlans(tuple(plans), tuple(indices), hashlib.sha256(manifest.body).hexdigest())
