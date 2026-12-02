"""Bounded, exact SegmentTimeline expansion; no network or execution authority.

Sample times remain distinct from MPD presentation times. A future assembler must
honour visible bounds, gaps and overlaps rather than concatenate blindly.
Reference: https://dashif.org/Guidelines-TimingModel/ (explicit addressing).
"""

from dataclasses import dataclass
from fractions import Fraction
from typing import Sequence


MAX_INTEGER = (1 << 63) - 1
MAX_SEGMENTS = 10_000


class DASHTimelineError(ValueError):
    """Sanitized failure: never include source URLs or manifest content."""


@dataclass(frozen=True)
class TimelineEntry:
    duration: int
    start: int | None = None
    repeat: int = 0


@dataclass(frozen=True)
class TimelineSegment:
    number: int
    sample_time: int
    duration: int
    timescale: int
    presentation_start: Fraction
    presentation_end: Fraction
    visible_start: Fraction
    visible_end: Fraction

    @property
    def requires_clipping(self) -> bool:
        return (self.presentation_start != self.visible_start or
                self.presentation_end != self.visible_end)


def _integer(value: int, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= MAX_INTEGER:
        raise DASHTimelineError('dash_timeline_integer')
    return value


def _seconds(value: Fraction | int, positive: bool = False) -> Fraction:
    if type(value) not in (int, Fraction):
        raise DASHTimelineError('dash_timeline_seconds')
    result = Fraction(value)
    if (result < 0 or (positive and result == 0) or
            abs(result.numerator) > MAX_INTEGER or result.denominator > MAX_INTEGER):
        raise DASHTimelineError('dash_timeline_seconds')
    return result


def expand_timeline(entries: Sequence[TimelineEntry], *, timescale: int = 1,
                    presentation_time_offset: int = 0, start_number: int = 1,
                    period_start: Fraction | int = 0,
                    period_duration: Fraction | int,
                    include_outside: bool = False) -> tuple[TimelineSegment, ...]:
    """Expand one finite Period, retaining raw and clipped times exactly.

    Negative repetition ends at the next explicit start or the Period boundary;
    the last segment may overlap that boundary. Off-Period references still
    consume sequence numbers and the resource budget. include_outside retains
    them with empty visible intervals for exact SegmentList cardinality checks.
    Empty visible timelines, unbounded repeats and overflow fail closed.
    """
    scale = _integer(timescale, 1)
    offset = _integer(presentation_time_offset)
    number = _integer(start_number)
    origin = _seconds(period_start)
    length = _seconds(period_duration, positive=True)
    end = origin + length
    if type(include_outside) is not bool:
        raise DASHTimelineError('dash_timeline_option')
    if not entries or len(entries) > MAX_SEGMENTS:
        raise DASHTimelineError('dash_timeline_count')
    for entry in entries:
        if not isinstance(entry, TimelineEntry):
            raise DASHTimelineError('dash_timeline_entry')
        _integer(entry.duration, 1)
        _integer(entry.repeat, -1)
        if entry.start is not None:
            _integer(entry.start)

    cursor = 0
    count = 0
    result = []
    for index, entry in enumerate(entries):
        start = cursor if entry.start is None else entry.start
        if entry.repeat == -1:
            if index + 1 < len(entries):
                boundary = entries[index + 1].start
                if boundary is None:
                    raise DASHTimelineError('dash_timeline_unbounded_repeat')
                boundary = Fraction(boundary)
            else:
                boundary = offset + length * scale
            distance = boundary - start
            if distance <= 0:
                raise DASHTimelineError('dash_timeline_repeat_boundary')
            quotient = distance / entry.duration
            repeats = -(-quotient.numerator // quotient.denominator)
        else:
            repeats = entry.repeat + 1
        if count + repeats > MAX_SEGMENTS:
            raise DASHTimelineError('dash_timeline_count')
        cursor = _integer(start + repeats * entry.duration)
        _integer(number + repeats - 1)
        for occurrence in range(repeats):
            sample = start + occurrence * entry.duration
            begin = origin + Fraction(sample - offset, scale)
            finish = begin + Fraction(entry.duration, scale)
            visible_begin = min(end, max(origin, begin))
            visible_finish = min(end, max(origin, finish))
            if visible_begin < visible_finish or include_outside:
                result.append(TimelineSegment(number + occurrence, sample,
                                              entry.duration, scale, begin, finish,
                                              visible_begin, visible_finish))
        number += repeats
        count += repeats
    if not result:
        raise DASHTimelineError('dash_timeline_empty')
    return tuple(result)
