"""Pure provenance-preserving comparator for AAC timing evidence.

This comparator reports contradictions.  It does not reconcile them, infer a
duration from Skip Samples, or certify real AAC presentation semantics.
"""
from dataclasses import dataclass
from fractions import Fraction
import re


class AACTimingOracleError(ValueError):
    pass


@dataclass(frozen=True)
class SourcedValue:
    provenance: str
    value: object
    time_base: Fraction | None = None


@dataclass(frozen=True)
class TimingConflict:
    kind: str
    left: SourcedValue
    right: SourcedValue
    packet_ordinal: int | None = None


@dataclass(frozen=True)
class PacketTimingEvidence:
    ordinal: int
    payload_sha256: str
    pts: int
    dts: int
    container_duration: SourcedValue
    ffprobe_duration: SourcedValue
    skip_samples: SourcedValue


@dataclass(frozen=True)
class AACTimingComparison:
    label: str
    global_mpd_duration: SourcedValue
    timeline_duration: SourcedValue
    packets: tuple[PacketTimingEvidence, ...]
    conflicts: tuple[TimingConflict, ...]
    reconciliation: None
    skip_samples_used_as_duration: bool
    real_aac_certified: bool


def _integer(value, *, positive=False, nonnegative=False):
    if type(value) is not int:
        raise AACTimingOracleError('aac_timing_evidence_invalid')
    if (positive and value <= 0) or (nonnegative and value < 0):
        raise AACTimingOracleError('aac_timing_evidence_invalid')
    return value


def _fraction(value):
    try:
        result = Fraction(value)
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        raise AACTimingOracleError('aac_timing_evidence_invalid') from None
    if result <= 0:
        raise AACTimingOracleError('aac_timing_evidence_invalid')
    return result


def _explicit_time_base(value):
    if value is None:
        raise AACTimingOracleError('aac_timing_time_base_missing')
    try:
        numerator, denominator = value.split('/')
        result = Fraction(int(numerator), int(denominator))
    except (AttributeError, ValueError, ZeroDivisionError, OverflowError):
        raise AACTimingOracleError('aac_timing_time_base_invalid') from None
    if not 0 < result <= 1:
        raise AACTimingOracleError('aac_timing_time_base_invalid')
    return result


def compare_timing_sources(receipt):
    """Compare declarations without collapsing their provenance or values."""
    try:
        fixture = receipt['fixture']
        observed = receipt['observed']
        mpd = observed['mpd']
        rows = observed['packets']
    except (KeyError, TypeError):
        raise AACTimingOracleError('aac_timing_evidence_invalid') from None
    label = receipt.get('oracle_fixture_label')
    if not isinstance(label, str) or not label:
        raise AACTimingOracleError('aac_timing_evidence_invalid')
    try:
        mdhd_timescale = observed['init']['mdhd'].get('timescale')
        stream_time_base = observed['stream'].get('time_base')
    except (KeyError, TypeError, AttributeError):
        raise AACTimingOracleError('aac_timing_time_base_missing') from None
    if mdhd_timescale is None:
        raise AACTimingOracleError('aac_timing_time_base_missing')
    container_base = Fraction(1, _integer(mdhd_timescale, positive=True))
    ffprobe_base = _explicit_time_base(stream_time_base)
    timescale = _integer(fixture.get('mpd_timescale'), positive=True)
    ticks = mpd.get('segment_timeline_ticks')
    if (not isinstance(ticks, list) or not ticks or
            any(type(item) is not int or item <= 0 for item in ticks)):
        raise AACTimingOracleError('aac_timing_evidence_invalid')
    timeline_ticks = sum(ticks)
    if mpd.get('segment_timeline_sum_ticks') != timeline_ticks:
        raise AACTimingOracleError('aac_timing_evidence_invalid')
    global_duration = SourcedValue(
        'mpd.mediaPresentationDuration', _fraction(mpd.get('media_presentation_duration')))
    timeline_duration = SourcedValue(
        'mpd.SegmentTimeline.sum', Fraction(timeline_ticks, timescale))
    conflicts = []
    if global_duration.value != timeline_duration.value:
        conflicts.append(TimingConflict('mpd_global_vs_timeline',
                                        global_duration, timeline_duration))
    if container_base != ffprobe_base:
        conflicts.append(TimingConflict('container_vs_ffprobe_time_base',
            SourcedValue('ffprobe.stream.time_base', ffprobe_base),
            SourcedValue('container.mdhd.timescale_inverse', container_base)))
    if not isinstance(rows, list) or not rows:
        raise AACTimingOracleError('aac_timing_evidence_invalid')
    packets = []
    for ordinal, row in enumerate(rows):
        if not isinstance(row, dict) or row.get('ordinal') != ordinal:
            raise AACTimingOracleError('aac_timing_evidence_invalid')
        payload = row.get('payload_sha256')
        if not isinstance(payload, str) or not re.fullmatch(r'[0-9a-f]{64}', payload):
            raise AACTimingOracleError('aac_timing_evidence_invalid')
        pts = _integer(row.get('pts'))
        dts = _integer(row.get('dts'))
        container = _integer(row.get('container_duration'), positive=True)
        source = row.get('container_duration_source')
        if not isinstance(source, str) or not source:
            raise AACTimingOracleError('aac_timing_provenance_missing')
        ffprobe = row.get('ffprobe_duration')
        if ffprobe is not None:
            ffprobe = _integer(ffprobe, positive=True)
        skip = row.get('skip_samples')
        if skip is not None:
            skip = _integer(skip, nonnegative=True)
        container_value = SourcedValue(f'container.{source}', container, container_base)
        ffprobe_value = SourcedValue('ffprobe.packet.duration', ffprobe, ffprobe_base)
        skip_value = SourcedValue('ffprobe.packet.side_data.skip_samples', skip)
        packets.append(PacketTimingEvidence(ordinal, payload, pts, dts,
                                            container_value, ffprobe_value, skip_value))
        if ffprobe is None:
            conflicts.append(TimingConflict('ffprobe_duration_missing',
                ffprobe_value, container_value, ordinal))
        elif ffprobe*ffprobe_base != container*container_base:
            conflicts.append(TimingConflict('ffprobe_vs_container_duration',
                ffprobe_value, container_value, ordinal))
    return AACTimingComparison(label, global_duration, timeline_duration,
        tuple(packets), tuple(conflicts), None, False, False)
