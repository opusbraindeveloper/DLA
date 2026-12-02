"""Local descriptor-only stream-copy assembly; no network protocols or transcoding.

Executables and descriptors are application-owned, never supplied by providers.
The engine must open a new unpublished output through SafeRoot. This module does
not publish files or configure a host FFmpeg automatically. POSIX supervision is
not an OS sandbox; binary provenance/licensing and platform support are separate.
"""
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import time

from .media_process import WorkerError, run_worker


class MediaMergeError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class MergeBackend:
    ffmpeg: Path
    ffprobe: Path

    def __post_init__(self):
        for path in (self.ffmpeg, self.ffprobe):
            if not isinstance(path, Path) or not path.is_absolute():
                raise MediaMergeError('media_merge_backend_invalid')


INPUT_FORMATS = 'mov,matroska,webm,mpegts,ogg,mp3,aac,flac,wav'


def _descriptor(fd, writable=False, *, output_links=1):
    import fcntl

    if type(fd) is not int or fd < 3:
        raise MediaMergeError('media_merge_descriptor_invalid')
    try:
        info = os.fstat(fd)
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        access = flags & os.O_ACCMODE
        if (not stat.S_ISREG(info.st_mode) or
                (writable and (access != os.O_RDWR or output_links not in (0, 1)
                               or info.st_nlink != output_links
                               or info.st_size != 0 or flags & os.O_APPEND)) or
                (not writable and (access != os.O_RDONLY or info.st_size <= 0))):
            raise MediaMergeError('media_merge_descriptor_invalid')
    except OSError:
        raise MediaMergeError('media_merge_descriptor_invalid') from None
    return info


def _input(fd):
    return ['-protocol_whitelist', 'fd', '-format_whitelist', INPUT_FORMATS, '-fd', str(fd), '-i', 'fd:']


def probe_tracks(backend, fd, *, timeout=30, cancel_event=None):
    _descriptor(fd)
    os.lseek(fd, 0, os.SEEK_SET)
    argv = [str(backend.ffprobe), '-v', 'error', *_input(fd),
            '-show_entries', 'stream=codec_type,codec_name', '-of', 'json']
    raw = run_worker(argv, b'', timeout=timeout, cancel_event=cancel_event, pass_fds=(fd,), max_output=65536)
    try:
        result = json.loads(raw)
        streams = result['streams']
        if (not isinstance(streams, list) or not streams or len(streams) > 16 or
                any(not isinstance(s, dict) or not isinstance(s.get('codec_name'), str) or
                    s.get('codec_type') not in ('audio', 'video') for s in streams)):
            raise ValueError()
        return [(s['codec_type'], s['codec_name']) for s in streams]
    except (ValueError, KeyError, TypeError):
        raise MediaMergeError('media_merge_probe_invalid') from None


def merge_tracks(backend, video_fd, audio_fd, output_fd, *, container='matroska',
                 max_output_bytes, timeout=300, cancel_event=None):
    if not isinstance(backend, MergeBackend) or container not in ('matroska', 'mp4', 'webm'):
        raise MediaMergeError('media_merge_configuration_invalid')
    if type(max_output_bytes) is not int or not 1024 <= max_output_bytes <= 2**63-1:
        raise MediaMergeError('media_merge_limit_invalid')
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise MediaMergeError('media_merge_limit_invalid')
    deadline = time.monotonic() + timeout
    def remaining(cap=None):
        left = deadline - time.monotonic()
        if left <= 0:
            raise WorkerError('timeout')
        return min(left, cap) if cap is not None else left
    infos = [_descriptor(video_fd), _descriptor(audio_fd), _descriptor(output_fd, writable=True)]
    if len({(s.st_dev, s.st_ino) for s in infos}) != 3:
        raise MediaMergeError('media_merge_descriptor_alias')
    try:
        video = probe_tracks(backend, video_fd, timeout=remaining(30), cancel_event=cancel_event)
        audio = probe_tracks(backend, audio_fd, timeout=remaining(30), cancel_event=cancel_event)
        if len(video) != 1 or video[0][0] != 'video' or len(audio) != 1 or audio[0][0] != 'audio':
            raise MediaMergeError('media_merge_tracks_invalid')
        for fd in (video_fd, audio_fd, output_fd):
            os.lseek(fd, 0, os.SEEK_SET)
        argv = [str(backend.ffmpeg), '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
                *_input(video_fd), *_input(audio_fd), '-map', '0:v:0', '-map', '1:a:0',
                '-c', 'copy', '-map_metadata', '-1', '-map_chapters', '-1',
                '-fs', str(max_output_bytes), '-protocol_whitelist', 'fd',
                '-fd', str(output_fd), '-f', container, 'fd:']
        run_worker(argv, b'', timeout=remaining(), cancel_event=cancel_event,
                   pass_fds=(video_fd, audio_fd, output_fd), max_output=65536)
        size = os.fstat(output_fd).st_size
        # FFmpeg's -fs can finish successfully at its limit. Such output must
        # never be accepted as a complete assembly.
        if not 0 < size < max_output_bytes:
            raise MediaMergeError('media_merge_output_limit')
        os.fsync(output_fd)
        os.lseek(output_fd, 0, os.SEEK_SET)
        digest = hashlib.sha256()
        while chunk := os.read(output_fd, 1024 * 1024):
            remaining()
            if cancel_event is not None and cancel_event.is_set():
                raise WorkerError('cancelled')
            digest.update(chunk)
        return {'bytes': size, 'sha256': digest.hexdigest(), 'container': container,
                'video_codec': video[0][1], 'audio_codec': audio[0][1], 'transcoded': False}
    except BaseException:
        os.ftruncate(output_fd, 0)
        os.lseek(output_fd, 0, os.SEEK_SET)
        raise


def remux_track(backend, input_fd, output_fd, *, container='matroska',
                max_output_bytes, timeout=300, cancel_event=None, normalize_h264=False):
    """Copy one local, continuous stream to a container, preserving its tracks."""
    if (not isinstance(backend,MergeBackend) or container not in ('matroska','mp4','webm')
            or type(normalize_h264) is not bool):
        raise MediaMergeError('media_merge_configuration_invalid')
    if (type(max_output_bytes) is not int or not 1024 <= max_output_bytes <= 2**63-1
            or type(timeout) not in (int,float) or not math.isfinite(timeout) or timeout <= 0):
        raise MediaMergeError('media_merge_limit_invalid')
    source,target = _descriptor(input_fd),_descriptor(output_fd,writable=True)
    if (source.st_dev,source.st_ino) == (target.st_dev,target.st_ino):
        raise MediaMergeError('media_merge_descriptor_alias')
    deadline = time.monotonic()+timeout
    def remaining():
        if cancel_event is not None and cancel_event.is_set():
            raise WorkerError('cancelled')
        value = deadline-time.monotonic()
        if value <= 0:raise WorkerError('timeout')
        return value
    try:
        tracks = probe_tracks(backend,input_fd,timeout=min(30,remaining()),cancel_event=cancel_event)
        if len(tracks)>2 or len({kind for kind,codec in tracks}) != len(tracks):
            raise MediaMergeError('media_merge_tracks_invalid')
        os.lseek(input_fd,0,os.SEEK_SET)
        os.lseek(output_fd,0,os.SEEK_SET)
        # Re-serialize H.264 parameter sets to remove Annex-B trailing padding.
        # Fixed filter, no metadata overrides, no decode/re-encode.
        normalization=['-bsf:v','h264_metadata'] if normalize_h264 and ('video','h264') in tracks else []
        argv = [str(backend.ffmpeg),'-hide_banner','-loglevel','error','-nostdin','-y',
                *_input(input_fd),'-map','0:v:0?','-map','0:a:0?','-c','copy',*normalization,
                '-map_metadata','-1','-map_chapters','-1','-fs',str(max_output_bytes),
                '-protocol_whitelist','fd','-fd',str(output_fd),'-f',container,'fd:']
        run_worker(argv,b'',timeout=remaining(),cancel_event=cancel_event,
                   pass_fds=(input_fd,output_fd),max_output=65536)
        size = os.fstat(output_fd).st_size
        if not 0 < size < max_output_bytes:
            raise MediaMergeError('media_merge_output_limit')
        os.fsync(output_fd);os.lseek(output_fd,0,os.SEEK_SET)
        digest=hashlib.sha256()
        while chunk := os.read(output_fd,1024*1024):
            remaining();digest.update(chunk)
        return {'bytes':size,'sha256':digest.hexdigest(),'container':container,
                'tracks':tracks,'transcoded':False}
    except BaseException:
        os.ftruncate(output_fd,0);os.lseek(output_fd,0,os.SEEK_SET)
        raise
