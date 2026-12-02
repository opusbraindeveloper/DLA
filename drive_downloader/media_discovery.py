"""Supervised discovery and private re-resolution for media UI and transfers."""
import json
from dataclasses import replace
import math
from pathlib import Path
import sys

from .http_transport import HTTPPolicyError, validate_url
from .media_catalog import MediaCatalogError, MediaItem, MediaSelection
from .media_process import WorkerError, run_worker
from .media_reference import DirectMediaReference, HLSMediaReference
from .media_dash_reference import DASHMediaReference


class MediaDiscoveryError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class MediaDiscoveryHTTPError(MediaDiscoveryError):
    def __init__(self, status, retry_after):
        if (type(status) is not int or status not in (403,410,429,500,502,503,504)
                or type(retry_after) not in (int,float) or not math.isfinite(retry_after)
                or not 0 <= retry_after <= 2**31-1):
            raise MediaDiscoveryError('media_worker_response_invalid')
        super().__init__('media_http_failure')
        self.status, self.retry_after = status, retry_after


def discover(url, *, backend_wheel, interpreter=None, timeout=30, cancel_event=None):
    return _request(url, backend_wheel=backend_wheel, interpreter=interpreter,
                    timeout=timeout, cancel_event=cancel_event)


def resolve_direct(url, selection, *, format_id=None, backend_wheel, interpreter=None, timeout=30, cancel_event=None):
    if not isinstance(selection, MediaSelection):
        raise MediaDiscoveryError('media_selection_invalid')
    return _request(url, backend_wheel=backend_wheel, interpreter=interpreter,
                    timeout=timeout, cancel_event=cancel_event, selection=selection, format_id=format_id)


def resolve_hls(url, selection, *, format_id=None, backend_wheel, interpreter=None, timeout=30, cancel_event=None):
    if not isinstance(selection, MediaSelection):
        raise MediaDiscoveryError('media_selection_invalid')
    return _request(url, backend_wheel=backend_wheel, interpreter=interpreter,
                    timeout=timeout, cancel_event=cancel_event, selection=selection,
                    format_id=format_id, delivery='hls')


def resolve_dash(url, selection, *, format_id=None, backend_wheel, interpreter=None, timeout=30, cancel_event=None):
    if not isinstance(selection, MediaSelection):
        raise MediaDiscoveryError('media_selection_invalid')
    return _request(url, backend_wheel=backend_wheel, interpreter=interpreter,
                    timeout=timeout, cancel_event=cancel_event, selection=selection,
                    format_id=format_id, delivery='dash')


def _request(url, *, backend_wheel, interpreter=None, timeout=30, cancel_event=None, selection=None, format_id=None, delivery='direct'):
    """Extract public metadata with application-owned backend/interpreter paths.

    Paths must never come from a page, provider response or imported project.
    The wheel hash is verified in the disposable child before importing it.
    Frozen packaging uses the same executable's dedicated pre-GUI worker route.
    """
    try:
        url = validate_url(url)
    except HTTPPolicyError:
        raise MediaDiscoveryError('media_network_policy_rejected') from None
    request = {'schema_version': 1, 'url': url}
    if selection is not None:
        request['selection'] = selection.to_dict()
    if format_id is not None:
        if selection is None or format_id not in selection.format_ids:
            raise MediaDiscoveryError('media_selection_invalid')
        request['format_id'] = format_id
    if delivery in ('hls', 'dash'):
        request['delivery'] = delivery
    payload = json.dumps(request, ensure_ascii=False).encode()
    if getattr(sys, 'frozen', False):
        if interpreter is not None:
            raise MediaDiscoveryError('media_frozen_worker_unavailable')
        argv = [str(Path(sys.executable).absolute()), '--media-worker']
    else:
        argv = [str(Path(interpreter or sys.executable).absolute()), '-I',
                str(Path(__file__).with_name('media_worker.py').resolve())]
    argv += ['--backend-wheel', str(Path(backend_wheel).absolute())]
    try:
        raw = run_worker(argv, payload, timeout=timeout, cancel_event=cancel_event, pace_http=True)
    except WorkerError as exc:
        raise MediaDiscoveryError('media_worker_' + exc.code) from None
    try:
        response = json.loads(raw)
        if (isinstance(response,dict) and set(response)=={'ok','code','status','retry_after'}
                and response['ok'] is False and response['code']=='media_http_failure'):
            raise MediaDiscoveryHTTPError(response['status'],response['retry_after'])
        fields = {'ok', 'catalog'} if selection is None else {'ok', 'catalog', 'selection', 'transfer_url'}
        if selection is None and isinstance(response, dict) and 'thumbnail' in response:
            fields.add('thumbnail')
        if format_id is not None:
            fields.add('format_id')
        if delivery in ('hls', 'dash'):
            fields.add('delivery')
        if delivery == 'dash':
            fields.add('dash_origins')
        if (not isinstance(response, dict) or response.get('ok') is not True
                or set(response) != fields):
            # Only known producer codes cross the untrusted output boundary.
            known = {'media_backend_integrity_failed', 'media_backend_version_mismatch',
                     'media_worker_requires_fresh_process', 'media_backend_external_operation',
                     'media_backend_uncontrolled_transport', 'media_worker_input_limit',
                     'media_worker_request_invalid', 'media_network_policy_rejected',
                     'media_collection_requires_expansion', 'media_formats_invalid',
                     'media_identifier_invalid', 'media_number_invalid', 'media_drm_invalid',
                     'media_title_invalid', 'media_format_invalid', 'media_extraction_failed',
                     'media_selection_source_changed', 'media_selection_format_unavailable',
                     'media_selection_tracks_incompatible', 'media_drm_unsupported', 'media_protocol_unsupported',
                     'media_merge_required', 'media_segmented_required', 'media_transfer_headers_unsupported',
                     'media_transfer_reference_unsupported', 'media_dash_backend_mismatch',
                     'media_dash_binding_limit', 'media_dash_binding_unavailable',
                     'media_dash_binding_ambiguous', 'media_dash_binding_invalid'}
            code = response.get('code') if isinstance(response, dict) else None
            if not isinstance(code, str) or code not in known:
                code = 'media_worker_response_invalid'
            raise MediaDiscoveryError(code)
        catalog = MediaItem.from_dict(response['catalog'])
        if selection is None:
            thumbnail = response.get('thumbnail')
            if isinstance(thumbnail, str) and len(thumbnail) <= 2048:
                try:
                    return replace(catalog, thumbnail=validate_url(thumbnail))
                except HTTPPolicyError:
                    pass
            return catalog
        returned = MediaSelection.from_dict(response['selection'])
        if returned != selection:
            raise MediaDiscoveryError('media_worker_response_invalid')
        if format_id is not None and response['format_id'] != format_id:
            raise MediaDiscoveryError('media_worker_response_invalid')
        if delivery in ('hls', 'dash') and response['delivery'] != delivery:
            raise MediaDiscoveryError('media_worker_response_invalid')
        if delivery == 'dash':
            return DASHMediaReference.from_payload(catalog, selection, response['transfer_url'],
                                                   format_id, response['dash_origins'])
        reference = HLSMediaReference if delivery == 'hls' else DirectMediaReference
        return reference(catalog, selection, response['transfer_url'], format_id)
    except (ValueError, TypeError, RecursionError, MediaCatalogError):
        raise MediaDiscoveryError('media_worker_response_invalid') from None
