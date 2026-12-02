"""Bind and assemble continuous DASH input with an exact packet comparison."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
import hashlib
import heapq
import json
import math
import os
import re
import time

from .media_dash import DASHPlan, DASHPlanError
from .media_dash_compatibility import (DASHInitializationCompatibility,
    inspect_dash_initializations, verify_dash_output_descriptions)
from .media_dash_periods import DASHPresentationSelection, resolve_dash_overlaps
from .media_merge import MergeBackend, MediaMergeError, _descriptor, _input
from .media_process import WorkerError, run_worker


_SEAL=object()


def _identity(info):
    return info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns


@dataclass(frozen=True)
class DASHBoundInput:
    fd: int | None = field(repr=False)
    sha256: str
    identity: tuple[int, int, int, int, int]
    opener: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class DASHStagedPeriod:
    representation_key: tuple[int, int, int]
    initialization_sha256: str
    staged: DASHBoundInput
    resources: tuple[DASHBoundInput, ...] = field(repr=False)


@dataclass(frozen=True)
class DASHContinuousProof:
    selection: DASHPresentationSelection
    compatibility: DASHInitializationCompatibility
    periods: tuple[DASHStagedPeriod, ...]
    _seal: object = field(default=None, repr=False, compare=False)
    verify_packet_coverage: bool = False


@dataclass(frozen=True)
class _PacketReceipt:
    packets: int
    first: Fraction
    end: Fraction
    time_base: Fraction


@dataclass(frozen=True)
class _StreamIdentity:
    ordinal: str | None
    codec_type: str
    source_index: int
    time_base: Fraction


def _options(timeout, cancel_event):
    try: valid=type(timeout) in (int,float) and math.isfinite(timeout) and timeout>0
    except OverflowError: valid=False
    if (not valid or (cancel_event is not None and
            not callable(getattr(cancel_event,'is_set',None)))):
        raise DASHPlanError('dash_final_argument_invalid')
    deadline=time.monotonic()+timeout
    def check():
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
        if time.monotonic()>=deadline:raise WorkerError('timeout')
    return deadline,check


def _hash(fd, original, check):
    digest=hashlib.sha256();offset=0
    while offset<original.st_size:
        check();chunk=os.pread(fd,min(1024*1024,original.st_size-offset),offset)
        if not chunk:raise DASHPlanError('dash_final_input_changed')
        digest.update(chunk);offset+=len(chunk)
    if _identity(os.fstat(fd))!=_identity(original):
        raise DASHPlanError('dash_final_input_changed')
    return digest.hexdigest()


def _bound(fd, expected, resource, check):
    try:info=_descriptor(fd)
    except MediaMergeError as error:raise DASHPlanError('dash_final_input_invalid') from error
    if (not isinstance(expected,str) or not re.fullmatch(r'[0-9a-f]{64}',expected) or
            (resource.length is not None and resource.length!=info.st_size)):
        raise DASHPlanError('dash_final_input_invalid')
    actual=_hash(fd,info,check)
    if actual!=expected:raise DASHPlanError('dash_final_input_changed')
    return DASHBoundInput(fd,actual,_identity(info))


@contextmanager
def _open_bound(item):
    if item.opener is None:
        yield item.fd
    else:
        with item.opener() as (fd, digest):
            if digest != item.sha256:
                raise DASHPlanError('dash_final_input_changed')
            yield fd


def validate_dash_continuous_schedule(plans, selection, *, allow_nominal=False):
    """Accept nominal right boundaries only for later exact packet verification."""
    if selection.schedule.gaps:
        raise DASHPlanError('dash_final_gap_unsupported')
    expected = []
    for plan in plans:
        if not plan.segments or any(segment.initialization is None for segment in plan.segments):
            raise DASHPlanError('dash_final_initialization_missing')
        if len({segment.initialization for segment in plan.segments}) != 1:
            raise DASHPlanError('dash_final_initialization_changed')
        nominal = allow_nominal and plan.nominal_timing
        for index, segment in enumerate(plan.segments):
            timing = segment.timing
            end = timing.presentation_end
            if nominal and index == len(plan.segments) - 1 and timing.visible_end == plan.period_start + plan.period_duration:
                end = timing.visible_end
            expected.append((plan.representation_key, index, timing.presentation_start,
                             timing.presentation_end, timing.presentation_start, end))
    actual = [(item.representation_key, item.segment_index, item.source_start, item.source_end,
               item.visible_start, item.visible_end) for item in selection.segments]
    if actual != expected:
        raise DASHPlanError('dash_final_trim_unsupported')


def _bounded_materialize(values,max_items,valid,check):
    """Validate an iterable incrementally, consuming at most max_items + 1."""
    check()
    try:iterator=iter(values)
    except TypeError:raise DASHPlanError('dash_final_argument_invalid') from None
    items=[]
    while True:
        check()
        try:item=next(iterator)
        except StopIteration:break
        except TypeError:raise DASHPlanError('dash_final_argument_invalid') from None
        if len(items)>=max_items or not valid(item):
            raise DASHPlanError('dash_final_argument_invalid')
        items.append(item)
    check()
    return tuple(items)


def prove_dash_continuous_inputs(plans, selection, descriptors, staged_fds, *,
                                 timeout=30, cancel_event=None, allow_nominal=False):
    """Bind an untrimmed, gapless J3 schedule to init/resource/staged bytes."""
    deadline,check=_options(timeout,cancel_event)
    check()
    if (not isinstance(selection,DASHPresentationSelection) or
            not (isinstance(descriptors,dict) or callable(descriptors))):
        raise DASHPlanError('dash_final_argument_invalid')
    plans=_bounded_materialize(plans,128,lambda item:isinstance(item,DASHPlan),check)
    if not plans:raise DASHPlanError('dash_final_argument_invalid')
    staged_fds=_bounded_materialize(staged_fds,len(plans),
                                    lambda item:type(item) is int and item>=3,check)
    if len(staged_fds)!=len(plans):raise DASHPlanError('dash_final_argument_invalid')
    fresh=resolve_dash_overlaps(plans,timeout=max(deadline-time.monotonic(),1e-9),
                                cancel_event=cancel_event)
    if selection!=fresh:raise DASHPlanError('dash_final_schedule_foreign')
    validate_dash_continuous_schedule(plans, selection, allow_nominal=allow_nominal)

    resources={}
    for plan in plans:
        for resource in (plan.segments[0].initialization,
                         *(segment.resource for segment in plan.segments)):
            if resource in resources:continue
            if callable(descriptors):
                def opener(resource=resource):
                    return descriptors(resource)
                with opener() as (fd, digest):
                    bound = _bound(fd, digest, resource, check)
                resources[resource] = DASHBoundInput(None, bound.sha256, bound.identity, opener)
            else:
                try:pair=descriptors[resource]
                except (KeyError,TypeError):raise DASHPlanError('dash_final_input_missing') from None
                if not isinstance(pair,tuple) or len(pair)!=2:
                    raise DASHPlanError('dash_final_input_invalid')
                resources[resource]=_bound(pair[0],pair[1],resource,check)
    init_resources=[plan.segments[0].initialization for plan in plans]
    with ExitStack() as stack:
        init_fds = [stack.enter_context(_open_bound(resources[resource])) for resource in init_resources]
        compatibility=inspect_dash_initializations(
            init_fds, timeout=max(deadline-time.monotonic(),1e-9),cancel_event=cancel_event)
    for init,bound in zip(compatibility.initializations,
                          (resources[item] for item in init_resources)):
        if (init.sha256,init.bytes,init.identity)!=(bound.sha256,bound.identity[2],bound.identity):
            raise DASHPlanError('dash_final_initialization_foreign')

    staged=[];used={(item.identity[0],item.identity[1]) for item in resources.values()}
    for plan,fd in zip(plans,staged_fds):
        check()
        try:info=_descriptor(fd)
        except MediaMergeError as error:raise DASHPlanError('dash_final_staged_invalid') from error
        inode=(info.st_dev,info.st_ino)
        if inode in used:raise DASHPlanError('dash_final_descriptor_alias')
        used.add(inode)
        sequence=(resources[plan.segments[0].initialization],)+tuple(
            resources[segment.resource] for segment in plan.segments)
        if info.st_size!=sum(item.identity[2] for item in sequence):
            raise DASHPlanError('dash_final_staged_mismatch')
        offset=0
        for item in sequence:
            with _open_bound(item) as source_fd:
                original=os.fstat(source_fd)
                if _identity(original)!=item.identity:raise DASHPlanError('dash_final_input_changed')
                source_offset=0
                while source_offset<original.st_size:
                    check();count=min(1024*1024,original.st_size-source_offset)
                    source=os.pread(source_fd,count,source_offset)
                    target=os.pread(fd,count,offset)
                    if not source or target!=source:raise DASHPlanError('dash_final_staged_mismatch')
                    source_offset+=len(source);offset+=len(source)
                if _identity(os.fstat(source_fd))!=item.identity:
                    raise DASHPlanError('dash_final_input_changed')
        staged_bound=DASHBoundInput(fd,_hash(fd,info,check),_identity(info))
        staged.append(DASHStagedPeriod(plan.representation_key,sequence[0].sha256,
                                       staged_bound,sequence))
    check()
    return DASHContinuousProof(selection,compatibility,tuple(staged),_SEAL,
                               allow_nominal and any(plan.nominal_timing for plan in plans))


def validate_dash_output(proof, output_fd, *, timeout=30, cancel_event=None):
    """Revalidate a genuine proof and require a distinct empty unpublished FD."""
    _,check=_options(timeout,cancel_event);check()
    _validate_proof(proof)
    try:
        target=os.fstat(output_fd)
        target_inode=(target.st_dev,target.st_ino)
    except (OSError,TypeError):
        raise DASHPlanError('dash_final_output_invalid') from None
    if any(target_inode==(item.identity[0],item.identity[1])
           for period in proof.periods for item in period.resources+(period.staged,)):
        raise DASHPlanError('dash_final_descriptor_alias')
    try:_descriptor(output_fd,writable=True)
    except MediaMergeError as error:raise DASHPlanError('dash_final_output_invalid') from error
    _revalidate_inputs(proof,check)
    return {'periods':len(proof.periods),'input_bytes':sum(p.staged.identity[2] for p in proof.periods)}


def _validate_proof(proof):
    if (not isinstance(proof,DASHContinuousProof) or proof._seal is not _SEAL or
            not proof.periods or
            len(proof.periods)!=len(proof.compatibility.initializations)):
        raise DASHPlanError('dash_final_proof_invalid')


def _revalidate_inputs(proof,check):
    seen=set()
    for period in proof.periods:
        for item in period.resources+(period.staged,):
            key=(item.fd,item.identity,item.sha256,id(item.opener))
            if key in seen:continue
            seen.add(key);check()
            with _open_bound(item) as fd:
                try:info=_descriptor(fd)
                except MediaMergeError as error:raise DASHPlanError('dash_final_input_changed') from error
                if _identity(info)!=item.identity or _hash(fd,info,check)!=item.sha256:
                    raise DASHPlanError('dash_final_input_changed')


def _stream_identity(backend,fd,remaining,cancel_event,selector):
    expected_type={None:None,'v:0':'video','a:0':'audio'}
    if selector is not None and (type(selector) is not str or selector not in expected_type):
        raise DASHPlanError('dash_final_argument_invalid')
    os.lseek(fd,0,os.SEEK_SET)
    selection=[] if selector is None else ['-select_streams',selector]
    raw=run_worker([str(backend.ffprobe),'-v','error',*_input(fd),*selection,
        '-show_entries','format=format_name:stream=index,codec_type,time_base','-of','json'],b'',
        timeout=remaining(),cancel_event=cancel_event,pass_fds=(fd,),max_output=65536)
    try:
        value=json.loads(raw);streams=value['streams'];name=value['format']['format_name']
        if (name!='mov,mp4,m4a,3gp,3g2,mj2' or not isinstance(streams,list) or
                len(streams)!=1):raise ValueError()
        stream=streams[0];source_index=stream['index'];codec_type=stream['codec_type']
        time_base=stream['time_base']
        if (type(source_index) is not int or not 0<=source_index<=2**31-1 or
                type(codec_type) is not str or codec_type not in ('video','audio') or
                type(time_base) is not str or
                (expected_type[selector] is not None and
                 codec_type!=expected_type[selector])):
            raise ValueError()
        numerator,denominator=time_base.split('/')
        base=Fraction(int(numerator),int(denominator))
        if not 0<base<=1:raise ValueError()
        return _StreamIdentity(selector,codec_type,source_index,base)
    except (KeyError,TypeError,ValueError,ZeroDivisionError,OverflowError):
        raise DASHPlanError('dash_final_packet_invalid') from None


def _packet_integer(value,*,positive=False):
    try:text=value.decode('ascii')
    except (AttributeError,UnicodeError):raise ValueError() from None
    if not re.fullmatch(r'-?[0-9]+',text):raise ValueError()
    result=int(text)
    if abs(result)>2**63-1 or (positive and result<=0):raise ValueError()
    return result


def _signature(digest,*values):
    for value in values:
        digest.update(f'{value.numerator}/{value.denominator};'.encode('ascii'))


def _packet_receipt(backend,fd,timeout,cancel_event,payload_digest,timing_digest,
                    expected_start,expected_end,selector=None,signature_offset=Fraction(0),
                    verify_coverage=False, audio_frame_duration=None, allow_missing_duration=False):
    deadline=time.monotonic()+timeout
    def remaining():
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
        left=deadline-time.monotonic()
        if left<=0:raise WorkerError('timeout')
        return left
    stream=_stream_identity(backend,fd,remaining,cancel_event,selector)
    base=stream.time_base
    pending=bytearray();count=0;first=last=None;previous_dts=None
    reorder = []
    cursor = expected_start
    def consume_presentation():
        nonlocal cursor
        start, end = heapq.heappop(reorder)
        if start != cursor or end > expected_end:
            raise DASHPlanError('dash_final_schedule_packet_mismatch')
        cursor = end
    def consume(chunk):
        nonlocal count,first,last,previous_dts
        pending.extend(chunk)
        while b'\n' in pending:
            line,_,rest=pending.partition(b'\n');pending[:]=rest
            if not line:continue
            if len(line)>4096 or count>=1_000_000:
                raise DASHPlanError('dash_final_packet_limit')
            try:
                fields=dict(item.split(b'=',1) for item in bytes(line).split(b'|'))
                if _packet_integer(fields[b'stream_index'])!=stream.source_index:
                    raise ValueError()
                pts=Fraction(_packet_integer(fields[b'pts']))*base
                dts=Fraction(_packet_integer(fields[b'dts']))*base
                raw_duration = fields[b'duration']
                if (audio_frame_duration is not None and allow_missing_duration
                        and count == 0 and raw_duration == b'N/A'):
                    # FFprobe can omit the first fragmented AAC packet duration.
                    # The verified LC configuration fixes the frame sample count.
                    duration = audio_frame_duration
                else:
                    duration = Fraction(_packet_integer(raw_duration, positive=True))*base
                if audio_frame_duration is not None and (duration != audio_frame_duration
                        or pts != dts or b'side_data_type' in fields):
                    raise ValueError()
                value=fields[b'data_hash'].decode('ascii')
                if (not re.fullmatch(r'SHA256:[0-9a-fA-F]{64}',value) or
                        (previous_dts is not None and dts<previous_dts)):
                    raise ValueError()
            except (KeyError,ValueError,UnicodeError):
                raise DASHPlanError('dash_final_packet_invalid') from None
            payload=bytes.fromhex(value[7:]);payload_digest.update(payload)
            _signature(timing_digest,pts+signature_offset,dts+signature_offset,duration)
            timing_digest.update(payload)
            count+=1;previous_dts=dts
            first=pts if first is None else min(first,pts)
            end=pts+duration;last=end if last is None else max(last,end)
            if verify_coverage:
                # Keep a bounded reorder window for AVC packet presentation.
                heapq.heappush(reorder, (pts, end))
                if len(reorder) > 64:
                    consume_presentation()
        if len(pending)>4096:raise DASHPlanError('dash_final_packet_limit')
    os.lseek(fd,0,os.SEEK_SET)
    selection=[] if selector is None else ['-select_streams',selector]
    entries = 'packet=stream_index,pts,dts,duration,data_hash'
    if audio_frame_duration is not None:
        entries += ':packet_side_data=side_data_type'
    run_worker([str(backend.ffprobe),'-v','error',*_input(fd),*selection,'-show_packets',
        '-show_entries',entries,
        '-show_data_hash','sha256','-of','compact=p=0:nk=0'],b'',timeout=remaining(),
        cancel_event=cancel_event,pass_fds=(fd,),max_output=256*1024*1024,
        stdout_handler=consume)
    if pending or count==0 or first is None or last is None or last<=first:
        raise DASHPlanError('dash_final_packet_invalid')
    while reorder:
        consume_presentation()
    if first!=expected_start or last!=expected_end or (verify_coverage and cursor != expected_end):
        raise DASHPlanError('dash_final_schedule_packet_mismatch')
    return _PacketReceipt(count,first,last,base)


def _period_bounds(proof,period):
    selected=[item for item in proof.selection.segments
              if item.representation_key==period.representation_key]
    if not selected:raise DASHPlanError('dash_final_proof_invalid')
    return selected[0].visible_start,selected[-1].visible_end


def _scan_proof(proof,backend,remaining,cancel_event):
    payloads=hashlib.sha256();timing=hashlib.sha256();receipts=[];durations=[]
    placements={item.representation_key:item for item in proof.selection.schedule.periods}
    for period in proof.periods:
        start,end=_period_bounds(proof,period)
        try:origin=placements[period.representation_key].period_start
        except KeyError:raise DASHPlanError('dash_final_proof_invalid') from None
        frame_duration = proof.compatibility.track.audio_frame_duration
        receipt=_packet_receipt(backend,period.staged.fd,remaining(30),cancel_event,
                                payloads,timing,start-origin,end-origin,
                                signature_offset=origin,
                                verify_coverage=proof.verify_packet_coverage or frame_duration is not None,
                                audio_frame_duration=frame_duration,
                                allow_missing_duration=frame_duration is not None)
        receipts.append(receipt);durations.append(end-start)
    return receipts,durations,payloads,timing


def _concat_script(proof,durations):
    return b'ffconcat version 1.0\n'+b''.join(
        (f'file fd:\noption fd {period.staged.fd}\nduration '
         f'{Decimal(duration.numerator)/Decimal(duration.denominator)}\n').encode('ascii')
        for period,duration in zip(proof.periods,durations))


def _concat_input(script_fd):
    return ['-protocol_whitelist','fd',
        '-format_whitelist','concat,mov,mp4,m4a,3gp,3g2,mj2','-safe','0','-f','concat',
        '-auto_convert','0','-fd',str(script_fd),'-i','fd:']


def assemble_dash_track(proof,backend,output_fd,*,max_output_bytes,
                        timeout=300,cancel_event=None,output_links=1):
    """Stream-copy one compatible, continuous DASH track across all Periods."""
    if (not isinstance(backend,MergeBackend) or type(max_output_bytes) is not int or
            not 1024<=max_output_bytes<=2**63-1):
        raise DASHPlanError('dash_final_argument_invalid')
    deadline,check=_options(timeout,cancel_event);_validate_proof(proof)
    try:
        target=os.fstat(output_fd);target_inode=(target.st_dev,target.st_ino)
    except (OSError,TypeError):raise DASHPlanError('dash_final_output_invalid') from None
    inputs=tuple(period.staged for period in proof.periods)
    if any(target_inode==(item.identity[0],item.identity[1]) for item in inputs):
        raise DASHPlanError('dash_final_descriptor_alias')
    try:target=_descriptor(output_fd,writable=True,output_links=output_links)
    except MediaMergeError as error:raise DASHPlanError('dash_final_output_invalid') from error
    def remaining(cap=None):
        check();left=deadline-time.monotonic()
        if left<=0:raise WorkerError('timeout')
        return min(left,cap) if cap is not None else left
    def target_owned():
        info=os.fstat(output_fd)
        return (info.st_dev,info.st_ino,info.st_nlink)==(target.st_dev,target.st_ino,output_links)
    try:
        _revalidate_inputs(proof,check)
        receipts,durations,input_payloads,input_timing=_scan_proof(
            proof,backend,remaining,cancel_event)
        for item in inputs:os.lseek(item.fd,0,os.SEEK_SET)
        os.lseek(output_fd,0,os.SEEK_SET)
        script=_concat_script(proof,durations)
        colour=proof.compatibility.track.colour
        argv=[str(backend.ffmpeg),'-hide_banner','-loglevel','error','-nostdin','-y',
            '-protocol_whitelist','pipe,fd',
            '-format_whitelist','concat,mov,mp4,m4a,3gp,3g2,mj2','-safe','0','-f','concat',
            '-auto_convert','0','-i','pipe:0','-map','0:v:0?','-map','0:a:0?','-c','copy',
            '-map_metadata','-1',*(['-movflags','+write_colr'] if colour is not None else []),
            '-map_chapters','-1','-fs',str(max_output_bytes),'-protocol_whitelist','fd',
            '-fd',str(output_fd),'-f','mp4','fd:']
        run_worker(argv,script,timeout=remaining(),cancel_event=cancel_event,
            pass_fds=tuple(item.fd for item in inputs)+(output_fd,),max_output=65536)
        _revalidate_inputs(proof,check)
        size=os.fstat(output_fd).st_size
        if not 0<size<max_output_bytes:raise DASHPlanError('dash_final_output_limit')
        os.fsync(output_fd)
        probe_fd=os.open(f'/proc/self/fd/{output_fd}',os.O_RDONLY|os.O_CLOEXEC)
        try:
            verify_dash_output_descriptions(probe_fd,remaining(30),cancel_event,colour=colour)
            output_payloads=hashlib.sha256();output_timing=hashlib.sha256()
            output=_packet_receipt(backend,probe_fd,remaining(30),cancel_event,
                output_payloads,output_timing,Fraction(0),
                proof.selection.schedule.presentation_duration)
        finally:os.close(probe_fd)
        expected_packets=sum(item.packets for item in receipts)
        if (output.packets!=expected_packets or
                output_payloads.digest()!=input_payloads.digest() or
                output_timing.digest()!=input_timing.digest()):
            raise DASHPlanError('dash_final_output_mismatch')
        check();written=_identity(os.fstat(output_fd));digest=hashlib.sha256();offset=0
        while offset<size:
            check();chunk=os.pread(output_fd,min(1024*1024,size-offset),offset)
            if not chunk:raise DASHPlanError('dash_final_output_changed')
            digest.update(chunk);offset+=len(chunk)
        if not target_owned() or _identity(os.fstat(output_fd))!=written:
            raise DASHPlanError('dash_final_output_changed')
        return {'bytes':size,'sha256':digest.hexdigest(),'container':'mp4',
                'periods':len(proof.periods),'packets':output.packets,
                'packet_payloads_sha256':output_payloads.hexdigest(),
                'packet_timing_sha256':output_timing.hexdigest(),
                'duration':f'{output.end.numerator}/{output.end.denominator}',
                'transcoded':False,'published':False}
    except BaseException:
        try:
            if not target_owned():raise DASHPlanError('dash_final_output_cleanup_unsafe')
            os.ftruncate(output_fd,0);os.lseek(output_fd,0,os.SEEK_SET);os.fsync(output_fd)
        except DASHPlanError:raise
        except OSError as error:raise DASHPlanError('dash_final_output_cleanup_failed') from error
        raise


def assemble_dash_presentation(video_proof,audio_proof,backend,output_fd,*,
                               max_output_bytes,timeout=300,cancel_event=None,output_links=1):
    """Copy two aligned tracks and verify both compressed packet timelines."""
    if (not isinstance(backend,MergeBackend) or type(max_output_bytes) is not int or
            not 1024<=max_output_bytes<=2**63-1 or not hasattr(os,'memfd_create')):
        raise DASHPlanError('dash_final_argument_invalid')
    deadline,check=_options(timeout,cancel_event)
    for proof,handler in ((video_proof,b'vide'),(audio_proof,b'soun')):
        _validate_proof(proof)
        if proof.compatibility.track.handler!=handler:
            raise DASHPlanError('dash_final_tracks_invalid')
    video_bounds=tuple(_period_bounds(video_proof,item) for item in video_proof.periods)
    audio_bounds=tuple(_period_bounds(audio_proof,item) for item in audio_proof.periods)
    if (video_bounds!=audio_bounds or video_proof.selection.schedule.presentation_duration!=
            audio_proof.selection.schedule.presentation_duration):
        raise DASHPlanError('dash_final_track_schedule_mismatch')
    inputs=tuple(period.staged for proof in (video_proof,audio_proof)
                 for period in proof.periods)
    try:
        target=os.fstat(output_fd);target_inode=(target.st_dev,target.st_ino)
    except (OSError,TypeError):raise DASHPlanError('dash_final_output_invalid') from None
    input_inodes=[(item.identity[0],item.identity[1]) for item in inputs]
    if target_inode in input_inodes or len(set(input_inodes))!=len(input_inodes):
        raise DASHPlanError('dash_final_descriptor_alias')
    try:target=_descriptor(output_fd,writable=True,output_links=output_links)
    except MediaMergeError as error:raise DASHPlanError('dash_final_output_invalid') from error
    def remaining(cap=None):
        check();left=deadline-time.monotonic()
        if left<=0:raise WorkerError('timeout')
        return min(left,cap) if cap is not None else left
    def target_owned():
        info=os.fstat(output_fd)
        return (info.st_dev,info.st_ino,info.st_nlink)==(target.st_dev,target.st_ino,output_links)
    scripts=[]
    try:
        _revalidate_inputs(video_proof,check);_revalidate_inputs(audio_proof,check)
        video_receipts,video_durations,video_payloads,video_timing=_scan_proof(
            video_proof,backend,remaining,cancel_event)
        audio_receipts,audio_durations,audio_payloads,audio_timing=_scan_proof(
            audio_proof,backend,remaining,cancel_event)
        for name,proof,durations in (('dla-dash-video',video_proof,video_durations),
                                     ('dla-dash-audio',audio_proof,audio_durations)):
            fd=os.memfd_create(name,os.MFD_CLOEXEC);scripts.append(fd)
            body=_concat_script(proof,durations);offset=0
            while offset<len(body):
                check();written=os.write(fd,body[offset:])
                if written<=0:raise DASHPlanError('dash_final_script_failed')
                offset+=written
            os.lseek(fd,0,os.SEEK_SET)
        for item in inputs:os.lseek(item.fd,0,os.SEEK_SET)
        os.lseek(output_fd,0,os.SEEK_SET)
        colour=video_proof.compatibility.track.colour
        argv=[str(backend.ffmpeg),'-hide_banner','-loglevel','error','-nostdin','-y',
            *_concat_input(scripts[0]),*_concat_input(scripts[1]),'-map','0:v:0',
            '-map','1:a:0','-c','copy','-map_metadata','-1','-map_chapters','-1',
            *(['-movflags','+write_colr'] if colour is not None else []),
            '-fs',str(max_output_bytes),'-protocol_whitelist','fd','-fd',str(output_fd),
            '-f','mp4','fd:']
        inherited=tuple(dict.fromkeys((*scripts,*(item.fd for item in inputs),output_fd)))
        run_worker(argv,b'',timeout=remaining(),cancel_event=cancel_event,
                   pass_fds=inherited,max_output=65536)
        _revalidate_inputs(video_proof,check);_revalidate_inputs(audio_proof,check)
        size=os.fstat(output_fd).st_size
        if not 0<size<max_output_bytes:raise DASHPlanError('dash_final_output_limit')
        os.fsync(output_fd)
        probe_fd=os.open(f'/proc/self/fd/{output_fd}',os.O_RDONLY|os.O_CLOEXEC)
        try:
            verify_dash_output_descriptions(
                probe_fd,remaining(30),cancel_event,colour=colour,
                audio_sha256=audio_proof.compatibility.track.codec_sha256)
            duration=video_proof.selection.schedule.presentation_duration
            out_video_payloads=hashlib.sha256();out_video_timing=hashlib.sha256()
            out_audio_payloads=hashlib.sha256();out_audio_timing=hashlib.sha256()
            out_video=_packet_receipt(backend,probe_fd,remaining(30),cancel_event,
                out_video_payloads,out_video_timing,Fraction(0),duration,'v:0')
            out_audio=_packet_receipt(backend,probe_fd,remaining(30),cancel_event,
                out_audio_payloads,out_audio_timing,Fraction(0),duration,'a:0',verify_coverage=True,
                audio_frame_duration=audio_proof.compatibility.track.audio_frame_duration)
        finally:os.close(probe_fd)
        checks=((out_video,video_receipts,out_video_payloads,video_payloads,
                 out_video_timing,video_timing),
                (out_audio,audio_receipts,out_audio_payloads,audio_payloads,
                 out_audio_timing,audio_timing))
        if any(output.packets!=sum(item.packets for item in receipts) or
               output_payload.digest()!=input_payload.digest() or
               output_timing_digest.digest()!=input_timing_digest.digest()
               for output,receipts,output_payload,input_payload,
                   output_timing_digest,input_timing_digest in checks):
            raise DASHPlanError('dash_final_output_mismatch')
        check();written=_identity(os.fstat(output_fd));digest=hashlib.sha256();offset=0
        while offset<size:
            check();chunk=os.pread(output_fd,min(1024*1024,size-offset),offset)
            if not chunk:raise DASHPlanError('dash_final_output_changed')
            digest.update(chunk);offset+=len(chunk)
        if not target_owned() or _identity(os.fstat(output_fd))!=written:
            raise DASHPlanError('dash_final_output_changed')
        return {'bytes':size,'sha256':digest.hexdigest(),'container':'mp4',
                'periods':len(video_bounds),'video_packets':out_video.packets,
                'audio_packets':out_audio.packets,
                'video_payloads_sha256':out_video_payloads.hexdigest(),
                'audio_payloads_sha256':out_audio_payloads.hexdigest(),
                'video_timing_sha256':out_video_timing.hexdigest(),
                'audio_timing_sha256':out_audio_timing.hexdigest(),
                'duration':f'{duration.numerator}/{duration.denominator}',
                'transcoded':False,'published':False}
    except BaseException:
        try:
            if not target_owned():raise DASHPlanError('dash_final_output_cleanup_unsafe')
            os.ftruncate(output_fd,0);os.lseek(output_fd,0,os.SEEK_SET);os.fsync(output_fd)
        except DASHPlanError:raise
        except OSError as error:raise DASHPlanError('dash_final_output_cleanup_failed') from error
        raise
    finally:
        for fd in scripts:os.close(fd)
