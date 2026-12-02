"""Pure rational oracle for a deliberately small MPD/edit-list mapping subset.

Inputs are already parsed declarations with explicit provenance.  Byte parsing
and product binding are deliberately out of scope.
"""
from dataclasses import dataclass
from fractions import Fraction


class RationalMappingRejected(ValueError):
    def __init__(self, code, *, missing=()):
        self.code = code
        self.missing = tuple(missing)
        detail = f':{",".join(self.missing)}' if self.missing else ''
        super().__init__(code+detail)


@dataclass(frozen=True)
class MappingEvidence:
    provenance: str
    domain: str
    unit: str
    value: object


@dataclass(frozen=True)
class RationalSegmentMapping:
    ordinal: int
    global_start: Fraction
    global_end: Fraction
    media_start: Fraction
    media_end: Fraction


@dataclass(frozen=True)
class RationalMappingResult:
    label: str
    status: str
    evidence: tuple[MappingEvidence, ...]
    segments: tuple[RationalSegmentMapping, ...]
    conflicts: tuple[str, ...]
    missing: tuple[str, ...]
    guarantees: tuple[tuple[str, bool], ...]


STRONG_FALSE = (
    ('audible_semantics_verified', False),
    ('priming_verified', False),
    ('padding_verified', False),
    ('sample_binding_verified', False),
    ('real_media_verified', False),
    ('product_accepted', False),
)


def _fraction(value, code='mapping_value_invalid'):
    try:
        result = Fraction(value)
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        raise RationalMappingRejected(code) from None
    return result


def _positive_integer(value):
    if type(value) is not int or value <= 0:
        raise RationalMappingRejected('mapping_units_invalid')
    return value


def _integer(value):
    if type(value) is not int:
        raise RationalMappingRejected('mapping_value_invalid')
    return value


def _provenance(value, path):
    provenance = value.get('provenance') if isinstance(value, dict) else None
    if not isinstance(provenance, str) or not provenance:
        raise RationalMappingRejected('mapping_provenance_missing', missing=(path,))
    return provenance


def _required(root, path):
    value = root
    for part in path.split('.'):
        if not isinstance(value, dict) or part not in value:
            raise RationalMappingRejected('mapping_evidence_missing', missing=(path,))
        value = value[part]
    return value


def map_supported_subset(contract):
    """Map one finite Period without clipping, guesses or implicit units."""
    label = _required(contract, 'label')
    if not isinstance(label, str) or not label:
        raise RationalMappingRejected('mapping_value_invalid')
    mpd = _required(contract, 'mpd')
    period = _required(contract, 'period')
    timeline = _required(contract, 'timeline')
    media = _required(contract, 'media')
    edit = _required(contract, 'edit_list')
    global_duration = _fraction(_required(mpd, 'global_duration'))
    period_start = _fraction(_required(period, 'start'))
    period_duration = _fraction(_required(period, 'duration'))
    if global_duration <= 0 or period_start < 0 or period_duration <= 0:
        raise RationalMappingRejected('mapping_value_invalid')
    period_end = period_start+period_duration
    evidence = [
        MappingEvidence(_provenance(mpd, 'mpd.provenance'), 'MPD-global',
                        'seconds-rational', global_duration),
        MappingEvidence(_provenance(period, 'period.provenance'), 'Period-global',
                        'seconds-rational', (period_start, period_end)),
    ]
    if global_duration != period_end:
        raise RationalMappingRejected('global_period_duration_conflict')

    timeline_scale = _positive_integer(_required(timeline, 'timescale'))
    pto = _integer(_required(timeline, 'presentation_time_offset'))
    rows = _required(timeline, 'segments')
    timeline_provenance = _provenance(timeline, 'timeline.provenance')
    if not isinstance(rows, list) or not rows or len(rows) > 128:
        raise RationalMappingRejected('timeline_segments_invalid')
    intervals = []
    raw_intervals = []
    previous_end = None
    for row in rows:
        if not isinstance(row, dict):
            raise RationalMappingRejected('timeline_segments_invalid')
        start = _integer(row.get('start'))
        duration = _positive_integer(row.get('duration'))
        if previous_end is not None and start != previous_end:
            raise RationalMappingRejected('timeline_continuity_invalid')
        global_start = period_start+Fraction(start-pto, timeline_scale)
        global_end = global_start+Fraction(duration, timeline_scale)
        intervals.append((global_start, global_end))
        raw_intervals.append((start, start+duration))
        previous_end = start+duration
    if intervals[0][0] < period_start:
        raise RationalMappingRejected('timeline_period_clipping_unsupported')
    if intervals[0][0] > period_start:
        raise RationalMappingRejected('timeline_origin_mismatch')
    if intervals[-1][1] > period_end:
        raise RationalMappingRejected('timeline_period_clipping_unsupported')
    if intervals[-1][1] < period_end:
        raise RationalMappingRejected('timeline_period_coverage_mismatch')
    evidence.extend((
        MappingEvidence(timeline_provenance, 'SegmentTimeline-source-intervals',
                        'timeline-ticks', tuple(raw_intervals)),
        MappingEvidence(timeline_provenance, 'SegmentTimeline-timescale',
                        'timeline-ticks-per-second', timeline_scale),
        MappingEvidence(timeline_provenance, 'SegmentTimeline-global-intervals',
                        'seconds-rational', tuple(intervals)),
    ))

    media_scale = _positive_integer(_required(media, 'timescale'))
    decode_start = _integer(_required(media, 'decode_start'))
    decode_end = _integer(_required(media, 'decode_end'))
    if decode_start < 0 or decode_end <= decode_start:
        raise RationalMappingRejected('media_interval_invalid')
    media_provenance = _provenance(media, 'media.provenance')
    entries = _required(edit, 'entries')
    movie_scale = _positive_integer(_required(edit, 'movie_timescale'))
    edit_provenance = _provenance(edit, 'edit_list.provenance')
    if not isinstance(entries, list) or len(entries) != 1:
        raise RationalMappingRejected('edit_list_ambiguous')
    entry = entries[0]
    if not isinstance(entry, dict) or entry.get('rate') != '1/1':
        raise RationalMappingRejected('edit_list_unsupported')
    edit_duration_ticks = _positive_integer(entry.get('segment_duration'))
    media_time = _integer(entry.get('media_time'))
    if media_time < 0:
        raise RationalMappingRejected('edit_list_unsupported')
    edit_duration = Fraction(edit_duration_ticks, movie_scale)
    if edit_duration != period_duration:
        raise RationalMappingRejected('edit_period_duration_mismatch')
    edit_media_end = Fraction(media_time)+edit_duration*media_scale
    if edit_media_end.denominator != 1:
        raise RationalMappingRejected('edit_media_units_inexact')
    if Fraction(decode_start) != media_time or Fraction(decode_end) != edit_media_end:
        raise RationalMappingRejected('edit_media_clipping_unsupported')
    evidence.extend((
        MappingEvidence(edit_provenance, 'edit-list-segment-duration',
                        'movie-ticks', edit_duration_ticks),
        MappingEvidence(edit_provenance, 'edit-list-movie-timescale',
                        'movie-ticks-per-second', movie_scale),
        MappingEvidence(edit_provenance, 'edit-list-media-time',
                        'media-ticks', media_time),
        MappingEvidence(edit_provenance, 'edit-list-rate',
                        'dimensionless-rational', Fraction(1)),
        MappingEvidence(media_provenance, 'media-timescale',
                        'media-ticks-per-second', media_scale),
        MappingEvidence(media_provenance, 'media-decode-interval',
                        'media-ticks', (decode_start, decode_end)),
    ))
    mappings = []
    for ordinal, (global_start, global_end) in enumerate(intervals):
        media_start = Fraction(media_time)+(global_start-period_start)*media_scale
        media_end = Fraction(media_time)+(global_end-period_start)*media_scale
        if media_start.denominator != 1 or media_end.denominator != 1:
            raise RationalMappingRejected('segment_media_units_inexact')
        mappings.append(RationalSegmentMapping(ordinal, global_start, global_end,
                                               media_start, media_end))
    return RationalMappingResult(label, 'partial_structural_mapping', tuple(evidence),
                                 tuple(mappings), (), (), STRONG_FALSE)


def assess_frozen_declarations(receipt, *, label, result_sha256):
    """Fail closed on the real research receipt before any mapping is attempted."""
    try:
        fixture = receipt['fixture']
        mpd = receipt['observed']['mpd']
    except (KeyError, TypeError):
        raise RationalMappingRejected('mapping_evidence_missing',
                                      missing=('fixture/observed.mpd',)) from None
    scale = _positive_integer(fixture.get('mpd_timescale'))
    global_duration = _fraction(mpd.get('media_presentation_duration'))
    ticks = mpd.get('segment_timeline_ticks')
    if not isinstance(ticks, list) or not ticks or any(type(x) is not int or x <= 0 for x in ticks):
        raise RationalMappingRejected('timeline_segments_invalid')
    timeline_duration = Fraction(sum(ticks), scale)
    evidence = (
        MappingEvidence(f'{result_sha256}:observed.mpd.media_presentation_duration',
                        'MPD-global', 'seconds-rational', global_duration),
        MappingEvidence(f'{result_sha256}:observed.mpd.segment_timeline_ticks',
                        'SegmentTimeline-source-durations', 'timeline-ticks', tuple(ticks)),
        MappingEvidence(f'{result_sha256}:fixture.mpd_timescale',
                        'SegmentTimeline-timescale', 'timeline-ticks-per-second', scale),
        MappingEvidence(f'{result_sha256}:observed.mpd.segment_timeline_ticks',
                        'SegmentTimeline-global-duration', 'seconds-rational', timeline_duration),
    )
    conflicts = () if global_duration == timeline_duration else ('mpd_global_vs_timeline',)
    missing = ('Period.start', 'Period.duration', 'unambiguous edit-list/media mapping')
    return RationalMappingResult(label, 'rejected_conflict' if conflicts else 'rejected_missing',
                                 evidence, (), conflicts, missing, STRONG_FALSE)
