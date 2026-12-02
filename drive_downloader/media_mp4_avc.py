"""Bounded AVC configuration framing, not H.264 bitstream certification.

Parameter sets remain opaque after NAL header validation. A decoder must still
validate their syntax, identifiers, dependencies and agreement with media samples.
"""
from dataclasses import dataclass
import hashlib
import struct

from .media_merge import MediaMergeError
from .media_mp4_tables import MAX_BYTES


def fail():
    raise MediaMergeError('media_mp4_avc_config_invalid')


@dataclass(frozen=True)
class AVCConfiguration:
    profile: int
    compatibility: int
    level: int
    nal_length_bytes: int
    sequence_parameters: tuple[tuple[int, int], ...]
    picture_parameters: tuple[tuple[int, int], ...]
    sequence_extensions: tuple[tuple[int, int], ...]
    chroma_format: int | None
    luma_depth: int | None
    chroma_depth: int | None
    sha256: str


def inspect_avc_configuration(payload):
    """Return immutable NAL spans relative to an avcC payload.

    Supports one-, two- and four-byte sample NAL lengths. Empty parameter-set
    arrays are retained: in-band configuration may be legal, but this result does
    not approve it for a particular sample-entry type. Trailing bytes cannot be
    silently discarded. Counts and 16-bit lengths bound work to <8 MiB.
    """
    if type(payload) is not bytes or not 7 <= len(payload) <= MAX_BYTES:
        fail()
    if payload[0] != 1 or payload[4] & 0xfc != 0xfc or payload[5] & 0xe0 != 0xe0:
        fail()
    length = (payload[4] & 3) + 1
    if length == 3:
        fail()
    position = 6

    def units(count, kind, minimum):
        nonlocal position
        spans = []
        for _ in range(count):
            if position + 2 > len(payload):
                fail()
            size = struct.unpack_from('>H', payload, position)[0]
            position += 2
            end = position + size
            if size < minimum or end > len(payload):
                fail()
            header = payload[position]
            if header & 0x80 or not header & 0x60 or header & 0x1f != kind:
                fail()
            spans.append((position, end))
            position = end
        return tuple(spans)

    sps = units(payload[5] & 31, 7, 4)
    if position >= len(payload):
        fail()
    count = payload[position]
    position += 1
    pps = units(count, 8, 2)
    extensions = ()
    chroma = luma_depth = chroma_depth = None
    if position < len(payload):
        # Baseline/Main/Extended do not carry the high-profile extension record.
        # Other profiles are framed here, not semantically approved.
        if payload[1] in (66, 77, 88) or len(payload) - position < 4:
            fail()
        chroma_byte, luma_byte, depth_byte, count = payload[position:position + 4]
        if (chroma_byte & 0xfc != 0xfc or luma_byte & 0xf8 != 0xf8 or
                depth_byte & 0xf8 != 0xf8):
            fail()
        chroma = chroma_byte & 3
        luma_depth = 8 + (luma_byte & 7)
        chroma_depth = 8 + (depth_byte & 7)
        position += 4
        extensions = units(count, 13, 2)
    if position != len(payload):
        fail()
    return AVCConfiguration(payload[1], payload[2], payload[3], length, sps, pps,
                            extensions, chroma, luma_depth, chroma_depth,
                            hashlib.sha256(payload).hexdigest())
