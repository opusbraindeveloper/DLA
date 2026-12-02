"""Bounded pairwise composition of compatible local Matroska timelines.

Only application-generated concat directives and inherited descriptors reach
FFmpeg. This primitive does not interpret external manifests or publish output.
"""
import hashlib
import json
import math
import os
import time
from decimal import Decimal, InvalidOperation

from .media_merge import MergeBackend,MediaMergeError,_descriptor,_input
from .media_process import WorkerError,run_worker

FIELDS=('index','codec_type','codec_name','profile','level','width','height','pix_fmt',
        'sample_rate','channels','channel_layout','time_base','extradata_hash',
        'color_range','color_space','color_transfer','color_primaries')


def _timeline(backend,fd,timeout,cancel_event):
    os.lseek(fd,0,os.SEEK_SET)
    raw=run_worker([str(backend.ffprobe),'-v','error',*_input(fd),
        '-show_entries','format=format_name,duration,start_time:stream='+','.join(FIELDS),
        '-show_data_hash','sha256','-of','json'],b'',timeout=timeout,
        cancel_event=cancel_event,pass_fds=(fd,),max_output=65536)
    try:
        value=json.loads(raw);streams=value['streams'];duration=float(value['format']['duration'])
        start=Decimal(value['format']['start_time'])
        if (value['format']['format_name'] not in ('matroska,webm','matroska')
                or not math.isfinite(duration) or not 0<duration<=2**31-1
                or not start.is_finite() or abs(start)>2**31-1
                or not isinstance(streams,list) or not 1<=len(streams)<=2):raise ValueError()
        signatures=[];kinds=set()
        for index,stream in enumerate(streams):
            kind=stream['codec_type'];codec=stream['codec_name']
            if (stream['index']!=index or kind not in ('video','audio') or kind in kinds
                    or not isinstance(codec,str) or not codec or not stream.get('time_base')):raise ValueError()
            if kind=='video' and (type(stream.get('width')) is not int or stream['width']<=0
                    or type(stream.get('height')) is not int or stream['height']<=0):raise ValueError()
            if kind=='audio' and (int(stream.get('sample_rate',0))<=0
                    or type(stream.get('channels')) is not int or stream['channels']<=0):raise ValueError()
            if codec in ('h264','hevc','aac') and not stream.get('extradata_hash'):raise ValueError()
            kinds.add(kind);signatures.append({key:stream.get(key) for key in FIELDS})
        return signatures,start
    except (ValueError,TypeError,KeyError,OverflowError,InvalidOperation):
        raise MediaMergeError('media_timeline_probe_invalid') from None


def _packet_span(backend,fd,timeout,cancel_event):
    """Measure presentation span with bounded memory and supervised packet output.

    Container duration may include codec delay or omit packet padding. Scan all
    packet timestamps, not a sample, so offsets do not accumulate those errors.
    Missing timestamps/durations are unsupported rather than guessed.
    """
    pending=bytearray();first=None;last=None
    def consume(chunk):
        nonlocal first,last
        pending.extend(chunk)
        while b'\n' in pending:
            line,_,rest=pending.partition(b'\n');pending[:]=rest
            if not line:continue
            if len(line)>4096:raise MediaMergeError('media_timeline_timestamps_invalid')
            try:
                fields=dict(item.split(b'=',1) for item in bytes(line).split(b'|'))
                start=Decimal(fields[b'pts_time'].decode('ascii'))
                duration=Decimal(fields[b'duration_time'].decode('ascii'))
                if (not start.is_finite() or not duration.is_finite()
                        or abs(start)>2**31-1 or not 0<duration<=2**31-1):raise ValueError()
            except (ValueError,KeyError,InvalidOperation,UnicodeError):
                raise MediaMergeError('media_timeline_timestamps_invalid') from None
            first=start if first is None else min(first,start)
            end=start+duration;last=end if last is None else max(last,end)
        if len(pending)>4096:raise MediaMergeError('media_timeline_timestamps_invalid')
    os.lseek(fd,0,os.SEEK_SET)
    run_worker([str(backend.ffprobe),'-v','error',*_input(fd),
        '-show_entries','packet=pts_time,duration_time','-of','compact=p=0:nk=0'],b'',
        timeout=timeout,cancel_event=cancel_event,pass_fds=(fd,),
        max_output=256*1024*1024,stdout_handler=consume)
    if pending or first is None or not 0<last-first<=2**31-1:
        raise MediaMergeError('media_timeline_timestamps_invalid')
    return first,last-first


def concat_timelines(backend,left_fd,right_fd,output_fd,*,max_output_bytes,timeout=300,cancel_event=None):
    """Stream-copy two verified local timelines with compatible stream headers.

    Output offsets use measured packet spans, not container duration metadata. Different audio/video end times may introduce a gap; callers must
    validate that policy against their source timeline before enabling a workflow.
    A higher-level balanced merge can use this constant-descriptor operation.
    """
    if not isinstance(backend,MergeBackend):raise MediaMergeError('media_merge_configuration_invalid')
    if (type(max_output_bytes) is not int or not 1024<=max_output_bytes<=2**63-1
            or type(timeout) not in (int,float) or not math.isfinite(timeout) or timeout<=0):
        raise MediaMergeError('media_merge_limit_invalid')
    infos=[_descriptor(left_fd),_descriptor(right_fd),_descriptor(output_fd,writable=True)]
    def identity(info):return info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns
    if len({(i.st_dev,i.st_ino) for i in infos})!=3:raise MediaMergeError('media_merge_descriptor_alias')
    deadline=time.monotonic()+timeout
    def remaining():
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
        seconds=deadline-time.monotonic()
        if seconds<=0:raise WorkerError('timeout')
        return seconds
    try:
        left,left_start=_timeline(backend,left_fd,min(30,remaining()),cancel_event)
        right,right_start=_timeline(backend,right_fd,min(30,remaining()),cancel_event)
        if left!=right:raise MediaMergeError('media_timeline_incompatible')
        left_first,left_span=_packet_span(backend,left_fd,remaining(),cancel_event)
        right_first,right_span=_packet_span(backend,right_fd,remaining(),cancel_event)
        if abs(left_first-left_start)>Decimal('.001') or abs(right_first-right_start)>Decimal('.001'):
            raise MediaMergeError('media_timeline_start_mismatch')
        for fd in (left_fd,right_fd,output_fd):os.lseek(fd,0,os.SEEK_SET)
        # No provider text or filenames enter this generated script. Each fd is
        # validated above; pipe is enabled only for the script's own stdin.
        script=(f'ffconcat version 1.0\nfile fd:\noption fd {left_fd}\n'
                f'duration {left_span}\nfile fd:\noption fd {right_fd}\n'
                f'duration {right_span}\n').encode('ascii')
        argv=[str(backend.ffmpeg),'-hide_banner','-loglevel','error','-nostdin','-y',
            '-protocol_whitelist','pipe,fd','-format_whitelist','concat,matroska,webm',
            '-safe','0','-f','concat','-i','pipe:0','-map','0:v:0?','-map','0:a:0?',
            '-c','copy','-map_metadata','-1','-map_chapters','-1','-fs',str(max_output_bytes),
            '-protocol_whitelist','fd','-fd',str(output_fd),'-f','matroska','fd:']
        run_worker(argv,script,timeout=remaining(),cancel_event=cancel_event,
            pass_fds=(left_fd,right_fd,output_fd),max_output=65536)
        for fd,info in zip((left_fd,right_fd),infos):
            if identity(os.fstat(fd))!=identity(info):raise MediaMergeError('media_timeline_input_changed')
        size=os.fstat(output_fd).st_size
        if not 0<size<max_output_bytes:raise MediaMergeError('media_merge_output_limit')
        # Reopen the owned output read-only: probing must not inherit a writable fd.
        probe_fd=os.open(f'/proc/self/fd/{output_fd}',os.O_RDONLY|os.O_CLOEXEC)
        try:
            _,output_span=_packet_span(backend,probe_fd,remaining(),cancel_event)
        finally:os.close(probe_fd)
        if abs(output_span-left_span-right_span)>Decimal('.002'):
            raise MediaMergeError('media_timeline_duration_mismatch')
        os.fsync(output_fd);os.lseek(output_fd,0,os.SEEK_SET);digest=hashlib.sha256()
        while chunk:=os.read(output_fd,1024*1024):remaining();digest.update(chunk)
        return {'bytes':size,'sha256':digest.hexdigest(),'container':'matroska',
                'duration_sum':float(left_span+right_span),'transcoded':False}
    except BaseException:
        os.ftruncate(output_fd,0);os.lseek(output_fd,0,os.SEEK_SET)
        raise
