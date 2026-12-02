"""Bounded descriptor-only MP4 metadata relocation, without publication.

This validates the relocation envelope, NOT replacement sample/codec semantics.
A trusted metadata preparer must validate those before calling this primitive.
The caller owns a read-only source and a fresh unpublished O_RDWR output opened
through SafeRoot. Neither descriptors nor paths are opened/closed here.
"""
from dataclasses import dataclass
import hashlib
import math
import os
import struct
import time

from .media_merge import _descriptor, MediaMergeError
from .media_mp4 import Box, _Reader
from .media_mp4_tables import MAX_BYTES
from .media_process import WorkerError

CHUNK_BYTES=1024*1024


def _identity(info):
    return info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns


def _fail(code):
    raise MediaMergeError('media_mp4_'+code)


def _arguments(timeout,cancel_event):
    try:valid=type(timeout) in (int,float) and math.isfinite(timeout) and timeout>0
    except OverflowError:valid=False
    if not valid or (cancel_event is not None and not callable(getattr(cancel_event,'is_set',None))):
        _fail('argument_invalid')


@dataclass(frozen=True)
class RelocationSource:
    identity: tuple[int,int,int,int,int]
    movie: Box
    media: tuple[Box,...]


def inspect_relocation_source(fd,*,timeout=30,cancel_event=None):
    """Capture identity BEFORE preparing replacement metadata.

    EOF-sized boxes cannot be appended after without changing their extent.
    Offset-bearing/fragmented or unknown top-level extensions are not accepted
    by this primitive. Nested metadata is the preparer's responsibility.
    """
    _arguments(timeout,cancel_event)
    reader=_Reader(fd,timeout,cancel_event)
    boxes=tuple(reader.boxes(0,reader.size,top=True))
    for box in boxes:
        if (box.kind not in (b'ftyp',b'moov',b'mdat',b'free',b'skip',b'wide') or
                reader.read(box.start,4)==b'\0'*4):
            _fail('relocation_unsupported')
    reader.one(boxes,b'ftyp',optional=True)
    movie=reader.one(boxes,b'moov')
    if movie.end-movie.start>MAX_BYTES:_fail('metadata_limit')
    media=tuple(box for box in boxes if box.kind==b'mdat')
    if not media:_fail('relocation_invalid')
    reader.unchanged()
    return RelocationSource(_identity(reader.original),movie,media)


def _replacement(data):
    if type(data) is not bytes or not 8<=len(data)<=MAX_BYTES:_fail('relocation_invalid')
    size,kind=struct.unpack_from('>I4s',data)
    if size==1:
        if len(data)<16:_fail('relocation_invalid')
        size=struct.unpack_from('>Q',data,8)[0]
    if kind!=b'moov' or size!=len(data):_fail('relocation_invalid')


def relocate_movie(input_fd,output_fd,source,replacement_moov,*,max_output_bytes,
                   timeout=300,cancel_event=None):
    """Copy unchanged media offsets, replace old moov type by free, append moov.

    Read back and hash the entire output, independently verifying retained mdat
    payloads. Returns a receipt only after fsync, stable identities and hashes.
    Ordinary failure truncates only the same singly-linked owned output inode;
    replaced/unlinked/linked-away descriptors are preserved for caller recovery.
    Descriptor positions remain unchanged. No paths are published or unlinked.
    """
    _arguments(timeout,cancel_event);_replacement(replacement_moov)
    if (type(source) is not RelocationSource or type(max_output_bytes) is not int or
            not 1<=max_output_bytes<=(1<<63)-1):_fail('argument_invalid')
    deadline=time.monotonic()+timeout
    def remaining():
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
        left=deadline-time.monotonic()
        if left<=0:raise WorkerError('timeout')
        return left
    actual=inspect_relocation_source(input_fd,timeout=remaining(),cancel_event=cancel_event)
    if actual!=source:_fail('input_changed')
    target=_descriptor(output_fd,writable=True)
    if (target.st_dev,target.st_ino)==source.identity[:2]:_fail('descriptor_alias')
    size=source.identity[2];total=size+len(replacement_moov)
    if total>max_output_bytes:_fail('output_limit')
    def target_owned():
        info=os.fstat(output_fd)
        return (info.st_dev,info.st_ino,info.st_nlink)==(target.st_dev,target.st_ino,1)
    def check_source():
        remaining()
        if _identity(os.fstat(input_fd))!=source.identity:_fail('input_changed')
    def write(data,offset):
        view=memoryview(data)
        while view:
            remaining()
            if not target_owned() or os.fstat(output_fd).st_size!=offset:_fail('output_changed')
            count=os.pwrite(output_fd,view,offset)
            if count<=0:_fail('output_write_failed')
            offset+=count;view=view[count:]
    def media_hash(digest,data,offset,cursor):
        # Extents are ordered, so a large number of mdat boxes does not cause
        # an O(chunks * boxes) scan. Include payloads only, in original order.
        end=offset+len(data)
        while cursor<len(source.media):
            box=source.media[cursor]
            if box.end<=offset:cursor+=1;continue
            if box.payload>=end:break
            left=max(offset,box.payload);right=min(end,box.end)
            if left<right:digest.update(memoryview(data)[left-offset:right-offset])
            if box.end<=end:cursor+=1
            else:break
        return cursor
    try:
        original_hash=hashlib.sha256();expected_hash=hashlib.sha256()
        media_original=hashlib.sha256();cursor=0
        patch_start=source.movie.start+4
        for offset in range(0,size,CHUNK_BYTES):
            check_source()
            count=min(CHUNK_BYTES,size-offset);data=os.pread(input_fd,count,offset)
            if len(data)!=count:_fail('input_changed')
            original_hash.update(data);cursor=media_hash(media_original,data,offset,cursor)
            left=max(offset,patch_start);right=min(offset+count,patch_start+4)
            if left<right:
                changed=bytearray(data)
                changed[left-offset:right-offset]=b'free'[left-patch_start:right-patch_start]
                data=bytes(changed)
            write(data,offset);expected_hash.update(data)
        for offset in range(0,len(replacement_moov),CHUNK_BYTES):
            data=replacement_moov[offset:offset+CHUNK_BYTES]
            write(data,size+offset);expected_hash.update(data)
        check_source()
        if not target_owned() or os.fstat(output_fd).st_size!=total:_fail('output_changed')
        os.fsync(output_fd)
        written=_identity(os.fstat(output_fd))
        verified=hashlib.sha256();media_verified=hashlib.sha256();cursor=0
        for offset in range(0,total,CHUNK_BYTES):
            remaining()
            count=min(CHUNK_BYTES,total-offset);data=os.pread(output_fd,count,offset)
            if len(data)!=count:_fail('output_changed')
            verified.update(data);cursor=media_hash(media_verified,data,offset,cursor)
        check_source()
        if not target_owned() or _identity(os.fstat(output_fd))!=written:_fail('output_changed')
        if verified.digest()!=expected_hash.digest() or media_verified.digest()!=media_original.digest():
            _fail('output_hash_mismatch')
        return {'bytes':total,'sha256':verified.hexdigest(),'source_sha256':original_hash.hexdigest(),
                'media_payloads_sha256':media_verified.hexdigest(),
                'source_identity':source.identity,'output_identity':written,
                'moov_sha256':hashlib.sha256(replacement_moov).hexdigest(),
                'media_offsets_retained':True,'validation':'relocation_envelope_only',
                'published':False}
    except BaseException:
        try:
            if target_owned():os.ftruncate(output_fd,0);os.fsync(output_fd)
        except OSError as error:
            raise MediaMergeError('media_mp4_output_cleanup_failed') from error
        raise
