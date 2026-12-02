"""Bounded descriptor-only ISO BMFF timing inspection; does not authorize edits.

Opaque media/sample tables are skipped, never loaded. Callers still need a
validated remux/edit plan, codec dependency handling and visible-output proof.
"""
from dataclasses import dataclass
from fractions import Fraction
import math
import os
import struct
import time

from .media_merge import _descriptor, MediaMergeError
from .media_process import WorkerError


@dataclass(frozen=True)
class Box:
    kind: bytes
    start: int
    end: int
    payload: int


@dataclass(frozen=True)
class TimingField:
    offset: int
    width: int
    value: int


@dataclass(frozen=True)
class Edit:
    duration: TimingField
    media_time: TimingField
    rate: Fraction


@dataclass(frozen=True)
class TrackTiming:
    track_id: int
    movie_duration: TimingField
    timescale: TimingField
    media_duration: TimingField
    edits: tuple[Edit, ...]


@dataclass(frozen=True)
class MovieTiming:
    timescale: TimingField
    duration: TimingField
    tracks: tuple[TrackTiming, ...]
    media_boxes: tuple[Box, ...]
    fragmented: bool
    bytes_read: int


def _invalid():
    raise MediaMergeError('media_mp4_invalid')


class _Reader:
    def __init__(self, fd, timeout, cancel_event):
        self.fd=fd;self.original=_descriptor(fd);self.size=self.original.st_size
        self.deadline=time.monotonic()+timeout;self.cancel=cancel_event
        self.bytes_read=0;self.box_count=0

    def check(self):
        if self.cancel is not None and self.cancel.is_set():raise WorkerError('cancelled')
        if time.monotonic()>=self.deadline:raise WorkerError('timeout')

    def read(self, offset, size):
        self.check()
        if offset<0 or size<0 or offset+size>self.size:_invalid()
        if self.bytes_read+size>8*1024*1024:raise MediaMergeError('media_mp4_metadata_limit')
        data=os.pread(self.fd,size,offset);self.bytes_read+=len(data)
        if len(data)!=size:_invalid()
        return data

    def boxes(self, start, end, *, top=False):
        while start<end:
            if end-start<8:_invalid()
            self.box_count+=1
            if self.box_count>100000:raise MediaMergeError('media_mp4_box_limit')
            size,kind=struct.unpack('>I4s',self.read(start,8));header=8
            if size==1:
                if end-start<16:_invalid()
                size=struct.unpack('>Q',self.read(start+8,8))[0];header=16
            elif size==0:
                # ISO size zero means through EOF, not an arbitrary parent end.
                if not top:_invalid()
                size=end-start
            if kind==b'uuid':header+=16
            if size<header or size>end-start:_invalid()
            yield Box(kind,start,start+size,start+header)
            start+=size

    def children(self, box):return tuple(self.boxes(box.payload,box.end))

    def one(self, boxes, kind, *, optional=False):
        found=[box for box in boxes if box.kind==kind]
        if len(found)>1 or (not found and not optional):_invalid()
        return found[0] if found else None

    def field(self, box, relative, width, *, signed=False):
        offset=box.payload+relative
        if offset+width>box.end:_invalid()
        return TimingField(offset,width,int.from_bytes(self.read(offset,width),'big',signed=signed))

    def version(self, box):
        full=self.field(box,0,4).value
        version=full>>24
        if version not in (0,1):raise MediaMergeError('media_mp4_version_unsupported')
        return version

    def timing(self, box):
        version=self.version(box)
        scale=self.field(box,20 if version else 12,4)
        duration=self.field(box,24 if version else 16,8 if version else 4)
        if not scale.value or duration.value==(1<<(duration.width*8))-1:_invalid()
        return scale,duration

    def edits(self, box):
        if box is None:return ()
        elst=self.one(self.children(box),b'elst')
        version=self.version(elst);count=self.field(elst,4,4).value
        if count>10000:raise MediaMergeError('media_mp4_edit_limit')
        width=8 if version else 4;stride=2*width+4
        if elst.end-elst.payload!=8+stride*count:_invalid()
        result=[]
        for i in range(count):
            offset=8+i*stride
            duration=self.field(elst,offset,width)
            media_time=self.field(elst,offset+width,width,signed=True)
            rate=Fraction(self.field(elst,offset+width*2,4,signed=True).value,65536)
            if media_time.value < -1:_invalid()
            result.append(Edit(duration,media_time,rate))
        return tuple(result)

    def unchanged(self):
        self.check()
        current=os.fstat(self.fd)
        fields=('st_dev','st_ino','st_size','st_mtime_ns','st_ctime_ns')
        if any(getattr(self.original,k)!=getattr(current,k) for k in fields):
            raise MediaMergeError('media_mp4_input_changed')


def inspect_movie(fd, *, timeout=30, cancel_event=None):
    """Read movie/track/edit timings without reading mdat or changing FD position.

    TimingField offsets describe the inspected snapshot, not safe patch handles.
    This reader does not certify sample tables, encryption or external data refs.
    A fragmented movie is reported, not silently treated as flat MP4.
    """
    try:valid=type(timeout) in (int,float) and math.isfinite(timeout) and timeout>0
    except OverflowError:valid=False
    if not valid or (cancel_event is not None and not callable(getattr(cancel_event,'is_set',None))):
        raise MediaMergeError('media_mp4_argument_invalid')
    reader=_Reader(fd,timeout,cancel_event)
    top=tuple(reader.boxes(0,reader.size,top=True))
    moov=reader.one(top,b'moov');children=reader.children(moov)
    scale,duration=reader.timing(reader.one(children,b'mvhd'))
    tracks=[];ids=set()
    for box in children:
        if box.kind!=b'trak':continue
        if len(tracks)>=16:raise MediaMergeError('media_mp4_track_limit')
        track=reader.children(box);tkhd=reader.one(track,b'tkhd');version=reader.version(tkhd)
        identifier=reader.field(tkhd,20 if version else 12,4).value
        if not identifier or identifier in ids:_invalid()
        ids.add(identifier)
        track_duration=reader.field(tkhd,28 if version else 20,8 if version else 4)
        media=reader.children(reader.one(track,b'mdia'))
        timescale,media_duration=reader.timing(reader.one(media,b'mdhd'))
        edits=reader.edits(reader.one(track,b'edts',optional=True))
        tracks.append(TrackTiming(identifier,track_duration,timescale,media_duration,edits))
    if not tracks:_invalid()
    reader.unchanged()
    return MovieTiming(scale,duration,tuple(tracks),tuple(b for b in top if b.kind==b'mdat'),
        any(b.kind==b'moof' for b in top) or any(b.kind==b'mvex' for b in children),reader.bytes_read)
