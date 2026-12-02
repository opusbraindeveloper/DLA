"""Bounded HLS media-playlist planning (RFC 8216 sections 4.1–4.3).

Plans are ephemeral: URLs may carry credentials and must not be persisted.
This parser does not enable HLS jobs. The durable segment writer and selection
resolver must be connected before advertising that capability.
"""
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
import math
from urllib.parse import urljoin
import unicodedata

from .http_transport import HTTPPolicyError, validate_url

MAX_PLAYLIST_BYTES = 2 * 1024 * 1024
MAX_SEGMENTS = 10000
MAX_INTEGER = 2**63 - 1


class HLSPlanError(ValueError):
    """A stable diagnostic code without playlist text or private URLs."""


MAX_RETRY_SECONDS = 2**31 - 1


class HLSRetryError(HLSPlanError):
    def __init__(self, retry_after=30):
        if (type(retry_after) not in (int,float) or not math.isfinite(retry_after)
                or not 0 <= retry_after <= MAX_RETRY_SECONDS):
            raise HLSPlanError('hls_worker_response_invalid')
        super().__init__('hls_manifest_retry')
        self.retry_after = retry_after


class HLSReferenceExpired(HLSRetryError):
    """A refused manifest may need resolution; retries must remain bounded."""
    def __init__(self, retry_after=30):
        super().__init__(retry_after)
        self.args = ('hls_manifest_reference_refused',)


@dataclass(frozen=True)
class HLSResource:
    url: str = field(repr=False)
    offset: int | None = None
    length: int | None = None


@dataclass(frozen=True)
class HLSSegment:
    sequence: int
    duration: Decimal
    resource: HLSResource
    initialization: HLSResource | None
    discontinuity: int


@dataclass(frozen=True)
class HLSPlan:
    target_duration: int
    segments: tuple[HLSSegment, ...]


def _integer(value, positive=False):
    if not re.fullmatch(r'[0-9]{1,19}', value):
        raise HLSPlanError('hls_invalid_integer')
    result = int(value)
    if result > MAX_INTEGER or (positive and result == 0):
        raise HLSPlanError('hls_invalid_integer')
    return result


def _attributes(value):
    result = {}
    while value:
        match = re.match(r'([A-Z0-9-]+)=("[^"\r\n]*"|[^,]+)(?:,|$)', value)
        if not match or match[1] in result:
            raise HLSPlanError('hls_invalid_attributes')
        result[match[1]] = match[2]
        value = value[match.end():]
        if match[0].endswith(',') and not value:
            raise HLSPlanError('hls_invalid_attributes')
    return result


def _quoted(value):
    if len(value) < 2 or not value.startswith('"') or not value.endswith('"'):
        raise HLSPlanError('hls_invalid_attributes')
    return value[1:-1]


def _url(base, value):
    if not value or any(ord(c) <= 32 for c in value):
        raise HLSPlanError('hls_invalid_url')
    try:
        return validate_url(urljoin(base, value))
    except (HTTPPolicyError, ValueError):
        raise HLSPlanError('hls_invalid_url') from None


def _resource(url, byte_range, previous=None):
    if byte_range is None:
        return HLSResource(url)
    values = byte_range.split('@')
    if len(values) not in (1, 2):
        raise HLSPlanError('hls_invalid_range')
    length = _integer(values[0], positive=True)
    if len(values) == 2:
        offset = _integer(values[1])
    elif previous and previous.url == url and previous.length is not None:
        offset = previous.offset + previous.length
    else:
        raise HLSPlanError('hls_implicit_range_without_predecessor')
    if offset + length > MAX_INTEGER:
        raise HLSPlanError('hls_invalid_range')
    return HLSResource(url, offset, length)


def parse_media_playlist(body, url):
    """Parse a finite unencrypted media playlist, including fMP4 maps/ranges.

    Master playlists require explicit format resolution; live/event refresh and
    encryption need their own state machines and are not silently approximated.
    Unknown EXT tags fail closed so unsupported semantics cannot corrupt output.
    Every eventual fetch must still use the pinned HTTP client; URL parsing alone
    does not establish public DNS or grant access to the destination.
    """
    if not isinstance(body, bytes) or len(body) > MAX_PLAYLIST_BYTES:
        raise HLSPlanError('hls_playlist_limit')
    try:
        text = body.decode('utf-8')
    except UnicodeError:
        raise HLSPlanError('hls_invalid_encoding') from None
    if (text.startswith('\ufeff') or unicodedata.normalize('NFC', text) != text
            or any((ord(c) < 32 and c not in '\r\n') or 127 <= ord(c) <= 159 for c in text)):
        raise HLSPlanError('hls_invalid_encoding')
    if '\r' in text.replace('\r\n', ''):
        raise HLSPlanError('hls_invalid_encoding')
    lines = text.splitlines()
    if not lines or lines[0] != '#EXTM3U':
        raise HLSPlanError('hls_missing_header')
    try:
        base = validate_url(url)
    except HTTPPolicyError:
        raise HLSPlanError('hls_invalid_url') from None
    segments = []
    target = None
    duration = byte_range = initialization = None
    sequence = discontinuity = 0
    seen = set()
    had_discontinuity = False
    ended = False
    for line in lines[1:]:
        if not line or (line.startswith('#') and not line.startswith('#EXT')):
            continue
        if ended:
            raise HLSPlanError('hls_data_after_end')
        if not line.startswith('#'):
            if duration is None or len(segments) >= MAX_SEGMENTS:
                raise HLSPlanError('hls_segment_limit_or_missing_duration')
            resource = _resource(_url(base, line), byte_range,
                                 segments[-1].resource if segments else None)
            if sequence + len(segments) > MAX_INTEGER:
                raise HLSPlanError('hls_invalid_integer')
            segments.append(HLSSegment(sequence + len(segments), duration, resource,
                                       initialization, discontinuity))
            duration = byte_range = None
            continue
        tag, separator, value = line.partition(':')
        if tag in ('#EXT-X-TARGETDURATION', '#EXT-X-MEDIA-SEQUENCE',
                   '#EXT-X-DISCONTINUITY-SEQUENCE', '#EXT-X-VERSION', '#EXT-X-PLAYLIST-TYPE',
                   '#EXT-X-ALLOW-CACHE'):
            if tag in seen or not separator:
                raise HLSPlanError('hls_duplicate_or_invalid_tag')
            seen.add(tag)
        if tag == '#EXTINF':
            if duration is not None or not separator or ',' not in value:
                raise HLSPlanError('hls_invalid_duration')
            value = value.split(',', 1)[0]
            if not re.fullmatch(r'[0-9]{1,19}(?:\.[0-9]{1,9})?', value):
                raise HLSPlanError('hls_invalid_duration')
            try: duration = Decimal(value)
            except InvalidOperation: raise HLSPlanError('hls_invalid_duration') from None
            if duration <= 0 or duration > MAX_INTEGER:
                raise HLSPlanError('hls_invalid_duration')
        elif tag == '#EXT-X-TARGETDURATION':
            target = _integer(value, positive=True)
        elif tag in ('#EXT-X-MEDIA-SEQUENCE', '#EXT-X-DISCONTINUITY-SEQUENCE'):
            if segments or duration is not None or (tag == '#EXT-X-DISCONTINUITY-SEQUENCE' and had_discontinuity):
                raise HLSPlanError('hls_late_sequence')
            if tag == '#EXT-X-MEDIA-SEQUENCE': sequence = _integer(value)
            else: discontinuity = _integer(value)
        elif tag == '#EXT-X-BYTERANGE':
            if byte_range is not None or not separator:
                raise HLSPlanError('hls_invalid_range')
            byte_range = value
        elif tag == '#EXT-X-MAP':
            attrs = _attributes(value)
            if 'URI' not in attrs or set(attrs) - {'URI','BYTERANGE'}:
                raise HLSPlanError('hls_invalid_map')
            initialization = _resource(_url(base, _quoted(attrs['URI'])),
                _quoted(attrs['BYTERANGE']) if 'BYTERANGE' in attrs else None)
        elif tag == '#EXT-X-KEY':
            if _attributes(value) != {'METHOD':'NONE'}:
                raise HLSPlanError('hls_encryption_pending')
        elif tag == '#EXT-X-DISCONTINUITY':
            if separator or discontinuity >= MAX_INTEGER:
                raise HLSPlanError('hls_invalid_discontinuity')
            discontinuity += 1
            had_discontinuity = True
        elif tag == '#EXT-X-ENDLIST':
            if separator or duration is not None or byte_range is not None:
                raise HLSPlanError('hls_incomplete_segment')
            ended = True
        elif tag == '#EXT-X-VERSION':
            if not 1 <= _integer(value) <= 7:
                raise HLSPlanError('hls_version_pending')
        elif tag == '#EXT-X-PLAYLIST-TYPE':
            if value not in ('VOD','EVENT'):
                raise HLSPlanError('hls_invalid_playlist_type')
        elif tag == '#EXT-X-ALLOW-CACHE':
            # Legacy playback cache hint, removed from HLS version 7. Archival
            # output is not a playback cache; do not alter HTTP cache/retry policy.
            if value not in ('YES','NO'):raise HLSPlanError('hls_invalid_cache_hint')
        elif tag == '#EXT-X-PROGRAM-DATE-TIME':
            # Wall-clock annotation, not a duration or an instruction to insert
            # silence. The saved movie follows packet spans/playlist order.
            if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
                                r'(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})?',value):
                raise HLSPlanError('hls_invalid_program_date_time')
            if re.search(r'[+-][0-9]{2}:[0-9]{2}$',value) and (int(value[-5:-3])>23 or int(value[-2:])>59):
                raise HLSPlanError('hls_invalid_program_date_time')
            try:datetime.fromisoformat(value)
            except ValueError:raise HLSPlanError('hls_invalid_program_date_time') from None
        elif tag == '#EXT-X-INDEPENDENT-SEGMENTS':
            if separator: raise HLSPlanError('hls_invalid_tag')
        elif tag in ('#EXT-X-STREAM-INF','#EXT-X-MEDIA','#EXT-X-I-FRAME-STREAM-INF'):
            raise HLSPlanError('hls_master_requires_selection')
        else:
            raise HLSPlanError('hls_tag_pending')
    if not ended:
        raise HLSPlanError('hls_live_pending')
    if target is None or not segments:
        raise HLSPlanError('hls_empty_or_missing_target')
    if any(s.duration.to_integral_value(rounding=ROUND_HALF_UP) > target for s in segments):
        raise HLSPlanError('hls_duration_exceeds_target')
    return HLSPlan(target, tuple(segments))


def fetch_media_playlist(url, *, transport=None):
    """Fetch bounded metadata through the pinned client, then plan final URL.

    Injected transports belong only to explicit test fixtures. Redirected bases
    come from the transport, not the originally requested manifest URL.
    """
    from .media_transport import MediaMetadataTransport
    client = transport if transport is not None else MediaMetadataTransport(
        max_requests=1, max_body=MAX_PLAYLIST_BYTES, max_total=MAX_PLAYLIST_BYTES)
    response = client.open(url)
    if response.status != 200:
        raise HLSPlanError('hls_manifest_http_status')
    return parse_media_playlist(response.body, response.url)


def load_hls_plan(url, *, timeout=30, cancel_event=None, interpreter=None):
    """Production manifest path with a killable whole-request deadline."""
    import base64
    import binascii
    import json
    from pathlib import Path
    import sys
    from .media_process import run_worker

    try:
        url = validate_url(url)
    except HTTPPolicyError:
        raise HLSPlanError('hls_invalid_url') from None
    if getattr(sys, 'frozen', False):
        if interpreter is not None:
            raise HLSPlanError('hls_frozen_worker_unavailable')
        argv = [str(Path(sys.executable).absolute()), '--media-manifest-worker']
    else:
        argv = [str(Path(interpreter or sys.executable).absolute()), '-I',
                str(Path(__file__).with_name('media_manifest_worker.py').resolve())]
    raw = run_worker(argv, json.dumps({'schema_version':1,'url':url}).encode(),
                     timeout=timeout, cancel_event=cancel_event, max_output=3*1024*1024, pace_http=True)
    try:
        response = json.loads(raw)
        if not isinstance(response, dict):
            raise ValueError()
        if (set(response) == {'ok','code','retry_after'} and response['ok'] is False
                and response['code'] in ('hls_manifest_retry','hls_manifest_reference_refused')):
            error = HLSReferenceExpired if response['code']=='hls_manifest_reference_refused' else HLSRetryError
            raise error(response['retry_after'])
        if set(response) == {'ok','code'} and response['ok'] is False:
            code = response['code']
            if not isinstance(code, str) or code not in {
                    'hls_manifest_http_status','media_network_policy_rejected','hls_manifest_fetch_failed','hls_manifest_retry'}:
                raise ValueError()
            raise HLSPlanError(code)
        if set(response) != {'ok','url','body'} or response['ok'] is not True:
            raise ValueError()
        if not isinstance(response['body'], str) or len(response['body']) > 4*((MAX_PLAYLIST_BYTES+2)//3):
            raise ValueError()
        body = base64.b64decode(response['body'], validate=True)
    except HLSPlanError:
        raise
    except (ValueError, TypeError, RecursionError, binascii.Error):
        raise HLSPlanError('hls_worker_response_invalid') from None
    return parse_media_playlist(body, response['url'])
