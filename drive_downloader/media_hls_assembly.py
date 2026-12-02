"""Stage a verified continuous HLS timeline from local descriptors only.

No manifests, URLs or filenames are passed to FFmpeg. Discontinuities and init
changes are handled by media_hls_compose, which invokes this per continuous group.
"""
from contextlib import contextmanager, nullcontext
from dataclasses import replace
import hashlib
import math
import os
import re
import time

from .media_hls import HLSPlanError
from .media_merge import _descriptor
from .media_process import WorkerError
from .media_segment_store import SegmentInventory


def split_hls_timelines(plan):
    """Partition a validated plan into consecutive continuous timelines."""
    _, order, _ = SegmentInventory._layout(plan)
    segments = plan.segments
    groups = []
    start = 0
    for index in range(1, len(segments)):
        if (order[index][2], order[index][4]) != (order[index - 1][2], order[index - 1][4]):
            groups.append(replace(plan, segments=segments[start:index]))
            start = index
    groups.append(replace(plan, segments=segments[start:]))
    return tuple(groups)


def local_resource_opener(root, bindings):
    """Open one completed inventory resource at a time relative to SafeRoot."""
    rows = {resource:row for row,resource in bindings}
    @contextmanager
    def open_resource(resource):
        row = rows.get(resource)
        if row is None or row['state'] != 'completed' or not row['local_hash']:
            raise HLSPlanError('hls_assembly_resource_missing')
        with root.parent(row['path'],create=False) as (parent,name):
            fd = os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=parent)
            try:
                root.check()
                yield fd,row['local_hash']
            finally:
                os.close(fd)
    return open_resource


def stage_hls(plan, descriptors, output_fd, *, max_bytes, timeout=300, cancel_event=None):
    """Stage one continuous HLS group without changing presentation semantics."""
    resources,order,_ = SegmentInventory._layout(plan)
    if len({row[2] for row in order}) != 1 or len({row[4] for row in order}) != 1:
        raise HLSPlanError('hls_discontinuous_assembly_pending')
    sequence = ([resources[order[0][4]]] if order[0][4] is not None else [])
    sequence += [resources[row[3]] for row in order]
    return stage_resource_sequence(sequence,descriptors,output_fd,max_bytes=max_bytes,
                                   timeout=timeout,cancel_event=cancel_event)


def stage_resource_sequence(sequence, descriptors, output_fd, *, max_bytes, timeout=300,
                            cancel_event=None, error=HLSPlanError, output_links=1):
    """Stage ordered local resources with bounded FDs, hashes and inode checks."""
    if (type(max_bytes) is not int or not 0 < max_bytes <= 2**63-1
            or type(timeout) not in (int,float) or not math.isfinite(timeout) or timeout <= 0):
        raise error('hls_assembly_limit_invalid')
    deadline=time.monotonic()+timeout
    def check():
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
        if time.monotonic()>=deadline:raise WorkerError('timeout')
    check()
    if not isinstance(sequence,(tuple,list)) or not 0<len(sequence)<=20000:
        raise error('hls_assembly_limit_invalid')
    resources=list(dict.fromkeys(sequence))
    target = _descriptor(output_fd,writable=True,output_links=output_links)
    def identity(info):
        return info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns
    def opened(resource):
        check()
        if callable(descriptors):return descriptors(resource)
        if resource not in descriptors:raise error('hls_assembly_resource_missing')
        return nullcontext(descriptors[resource])
    inputs = {}
    for resource in resources:
        with opened(resource) as (fd,digest):
            info = _descriptor(fd)
            if ((info.st_dev,info.st_ino)==(target.st_dev,target.st_ino)
                    or not isinstance(digest,str) or not re.fullmatch(r'[0-9a-f]{64}',digest)
                    or (resource.length is not None and resource.length != info.st_size)):
                raise error('hls_assembly_resource_invalid')
            inputs[resource]=(digest,info)
    total = sum(inputs[r][1].st_size for r in sequence)
    if total > max_bytes:raise error('hls_assembly_limit_exceeded')
    result_hash=hashlib.sha256()
    try:
        os.lseek(output_fd,0,os.SEEK_SET)
        for resource in sequence:
            expected,original = inputs[resource]
            with opened(resource) as (fd,receipt):
                if receipt != expected or identity(_descriptor(fd)) != identity(original):
                    raise error('hls_assembly_resource_changed')
                digest=hashlib.sha256();offset=0
                while offset < original.st_size:
                    check()
                    chunk=os.pread(fd,min(1024*1024,original.st_size-offset),offset)
                    if not chunk:raise error('hls_assembly_resource_changed')
                    digest.update(chunk);result_hash.update(chunk);offset+=len(chunk)
                    view=memoryview(chunk)
                    while view:
                        check();written=os.write(output_fd,view);view=view[written:]
                if digest.hexdigest()!=expected or identity(os.fstat(fd))!=identity(original):
                    raise error('hls_assembly_resource_changed')
        check();os.fsync(output_fd)
        return {'bytes':total,'sha256':result_hash.hexdigest()}
    except BaseException:
        os.ftruncate(output_fd,0);os.lseek(output_fd,0,os.SEEK_SET)
        raise
