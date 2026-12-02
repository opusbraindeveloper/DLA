"""Bounded sample-description envelopes and local data-reference binding.

This parses entry boundaries and known audio/video prefixes, not codec bitstreams.
Returned extension offsets reference the supplied immutable stsd payload. Opaque
extensions must still be validated by a codec-aware metadata preparer. No URLs,
paths, network requests, media reads or output mutations are performed here.
"""
from dataclasses import dataclass
import hashlib
import math
import struct
import time

from .media_merge import MediaMergeError
from .media_mp4 import Box
from .media_mp4_tables import MAX_BYTES
from .media_process import WorkerError


def fail(code='description_invalid'):
    raise MediaMergeError('media_mp4_'+code)


@dataclass(frozen=True)
class SampleDescription:
    entry: Box
    data_reference_index: int
    fields_size: int
    audio_version: int | None
    extensions: tuple[Box,...]


@dataclass(frozen=True)
class LocalDescriptions:
    entries: tuple[SampleDescription,...]
    data_reference_count: int
    stsd_sha256: str
    dref_sha256: str


def inspect_local_descriptions(stsd,dref,handler,*,timeout=30,cancel_event=None):
    """Validate declared entry counts and bind every entry to a local url ref.

    Supports visual prefixes and audio v0/v1/v2 prefix extents, including the
    explicitly sized QT v2 extension. Unknown codecs/configuration leaves remain
    opaque, so success is NOT a codec or rewrite approval. Known protection and
    UUID declarations reject; only recognized wave containers are descended.
    """
    try:valid_time=type(timeout) in (int,float) and math.isfinite(timeout) and timeout>0
    except OverflowError:valid_time=False
    if (type(stsd) is not bytes or type(dref) is not bytes or type(handler) is not bytes or
            not valid_time or (cancel_event is not None and not callable(getattr(cancel_event,'is_set',None)))):
        fail('argument_invalid')
    if len(stsd)+len(dref)>MAX_BYTES:fail('metadata_limit')
    if handler not in (b'vide',b'soun'):fail('handler_unsupported')
    deadline=time.monotonic()+timeout;box_count=0
    def check():
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
        if time.monotonic()>=deadline:raise WorkerError('timeout')
    def boxes(data,start,end):
        nonlocal box_count
        while start<end:
            check();box_count+=1
            if box_count>100000:fail('box_limit')
            if end-start<8:fail()
            size,kind=struct.unpack_from('>I4s',data,start);header=8
            if size==1:
                if end-start<16:fail()
                size=struct.unpack_from('>Q',data,start+8)[0];header=16
            if kind==b'uuid':header+=16
            if size<header or size>end-start:fail()
            yield Box(kind,start,start+size,start+header)
            start+=size
    def table(data):
        check()
        if len(data)<8 or data[:4]!=b'\0'*4:fail()
        count=struct.unpack_from('>I',data,4)[0]
        if count>1024:fail('description_limit')
        result=[]
        for entry in boxes(data,8,len(data)):
            if len(result)>=count:fail('description_count_mismatch')
            result.append(entry)
        if len(result)!=count:fail('description_count_mismatch')
        return tuple(result)
    references=table(dref)
    for reference in references:
        check()
        if reference.kind!=b'url ':fail('data_reference_unsupported')
        if reference.end-reference.payload<4:fail()
        full=struct.unpack_from('>I',dref,reference.payload)[0]
        if full>>24 or full&0xfffffe:fail('data_reference_unsupported')
        if not full&1:fail('external_reference_unsupported')
        if reference.end-reference.payload!=4:fail()
    def extensions(start,end,depth=1):
        if depth>8:fail('extension_depth_limit')
        for entry in boxes(stsd,start,end):
            if entry.kind==b'uuid':fail('extension_unsupported')
            if entry.kind in (b'sinf',b'schm',b'schi',b'tenc',b'senc',b'saiz',b'saio',b'pssh'):
                fail('protection_unsupported')
            yield entry
            if entry.kind==b'wave':yield from extensions(entry.payload,entry.end,depth+1)
    result=[]
    for entry in table(stsd):
        check()
        if entry.kind in (b'encv',b'enca',b'enct',b'encs',b'drms',b'drmi'):fail('protection_unsupported')
        if entry.kind==b'uuid':fail('extension_unsupported')
        if entry.end-entry.payload<8:fail()
        if stsd[entry.payload:entry.payload+6]!=b'\0'*6:fail()
        reference=struct.unpack_from('>H',stsd,entry.payload+6)[0]
        if not 1<=reference<=len(references):fail('data_reference_index_invalid')
        audio_version=None
        if handler==b'vide':
            fields=78
        else:
            if entry.end-entry.payload<28:fail()
            audio_version=struct.unpack_from('>H',stsd,entry.payload+8)[0]
            if audio_version not in (0,1,2):fail('audio_entry_version_unsupported')
            fields=(28,44,64)[audio_version]
            if audio_version==2:
                if entry.end-entry.payload<64:fail()
                declared=struct.unpack_from('>I',stsd,entry.payload+28)[0]
                if declared<72:fail()
                fields=declared-8
        if fields>entry.end-entry.payload:fail()
        children=tuple(extensions(entry.payload+fields,entry.end))
        result.append(SampleDescription(entry,reference,fields,audio_version,children))
    check()
    proof=LocalDescriptions(tuple(result),len(references),hashlib.sha256(stsd).hexdigest(),hashlib.sha256(dref).hexdigest())
    check()
    return proof
