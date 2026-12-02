"""Balanced local HLS composition with durable ownership callbacks.

Caller supplies SafeRoot, verified resource opener and receipt persistence/cleanup.
Only a constant number of artifact descriptors are open, regardless of group count.
"""
from contextlib import contextmanager
import math
import os
import stat
import time
import uuid

from .media_concat import concat_timelines
from .media_hls_assembly import stage_hls, split_hls_timelines
from .media_merge import MediaMergeError, remux_track
from .media_process import WorkerError


def _identity(info):
    return info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns


@contextmanager
def compose_hls(plan, opener, backend, root, prefix, sizes, *, record, cleanup,
                max_workspace_bytes, timeout=300, cancel_event=None):
    """Yield an owned assembled (parent, name, writable fd, result).

    All completed artifacts are receipted before reuse. On ordinary failure,
    clean verified artifacts only. A crash may retain incomplete unreceipted files;
    the caller's recovery policy must preserve these. Source resources are untouched.
    The workspace ceiling includes retained changed artifacts, not source resources.
    """
    if (type(max_workspace_bytes) is not int or not 1024<=max_workspace_bytes<=2**63-1
            or type(timeout) not in (int,float) or not math.isfinite(timeout) or timeout<=0):
        raise MediaMergeError('media_merge_limit_invalid')
    deadline=time.monotonic()+timeout
    records=[];live={}
    def remaining():
        if cancel_event is not None and cancel_event.is_set():raise WorkerError('cancelled')
        left=deadline-time.monotonic()
        if left<=0:raise WorkerError('timeout')
        return left
    def available():
        remaining()
        capacity=os.fstatvfs(root.fd)
        return min(max_workspace_bytes-sum(r['size'] for r in live.values()),
                   capacity.f_bavail*capacity.f_frsize)
    @contextmanager
    def opened(row,writable=False):
        with root.parent(row['path'],create=False) as (parent,name):
            fd=os.open(name,(os.O_RDWR if writable else os.O_RDONLY)|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=parent)
            try:
                info=os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1
                        or _identity(info)!=tuple(row[k] for k in ('device','inode','size','mtime_ns','ctime_ns'))):
                    raise MediaMergeError('media_timeline_input_changed')
                root.check();yield parent,name,fd
            finally:os.close(fd)
    def create(operation):
        remaining();path=f'{prefix}-{uuid.uuid4().hex}.part'
        with root.parent(path) as (parent,name):
            fd=os.open(name,os.O_CREAT|os.O_EXCL|os.O_RDWR|os.O_NOFOLLOW,0o600,dir_fd=parent)
            original=os.fstat(fd)
            try:
                result=operation(fd,available())
                info=os.fstat(fd)
                if info.st_size!=result['bytes']:raise MediaMergeError('media_timeline_input_changed')
                record(path,fd,result)
                row=dict(zip(('device','inode','size','mtime_ns','ctime_ns'),_identity(info)))
                row.update(path=path,sha256=result['sha256'],result=result)
                records.append(row);live[path]=row
                return row
            except BaseException:
                # Only this still-open, unpublished inode belongs to this operation.
                try:
                    current=os.stat(name,dir_fd=parent,follow_symlinks=False)
                    if (current.st_dev,current.st_ino,current.st_nlink)==(original.st_dev,original.st_ino,1):
                        os.unlink(name,dir_fd=parent);os.fsync(parent)
                except OSError:pass
                raise
            finally:os.close(fd)
    def discard(rows):
        cleanup(rows)
        for row in rows:
            with root.parent(row['path'],create=False) as (parent,name):
                try:os.stat(name,dir_fd=parent,follow_symlinks=False)
                except FileNotFoundError:live.pop(row['path'],None)
    def pair(left,right):
        with opened(left) as (_,_,left_fd),opened(right) as (_,_,right_fd):
            result=create(lambda fd,limit:concat_timelines(backend,left_fd,right_fd,fd,
                max_output_bytes=limit,timeout=remaining(),cancel_event=cancel_event))
        discard((left,right));return result
    try:
        # Binary carry: at most one closed artifact per tree level. Each byte is
        # rewritten O(log n) times; descriptors do not grow with the frontier.
        levels=[]
        for group in split_hls_timelines(plan):
            expected=sum(sizes[s.resource] for s in group.segments)
            if group.segments[0].initialization is not None:
                expected+=sizes[group.segments[0].initialization]
            raw=create(lambda fd,limit:stage_hls(group,opener,fd,max_bytes=min(expected,limit),
                timeout=remaining(),cancel_event=cancel_event))
            with opened(raw) as (_,_,source):
                node=create(lambda fd,limit:remux_track(backend,source,fd,max_output_bytes=limit,normalize_h264=True,
                    timeout=remaining(),cancel_event=cancel_event))
            discard((raw,));level=0
            while level<len(levels) and levels[level] is not None:
                node=pair(levels[level],node);levels[level]=None;level+=1
            if level==len(levels):levels.append(node)
            else:levels[level]=node
        node=None
        for entry in reversed(levels):
            if entry is not None:node=entry if node is None else pair(node,entry)
        with opened(node,writable=True) as (parent,name,fd):
            yield parent,name,fd,node['result']
    finally:
        cleanup(records)
