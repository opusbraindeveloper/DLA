"""Pure parser for one bounded ISO BMFF Segment Index (sidx) box."""

from dataclasses import dataclass
import struct


MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_REFERENCES = 10_000
MAX_INTEGER = (1 << 63) - 1


class SIDXError(ValueError):
    """Sanitized parse failure; input bytes are never included."""


@dataclass(frozen=True)
class SIDXReference:
    offset: int
    length: int
    sample_time: int
    duration: int
    starts_with_sap: bool
    sap_type: int
    sap_delta_time: int


@dataclass(frozen=True)
class SIDXIndex:
    reference_id: int
    timescale: int
    earliest_presentation_time: int
    references: tuple[SIDXReference, ...]


def _invalid(code: str = "sidx_invalid"):
    raise SIDXError(code)


def parse_sidx(body: bytes, *, offset: int = 0) -> SIDXIndex:
    """Parse a complete single sidx box; offset is its absolute file position."""
    if (type(body) is not bytes or not body or len(body) > MAX_BODY_BYTES or
            type(offset) is not int or not 0 <= offset <= MAX_INTEGER):
        _invalid("sidx_input")
    if len(body) < 8 or body[4:8] != b"sidx":
        _invalid("sidx_box")

    size32 = struct.unpack_from(">I", body, 0)[0]
    if size32 == 0:
        _invalid("sidx_size")
    header_size = 8
    if size32 == 1:
        if len(body) < 16:
            _invalid("sidx_truncated")
        box_size = struct.unpack_from(">Q", body, 8)[0]
        header_size = 16
    else:
        box_size = size32
    if box_size != len(body) or box_size > MAX_BODY_BYTES:
        _invalid("sidx_size")

    # FullBox fields and fixed fields through reserved/reference_count.
    fixed_size = header_size + 4 + 4 + 4
    if len(body) < fixed_size:
        _invalid("sidx_truncated")
    version = body[header_size]
    flags = int.from_bytes(body[header_size + 1:header_size + 4], "big")
    if version not in (0, 1) or flags:
        _invalid("sidx_version_or_flags")
    cursor = header_size + 4
    reference_id, timescale = struct.unpack_from(">II", body, cursor)
    cursor += 8
    field_width = 4 if version == 0 else 8
    fields_size = field_width * 2 + 4
    if len(body) < cursor + fields_size:
        _invalid("sidx_truncated")
    if version == 0:
        earliest, first_offset = struct.unpack_from(">II", body, cursor)
    else:
        earliest, first_offset = struct.unpack_from(">QQ", body, cursor)
    cursor += field_width * 2
    reserved, count = struct.unpack_from(">HH", body, cursor)
    cursor += 4
    if reserved or count > MAX_REFERENCES:
        _invalid("sidx_reserved_or_count")
    expected_size = cursor + count * 12
    if expected_size != len(body):
        _invalid("sidx_reference_size")
    if timescale == 0 or earliest > MAX_INTEGER:
        _invalid("sidx_timing")

    box_end = offset + box_size
    if box_end > MAX_INTEGER or first_offset > MAX_INTEGER - box_end:
        _invalid("sidx_offset_overflow")
    reference_offset = box_end + first_offset
    sample_time = earliest
    references = []
    for _ in range(count):
        first, duration, sap = struct.unpack_from(">III", body, cursor)
        cursor += 12
        reference_type = first >> 31
        length = first & 0x7FFFFFFF
        starts_with_sap = bool(sap >> 31)
        sap_type = (sap >> 28) & 0x7
        sap_delta_time = sap & 0x0FFFFFFF
        if reference_type:
            _invalid("sidx_hierarchical_pending")
        if length == 0 or duration == 0:
            _invalid("sidx_reference_value")
        if (reference_offset > MAX_INTEGER - length or
                sample_time > MAX_INTEGER - duration):
            _invalid("sidx_reference_overflow")
        references.append(SIDXReference(reference_offset, length, sample_time,
                                        duration, starts_with_sap, sap_type,
                                        sap_delta_time))
        reference_offset += length
        sample_time += duration

    return SIDXIndex(reference_id, timescale, earliest, tuple(references))
