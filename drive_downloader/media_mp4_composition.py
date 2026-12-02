"""Exact compressed-table composition bounds and cslg reconstruction.

The endpoint and decode-buffer shift are caller-supplied semantics. This module
checks arithmetic consistency, not codec buffer-model conformance.
"""
from dataclasses import dataclass
import math
import struct
import time

from .media_merge import MediaMergeError
from .media_mp4_boundary import _runs
from .media_mp4_tables import MAX_BYTES, I64, payload_version
from .media_process import WorkerError


def fail():
    raise MediaMergeError('media_mp4_composition_invalid')


@dataclass(frozen=True)
class CompositionBounds:
    samples: int
    decode_duration: int
    least_offset: int
    greatest_offset: int
    first_pts: int
    last_pts: int


def composition_bounds(stts,ctts=None,*,timeout=30,cancel_event=None,max_samples=5_000_000):
    """Intersect compressed timing runs without expanding a per-sample array."""
    try:valid_time=type(timeout) in (int,float) and math.isfinite(timeout) and timeout>0
    except OverflowError:valid_time=False
    if (type(stts) is not bytes or (ctts is not None and type(ctts) is not bytes) or
            not valid_time or type(max_samples) is not int or not 1<=max_samples<=5_000_000 or
            (cancel_event is not None and not callable(getattr(cancel_event,'is_set',None)))):
        fail()
    if len(stts)+(len(ctts) if ctts is not None else 0)>MAX_BYTES:fail()
    deadline=time.monotonic()+timeout
    def check():
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
        if time.monotonic()>=deadline:raise WorkerError('timeout')
    check()
    decode=iter(_runs(b'stts',stts));composition=None if ctts is None else iter(_runs(b'ctts',ctts))
    remaining=0;offset=0;dts=0;samples=0
    low=high=first=last=None
    for count,delta in decode:
        check()
        if not count or not delta or samples+count>max_samples:fail()
        left=count
        while left:
            check()
            if composition is None:
                take=left
            else:
                if not remaining:
                    pair=next(composition,None)
                    if pair is None:fail()
                    remaining,offset=pair
                    if not remaining:fail()
                take=min(left,remaining);remaining-=take
            start=dts+offset;end=start+(take-1)*delta
            if not -I64-1<=start<=end<=I64:fail()
            low=offset if low is None else min(low,offset)
            high=offset if high is None else max(high,offset)
            first=start if first is None else min(first,start)
            last=end if last is None else max(last,end)
            dts+=take*delta;samples+=take;left-=take
            if dts>I64:fail()
    if not samples or (composition is not None and (remaining or next(composition,None) is not None)):fail()
    check()
    return CompositionBounds(samples,dts,low,high,first,last)


def rewrite_composition_summary(payload,bounds,*,presentation_end,composition_shift):
    """Rewrite cslg extrema/start/end, preserving v1 and checking shift capacity.

    Caller must establish the final sample's presentation end and justify the
    shift against the codec's buffer model. Neither value is guessed here.
    """
    version=payload_version(payload)
    if (payload[1:4]!=b'\0'*3 or len(payload)!=(44 if version else 24) or
            type(bounds) is not CompositionBounds or
            type(presentation_end) is not int or type(composition_shift) is not int):fail()
    fields=(bounds.samples,bounds.decode_duration,bounds.least_offset,bounds.greatest_offset,bounds.first_pts,bounds.last_pts)
    if any(type(value) is not int for value in fields):fail()
    if (not 1<=bounds.samples<=5_000_000 or not 0<bounds.decode_duration<=I64 or
            not -I64-1<=bounds.least_offset<=bounds.greatest_offset<=I64 or
            not -I64-1<=bounds.first_pts<=bounds.last_pts<presentation_end<=I64 or
            not max(0,-bounds.least_offset)<=composition_shift<=I64):fail()
    values=(composition_shift,bounds.least_offset,bounds.greatest_offset,bounds.first_pts,presentation_end)
    version=max(version,int(any(not -(1<<31)<=value<(1<<31) for value in values)))
    return bytes([version])+b'\0'*3+struct.pack('>5q' if version else '>5i',*values)
