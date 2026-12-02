"""Bounded exact sample timing transformation for one visible video window.

Input tables must already use the planned media timescale. The caller must
verify codec/sample-table consistency and the terminal presentation extent.
Visible sample durations are derived in PTS order, not from decode deltas.
This does not certify arbitrary codecs,
multiple edits, encryption or a complete MP4. No coded samples are removed.
"""
from dataclasses import dataclass
import math
import heapq
import struct
import time

from .media_merge import MediaMergeError
from .media_process import WorkerError
from .media_mp4_tables import payload_version, U32, U64, MAX_BYTES


@dataclass(frozen=True)
class BoundaryTables:
    stts: bytes
    ctts: bytes
    media_duration: int
    samples: int
    intersecting_samples: int
    shortened_samples: int
    hidden_after_samples: int
    lengthened_samples: int = 0


def fail(code='media_mp4_boundary_invalid'):
    raise MediaMergeError(code)


def _runs(kind,payload):
    version=payload_version(payload,(0,) if kind==b'stts' else (0,1))
    if len(payload)<8 or payload[1:4]!=b'\0'*3:fail()
    count=struct.unpack_from('>I',payload,4)[0]
    if len(payload)!=8+8*count:fail()
    fmt='>Ii' if kind==b'ctts' and version else '>II'
    return struct.iter_unpack(fmt,memoryview(payload)[8:])


class _Runs:
    def __init__(self,kind,payload):
        self.iterator=_runs(kind,payload);self.remaining=0;self.value=0

    def next(self):
        if not self.remaining:
            try:self.remaining,self.value=next(self.iterator)
            except StopIteration:return None
            if not self.remaining:fail()
        self.remaining-=1
        return self.value

    def exhausted(self):
        return self.remaining==0 and next(self.iterator,None) is None


class _EncodedRuns:
    def __init__(self,reserve):
        self.reserve=reserve;self.data=bytearray(b'\0'*8)
        self.count=0;self.value=None;self.entries=0
        self.minimum=0;self.maximum=0

    def push(self,value):
        if not -(1<<31)<=value<=U32:fail('media_mp4_timing_overflow')
        self.minimum=min(self.minimum,value);self.maximum=max(self.maximum,value)
        if self.value==value and self.count<U32:self.count+=1
        else:
            self.flush();self.value=value;self.count=1

    def flush(self):
        if not self.count:return
        self.reserve(8)
        self.data.extend(struct.pack('>II',self.count,self.value&U32))
        self.entries+=1;self.count=0

    def finish(self,composition=False):
        self.flush()
        if composition and self.minimum<0:
            if self.maximum>(1<<31)-1:fail('media_mp4_timing_overflow')
            self.data[0]=1
        struct.pack_into('>I',self.data,4,self.entries)
        return bytes(self.data)


def transform_boundary(stts,ctts,first,last,*,presentation_end=None,timeout=30,cancel_event=None,
                       max_samples=5_000_000,max_output_bytes=MAX_BYTES,max_reorder_samples=1024):
    """Normalize visible durations; hide post-window PTS before the edit start.

    Derive display intervals using bounded PTS lookahead, then restore decode
    order. Normalize visible sample durations and adjust composition offsets.
    Reject reordering beyond the bounded lookahead or ambiguous timestamps. Return
    replacement stts/ctts payloads and the new decode duration for mdhd.
    None ctts denotes zero composition offsets for all samples.
    presentation_end is the exclusive end of the last presented sample. When
    omitted, its decode delta is used only for constant-duration or unreordered
    timelines. Reordered variable-duration input requires an explicit endpoint.
    max_reorder_samples bounds the presentation heap; the decode-order backlog
    is bounded to twice that value plus two. Failure returns no partial tables.
    """
    try:valid_timeout=type(timeout) in (int,float) and math.isfinite(timeout) and timeout>0
    except OverflowError:valid_timeout=False
    if (type(first) is not int or type(last) is not int or not 0<=first<last<=(1<<63)-1
            or not valid_timeout or type(max_samples) is not int or not 1<=max_samples<=5_000_000
            or type(max_reorder_samples) is not int or not 1<=max_reorder_samples<=16384
            or type(max_output_bytes) is not int or not 16<=max_output_bytes<=MAX_BYTES
            or (presentation_end is not None and (type(presentation_end) is not int or
                not 0<presentation_end<=U64))
            or (cancel_event is not None and not callable(getattr(cancel_event,'is_set',None)))):fail()
    deadline=time.monotonic()+timeout
    def check():
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
        if time.monotonic()>=deadline:raise WorkerError('timeout')
    check()
    def samples_iter():
        durations=_Runs(b'stts',stts);offsets=None if ctts is None else _Runs(b'ctts',ctts)
        dts=count=0
        while True:
            if count%1024==0:check()
            delta=durations.next()
            if delta is None:break
            if count>=max_samples:fail('media_mp4_sample_limit')
            if delta<=0:fail()
            offset=0 if offsets is None else offsets.next()
            if offset is None:fail('media_mp4_sample_count_mismatch')
            yield count,dts+offset,delta
            count+=1;dts+=delta
            if dts>U64:fail('media_mp4_timing_overflow')
        if offsets is not None and not offsets.exhausted():fail('media_mp4_sample_count_mismatch')

    # First validate cardinality and determine the terminal display extent.
    maximum=None;previous=None;first_delta=None;variable=reordered=False
    for index,pts,delta in samples_iter():
        if first_delta is None:first_delta=delta
        variable |= delta!=first_delta
        reordered |= previous is not None and pts<previous
        previous=pts
        if maximum is None or pts>maximum[0]:maximum=(pts,delta)
    if maximum is None:fail('media_mp4_window_without_samples')
    if presentation_end is None:
        if variable and reordered:fail('media_mp4_presentation_end_required')
        presentation_end=maximum[0]+maximum[1]
    if not maximum[0]<presentation_end<=U64:fail('media_mp4_boundary_invalid')

    def presentation_order():
        # Bound lookahead instead of sorting every sample. A late timestamp or
        # an oversized decode-order backlog rejects the entire transformation.
        pending=[]
        for index,pts,delta in samples_iter():
            if not reordered:
                yield pts,index,delta
                continue
            heapq.heappush(pending,(pts,index,delta))
            if len(pending)>max_reorder_samples:
                yield heapq.heappop(pending)
        while pending:yield heapq.heappop(pending)

    def presentation_intervals():
        previous=None
        for pts,index,delta in presentation_order():
            if previous is not None:
                if pts==previous[0]:fail('media_mp4_presentation_ambiguous')
                if pts<previous[0]:fail('media_mp4_presentation_reorder_limit')
                yield previous[1],previous[0],previous[2],pts
            previous=(pts,index,delta)
        if previous is not None:
            yield previous[1],previous[0],previous[2],presentation_end

    def decode_intervals():
        pending=[];expected=0
        for item in presentation_intervals():
            heapq.heappush(pending,item)
            if len(pending)>2*max_reorder_samples+2:fail('media_mp4_presentation_reorder_limit')
            while pending and pending[0][0]==expected:
                yield heapq.heappop(pending)
                expected+=1
        if pending:fail('media_mp4_presentation_reorder_limit')
    used=16
    def reserve(size):
        nonlocal used
        used+=size
        if used>max_output_bytes:fail('media_mp4_metadata_limit')
    new_durations=_EncodedRuns(reserve);new_offsets=_EncodedRuns(reserve)
    new_dts=samples=inside=shortened=hidden=lengthened=0
    for index,pts,delta,display_end in decode_intervals():
        if samples%1024==0:check()
        target=pts;new_delta=delta
        if pts<last and display_end>first:
            target=max(first,pts)
            new_delta=min(last,display_end)-target
            inside+=1
        elif pts>=last:
            target=first-1;hidden+=1
        shortened+=int(new_delta<delta);lengthened+=int(new_delta>delta)
        new_durations.push(new_delta);new_offsets.push(target-new_dts)
        samples+=1;new_dts+=new_delta
        if new_dts>U64:fail('media_mp4_timing_overflow')
    if not samples or not inside:fail('media_mp4_window_without_samples')
    result=BoundaryTables(new_durations.finish(),new_offsets.finish(True),new_dts,
                          samples,inside,shortened,hidden,lengthened)
    check()
    return result
