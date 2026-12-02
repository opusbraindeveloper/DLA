"""Bounded local MPEG-4 ES descriptor envelopes; decoder payloads stay opaque."""
from dataclasses import dataclass
import hashlib
import struct

from .media_merge import MediaMergeError
from .media_mp4_tables import MAX_BYTES


def fail(code='esds_invalid'):
    raise MediaMergeError('media_mp4_'+code)


@dataclass(frozen=True)
class ESConfiguration:
    es_id: int
    priority: int
    depends_on_es_id: int | None
    ocr_es_id: int | None
    object_type: int
    stream_type: int
    upstream: bool
    buffer_bytes: int
    max_bitrate: int
    average_bitrate: int
    decoder_specific: tuple[int, int] | None
    sl_configuration: tuple[int, int]
    sha256: str


def inspect_es_configuration(payload):
    """Frame ES/DecoderConfig/DecoderSpecific/SL descriptors inside esds.

    Spans reference immutable input. URL indirection is rejected without reading
    or exposing it. Dependencies are reported, not approved. Unknown descriptor
    tags reject explicitly: extending the supported grammar requires validation.
    DecoderSpecificInfo and SLConfig bodies are NOT semantically validated.
    """
    if type(payload) is not bytes or not 4 <= len(payload) <= MAX_BYTES:
        fail()
    if payload[:4] != b'\0'*4:
        fail()

    def descriptor(position, end):
        if position >= end:
            fail()
        tag = payload[position]
        position += 1
        size = 0
        for _ in range(4):
            if position >= end:
                fail()
            value = payload[position]
            position += 1
            size = (size << 7) | (value & 127)
            if not value & 128:
                break
        else:
            fail()
        if size > end-position:
            fail()
        return tag, position, position+size

    tag, start, end = descriptor(4, len(payload))
    if tag != 3 or end != len(payload) or end-start < 3:
        fail()
    es_id, flags = struct.unpack_from('>HB', payload, start)
    position = start+3
    dependency = ocr = None
    if flags & 128:
        if end-position < 2:
            fail()
        dependency = struct.unpack_from('>H', payload, position)[0]
        position += 2
    if flags & 64:
        fail('external_reference_unsupported')
    if flags & 32:
        if end-position < 2:
            fail()
        ocr = struct.unpack_from('>H', payload, position)[0]
        position += 2
    tag, decoder_start, decoder_end = descriptor(position, end)
    if tag != 4 or decoder_end-decoder_start < 13:
        fail()
    object_type, stream_flags = payload[decoder_start:decoder_start+2]
    if not stream_flags & 1:
        fail()
    buffer_bytes = int.from_bytes(payload[decoder_start+2:decoder_start+5], 'big')
    maximum, average = struct.unpack_from('>II', payload, decoder_start+5)
    position = decoder_start+13
    specific = None
    if position < decoder_end:
        tag, specific_start, specific_end = descriptor(position, decoder_end)
        if tag != 5:
            fail('descriptor_unsupported')
        if specific_start == specific_end or specific_end != decoder_end:
            fail()
        specific = (specific_start, specific_end)
    tag, sl_start, sl_end = descriptor(decoder_end, end)
    if tag != 6:
        fail('descriptor_unsupported')
    if sl_start == sl_end or sl_end != end:
        fail()
    return ESConfiguration(es_id, flags & 31, dependency, ocr, object_type,
        stream_flags >> 2, bool(stream_flags & 2), buffer_bytes, maximum, average,
        specific, (sl_start, sl_end), hashlib.sha256(payload).hexdigest())
