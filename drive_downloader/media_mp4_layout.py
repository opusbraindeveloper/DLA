"""Bounded flat-MP4 sample-table consistency and media-extent validation.

Payloads exclude box headers. This does not validate codecs, stsd/dref entries,
encryption or arbitrary extensions, and does not authorize a file rewrite.
Chunk ranges are packed, not Python sample arrays; media bytes are never read.
"""
from array import array
from bisect import bisect_right
from dataclasses import dataclass
import hashlib
import heapq
import math
import struct
import sys
import time

from .media_merge import MediaMergeError
from .media_mp4_tables import MAX_BYTES,U64
from .media_process import WorkerError

KINDS={b'stts',b'ctts',b'stsc',b'stsz',b'stz2',b'stco',b'co64',b'stss'}


def fail(code='sample_layout_invalid'):
    raise MediaMergeError('media_mp4_'+code)


@dataclass(frozen=True)
class SampleLayout:
    samples: int
    chunks: int
    media_bytes: int
    decode_duration: int
    sync_samples: int | None
    descriptions_used: tuple[int,...]
    overlapping_chunks: int
    # Sorted nonempty ranges, big-endian uint64 start/end pairs. Byte sharing
    # is reported rather than silently prohibited as a format-wide policy.
    packed_ranges: bytes
    tables_sha256: str


def _full(data,versions=(0,)):
    if len(data)<8 or data[0] not in versions or data[1:4]!=b'\0'*3:fail()


def _entries(data,width,versions=(0,)):
    _full(data,versions)
    count=struct.unpack_from('>I',data,4)[0]
    if len(data)!=8+count*width:fail()
    return count


def _sort_ranges(data,check):
    """In-place heapsort of packed pairs; constant extra sorting memory."""
    count=len(data)//2
    def less(a,b):
        return data[2*a]<data[2*b] or (data[2*a]==data[2*b] and data[2*a+1]<data[2*b+1])
    def swap(a,b):
        a*=2;b*=2
        data[a],data[b]=data[b],data[a]
        data[a+1],data[b+1]=data[b+1],data[a+1]
    def sift(root,end):
        while 2*root+1<end:
            child=2*root+1
            if child+1<end and less(child,child+1):child+=1
            if not less(root,child):break
            swap(root,child);root=child
    for root in range(count//2-1,-1,-1):
        if root%1024==0:check()
        sift(root,count)
    for end in range(count-1,0,-1):
        if end%1024==0:check()
        swap(0,end);sift(0,end)


def validate_sample_layout(tables,media_ranges,*,description_count,expected_duration=None,
                           timeout=30,cancel_event=None,max_samples=5_000_000):
    """Check counts/timing/chunks and return a metadata proof, not a codec proof.

    media_ranges are immutable ordered (payload_start, payload_end) pairs from
    the same source snapshot. Offsets may occur in arbitrary chunk order.
    Zero-byte samples are allowed; no sample may cross an mdat payload boundary.
    description_count must come from separately validated sample descriptions.
    media_bytes counts references, including byte ranges referenced repeatedly.
    """
    if type(tables) is not dict:fail('argument_invalid')
    tables=tables.copy()
    try:valid_time=type(timeout) in (int,float) and math.isfinite(timeout) and timeout>0
    except OverflowError:valid_time=False
    if (type(tables) is not dict or not tables or not set(tables)<=KINDS or
            any(type(data) is not bytes for data in tables.values()) or
            type(description_count) is not int or not 0<=description_count<=1024 or
            type(max_samples) is not int or not 1<=max_samples<=5_000_000 or
            (expected_duration is not None and (type(expected_duration) is not int or not 0<=expected_duration<U64)) or
            not valid_time or (cancel_event is not None and not callable(getattr(cancel_event,'is_set',None)))):
        fail('argument_invalid')
    if sum(map(len,tables.values()))>MAX_BYTES:fail('metadata_limit')
    if type(media_ranges) is not tuple or len(media_ranges)>100000:fail('argument_invalid')
    deadline=time.monotonic()+timeout
    def check():
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
        if time.monotonic()>=deadline:raise WorkerError('timeout')
    check()
    previous=0
    for index,extent in enumerate(media_ranges):
        if index%1024==0:check()
        if (type(extent) is not tuple or len(extent)!=2 or any(type(n) is not int for n in extent) or
                not 0<=extent[0]<=extent[1]<=U64 or extent[0]<previous):fail('sample_extent_invalid')
        previous=extent[1]
    if (not {b'stts',b'stsc'}<=set(tables) or
            sum(kind in tables for kind in (b'stsz',b'stz2'))!=1 or
            sum(kind in tables for kind in (b'stco',b'co64'))!=1):fail()
    sizes=tables.get(b'stsz',tables.get(b'stz2'))
    _full(sizes)
    if len(sizes)<12:fail()
    samples=struct.unpack_from('>I',sizes,8)[0]
    if not 0<=samples<=max_samples:fail('sample_limit')
    if b'stsz' in tables:
        fixed=struct.unpack_from('>I',sizes,4)[0]
        if len(sizes)!=12+(0 if fixed else 4*samples):fail()
        def size_at(index):return fixed or struct.unpack_from('>I',sizes,12+4*index)[0]
    else:
        bits=sizes[7]
        if sizes[4:7]!=b'\0'*3 or bits not in (4,8,16) or len(sizes)!=12+(samples*bits+7)//8:fail()
        def size_at(index):
            if bits==4:return (sizes[12+index//2]>>(4 if index%2==0 else 0))&15
            if bits==8:return sizes[12+index]
            return struct.unpack_from('>H',sizes,12+index*2)[0]
    duration=timed=0
    timing=tables[b'stts'];_entries(timing,8)
    for index,(count,delta) in enumerate(struct.iter_unpack('>II',memoryview(timing)[8:])):
        if index%1024==0:check()
        if not count or not delta:fail()
        timed+=count;duration+=count*delta
        if timed>samples or duration>=U64:fail('sample_timing_mismatch')
    if timed!=samples or (expected_duration is not None and duration!=expected_duration):fail('sample_timing_mismatch')
    if b'ctts' in tables:
        composition=tables[b'ctts'];_entries(composition,8,(0,1));composed=0
        for index,(count,_) in enumerate(struct.iter_unpack('>II',memoryview(composition)[8:])):
            if index%1024==0:check()
            if not count:fail()
            composed+=count
            if composed>samples:fail('sample_timing_mismatch')
        if composed!=samples:fail('sample_timing_mismatch')
    sync_count=None
    if b'stss' in tables:
        sync=tables[b'stss'];sync_count=_entries(sync,4);last=0
        for index,(number,) in enumerate(struct.iter_unpack('>I',memoryview(sync)[8:])):
            if index%1024==0:check()
            if not last<number<=samples:fail('sync_sample_invalid')
            last=number
    offsets=tables.get(b'stco',tables.get(b'co64'));width=4 if b'stco' in tables else 8
    chunks=_entries(offsets,width)
    if not 0<=chunks<=samples or (samples>0 and chunks==0):fail('sample_chunk_mismatch')
    mapping=tables[b'stsc'];groups=_entries(mapping,12)
    if not 0<=groups<=chunks or bool(groups)!=bool(chunks):fail('sample_chunk_mismatch')
    last_first=0
    for index,(first,count,description) in enumerate(struct.iter_unpack('>III',memoryview(mapping)[8:])):
        if index%1024==0:check()
        if (not last_first<first<=chunks or (index==0 and first!=1) or
                not count or not 1<=description<=description_count):fail('sample_chunk_mismatch')
        last_first=first
    group=sample=total=0;used=set();ranges=array('Q');ordered=True;previous_start=0
    _,per_chunk,description=struct.unpack_from('>III',mapping,8) if groups else (0,0,0)
    next_first=struct.unpack_from('>I',mapping,20)[0] if groups>1 else chunks+1
    for index,(offset,) in enumerate(struct.iter_unpack('>I' if width==4 else '>Q',memoryview(offsets)[8:])):
        if index%1024==0:check()
        if index+1==next_first:
            group+=1;_,per_chunk,description=struct.unpack_from('>III',mapping,8+12*group)
            next_first=struct.unpack_from('>I',mapping,8+12*(group+1))[0] if group+1<groups else chunks+1
        if sample+per_chunk>samples:fail('sample_chunk_mismatch')
        length=0
        for number in range(sample,sample+per_chunk):
            if number%1024==0:check()
            length+=size_at(number)
        sample+=per_chunk;total+=length;used.add(description)
        end=offset+length
        location=bisect_right(media_ranges,(offset,U64))-1
        if location<0 or end>media_ranges[location][1] or offset<media_ranges[location][0]:
            fail('sample_extent_invalid')
        if length:
            ordered &= offset>=previous_start;previous_start=offset
            ranges.extend((offset,end))
    if sample!=samples:fail('sample_chunk_mismatch')
    if not ordered:_sort_ranges(ranges,check)
    previous_end=overlaps=0
    for index in range(0,len(ranges),2):
        if index%2048==0:check()
        overlaps+=int(ranges[index]<previous_end)
        previous_end=max(previous_end,ranges[index+1])
    if sys.byteorder=='little':ranges.byteswap()
    digest=hashlib.sha256()
    for kind in sorted(tables):
        digest.update(kind);digest.update(struct.pack('>I',len(tables[kind])));digest.update(tables[kind])
    result=SampleLayout(samples,chunks,total,duration,sync_count,tuple(sorted(used)),overlaps,ranges.tobytes(),digest.hexdigest())
    check()
    return result


def validate_disjoint_layouts(layouts,*,timeout=30,cancel_event=None):
    """Optional policy check, not a claim that all MP4 tracks must be disjoint."""
    if type(layouts) is not tuple or not 1<=len(layouts)<=16 or any(type(x) is not SampleLayout for x in layouts):
        fail('argument_invalid')
    try:valid_time=type(timeout) in (int,float) and math.isfinite(timeout) and timeout>0
    except OverflowError:valid_time=False
    if not valid_time or (cancel_event is not None and not callable(getattr(cancel_event,'is_set',None))):
        fail('argument_invalid')
    deadline=time.monotonic()+timeout
    def check():
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
        if time.monotonic()>=deadline:raise WorkerError('timeout')
    check()
    previous_end=0
    for index,(start,end) in enumerate(heapq.merge(*(struct.iter_unpack('>QQ',item.packed_ranges) for item in layouts))):
        if index%1024==0:check()
        if start<previous_end:fail('sample_tracks_overlap')
        previous_end=end
    check()
