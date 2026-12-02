"""Bounded compatibility proof for supported single-track DASH init files."""
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import math
import os
import time

from .media_dash import DASHPlanError
from .media_merge import MediaMergeError
from .media_mp4 import _Reader
from .media_mp4_aac import inspect_aac_elementary_stream
from .media_mp4_descriptions import inspect_local_descriptions
from .media_mp4_esds import inspect_es_configuration
from .media_mp4_extensions import inspect_supported_extensions
from .media_mp4_h264 import inspect_avc_parameter_sets
from .media_mp4_tables import MAX_BYTES
from .media_process import WorkerError


@dataclass(frozen=True)
class DASHInitTrack:
    handler: bytes
    timescale: int
    format: bytes
    stsd_sha256: str
    codec_sha256: str
    colour: bytes | None = None
    audio_frame_duration: Fraction | None = None


@dataclass(frozen=True)
class DASHInitialization:
    sha256: str
    bytes: int
    identity: tuple[int, int, int, int, int]
    track: DASHInitTrack


@dataclass(frozen=True)
class DASHInitializationCompatibility:
    initializations: tuple[DASHInitialization, ...]
    track: DASHInitTrack


def _description(reader, media, handler):
    minf = reader.children(reader.one(media, b'minf'))
    dref = reader.one(reader.children(reader.one(minf, b'dinf')), b'dref')
    stsd = reader.one(reader.children(reader.one(minf, b'stbl')), b'stsd')
    payload = reader.read(stsd.payload, stsd.end - stsd.payload)
    descriptions = inspect_local_descriptions(payload, reader.read(dref.payload, dref.end - dref.payload), handler)
    if len(descriptions.entries) != 1:
        raise DASHPlanError('dash_init_description_count_unsupported')
    policy = inspect_supported_extensions(payload, descriptions, handler)
    return payload, descriptions, policy


def _extension_payload(payload, description, kind):
    return next((payload[box.payload:box.end] for box in description.extensions
                 if box.kind == kind), None)


def _audio_configuration(payload, description):
    config = _extension_payload(payload, description, b'esds')
    return inspect_aac_elementary_stream(config, inspect_es_configuration(config)).configuration


def verify_dash_output_descriptions(fd, timeout, cancel_event, *, colour=None, audio_sha256=None):
    """Check the remux's nclx and AAC configuration against the source proof."""
    if colour is None and audio_sha256 is None:
        return
    reader = _Reader(fd, timeout, cancel_event)
    moov = reader.one(tuple(reader.boxes(0, reader.size, top=True)), b'moov')
    colours, audio_configs = [], []
    for track in reader.children(moov):
        if track.kind != b'trak':
            continue
        media = reader.children(reader.one(reader.children(track), b'mdia'))
        handler = reader.read(reader.one(media, b'hdlr').payload + 8, 4)
        if handler == b'vide' and colour is not None:
            payload, descriptions, _ = _description(reader, media, handler)
            colours.append(_extension_payload(payload, descriptions.entries[0], b'colr'))
        if handler == b'soun' and audio_sha256 is not None:
            payload, descriptions, _ = _description(reader, media, handler)
            audio_configs.append(_audio_configuration(payload, descriptions.entries[0]).sha256)
    reader.unchanged()
    if colour is not None and colours != [colour]:
        raise DASHPlanError('dash_final_colour_changed')
    if audio_sha256 is not None and audio_configs != [audio_sha256]:
        raise DASHPlanError('dash_final_audio_configuration_changed')


def _inspect(fd, timeout, cancel_event):
    reader=_Reader(fd,timeout,cancel_event)
    if not 1<=reader.size<=MAX_BYTES:raise DASHPlanError('dash_init_limit')
    top=tuple(reader.boxes(0,reader.size,top=True))
    if any(box.kind not in (b'ftyp',b'moov',b'free',b'skip') for box in top):
        raise DASHPlanError('dash_init_box_unsupported')
    reader.one(top,b'ftyp');moov=reader.one(top,b'moov');children=reader.children(moov)
    reader.one(children,b'mvex')
    tracks=[box for box in children if box.kind==b'trak']
    if len(tracks)!=1:raise DASHPlanError('dash_init_track_count_unsupported')
    track=reader.children(tracks[0]);media=reader.children(reader.one(track,b'mdia'))
    handler=reader.read(reader.one(media,b'hdlr').payload+8,4)
    if handler not in (b'vide',b'soun'):raise DASHPlanError('dash_init_handler_unsupported')
    timescale=reader.timing(reader.one(media,b'mdhd'))[0].value
    stsd_payload, descriptions, policy = _description(reader, media, handler)
    description=descriptions.entries[0]
    frame_duration = None
    if handler==b'vide':
        config = _extension_payload(stsd_payload, description, b'avcC')
        codec = inspect_avc_parameter_sets(config).sha256
    else:
        configuration = _audio_configuration(stsd_payload, description)
        codec = configuration.sha256
        frame_duration = Fraction(configuration.frame_samples, configuration.sample_rate)
    reader.unchanged()
    digest=hashlib.sha256();offset=0
    while offset<reader.size:
        reader.check();data=os.pread(fd,min(1024*1024,reader.size-offset),offset)
        if not data:raise MediaMergeError('media_mp4_input_changed')
        digest.update(data);offset+=len(data)
    reader.unchanged()
    info=os.fstat(fd)
    identity=(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)
    return DASHInitialization(digest.hexdigest(),reader.size,identity,DASHInitTrack(handler,
        timescale,policy.descriptions[0].format,descriptions.stsd_sha256,codec,
        _extension_payload(stsd_payload, description, b'colr'), frame_duration))


def inspect_dash_initializations(fds, *, timeout=30, cancel_event=None):
    """Require exact supported track metadata across all selected Period inits."""
    try: valid=type(timeout) in (int,float) and math.isfinite(timeout) and timeout>0
    except OverflowError: valid=False
    try:fds=tuple(fds)
    except TypeError:fds=()
    if (not 1<=len(fds)<=128 or not valid or any(type(fd) is not int or fd<0 for fd in fds) or
            (cancel_event is not None and not callable(getattr(cancel_event,'is_set',None)))):
        raise DASHPlanError('dash_init_argument_invalid')
    deadline=time.monotonic()+timeout;result=[]
    for fd in fds:
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
        remaining=deadline-time.monotonic()
        if remaining<=0:raise WorkerError('timeout')
        try:result.append(_inspect(fd,remaining,cancel_event))
        except MediaMergeError as error:
            raise DASHPlanError('dash_init_metadata_invalid') from error
    track=result[0].track
    if any(item.track!=track for item in result[1:]):
        raise DASHPlanError('dash_init_incompatible')
    return DASHInitializationCompatibility(tuple(result),track)
