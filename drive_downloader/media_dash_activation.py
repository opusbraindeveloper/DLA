"""J5.1 gate for reviewed local two-Period H264 evidence.

Trusted records are produced by a separate validated harness.  Their expected
values are local configuration, not signatures and not client authority.
"""
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass, field
from fractions import Fraction
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time

from .errors import AppError
from .media_catalog import MediaItem, MediaSelection
from .media_dash import DASHPlanError, parse_mpd, plan_representation
from .media_dash_fetch import DASHLoadedPlans
from .media_dash_final import (prove_dash_continuous_inputs, _packet_receipt,
                               _scan_proof, validate_dash_continuous_schedule)
from .media_dash_periods import DASHPresentationSelection, resolve_dash_overlaps
from .media_dash_store import layout, MAX_DASH_REMOTE_TRANSFER_BYTES
from .media_discovery import MediaDiscoveryError, resolve_dash
from .media_merge import MergeBackend
from .media_process import WorkerError
from . import v1_video_candidate as v1


PROFILE = 'dash-video-only-h264-two-period-v1'
RUNNER_SHA256 = 'ee9ff1d246186c69256cc2d521499be87ac468744245ca9664eea2021454833a'
MAX_EVIDENCE = 32
MAX_TOKENS = 64
TOKEN_TTL = 300


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value)


@dataclass(frozen=True)
class DASHVideoExpected:
    receipt_sha256: str
    manifest_sha256: str
    manifest_tree_sha256: str
    output_sha256: str
    packet_payloads_sha256: str
    packet_timing_sha256: str
    stage_sha256: tuple[str, str]
    packets: int
    duration: str

    def __post_init__(self):
        values = (self.receipt_sha256, self.manifest_sha256,
                  self.manifest_tree_sha256, self.output_sha256,
                  self.packet_payloads_sha256, self.packet_timing_sha256,
                  *self.stage_sha256)
        if (any(not _digest(value) for value in values) or
                type(self.packets) is not int or not 1 <= self.packets <= 1_000_000 or
                not isinstance(self.duration, str) or
                not re.fullmatch(r'[1-9][0-9]*/[1-9][0-9]*', self.duration)):
            raise ValueError('Invalid trusted DASH video expectation')


@dataclass(frozen=True)
class DASHVideoEvidence:
    root: Path
    mpd_name: str
    output_name: str
    receipt_name: str
    retention_run_id: str
    extractor: str
    media_id: str
    format_id: str
    protocol: str
    candidate_id: str
    expected: DASHVideoExpected = field(repr=False)
    merge_backend: MergeBackend = field(repr=False)
    review_sha256: str = RUNNER_SHA256

    def __post_init__(self):
        root = Path(self.root)
        if (not root.is_absolute() or
                not re.fullmatch(r'[0-9a-f]{32}', self.retention_run_id) or
                self.protocol not in ('dash', 'http_dash_segments') or
                not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', self.candidate_id) or
                self.review_sha256 != RUNNER_SHA256 or
                not isinstance(self.expected, DASHVideoExpected) or
                not isinstance(self.merge_backend, MergeBackend)):
            raise ValueError('Invalid trusted DASH video evidence')
        for value in (self.mpd_name, self.output_name, self.receipt_name,
                      self.extractor, self.media_id, self.format_id):
            if not isinstance(value, str) or not value:
                raise ValueError('Invalid trusted DASH video evidence')
        for value in (self.mpd_name, self.output_name, self.receipt_name):
            v1._parts(value)
        object.__setattr__(self, 'root', root)

    @property
    def key(self):
        return self.extractor, self.media_id, self.format_id, self.protocol


@dataclass(frozen=True)
class VerifiedDASHVideo:
    capability: dict = field(repr=False)
    fingerprint: str
    output_name: str


def _check(deadline, cancel_event):
    v1._deadline_check(deadline, cancel_event)


def _runner_sha256(deadline, cancel_event):
    _check(deadline, cancel_event)
    fd = os.open(os.fspath(Path(v1.__file__)), os.O_RDONLY | os.O_CLOEXEC |
                 os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 1 <= info.st_size <= 512 * 1024:
            raise DASHPlanError('dash_video_runner_invalid')
        digest = hashlib.sha256()
        offset = 0
        while offset < info.st_size:
            _check(deadline, cancel_event)
            data = os.pread(fd, min(1024 * 1024, info.st_size - offset), offset)
            if not data:
                raise DASHPlanError('dash_video_runner_invalid')
            digest.update(data)
            offset += len(data)
        if v1._identity(os.fstat(fd)) != v1._identity(info):
            raise DASHPlanError('dash_video_runner_invalid')
        return digest.hexdigest()
    finally:
        os.close(fd)


def _scope(catalog, selection, key=None, *, require_explicit_clear=True):
    chosen = selection.resolve(catalog)
    codec = chosen[0].video_codec if len(chosen) == 1 else None
    if (len(chosen) != 1 or selection.mode != 'video' or
            (key is not None and (catalog.extractor, catalog.media_id, chosen[0].format_id,
                                  chosen[0].protocol) != key) or
            chosen[0].delivery != 'dash' or chosen[0].drm is True or
            (require_explicit_clear and chosen[0].drm is not False) or
            chosen[0].audio_codec != 'none' or not isinstance(codec, str) or
            not re.fullmatch(r'(?:h264|avc[13](?:\.[A-Za-z0-9]+)?)', codec,
                             re.IGNORECASE)):
        raise DASHPlanError('dash_video_scope_unsupported')
    return {'extractor': catalog.extractor, 'media_id': catalog.media_id,
            'format_id': chosen[0].format_id, 'protocol': chosen[0].protocol,
            'video_codec': 'h264', 'audio_codec': 'none'}


def _stage_descriptors(run_fd, retained, deadline, cancel_event):
    result = []
    try:
        for entry in retained:
            _check(deadline, cancel_event)
            fd = os.open(entry['name'], os.O_RDONLY | os.O_CLOEXEC |
                         os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=run_fd)
            result.append(fd)
            info = os.fstat(fd)
            access = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE
            if (not v1._private(info, stat.S_ISREG, 0o600) or info.st_nlink != 1
                    or access != os.O_RDONLY or info.st_size != entry['bytes']
                    or v1._hash_retained(fd, info, deadline, cancel_event) != entry['sha256']
                    or v1._named_regular_identity(run_fd, entry['name']) != v1._identity(info)):
                raise DASHPlanError('dash_video_stage_changed')
        return result
    except BaseException:
        v1._close_stages(result)
        raise


def _verify_output(proof, backend, output_fd, expected, deadline, cancel_event):
    def remaining(cap=None):
        _check(deadline, cancel_event)
        value = deadline - time.monotonic()
        if value <= 0:
            raise WorkerError('timeout')
        return min(value, cap) if cap is not None else value

    receipts, _, input_payloads, input_timing = _scan_proof(
        proof, backend, remaining, cancel_event)
    output_payloads = hashlib.sha256()
    output_timing = hashlib.sha256()
    output = _packet_receipt(
        backend, output_fd, remaining(30), cancel_event,
        output_payloads, output_timing, Fraction(0),
        proof.selection.schedule.presentation_duration)
    packets = sum(item.packets for item in receipts)
    duration = f'{output.end.numerator}/{output.end.denominator}'
    if (output.packets != packets or
            output_payloads.digest() != input_payloads.digest() or
            output_timing.digest() != input_timing.digest() or
            output.packets != expected.packets or duration != expected.duration or
            output_payloads.hexdigest() != expected.packet_payloads_sha256 or
            output_timing.hexdigest() != expected.packet_timing_sha256):
        raise DASHPlanError('dash_video_output_mismatch')
    return {'packets': output.packets, 'duration': duration,
            'packet_payloads_sha256': output_payloads.hexdigest(),
            'packet_timing_sha256': output_timing.hexdigest()}


def verify_dash_video_evidence(evidence, catalog, selection, cancel_event=None,
                               timeout=60):
    with _open_verified_dash_video(evidence, catalog, selection, cancel_event, timeout) as inputs:
        return inputs.verified


@dataclass(frozen=True)
class _DASHTrackInputs:
    loaded: DASHLoadedPlans
    schedule: DASHPresentationSelection


@dataclass(frozen=True)
class _VerifiedDASHInputs:
    verified: VerifiedDASHVideo
    loaded: DASHLoadedPlans
    schedule: DASHPresentationSelection
    resources: dict = field(repr=False)
    expected: DASHVideoExpected | None
    backend: MergeBackend
    audio: _DASHTrackInputs | None = None


@contextmanager
def _open_verified_dash_video(evidence, catalog, selection, cancel_event, timeout=60):
    if (not isinstance(evidence, DASHVideoEvidence) or
            not isinstance(catalog, MediaItem) or
            not isinstance(selection, MediaSelection) or
            type(timeout) not in (int, float) or not math.isfinite(timeout) or
            not 0 < timeout <= 300):
        raise DASHPlanError('dash_video_evidence_invalid')
    deadline = time.monotonic() + timeout
    _check(deadline, cancel_event)
    if _runner_sha256(deadline, cancel_event) != evidence.review_sha256:
        raise DASHPlanError('dash_video_runner_changed')
    scope = dict(_scope(catalog, selection, evidence.key), periods=2)
    root_fd = v1._open_root(evidence.root, cancel_event)
    mpd = output = receipt = None
    resources = []
    run_fd = None
    stage_fds = []
    try:
        _check(deadline, cancel_event)
        mpd, body = v1._read_regular(
            root_fd, evidence.mpd_name, v1.MAX_MPD_BYTES, cancel_event)
        output, _ = v1._read_regular(
            root_fd, evidence.output_name, v1.MAX_TOTAL_BYTES, cancel_event)
        receipt, receipt_body = v1._read_regular(
            root_fd, evidence.receipt_name,
            v1.MAX_RETENTION_MANIFEST_BYTES, cancel_event)
        expected = evidence.expected
        if (receipt.sha256 != expected.receipt_sha256 or
                mpd.sha256 != expected.manifest_sha256 or
                output.sha256 != expected.output_sha256):
            raise DASHPlanError('dash_video_expected_mismatch')
        try:
            parsed_receipt = json.loads(receipt_body)
        except (ValueError, TypeError, UnicodeError):
            raise DASHPlanError('dash_video_receipt_invalid') from None
        if not isinstance(parsed_receipt, dict):
            raise DASHPlanError('dash_video_receipt_invalid')
        manifest = parse_mpd(
            body, f'https://{v1.LOCAL_ORIGIN}/{evidence.mpd_name}')
        if manifest.tree_sha256 != expected.manifest_tree_sha256:
            raise DASHPlanError('dash_video_expected_mismatch')
        representations = v1._profile(manifest)
        plans = tuple(plan_representation(item) for item in representations)
        selection_proof = resolve_dash_overlaps(
            plans, timeout=max(0.001, deadline - time.monotonic()),
            cancel_event=cancel_event)
        descriptors, resources, downloaded = v1._open_resources(
            plans, root_fd, cancel_event)
        run_fd, leaf = v1._open_parent(
            root_fd,
            f'{v1.RETENTION_DIRECTORY}/run-{evidence.retention_run_id}/reservation.json',
            cancel_event)
        if leaf != 'reservation.json' or not v1._private(
                os.fstat(run_fd), stat.S_ISDIR, 0o700):
            raise DASHPlanError('dash_video_retention_invalid')
        names, retained = v1._current_retained_files(
            run_fd, evidence.retention_run_id, deadline, cancel_event)
        if (names != {'reservation.json', 'period-0.mp4', 'period-1.mp4',
                      'success.json'} or
                tuple(item['sha256'] for item in retained) != expected.stage_sha256):
            raise DASHPlanError('dash_video_retention_invalid')
        success = v1._read_json_at(run_fd, 'success.json', deadline, cancel_event)
        v1._validate_terminal(
            success, evidence.retention_run_id, retained, 'success')
        stage_fds = _stage_descriptors(
            run_fd, retained, deadline, cancel_event)
        proof = prove_dash_continuous_inputs(
            plans, selection_proof, descriptors, stage_fds,
            timeout=max(0.001, deadline - time.monotonic()),
            cancel_event=cancel_event)
        if (proof.compatibility.track.handler != b'vide' or
                proof.compatibility.track.format != b'avc1' or
                len(proof.periods) != 2):
            raise DASHPlanError('dash_video_scope_unsupported')
        observed_output = _verify_output(
            proof, evidence.merge_backend, output.fd, expected,
            deadline, cancel_event)
        v1._revalidate(mpd)
        v1._revalidate(output)
        v1._revalidate(receipt)
        for item in resources:
            v1._revalidate(item)
        names_after, retained_after = v1._current_retained_files(
            run_fd, evidence.retention_run_id, deadline, cancel_event)
        if names_after != names or retained_after != retained:
            raise DASHPlanError('dash_video_evidence_changed')
        material = {'schema_version': 1, 'profile': PROFILE, 'scope': scope,
                    'candidate_id': evidence.candidate_id,
                    'review_sha256': evidence.review_sha256,
                    'receipt_sha256': receipt.sha256,
                    'manifest_sha256': mpd.sha256,
                    'manifest_tree_sha256': manifest.tree_sha256,
                    'output_sha256': output.sha256,
                    'downloaded_bytes': downloaded, 'stages': retained,
                    'output': observed_output,
                    'resource_sha256': sorted(item.sha256 for item in resources),
                    'resource_identity': sorted(item.identity for item in resources)}
        fingerprint = hashlib.sha256(json.dumps(
            material, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        capability = {'schema_version': 1, 'state': 'verified',
                      'candidate_id': evidence.candidate_id,
                      'review_sha256': evidence.review_sha256,
                      'scope': scope}
        yield _VerifiedDASHInputs(
            VerifiedDASHVideo(capability, fingerprint, evidence.output_name),
            DASHLoadedPlans(plans, (), mpd.sha256), selection_proof, descriptors,
            expected, evidence.merge_backend)
    finally:
        v1._close_stages(stage_fds)
        if run_fd is not None:
            os.close(run_fd)
        for item in resources:
            item.close()
        for item in (receipt, output, mpd):
            if item is not None:
                item.close()
        os.close(root_fd)


def _bounded_evidence(values):
    try:
        iterator = iter(values)
    except TypeError:
        raise ValueError('Invalid trusted DASH video evidence') from None
    result = []
    while True:
        try:
            item = next(iterator)
        except StopIteration:
            break
        if len(result) >= MAX_EVIDENCE or not isinstance(item, DASHVideoEvidence):
            raise ValueError('Invalid trusted DASH video evidence')
        result.append(item)
    if not result:
        raise ValueError('Invalid trusted DASH video evidence')
    return tuple(result)


class DASHVideoGate:
    def __init__(self, evidence):
        evidence = _bounded_evidence(evidence)
        self._evidence = {item.key: item for item in evidence}
        if len(self._evidence) != len(evidence):
            raise ValueError('Duplicate trusted DASH video evidence')
        self._init_tokens()

    def _init_tokens(self):
        self._tokens = {}
        self._lock = threading.Lock()

    def _match(self, catalog, selection):
        chosen = selection.resolve(catalog)
        if len(chosen) != 1:
            raise AppError('media_dash_video_unsupported')
        evidence = self._evidence.get(
            (catalog.extractor, catalog.media_id, chosen[0].format_id,
             chosen[0].protocol))
        if evidence is None:
            raise AppError('media_dash_video_unsupported')
        return evidence

    def _verify(self, catalog, selection, cancel_event, source):
        evidence = self._match(catalog, selection)
        return verify_dash_video_evidence(evidence, catalog, selection, cancel_event)

    def issue(self, draft_id, revision, catalog, selection, cancel_event=None, *, source=None):
        try:
            verified = self._verify(catalog, selection, cancel_event, source)
        except WorkerError as error:
            raise AppError('media_cancelled' if error.code == 'cancelled'
                           else 'media_timeout') from None
        except (DASHPlanError, OSError, ValueError, MediaDiscoveryError):
            if cancel_event is not None and cancel_event.is_set():
                raise AppError('media_cancelled') from None
            raise AppError('media_dash_video_unsupported') from None
        now = time.monotonic()
        with self._lock:
            self._tokens = {key: value for key, value in self._tokens.items()
                            if value[0] > now}
            if len(self._tokens) >= MAX_TOKENS:
                raise AppError('media_busy')
            token = secrets.token_urlsafe(32)
            self._tokens[token] = (
                now + TOKEN_TTL, draft_id, revision, verified.fingerprint)
        return {('dash_audio_video' if verified.capability['scope']['audio_codec'] == 'aac'
                 else 'dash_video_only'): verified.capability,
                'activation_token': token}

    def validate(self, token, draft_id, revision, catalog, selection,
                 cancel_event=None, *, source=None):
        if not isinstance(token, str) or not 32 <= len(token) <= 128:
            raise AppError('media_dash_activation_required')
        with self._lock:
            claimed = self._tokens.pop(token, None)
        if (claimed is None or claimed[0] <= time.monotonic() or
                claimed[1:3] != (draft_id, revision)):
            raise AppError('media_dash_activation_required')
        try:
            verified = self._verify(catalog, selection, cancel_event, source)
        except (DASHPlanError, OSError, ValueError, WorkerError, MediaDiscoveryError):
            if cancel_event is not None and cancel_event.is_set():
                raise AppError('media_cancelled') from None
            raise AppError('media_dash_evidence_stale') from None
        if not secrets.compare_digest(claimed[3], verified.fingerprint):
            raise AppError('media_dash_evidence_stale')
        return verified

    def close(self):
        with self._lock:
            self._tokens.clear()

    @contextmanager
    def open_for_transfer(self, catalog, selection, persisted, cancel_event):
        evidence = self._match(catalog, selection)
        with ExitStack() as stack:
            try:
                inputs = stack.enter_context(_open_verified_dash_video(
                    evidence, catalog, selection, cancel_event))
            except (DASHPlanError, OSError, ValueError):
                raise AppError('media_dash_evidence_stale') from None
            current = {'schema_version': 1, 'fingerprint': inputs.verified.fingerprint,
                       'capability': inputs.verified.capability}
            if persisted != current:
                raise AppError('media_dash_evidence_stale')
            yield inputs


class RemoteDASHVideoGate(DASHVideoGate):
    """Admit supervised DASH tracks and re-resolve them at use."""
    def __init__(self, backend, merge_backend):
        if backend is None or not isinstance(merge_backend, MergeBackend):
            raise ValueError('Remote DASH requires trusted media and merge backends')
        self.backend = backend
        self.merge_backend = merge_backend
        self._init_tokens()

    @staticmethod
    def _scope(catalog, selection):
        if selection.mode != 'combined':
            return _scope(catalog, selection, require_explicit_clear=False)
        tracks = selection.resolve(catalog)
        if len(tracks) != 2 or any(track.delivery != 'dash' for track in tracks):
            raise DASHPlanError('dash_video_scope_unsupported')
        video, audio = sorted(tracks, key=lambda track: not track.has_video)
        if not re.fullmatch(r'(?:aac|mp4a\.40\.2)', audio.audio_codec, re.IGNORECASE):
            raise DASHPlanError('dash_video_scope_unsupported')
        video_selection = MediaSelection(catalog.extractor, catalog.media_id, 'video', (video.format_id,))
        return dict(_scope(catalog, video_selection, require_explicit_clear=False),
                    audio_codec='aac', audio_format_id=audio.format_id, audio_protocol=audio.protocol)

    def _track(self, catalog_scope, selection, format_id, cancel_event, source):
        reference = resolve_dash(source, selection, format_id=format_id,
                                 backend_wheel=self.backend.wheel, interpreter=self.backend.interpreter,
                                 cancel_event=cancel_event)
        if self._scope(reference.catalog, selection) != catalog_scope:
            raise DASHPlanError('dash_video_scope_unsupported')
        # Resolving the exact static MPD rejects ContentProtection. The output
        # proof independently checks the initialization/fragment types.
        loaded = reference.load_plans(cancel_event=cancel_event, interpreter=self.backend.interpreter)
        schedule = resolve_dash_overlaps(loaded.plans, cancel_event=cancel_event)
        if len(loaded.plans) not in (1, 2) or any(index.etag is None for index in loaded.indices):
            raise DASHPlanError('dash_video_scope_unsupported')
        validate_dash_continuous_schedule(loaded.plans, schedule, allow_nominal=True)
        resources, payload, _ = layout(loaded)
        _, _, _, periods, indices = json.loads(payload)
        geometry = [(resource.offset, resource.length) for resource in resources]
        return (_DASHTrackInputs(loaded, schedule), geometry, periods,
                [(index[2], index[4]) for index in indices])

    def _resolve(self, catalog, selection, cancel_event, source):
        scope = self._scope(catalog, selection)
        video, geometry, periods, indices = self._track(
            scope, selection, scope['format_id'], cancel_event, source)
        # Signed URLs and validators can rotate. The page, track, timeline,
        # range geometry and index contents are stable across admission/retry.
        material = ['supervised-remote-video-v1', source, scope, geometry, periods, indices]
        known_bytes = sum(length or 0 for _, length in geometry)
        audio = None
        if 'audio_format_id' in scope:
            audio, audio_geometry, audio_periods, audio_indices = self._track(
                scope, selection, scope['audio_format_id'], cancel_event, source)
            video_bounds = tuple((p.visible_start, p.visible_end) for p in video.schedule.schedule.periods)
            audio_bounds = tuple((p.visible_start, p.visible_end) for p in audio.schedule.schedule.periods)
            if video_bounds != audio_bounds:
                raise DASHPlanError('dash_final_track_schedule_mismatch')
            known_bytes += sum(length or 0 for _, length in audio_geometry)
            material[0] = 'supervised-remote-audio-video-v1'
            material.extend((audio_geometry, audio_periods, audio_indices))
        scope['periods'] = len(video.loaded.plans)
        if known_bytes > MAX_DASH_REMOTE_TRANSFER_BYTES:
            raise DASHPlanError('dash_video_scope_unsupported')
        fingerprint = hashlib.sha256(json.dumps(
            material, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        capability = {'schema_version': 1, 'state': 'verified', 'scope': scope,
                      'candidate_id': material[0], 'review_sha256': fingerprint}
        return _VerifiedDASHInputs(VerifiedDASHVideo(capability, fingerprint, ''),
                                   video.loaded, video.schedule, {}, None, self.merge_backend, audio)

    def _verify(self, catalog, selection, cancel_event, source):
        return self._resolve(catalog, selection, cancel_event, source).verified

    @contextmanager
    def open_for_transfer(self, catalog, selection, persisted, cancel_event, *, source):
        inputs = self._resolve(catalog, selection, cancel_event, source)
        current = {'schema_version': 1, 'fingerprint': inputs.verified.fingerprint,
                   'capability': inputs.verified.capability}
        if persisted != current:
            raise AppError('media_dash_evidence_stale')
        yield inputs
