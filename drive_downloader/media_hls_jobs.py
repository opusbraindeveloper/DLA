"""Persistent queue execution for finite, unencrypted HLS media playlists."""
from contextlib import contextmanager
import os
import uuid

from .errors import AppError
from .media_discovery import MediaDiscoveryError,MediaDiscoveryHTTPError
from .media_hls import HLSPlanError,HLSReferenceExpired
from .media_hls_assembly import stage_hls,local_resource_opener,split_hls_timelines
from .media_hls_compose import compose_hls
from .media_merge import remux_track,MediaMergeError
from .media_process import WorkerError
from .media_segment_store import SegmentInventory
from .media_segments import SegmentProvider,SegmentReferenceExpired
from .media_segment_verify import verify_remote_segment
from .provider import ProviderTemporaryError
from .storage import SafeRoot


@contextmanager
def assembly_file(root, relative):
    """A new unpublished file; remove only this opened inode on normal exit."""
    with root.parent(relative) as (parent,name):
        fd=os.open(name,os.O_CREAT|os.O_EXCL|os.O_RDWR|os.O_NOFOLLOW,0o600,dir_fd=parent)
        original=os.fstat(fd)
        try:
            yield parent,name,fd
        finally:
            try:
                current=os.stat(name,dir_fd=parent,follow_symlinks=False)
                if (current.st_dev,current.st_ino,current.st_nlink)==(original.st_dev,original.st_ino,1):
                    os.unlink(name,dir_fd=parent);os.fsync(parent)
            except OSError:
                pass
            os.close(fd)


class HLSJobs:
    def _transfer_media_hls(self,job,file,provider):
        from .engine import Interrupted
        class Cancelled:
            def is_set(inner):
                return self.stop.is_set() or self.get(job['id'])['state']!='running'
        cancel=Cancelled();provider.cancel_event=cancel
        self._continue(job['id'])
        if '/' in file['path']:raise AppError('media_invalid')
        with self._hls_failure_policy(file,cancel):
            with SafeRoot(job['destination'],(job['device'],job['inode'])) as root:
                with root.parent(file['path']) as (parent,final):
                    try:os.stat(final,dir_fd=parent,follow_symlinks=False)
                    except FileNotFoundError:pass
                    else:
                        self._transfer(job,file,provider=provider)
                        self._cleanup_hls_resources(root,file['id'])
                        return
                if self.media.merge_backend is None:raise AppError('media_unavailable')
                plan=provider.resolve_hls_plan()
                track_key=provider.tracks[0].format_id
                bindings=self._download_hls_track(job,file,provider,plan,track_key,cancel)
                sizes={reference:row['size'] for row,reference in bindings}
                groups=split_hls_timelines(plan)
                expected=sum(sizes[s.resource] for s in plan.segments)
                expected+=sum(sizes[g.segments[0].initialization] for g in groups
                              if g.segments[0].initialization is not None)
                capacity=os.fstatvfs(root.fd);free=capacity.f_bavail*capacity.f_frsize
                if free < expected*2+16*1024*1024:raise OSError('Espacio insuficiente')
                if len(groups)>1:
                    self._compose_hls_groups(job,file,root,plan,bindings,sizes,expected,free,cancel)
                    self._cleanup_hls_resources(root,file['id'])
                    return
                suffix=uuid.uuid4().hex
                staging=f'.gdd-hls-{file["id"]}/assembly-{suffix}.part'
                output=f'.gdd-hls-output-{file["id"]}-{suffix}.part'
                receipts={}
                opener=local_resource_opener(root,bindings)
                @contextmanager
                def recording(resource):
                    with opener(resource) as pair:
                        info=os.fstat(pair[0])
                        receipts[resource]=(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)
                        yield pair
                with assembly_file(root,staging) as (stage_parent,stage_name,stage_fd):
                    staged_result=stage_hls(plan,recording,stage_fd,
                              max_bytes=expected, cancel_event=cancel)
                    self._record_media_staging(file['id'],staging,stage_fd,staged_result)
                    # stage_hls verified every resource against its local hash.
                    # Persist ownership before publication for crash recovery.
                    with self.db.transaction() as c:
                        for row,reference in bindings:
                            c.execute('INSERT OR REPLACE INTO media_segment_receipts '
                                '(resource_id,device,inode,size,mtime_ns,ctime_ns,sha256) VALUES(?,?,?,?,?,?,?)',
                                (row['id'],*receipts[reference],row['local_hash']))
                    source=os.open(stage_name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=stage_parent)
                    try:
                        opened,named=os.fstat(stage_fd),os.fstat(source)
                        if (opened.st_dev,opened.st_ino)!=(named.st_dev,named.st_ino):
                            raise AppError('transfer_temp_changed')
                        with assembly_file(root,output) as (parent,part,fd):
                            result=remux_track(self.media.merge_backend,source,fd,
                                max_output_bytes=min(expected*2+16*1024*1024,free-expected),cancel_event=cancel)
                            self._continue(job['id'])
                            self._record_media_staging(file['id'],output,fd,result)
                            self.db.execute("UPDATE files SET state='verifying',local_hash=?,size=?,bytes=?,verification='local-assembly' WHERE id=?",
                                (result['sha256'],result['bytes'],result['bytes'],file['id']))
                            self._publish_completed(root,parent,part,file['path'],fd,job,file,
                                'files',file['id'],result['bytes'],'local-assembly')
                    finally:os.close(source)
                self._cleanup_hls_resources(root,file['id'])
    @contextmanager
    def _hls_failure_policy(self,file,cancel):
        from .engine import Interrupted
        try:
            yield
        except (SegmentReferenceExpired,HLSReferenceExpired) as exc:
            if cancel.is_set():raise Interrupted() from None
            if SegmentInventory(self.db).claim_reference_refresh(file['id']):
                raise ProviderTemporaryError(AppError('media_reference_refresh'),retry_after=max(30,exc.retry_after)) from None
            raise AppError('media_reference_refused') from None
        except MediaDiscoveryHTTPError as exc:
            if cancel.is_set():raise Interrupted() from None
            if exc.status in (403,410) and not SegmentInventory(self.db).claim_reference_refresh(file['id']):
                raise AppError('media_reference_refused') from None
            raise ProviderTemporaryError(AppError('media_reference_refresh' if exc.status in (403,410) else 'media_failed'),
                                         retry_after=max(30,exc.retry_after)) from None
        except (WorkerError,MediaDiscoveryError) as exc:
            if cancel.is_set():raise Interrupted() from None
            if exc.code in ('timeout','media_worker_timeout'):
                raise ProviderTemporaryError(AppError('media_timeout'),retry_after=30) from None
            raise AppError('media_failed') from None
        except HLSPlanError as exc:
            if str(exc) in ('hls_manifest_retry','hls_manifest_fetch_failed'):
                raise ProviderTemporaryError(AppError('media_failed'),retry_after=max(30,getattr(exc,'retry_after',30))) from None
            raise AppError('media_invalid') from None
        except MediaMergeError:
            raise AppError('media_invalid') from None

    def _transfer_media_hls_pair(self,job,file,provider):
        class Cancelled:
            def is_set(inner):
                return self.stop.is_set() or self.get(job['id'])['state']!='running'
        with self._hls_failure_policy(file,Cancelled()):
            self._transfer_media_pair(job,file,provider)

    def _download_hls_track(self,job,file,provider,plan,track_key,cancel):
        """Recover one track's resources without publishing or touching other tracks."""
        inventory=SegmentInventory(self.db)
        existing=self.db.rows('SELECT file_id FROM media_segment_plans WHERE file_id=? AND track_key=?',
                              (file['id'],track_key))
        def count_verified_bytes(count):
            with self.guard:
                self.network[job['id']]=self.network.get(job['id'],0)+count
        if existing:
            bindings=inventory.revalidate(file['id'],track_key,plan,
                lambda row,resource:verify_remote_segment(row,resource,provider.client,
                    cancel_event=cancel,on_bytes=count_verified_bytes))
        else:
            bindings=inventory.bind(file['id'],track_key,plan)
        for row,reference in bindings:
            self._continue(job['id'])
            segment=SegmentProvider(row['source_id'],reference,provider.client)
            self._transfer(job,row,provider=segment,table='media_segments',activity_id=file['id'])
            if row['state']!='completed':inventory.reset_reference_refresh(file['id'])
        return inventory.bind(file['id'],track_key,plan)

    @contextmanager
    def _assembled_hls_track(self,job,file,root,plan,bindings,sizes,expected,free,cancel):
        """Yield one verified local track; ownership stays with this context.

        Publication is deliberately caller-owned so paired tracks can be merged
        only after both complete. Source resources survive this context and are
        removed only after the final visible output has been committed.
        """
        receipts={};opener=local_resource_opener(root,bindings)
        @contextmanager
        def recording(resource):
            with opener(resource) as pair:
                info=os.fstat(pair[0])
                receipts[resource]=(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)
                yield pair
        with compose_hls(plan,recording,self.media.merge_backend,root,
                f'.gdd-hls-output-{file["id"]}',sizes,
                record=lambda path,fd,result:self._record_media_staging(file['id'],path,fd,result),
                cleanup=lambda rows:self._cleanup_media_receipt_rows(root,rows),
                max_workspace_bytes=min(expected*4+32*1024*1024,free),cancel_event=cancel) as assembled:
            self._continue(job['id'])
            with self.db.transaction() as c:
                for row,reference in bindings:
                    c.execute('INSERT OR REPLACE INTO media_segment_receipts '
                        '(resource_id,device,inode,size,mtime_ns,ctime_ns,sha256) VALUES(?,?,?,?,?,?,?)',
                        (row['id'],*receipts[reference],row['local_hash']))
            yield assembled

    def _compose_hls_groups(self,job,file,root,plan,bindings,sizes,expected,free,cancel):
        with self._assembled_hls_track(job,file,root,plan,bindings,sizes,expected,free,cancel) as (parent,part,fd,result):
            self.db.execute("UPDATE files SET state='verifying',local_hash=?,size=?,bytes=?,verification='local-assembly' WHERE id=?",
                (result['sha256'],result['bytes'],result['bytes'],file['id']))
            self._publish_completed(root,parent,part,file['path'],fd,job,file,
                'files',file['id'],result['bytes'],'local-assembly')

    def _cleanup_hls_resources(self, root, file_id):
        self._cleanup_segment_resources(root, file_id, 'hls')

    def _cleanup_segment_resources(self, root, file_id, kind):
        """Recover cleanup from durable receipts; retain unknown/changed entries."""
        SegmentInventory(self.db)
        rows=self.db.rows('SELECT s.path,r.* FROM media_segments s '
            'JOIN media_segment_receipts r ON r.resource_id=s.id WHERE s.file_id=?',(file_id,))
        self._cleanup_media_receipt_rows(root,rows)
        staging=self.db.rows('SELECT * FROM media_staging_receipts WHERE file_id=?',(file_id,))
        self._cleanup_media_receipt_rows(root,staging)
        directories={row['path'].rsplit('/',1)[0] for row in rows}
        for directory in (*sorted(directories,reverse=True),f'.gdd-{kind}-{file_id}'):
            try:
                root.check()
                with root.parent(directory,create=False) as (parent,name):
                    os.rmdir(name,dir_fd=parent);os.fsync(parent)
            except OSError:pass
