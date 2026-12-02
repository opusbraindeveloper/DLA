"""Independent packet-ledger oracle for bounded local AAC QA fixtures.

This preparatory oracle does not prove audible semantics.  It treats timestamps,
durations and Skip Samples side data as separate observations and never derives
a duration from ``skip_samples`` or from an AAC frame size.
"""
from dataclasses import dataclass, replace
from fractions import Fraction
import json
import re


class AACOracleError(ValueError):
    pass


class AACOracleInsufficientMetadata(AACOracleError):
    pass


@dataclass(frozen=True)
class AACPacket:
    payload_sha256: str
    pts: int
    dts: int
    duration: int
    side_data: tuple[tuple[str, int | None, int | None], ...]


@dataclass(frozen=True)
class AACPeriod:
    time_base: Fraction
    presentation_offset: int
    presentation_duration: int
    packets: tuple[AACPacket, ...]


@dataclass(frozen=True)
class AACPresentationExpectation:
    time_base: Fraction
    presentation_start: int
    presentation_end: int
    period_boundaries: tuple[int, ...]
    packets: tuple[AACPacket, ...]


def _integer(value, *, positive=False, nonnegative=False):
    if type(value) is not int:
        raise AACOracleInsufficientMetadata('aac_oracle_metadata_insufficient')
    if (positive and value <= 0) or (nonnegative and value < 0):
        raise AACOracleError('aac_oracle_metadata_invalid')
    return value


def _time_base(value):
    try:
        numerator, denominator = value.split('/')
        result = Fraction(int(numerator), int(denominator))
    except (AttributeError, ValueError, ZeroDivisionError, OverflowError):
        raise AACOracleError('aac_oracle_metadata_invalid') from None
    if not 0 < result <= 1:
        raise AACOracleError('aac_oracle_metadata_invalid')
    return result


def period_from_ffprobe(value, *, presentation_offset):
    """Parse one local FFprobe JSON observation without filling missing fields."""
    if isinstance(value, (bytes, str)):
        try:
            value = json.loads(value)
        except (json.JSONDecodeError, UnicodeError):
            raise AACOracleError('aac_oracle_metadata_invalid') from None
    try:
        streams, rows = value['streams'], value['packets']
        stream = streams[0]
    except (KeyError, IndexError, TypeError):
        raise AACOracleError('aac_oracle_metadata_invalid') from None
    if (not isinstance(streams, list) or len(streams) != 1 or
            stream.get('codec_type') != 'audio' or
            type(stream.get('index')) is not int or stream['index'] < 0 or
            not isinstance(rows, list) or not rows or
            type(presentation_offset) is not int):
        raise AACOracleError('aac_oracle_metadata_invalid')
    base = _time_base(stream.get('time_base'))
    presentation_duration = _integer(stream.get('duration_ts'), positive=True)
    packets = []
    previous_dts = None
    for row in rows:
        if not isinstance(row, dict) or row.get('stream_index') != stream['index']:
            raise AACOracleError('aac_oracle_packet_invalid')
        pts = _integer(row.get('pts'))
        dts = _integer(row.get('dts'))
        duration = _integer(row.get('duration'), positive=True)
        payload = row.get('data_hash')
        if (not isinstance(payload, str) or
                not re.fullmatch(r'SHA256:[0-9a-fA-F]{64}', payload) or
                (previous_dts is not None and dts < previous_dts)):
            raise AACOracleError('aac_oracle_packet_invalid')
        observed = []
        side_data = row.get('side_data_list', [])
        if not isinstance(side_data, list):
            raise AACOracleError('aac_oracle_packet_invalid')
        for item in side_data:
            if not isinstance(item, dict) or not isinstance(item.get('side_data_type'), str):
                raise AACOracleError('aac_oracle_packet_invalid')
            skip = item.get('skip_samples')
            discard = item.get('discard_padding')
            if skip is not None:
                skip = _integer(skip, nonnegative=True)
            if discard is not None:
                discard = _integer(discard, nonnegative=True)
            observed.append((item['side_data_type'], skip, discard))
        packets.append(AACPacket(payload[7:].lower(), pts, dts, duration,
                                 tuple(observed)))
        previous_dts = dts
    return AACPeriod(base, presentation_offset, presentation_duration,
                     tuple(packets))


def expected_presentation(periods):
    """Place exact packet observations using only explicit Period offsets."""
    try:
        periods = tuple(periods)
    except TypeError:
        raise AACOracleError('aac_oracle_periods_invalid') from None
    if not periods or any(not isinstance(item, AACPeriod) for item in periods):
        raise AACOracleError('aac_oracle_periods_invalid')
    base = periods[0].time_base
    if any(item.time_base != base for item in periods):
        raise AACOracleError('aac_oracle_time_base_mismatch')
    packets = []
    boundaries = []
    expected_offset = periods[0].presentation_offset
    for index, period in enumerate(periods):
        if period.presentation_offset != expected_offset:
            raise AACOracleError('aac_oracle_period_boundary_mismatch')
        packets.extend(replace(packet, pts=packet.pts+period.presentation_offset,
                               dts=packet.dts+period.presentation_offset)
                       for packet in period.packets)
        expected_offset += period.presentation_duration
        if index + 1 < len(periods):
            boundaries.append(len(packets))
    return AACPresentationExpectation(base, periods[0].presentation_offset,
                                      expected_offset, tuple(boundaries),
                                      tuple(packets))


def verify_presentation(expected, *, time_base, presentation_start,
                        presentation_end, packets):
    """Require the full ledger; equal payloads and outer span are insufficient."""
    if not isinstance(expected, AACPresentationExpectation):
        raise AACOracleError('aac_oracle_expectation_invalid')
    if (time_base != expected.time_base or
            presentation_start != expected.presentation_start or
            presentation_end != expected.presentation_end):
        raise AACOracleError('aac_oracle_presentation_mismatch')
    try:
        packets = tuple(packets)
    except TypeError:
        raise AACOracleError('aac_oracle_packet_mismatch') from None
    if packets != expected.packets:
        raise AACOracleError('aac_oracle_packet_mismatch')
    return {
        'packets': len(packets),
        'period_boundaries': expected.period_boundaries,
        'presentation_start': expected.presentation_start,
        'presentation_end': expected.presentation_end,
        'time_base': f'{expected.time_base.numerator}/{expected.time_base.denominator}',
        'audible_semantics_verified': False,
        'integrated_dash_certified': False,
    }
