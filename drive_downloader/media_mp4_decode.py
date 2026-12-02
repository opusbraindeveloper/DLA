"""Supervised full-sample MP4 decode check; no publication or replacement media.

This is a decoder observation, not a proof of specification conformance or a
security sandbox. Callers own a read-only regular FD exclusively during the call.
"""
import hashlib
import math
import os
import time

from .media_merge import MergeBackend, MediaMergeError, _descriptor
from .media_process import WorkerError, run_worker


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def verify_mp4_decode(backend, fd, *, memory_limit_bytes=1024*1024*1024,
                      timeout=300, cancel_event=None):
    """Hash input then decode all audio/video samples with edit lists ignored.

    Fixed argv, MOV demuxer and fd-only input protocol. Strict decoder errors
    fail; null output stores no replacement. Linux RLIMIT_AS is per process,
    not a cumulative descendant limit. No other platform silently bypasses it.
    Success does not establish timing fidelity, all-player compatibility, absence
    of unknown metadata, or equivalence of source and transformed presentations.
    """
    try:
        valid_time=type(timeout) in (int,float) and math.isfinite(timeout) and timeout>0
    except OverflowError:
        valid_time=False
    if (not isinstance(backend,MergeBackend) or not valid_time or
            type(memory_limit_bytes) is not int or not 1<=memory_limit_bytes<=2**63-1 or
            (cancel_event is not None and not callable(getattr(cancel_event,'is_set',None)))):
        raise MediaMergeError('media_mp4_decode_argument_invalid')
    original=_descriptor(fd)
    identity=_identity(original)
    position=os.lseek(fd,0,os.SEEK_CUR)
    deadline=time.monotonic()+timeout

    def remaining():
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
        value=deadline-time.monotonic()
        if value<=0:raise WorkerError('timeout')
        return value

    def unchanged():
        if _identity(os.fstat(fd))!=identity:
            raise MediaMergeError('media_mp4_source_changed')

    digest=hashlib.sha256()
    offset=0
    while offset<original.st_size:
        remaining()
        chunk=os.pread(fd,min(1024*1024,original.st_size-offset),offset)
        if not chunk:raise MediaMergeError('media_mp4_source_changed')
        digest.update(chunk);offset+=len(chunk)
    unchanged()
    argv=[str(backend.ffmpeg),'-hide_banner','-loglevel','error','-nostdin',
          '-xerror','-max_error_rate','0','-abort_on','empty_output+empty_output_stream',
          '-threads','1','-err_detect','explode','-protocol_whitelist','fd',
          '-format_whitelist','mov','-f','mov','-ignore_editlist','1',
          '-enable_drefs','0','-fd',str(fd),'-i','fd:',
          '-map','0:v?','-map','0:a?','-map_metadata','-1','-map_chapters','-1',
          '-threads','1','-filter_threads','1','-filter_complex_threads','1',
          '-fps_mode','passthrough','-f','null','-']
    try:
        os.lseek(fd,0,os.SEEK_SET)
        run_worker(argv,b'',timeout=remaining(),cancel_event=cancel_event,
                   pass_fds=(fd,),max_output=65536,memory_limit_bytes=memory_limit_bytes)
        remaining();unchanged()
    finally:
        # Never move an unrelated descriptor if a caller violated ownership.
        current=os.fstat(fd)
        if (current.st_dev,current.st_ino)==identity[:2]:os.lseek(fd,position,os.SEEK_SET)
    return {'source_sha256':digest.hexdigest(),'source_identity':identity,
            'source_bytes':original.st_size,'decoder':str(backend.ffmpeg),
            'edit_lists_ignored':True,'audio_video_decode_completed':True,
            'memory_limit_bytes':memory_limit_bytes,'memory_limit_scope':'per_process_virtual_address_space',
            'published':False,'replacement_media_created':False,
            'validation':'ffmpeg_decode_observation_not_semantic_certification'}
