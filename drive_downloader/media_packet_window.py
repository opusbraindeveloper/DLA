"""Bounded exact-tick inspection before local media trimming.

This reports packet boundaries; it does not claim that arbitrary cuts can be
stream-copied or that decoder dependencies are satisfied by a keyframe flag.
"""
from dataclasses import dataclass
from fractions import Fraction
import json
import math
import os
import re
import time

from .media_merge import _descriptor, _input, MediaMergeError
from .media_process import run_worker, WorkerError

LIMIT=(1<<63)-1

@dataclass(frozen=True)
class PacketWindow:
    stream_index: int
    kind: str
    time_base: Fraction
    packets: int
    intersecting_packets: int
    crossing_start: int
    crossing_end: int
    exact_start: bool
    exact_end: bool
    keyframe_at_start: bool
    source_start: Fraction
    source_end: Fraction

    @property
    def packet_aligned(self):
        return self.exact_start and self.exact_end and not self.crossing_start and not self.crossing_end


def probe_packet_window(backend, fd, start, end, *, timeout=30, cancel_event=None):
    try:
        valid_timeout=type(timeout) in (int,float) and math.isfinite(timeout) and timeout>0
    except OverflowError:
        valid_timeout=False
    if (type(start) not in (int,Fraction) or type(end) not in (int,Fraction)
            or not start<end or any(abs(Fraction(v).numerator)>LIMIT or Fraction(v).denominator>LIMIT for v in (start,end))
            or not valid_timeout
            or (cancel_event is not None and not callable(getattr(cancel_event,'is_set',None)))):
        raise MediaMergeError('media_window_invalid')
    start,end=Fraction(start),Fraction(end)
    original=_descriptor(fd)
    def identity(info):return info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns
    deadline=time.monotonic()+timeout
    def remaining():
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
        left=deadline-time.monotonic()
        if left<=0:raise WorkerError('timeout')
        return left
    os.lseek(fd,0,os.SEEK_SET)
    raw=run_worker([str(backend.ffprobe),'-v','error',*_input(fd),
        '-show_entries','stream=index,codec_type,time_base','-of','json'],b'',
        timeout=remaining(),cancel_event=cancel_event,pass_fds=(fd,),max_output=65536)
    states={}
    try:
        streams=json.loads(raw)['streams']
        if not isinstance(streams,list) or not 1<=len(streams)<=16:raise ValueError()
        for stream in streams:
            i=stream['index'];kind=stream['codec_type'];base=stream['time_base']
            if (type(i) is not int or not 0<=i<16 or i in states or kind not in ('video','audio')
                    or not isinstance(base,str) or not re.fullmatch(r'[0-9]{1,19}/[0-9]{1,19}',base)):raise ValueError()
            scale=Fraction(base)
            if not 0<scale or scale.numerator>LIMIT or scale.denominator>LIMIT:raise ValueError()
            states[i]=dict(kind=kind,scale=scale,count=0,inside=0,left=0,right=0,exact_start=False,
                           exact_end=False,key=False,first=None,last=None)
    except (ValueError,KeyError,TypeError,ZeroDivisionError):
        raise MediaMergeError('media_window_probe_invalid') from None
    pending=bytearray();count=0
    def consume(chunk):
        nonlocal count
        pending.extend(chunk)
        while b'\n' in pending:
            line,_,rest=pending.partition(b'\n');pending[:]=rest
            if not line:continue
            if len(line)>4096:raise MediaMergeError('media_window_packet_invalid')
            try:
                pairs=[part.split(b'=',1) for part in bytes(line).split(b'|') if part]
                if any(len(pair)!=2 for pair in pairs):raise ValueError()
                fields=dict(pairs)
                if len(fields)!=len(pairs):raise ValueError()
                values=[]
                for name in (b'stream_index',b'pts',b'duration'):
                    raw=fields[name]
                    if not re.fullmatch(rb'-?[0-9]{1,19}',raw):raise ValueError()
                    v=int(raw)
                    if abs(v)>LIMIT:raise ValueError()
                    values.append(v)
                i,pts,duration=values
                if i not in states or duration<=0:raise ValueError()
                flags=fields[b'flags']
                if len(flags)>16:raise ValueError()
            except (ValueError,KeyError,TypeError):
                raise MediaMergeError('media_window_packet_invalid') from None
            count+=1
            if count>5_000_000:raise MediaMergeError('media_window_packet_limit')
            state=states[i];left=pts*state['scale'];right=(pts+duration)*state['scale']
            state['count']+=1
            state['first']=left if state['first'] is None else min(state['first'],left)
            state['last']=right if state['last'] is None else max(state['last'],right)
            state['inside']+=int(left<end and right>start)
            state['left']+=int(left<start<right);state['right']+=int(left<end<right)
            state['exact_start']|=left==start;state['exact_end']|=right==end
            state['key']|=left==start and b'K' in flags
        if len(pending)>4096:raise MediaMergeError('media_window_packet_invalid')
    os.lseek(fd,0,os.SEEK_SET)
    run_worker([str(backend.ffprobe),'-v','error',*_input(fd),
        '-show_entries','packet=stream_index,pts,duration,flags','-of','compact=p=0:nk=0'],b'',
        timeout=remaining(),cancel_event=cancel_event,pass_fds=(fd,),max_output=256*1024*1024,stdout_handler=consume)
    remaining()
    if pending or any(not state['count'] for state in states.values()):raise MediaMergeError('media_window_packet_invalid')
    if identity(os.fstat(fd))!=identity(original):raise MediaMergeError('media_window_input_changed')
    return tuple(PacketWindow(i,s['kind'],s['scale'],s['count'],s['inside'],s['left'],s['right'],
        s['exact_start'],s['exact_end'],s['key'],s['first'],s['last']) for i,s in sorted(states.items()))
