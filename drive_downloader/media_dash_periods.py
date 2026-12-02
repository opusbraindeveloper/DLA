"""Exact in-memory placement of finite DASH Period plans."""
from dataclasses import dataclass
from fractions import Fraction
import math
import time

from .media_dash import DASHPlan, DASHPlanError, MAX_INTEGER
from .media_process import WorkerError


@dataclass(frozen=True)
class DASHPeriodPlacement:
    representation_key: tuple[int, int, int]
    period_start: Fraction
    period_end: Fraction
    presentation_start: Fraction
    presentation_end: Fraction
    visible_start: Fraction
    visible_end: Fraction


@dataclass(frozen=True)
class DASHGap:
    start: Fraction
    end: Fraction


@dataclass(frozen=True)
class DASHPeriodSchedule:
    presentation_duration: Fraction
    periods: tuple[DASHPeriodPlacement, ...]
    gaps: tuple[DASHGap, ...]


@dataclass(frozen=True)
class DASHVisibleSelection:
    representation_key: tuple[int, int, int]
    segment_index: int
    source_start: Fraction
    source_end: Fraction
    visible_start: Fraction
    visible_end: Fraction

    @property
    def trim_start(self):return self.visible_start-self.source_start
    @property
    def trim_end(self):return self.source_end-self.visible_end


@dataclass(frozen=True)
class DASHPresentationSelection:
    schedule: DASHPeriodSchedule
    segments: tuple[DASHVisibleSelection, ...]


def _operation(timeout, cancel_event):
    try:
        valid_time=type(timeout) in (int,float) and math.isfinite(timeout) and timeout>0
    except OverflowError:
        valid_time=False
    if (not valid_time or (cancel_event is not None and
            not callable(getattr(cancel_event,'is_set',None)))):
        raise DASHPlanError('dash_period_placement_invalid')
    deadline=time.monotonic()+timeout
    def check():
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
        if time.monotonic()>=deadline:raise WorkerError('timeout')
    check()
    return check


def _plans(plans,check):
    check()
    try:iterator=iter(plans)
    except TypeError:raise DASHPlanError('dash_period_placement_invalid') from None
    result=[]
    for _ in range(129):
        check()
        try:plan=next(iterator)
        except StopIteration:break
        result.append(plan)
    if not result or len(result)>128:raise DASHPlanError('dash_period_placement_invalid')
    check();return tuple(result)


def _place(plans,check):
    result=[];previous_index=-1;previous_end=None;segments=0
    for plan in plans:
        check()
        if (not isinstance(plan,DASHPlan) or type(plan.period_start) is not Fraction or
                type(plan.period_duration) is not Fraction or plan.period_start<0 or
                plan.period_duration<=0 or plan.period_start+plan.period_duration>MAX_INTEGER or
                type(plan.presentation_duration) is not Fraction or
                plan.presentation_duration<plan.period_start+plan.period_duration or
                not isinstance(plan.segments,tuple) or not plan.segments or
                not isinstance(plan.representation_key,tuple) or
                len(plan.representation_key)!=3 or
                any(type(value) is not int or value<0 for value in plan.representation_key)):
            raise DASHPlanError('dash_period_placement_invalid')
        index=plan.representation_key[0]
        if index<=previous_index:
            raise DASHPlanError('dash_period_placement_invalid')
        end=plan.period_start+plan.period_duration
        if previous_end is not None and plan.period_start<previous_end:
            raise DASHPlanError('dash_period_overlap_unsupported')
        presentation_start=presentation_end=visible_start=visible_end=None
        previous_segment_start=None
        for segment in plan.segments:
            check();segments+=1
            if segments>10000:raise DASHPlanError('dash_period_placement_limit')
            try:
                timing=segment.timing
                bounds=(timing.presentation_start,timing.presentation_end,
                        timing.visible_start,timing.visible_end)
            except AttributeError:
                raise DASHPlanError('dash_period_placement_invalid') from None
            if (any(type(value) is not Fraction for value in bounds) or
                    not timing.presentation_start<=timing.visible_start<
                        timing.visible_end<=timing.presentation_end or
                    not plan.period_start<=timing.visible_start<timing.visible_end<=end or
                    (previous_segment_start is not None and
                     timing.visible_start<previous_segment_start)):
                raise DASHPlanError('dash_period_placement_invalid')
            previous_segment_start=timing.visible_start
            presentation_start=(timing.presentation_start if presentation_start is None else
                                min(presentation_start,timing.presentation_start))
            presentation_end=(timing.presentation_end if presentation_end is None else
                              max(presentation_end,timing.presentation_end))
            visible_start=(timing.visible_start if visible_start is None else
                           min(visible_start,timing.visible_start))
            visible_end=(timing.visible_end if visible_end is None else
                         max(visible_end,timing.visible_end))
        result.append(DASHPeriodPlacement(plan.representation_key,plan.period_start,end,
            presentation_start,presentation_end,visible_start,visible_end))
        previous_index=index;previous_end=end
    check();return tuple(result)


def place_dash_periods(plans, *, timeout=30, cancel_event=None):
    """Retain exact MPD and segment bounds without filling or retiming them."""
    check=_operation(timeout,cancel_event)
    return _place(_plans(plans,check),check)


def _schedule(plans,check):
    periods=_place(plans,check)
    total=plans[0].presentation_duration
    for plan in plans:
        check()
        if plan.presentation_duration!=total:
            raise DASHPlanError('dash_presentation_duration_mismatch')
    gaps=[];cursor=Fraction(0)
    for plan in plans:
        check()
        for segment in plan.segments:
            check();start,end=segment.timing.visible_start,segment.timing.visible_end
            if start<cursor:
                # Ordered overlap is valid; the covered union still advances monotonically.
                cursor=max(cursor,end)
                continue
            if start>cursor:gaps.append(DASHGap(cursor,start))
            cursor=end
    if cursor<total:gaps.append(DASHGap(cursor,total))
    check();return DASHPeriodSchedule(total,periods,tuple(gaps))


def schedule_dash_gaps(plans, *, timeout=30, cancel_event=None):
    """Represent uncovered MPD time as empty intervals, never synthetic media."""
    check=_operation(timeout,cancel_event);plans=_plans(plans,check)
    return _schedule(plans,check)


def resolve_dash_overlaps(plans, *, timeout=30, cancel_event=None):
    """Apply stable earlier-visible ownership without inventing media."""
    check=_operation(timeout,cancel_event);plans=_plans(plans,check)
    schedule=_schedule(plans,check)
    selected=[]
    for plan in plans:
        check()
        cursor=plan.period_start
        for index,segment in enumerate(plan.segments):
            check()
            timing=segment.timing
            start=max(timing.visible_start,cursor)
            if start<timing.visible_end:
                selected.append(DASHVisibleSelection(plan.representation_key,index,
                    timing.presentation_start,timing.presentation_end,start,timing.visible_end))
                cursor=timing.visible_end
    for left,right in zip(selected,selected[1:]):
        check()
        if right.visible_start<left.visible_end:
            raise DASHPlanError('dash_overlap_resolution_invalid')
    check();return DASHPresentationSelection(schedule,tuple(selected))
