"""Atomic draft activation and private immutable bindings for durable media jobs."""
import json
import os
import re
import time
import uuid
from contextlib import nullcontext

from .errors import AppError
from .media_catalog import MediaItem, MediaSelection
from .media_provider import DirectMediaProvider
from .media_service import translated
from .storage import SafeRoot, safe_name
from .media_hls_jobs import HLSJobs
from .media_dash_jobs import DASHJobs


class MediaJobs(HLSJobs, DASHJobs):
    def _init_media_jobs(self):
        self.db.execute('''CREATE TABLE IF NOT EXISTS media_jobs (
            job_id TEXT PRIMARY KEY, draft_id TEXT NOT NULL, revision INTEGER NOT NULL,
            source TEXT NOT NULL, catalog TEXT NOT NULL, selection TEXT NOT NULL,
            UNIQUE(draft_id, revision))''')
        self.db.execute('''CREATE TABLE IF NOT EXISTS media_tracks (
            id INTEGER PRIMARY KEY CHECK(id<0), file_id INTEGER NOT NULL,
            ordinal INTEGER NOT NULL, source_id TEXT NOT NULL, path TEXT NOT NULL,
            size INTEGER, md5 TEXT, bytes INTEGER NOT NULL DEFAULT 0,
            etag TEXT, prefix_hash TEXT, local_hash TEXT, verification TEXT,
            remote_modified TEXT, error TEXT, state TEXT NOT NULL DEFAULT 'pending',
            UNIQUE(file_id,ordinal))''')
        # Additive cleanup receipts: older schema-6 jobs without these retain
        # their staging rather than guessing ownership from a matching name.
        self.db.execute('''CREATE TABLE IF NOT EXISTS media_track_receipts (
            track_id INTEGER PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL,
            size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL,
            sha256 TEXT NOT NULL)''')
        self.db.execute('''CREATE TABLE IF NOT EXISTS media_staging_receipts (
            file_id INTEGER NOT NULL, path TEXT NOT NULL, device INTEGER NOT NULL,
            inode INTEGER NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
            ctime_ns INTEGER NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(file_id,path))''')
        # Independently revalidated activation, shared by admission and dispatch.
        self.db.execute('''CREATE TABLE IF NOT EXISTS media_dash_video_jobs (
            job_id TEXT PRIMARY KEY, evidence TEXT NOT NULL)''')
        if self.media.merge_backend is not None:
            from .media_merge import MergeBackend
            if not isinstance(self.media.merge_backend, MergeBackend):
                raise ValueError('Trusted MergeBackend configuration required')
        if hasattr(self.provider, 'media_factory'):
            self.provider.media_factory = self._media_provider
            self.media.activation = self.activate_media

    def _media_provider(self, source):
        dash = self.db.rows('SELECT 1 FROM media_dash_video_jobs WHERE job_id=?',
                            (source[6:],))
        if dash:
            raise AppError('media_dash_activation_required')
        rows = self.db.rows('SELECT * FROM media_jobs WHERE job_id=?', (source[6:],))
        if not rows:
            raise AppError('media_invalid')
        row = rows[0]
        try:
            provider = DirectMediaProvider(row['source'], MediaItem.from_dict(json.loads(row['catalog'])),
                MediaSelection.from_dict(json.loads(row['selection'])), self.media.backend,
                self.provider.http_client, cancel_event=self.stop, allow_pair=True, allow_hls=True)
        except (ValueError, TypeError, RecursionError):
            raise AppError('media_invalid') from None
        provider.source = source
        return provider

    def _media_redownload_recipe(self, job):
        if not self.media.capabilities()['transfers']:
            return None
        dash = self._dash_job(job)
        if dash:
            if self.media.dash_video_gate is None or not (self.dash_video_queue or self.media.dash_remote):
                return None
            try:
                fingerprint = json.loads(dash['evidence'])['fingerprint']
            except (TypeError, KeyError, ValueError, RecursionError):
                return None
            if not isinstance(fingerprint, str) or not re.fullmatch('[0-9a-f]{64}', fingerprint):
                return None
            # The regular DASH worker revalidates the existing activation
            # and opens a fresh supervised lease before transferring bytes.
            return 'dash-video:' + fingerprint, None, ()
        try:
            provider = self._media_provider(job['source'])
        except (ValueError, RuntimeError):
            return None
        if (provider.segmented or provider.paired) and self.media.merge_backend is None:
            return None
        return provider.identity, provider.size, provider.tracks if provider.paired else ()

    @staticmethod
    def _insert_media_tracks(connection, file_id, tracks):
        for ordinal, fmt in enumerate(tracks):
            connection.execute('INSERT INTO media_tracks(id,file_id,ordinal,source_id,path,size) VALUES(?,?,?,?,?,?)',
                               (-(file_id * 2 + ordinal + 1), file_id, ordinal, fmt.format_id,
                                f'.gdd-media-{file_id}/track-{ordinal}', fmt.size))

    @translated
    def activate_media(self, key, expected_revision, destination,
                       dash_activation_token=None):
        """Create a ready job; starting it remains an explicit queue action.

        DB state, inventory, immutable binding and schema barrier commit together.
        A pre-activation backup is retained before raising the schema barrier
        (5 for direct files, 6 for pairs). An abrupt death can leave an empty
        uniquely named directory; it cannot schedule an unbound job.
        """
        store = self.media_drafts
        key = store._key(key)
        store._revision(expected_revision)
        if not isinstance(destination, str) or not os.path.isabs(os.path.expanduser(destination)):
            raise AppError('destination_absolute')
        destination = os.path.abspath(os.path.expanduser(destination))
        # Classification is only advisory here.  The draft is read again under
        # the activation transaction and a disagreement fails closed.
        with self.media._store_lock, self.db.mutex:
            preliminary_row = store._row(self.db.conn, key, expected_revision)
            preliminary = store._public(preliminary_row)
            preliminary_catalog = MediaItem.from_dict(preliminary['catalog'])
            preliminary_selection = MediaSelection.from_dict(
                preliminary['selection']) if preliminary['selection'] else None
            preliminary_dash = bool(preliminary_selection and any(
                item.delivery == 'dash'
                for item in preliminary_selection.resolve(preliminary_catalog)))
        if preliminary_dash:
            self.media._begin_dash_operation()
        try:
            remote_verified = remote_source = None
            if preliminary_dash and self.media.dash_remote:
                remote_source = preliminary_row['source']
                # Supervised network work must not hold the scheduler or DB locks.
                remote_verified = self.media.validate_dash_activation(
                    key, expected_revision, dash_activation_token,
                    preliminary_catalog, preliminary_selection, source=remote_source)
            return self._activate_media_locked(
                key, expected_revision, destination, dash_activation_token,
                preliminary_dash, remote_verified, remote_source)
        finally:
            if preliminary_dash:
                self.media._end_dash_operation()

    def _activate_media_locked(self, key, expected_revision, destination,
                               dash_activation_token, preliminary_dash,
                               remote_verified=None, remote_source=None):
        store = self.media_drafts
        with self.guard, self.media._store_lock, self.db.mutex:
            self.media._check_open()
            if self.media.backend is None or not hasattr(self.provider, 'media_factory'):
                raise AppError('media_unavailable')
            row = store._row(self.db.conn, key, expected_revision)
            public = store._public(row)
            if public['status'] != 'selected':
                raise AppError('media_invalid')
            catalog = MediaItem.from_dict(public['catalog'])
            selection = MediaSelection.from_dict(public['selection'])
            chosen = selection.resolve(catalog)
            is_dash = any(item.delivery == 'dash' for item in chosen)
            if is_dash != preliminary_dash:
                raise AppError('media_conflict')
            if remote_verified is not None and row['source'] != remote_source:
                raise AppError('media_conflict')
            saved = self.db.rows('SELECT jobs.* FROM jobs JOIN media_jobs ON jobs.id=media_jobs.job_id '
                                'WHERE draft_id=? AND media_jobs.revision=?', (key, expected_revision))
            if saved:
                if os.path.dirname(saved[0]['destination']) != destination:
                    raise AppError('media_conflict')
                if is_dash:
                    verified = remote_verified or self.media.validate_dash_activation(
                        key, expected_revision, dash_activation_token,
                        catalog, selection)
                    with self.media._dash_commit_boundary():
                        binding = self.db.rows(
                            'SELECT evidence FROM media_dash_video_jobs WHERE job_id=?',
                            (saved[0]['id'],))
                        expected = {'schema_version': 1,
                                    'fingerprint': verified.fingerprint,
                                    'capability': verified.capability}
                        try:
                            persisted = json.loads(binding[0]['evidence'])
                        except (IndexError, KeyError, TypeError, ValueError):
                            raise AppError('media_dash_evidence_stale') from None
                        if persisted != expected:
                            raise AppError('media_dash_evidence_stale')
                        return dict(saved[0], activation_accepted=True)
                elif dash_activation_token is not None:
                    raise AppError('media_dash_activation_required')
                return saved[0]
            if len(self.db.rows('SELECT id FROM jobs')) >= 100:
                raise AppError('project_limit')
            verified = None
            if is_dash:
                verified = remote_verified or self.media.validate_dash_activation(
                    key, expected_revision, dash_activation_token,
                    catalog, selection)
                name = safe_name(catalog.title + '.mp4')
                identity = 'dash-video:' + verified.fingerprint
                size = None
                required_schema = 9
                paired = False
            else:
                if dash_activation_token is not None:
                    raise AppError('media_dash_activation_required')
                provider = DirectMediaProvider(
                    row['source'], catalog, selection, self.media.backend,
                    self.provider.http_client, cancel_event=self.stop,
                    allow_pair=True, allow_hls=True)
                if (provider.paired or provider.segmented) and self.media.merge_backend is None:
                    raise AppError('media_unavailable')
                required_schema = (8 if provider.paired and provider.has_hls
                                   else 7 if provider.segmented
                                   else 6 if provider.paired else 5)
                name, identity, size = provider.name, provider.identity, provider.size
                paired = provider.paired
            previous_schema = self.db.conn.execute('PRAGMA user_version').fetchone()[0]
            if previous_schema < required_schema:
                self.db.backup(self.db.path.with_name(self.db.path.name + f'.pre-media-v{previous_schema}-{time.time_ns()}.bak'))
            ident = uuid.uuid4().hex
            child = 'DLA-' + ident[:12]
            with SafeRoot(destination) as base:
                os.mkdir(child, mode=0o700, dir_fd=base.fd)
                target = os.path.join(destination, child)
                try:
                    with SafeRoot(target) as root:
                        device, inode = root.identity
                    boundary = (self.media._dash_commit_boundary()
                                if verified is not None else nullcontext())
                    with boundary:
                        with self.db.transaction() as c:
                            # Guard and store lock prevent concurrent draft changes.
                            store._row(c, key, expected_revision)
                            c.execute(f'PRAGMA user_version={max(previous_schema, required_schema)}')
                            c.execute('''INSERT INTO jobs(id,source,name,destination,device,inode,state,concurrency,
                                index_complete,created,last_indexed_at) VALUES(?,?,?,?,?,?,'ready',1,1,?,?)''',
                                (ident, 'media:' + ident, name, target, device, inode, time.time(), time.time()))
                            c.execute('INSERT INTO media_jobs VALUES(?,?,?,?,?,?)',
                                (ident, key, expected_revision, row['source'], row['catalog'], row['selection']))
                            if verified is not None:
                                evidence = json.dumps(
                                    {'schema_version': 1,
                                     'fingerprint': verified.fingerprint,
                                     'capability': verified.capability},
                                    sort_keys=True, separators=(',', ':'))
                                c.execute('INSERT INTO media_dash_video_jobs VALUES(?,?)',
                                          (ident, evidence))
                            c.execute('''INSERT INTO folders(job_id,source_id,path,path_key,state,seen_revision)
                                VALUES(?,?,'','','completed',1)''', (ident, identity))
                            cursor = c.execute('''INSERT INTO files(job_id,source_id,path,path_key,size,source_parent,source_name,
                                seen_revision,source_status) VALUES(?,?,?,?,?,?,?,1,'present')''',
                                (ident, identity, name, name.casefold(), size,
                                 identity, name))
                            if paired:
                                self._insert_media_tracks(c, cursor.lastrowid, provider.tracks)
                        result = self.get(ident)
                        if verified is not None:
                            return dict(result, activation_accepted=True)
                except BaseException:
                    # Never recursively remove contents or follow a substituted link.
                    try:
                        os.rmdir(child, dir_fd=base.fd)
                    except OSError:
                        pass
                    raise
            return self.get(ident)

    def _transfer_media_pair(self, job, file, provider):
        """Recover private tracks, assemble locally, publish one visible output."""
        import hashlib
        import stat
        from contextlib import ExitStack
        from .engine import Interrupted, TransferError
        from .media_merge import merge_tracks, MediaMergeError
        from .media_process import WorkerError

        class Cancelled:
            def is_set(inner):
                return self.stop.is_set() or self.get(job['id'])['state'] != 'running'
        cancel = Cancelled()
        provider.cancel_event = cancel
        self._continue(job['id'])
        with SafeRoot(job['destination'], (job['device'], job['inode'])) as root:
            with root.parent(file['path']) as (parent, final):
                try:
                    os.stat(final, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    # Recover a crash after publication using the same receipt
                    # verification as every other transfer; never overwrite.
                    self._transfer(job, file, provider=provider)
                    self._cleanup_media_tracks(root, file['id'])
                    if provider.has_hls:self._cleanup_hls_resources(root,file['id'])
                    return
            if self.media.merge_backend is None:
                raise AppError('media_unavailable')
            tracks = self.db.rows('SELECT * FROM media_tracks WHERE file_id=? ORDER BY ordinal', (file['id'],))
            if len(tracks) != 2 or [t['source_id'] for t in tracks] != [f.format_id for f in provider.tracks]:
                raise AppError('media_invalid')
            for track,fmt in zip(tracks,provider.tracks):
                if fmt.delivery == 'direct':
                    self._transfer(job, track, provider=provider.track_provider(track['source_id']),
                                   table='media_tracks', activity_id=file['id'])
            self._continue(job['id'])
            tracks = self.db.rows('SELECT * FROM media_tracks WHERE file_id=? ORDER BY ordinal', (file['id'],))
            with ExitStack() as stack:
                descriptors = []
                for track,fmt in zip(tracks,provider.tracks):
                    if fmt.delivery == 'hls':
                        from .media_hls_assembly import split_hls_timelines
                        plan=provider.resolve_hls_plan(fmt.format_id)
                        bindings=self._download_hls_track(job,file,provider,plan,fmt.format_id,cancel)
                        sizes={reference:row['size'] for row,reference in bindings}
                        groups=split_hls_timelines(plan)
                        expected=sum(sizes[segment.resource] for segment in plan.segments)
                        expected+=sum(sizes[group.segments[0].initialization] for group in groups
                                      if group.segments[0].initialization is not None)
                        capacity=os.fstatvfs(root.fd)
                        free=capacity.f_bavail*capacity.f_frsize
                        if free<expected*2+16*1024*1024:raise OSError('Espacio insuficiente')
                        _,name,staged_fd,result=stack.enter_context(self._assembled_hls_track(
                            job,file,root,plan,bindings,sizes,expected,free,cancel))
                        track=dict(track,path=name,local_hash=result['sha256'])
                        staged_identity=self._media_track_identity(os.fstat(staged_fd))
                    parent, name = stack.enter_context(root.parent(track['path'], create=False))
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                    stack.callback(os.close, fd)
                    info = os.fstat(fd)
                    if fmt.delivery == 'hls' and self._media_track_identity(info)!=staged_identity:
                        raise TransferError(AppError('transfer_temp_changed'))
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise TransferError(AppError('transfer_temp_unsafe'))
                    digest = hashlib.sha256()
                    while chunk := os.read(fd, 1024*1024):
                        self._continue(job['id']); digest.update(chunk)
                    if digest.hexdigest() != track['local_hash']:
                        raise TransferError(AppError('transfer_target_exists'))
                    descriptors.append(fd)
                    after = os.fstat(fd)
                    if self._media_track_identity(after) != self._media_track_identity(info):
                        raise TransferError(AppError('transfer_final_changed'))
                    if fmt.delivery == 'direct':
                        self.db.execute('INSERT OR REPLACE INTO media_track_receipts '
                            '(track_id,device,inode,size,mtime_ns,ctime_ns,sha256) VALUES (?,?,?,?,?,?,?)',
                            (track['id'], *self._media_track_identity(info), track['local_hash']))
                parent, final = stack.enter_context(root.parent(file['path']))
                part = '.gdd-' + str(file['id']) + '.part'
                output = os.open(part, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
                stack.callback(os.close, output)
                info = os.fstat(output)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise TransferError(AppError('transfer_temp_unsafe'))
                os.ftruncate(output, 0)
                capacity = os.fstatvfs(output)
                free = capacity.f_bavail * capacity.f_frsize
                input_size = sum(os.fstat(fd).st_size for fd in descriptors)
                if free < input_size + 16*1024*1024:
                    raise OSError('Espacio insuficiente')
                try:
                    result = merge_tracks(self.media.merge_backend, *descriptors, output,
                        max_output_bytes=min(input_size*2+16*1024*1024, free-1024*1024), cancel_event=cancel)
                except WorkerError as exc:
                    if cancel.is_set():
                        raise Interrupted() from None
                    raise TransferError(AppError('media_timeout' if exc.code == 'timeout' else 'media_failed'),
                                        retry=exc.code == 'timeout') from None
                except MediaMergeError:
                    raise AppError('media_invalid') from None
                self.db.execute("UPDATE files SET state='verifying',local_hash=?,size=?,bytes=?,verification='local-assembly' WHERE id=?",
                                (result['sha256'], result['bytes'], result['bytes'], file['id']))
                self._publish_completed(root, parent, part, final, output, job, file,
                                        'files', file['id'], result['bytes'], 'local-assembly')
                self._cleanup_media_tracks(root, file['id'])
            if provider.has_hls:self._cleanup_hls_resources(root,file['id'])

    @staticmethod
    def _media_track_identity(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def _cleanup_media_tracks(self, root, file_id):
        """Best-effort cleanup after publication, requiring a durable receipt.

        Unknown or changed entries are retained; never recursively delete the
        private directory. Cleanup errors cannot invalidate a published output.
        """
        rows = self.db.rows('SELECT t.path,r.* FROM media_tracks t '
            'JOIN media_track_receipts r ON r.track_id=t.id WHERE t.file_id=?', (file_id,))
        self._cleanup_media_receipt_rows(root,rows)
        try:
            root.check()
            os.rmdir(f'.gdd-media-{file_id}', dir_fd=root.fd)
            os.fsync(root.fd)
        except OSError:
            pass

    def _cleanup_media_receipt_rows(self, root, rows):
        """Remove only regular, single-link files matching persisted identity/hash."""
        import hashlib
        import stat
        for row in rows:
            expected = tuple(row[k] for k in ('device','inode','size','mtime_ns','ctime_ns'))
            try:
                with root.parent(row['path'], create=False) as (parent, name):
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                    try:
                        info = os.fstat(fd)
                        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                                or self._media_track_identity(info) != expected):
                            continue
                        digest = hashlib.sha256()
                        while chunk := os.read(fd, 1024*1024):
                            if self.stop.is_set():
                                return
                            digest.update(chunk)
                        if digest.hexdigest() != row['sha256']:
                            continue
                        root.check()
                        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                        if (current.st_nlink == 1 and self._media_track_identity(current) == expected
                                and self._media_track_identity(os.fstat(fd)) == expected):
                            os.unlink(name, dir_fd=parent)
                            os.fsync(parent)
                    finally:
                        os.close(fd)
            except (OSError, ValueError):
                continue

    def _record_media_staging(self, file_id, path, fd, result):
        info=os.fstat(fd)
        if info.st_size!=result['bytes']:raise AppError('transfer_final_changed')
        self.db.execute('INSERT OR REPLACE INTO media_staging_receipts '
            '(file_id,path,device,inode,size,mtime_ns,ctime_ns,sha256) VALUES(?,?,?,?,?,?,?,?)',
            (file_id,path,*self._media_track_identity(info),result['sha256']))

    def _reconcile_completed_media(self):
        """One cancellable startup pass; no provider/extractor or output mutation."""
        import hashlib
        import stat
        has_segments=bool(self.db.rows("SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_segment_receipts'"))
        last_id=0
        while not self.stop.is_set():
            rows=self.db.rows("SELECT f.*,j.destination,j.device,j.inode,d.job_id AS dash_job FROM files f "
                "JOIN jobs j ON j.id=f.job_id JOIN media_jobs m ON m.job_id=j.id "
                "LEFT JOIN media_dash_video_jobs d ON d.job_id=j.id "
                "WHERE f.id>? AND f.state='completed' AND j.state IN ('running','completed') "
                "AND f.verification='local-assembly' ORDER BY f.id LIMIT 32",(last_id,))
            if not rows:return
            for file in rows:
                last_id=file['id']
                if self.stop.is_set():return
                tracks=self.db.rows('SELECT t.path FROM media_tracks t JOIN media_track_receipts r '
                                    'ON r.track_id=t.id WHERE t.file_id=?',(file['id'],))
                segments=(self.db.rows('SELECT s.path FROM media_segments s JOIN media_segment_receipts r '
                                      'ON r.resource_id=s.id WHERE s.file_id=?',(file['id'],)) if has_segments else [])
                staging=self.db.rows('SELECT path FROM media_staging_receipts WHERE file_id=?',(file['id'],))
                if not tracks and not segments and not staging:continue
                try:
                    with SafeRoot(file['destination'],(file['device'],file['inode'])) as root:
                        # Avoid hashing a large final again when cleanup already finished.
                        residual=False
                        for resource in (*tracks,*segments,*staging):
                            try:
                                with root.parent(resource['path'],create=False) as (parent,name):
                                    os.stat(name,dir_fd=parent,follow_symlinks=False)
                                    residual=True;break
                            except FileNotFoundError:pass
                        if not residual:continue
                        with root.parent(file['path'],create=False) as (parent,name):
                            fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=parent)
                            try:
                                info=os.fstat(fd)
                                if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size!=file['size']:continue
                                digest=hashlib.sha256()
                                while chunk:=os.read(fd,1024*1024):
                                    if self.stop.is_set():return
                                    digest.update(chunk)
                                if digest.hexdigest()!=file['local_hash']:continue
                                identity=self._media_track_identity(info)
                                if (self._media_track_identity(os.fstat(fd))!=identity
                                        or self._media_track_identity(os.stat(name,dir_fd=parent,follow_symlinks=False))!=identity):continue
                                current=self.db.rows("SELECT f.local_hash FROM files f JOIN jobs j ON j.id=f.job_id "
                                    "WHERE f.id=? AND f.state='completed' AND j.state IN ('running','completed')",(file['id'],))
                                if not current or current[0]['local_hash']!=file['local_hash']:continue
                                if tracks:self._cleanup_media_tracks(root,file['id'])
                                if segments or staging:
                                    if file['dash_job']:
                                        self._cleanup_segment_resources(root,file['id'],'dash')
                                    else:
                                        self._cleanup_hls_resources(root,file['id'])
                            finally:os.close(fd)
                except (OSError,ValueError):
                    # Missing/changed destinations or outputs retain all resources.
                    continue
