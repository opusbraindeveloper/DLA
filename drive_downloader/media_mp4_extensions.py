"""Strict extension allowlist for the supported MP4 metadata preparer."""
from dataclasses import dataclass
import hashlib
import math
import struct
import time

from .media_merge import MediaMergeError
from .media_mp4_descriptions import LocalDescriptions
from .media_process import WorkerError


def fail(code='extension_unsupported'):
    raise MediaMergeError('media_mp4_'+code)


@dataclass(frozen=True)
class SupportedDescription:
    format: bytes
    extensions: tuple[bytes, ...]


@dataclass(frozen=True)
class SupportedExtensions:
    descriptions: tuple[SupportedDescription, ...]
    stsd_sha256: str


def inspect_supported_extensions(stsd, descriptions, handler, *, timeout=30,
                                 cancel_event=None):
    """Approve only leaves whose complete local policy is implemented."""
    try:
        valid_time = type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0
    except OverflowError:
        valid_time = False
    if (type(stsd) is not bytes or type(descriptions) is not LocalDescriptions or
            handler not in (b'vide', b'soun') or not valid_time or
            (cancel_event is not None and not callable(getattr(cancel_event, 'is_set', None)))):
        fail('extension_argument_invalid')
    if hashlib.sha256(stsd).hexdigest() != descriptions.stsd_sha256:
        fail('extension_source_mismatch')
    deadline = time.monotonic()+timeout

    def check():
        if cancel_event is not None and cancel_event.is_set():
            raise WorkerError('cancelled')
        if time.monotonic() >= deadline:
            raise WorkerError('timeout')

    result = []
    for description in descriptions.entries:
        check(); kind = description.entry.kind
        required = b'avcC' if handler == b'vide' else b'esds'
        if kind != (b'avc1' if handler == b'vide' else b'mp4a'):
            fail('sample_entry_unsupported')
        allowed = {required, b'btrt'} | ({b'pasp', b'colr'} if handler == b'vide' else set())
        counts = {}
        for child in description.extensions:
            check(); counts[child.kind] = counts.get(child.kind, 0)+1
            if child.kind not in allowed or counts[child.kind] > 1:
                fail()
            size = child.end-child.payload
            if child.kind == b'pasp':
                if size != 8 or 0 in struct.unpack_from('>II', stsd, child.payload):
                    fail('extension_invalid')
            elif child.kind == b'colr':
                # ISO BMFF nclx carries three 16-bit values and one range bit.
                if size != 11 or stsd[child.payload:child.payload + 4] != b'nclx':
                    fail()
                if stsd[child.end - 1] & 0x7f:
                    fail('extension_invalid')
            elif child.kind == b'btrt' and size != 12:
                fail('extension_invalid')
            elif child.kind == required and not size:
                fail('extension_invalid')
        if counts.get(required) != 1:
            fail('codec_configuration_missing')
        result.append(SupportedDescription(kind,
            tuple(child.kind for child in description.extensions)))
    check()
    return SupportedExtensions(tuple(result), descriptions.stsd_sha256)
