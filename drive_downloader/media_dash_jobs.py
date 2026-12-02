"""Durable DASH resource writing, assembly and publication recovery."""
from contextlib import ExitStack, contextmanager
import errno
import hashlib
import json
import os
import re
import stat
import uuid

from .errors import AppError
from .media_catalog import MediaItem, MediaSelection
from .media_dash import DASHPlanError
from .media_dash_assembly import DASHAssemblyGroup, stage_dash_group
from .media_dash_final import (assemble_dash_presentation, assemble_dash_track,
                               prove_dash_continuous_inputs)
from .media_dash_fetch import DASHFetchError
from .media_dash_store import (DASHInventory, layout, MAX_DASH_REMOTE_TRANSFER_BYTES,
                               MAX_DASH_REMOTE_ASSEMBLY_BYTES)
from .media_discovery import MediaDiscoveryError, MediaDiscoveryHTTPError
from .media_dash_fetch_worker import _strong_etag
from .media_dash_segments import VerifiedDASHClient, indexed_segment_provider
from .media_hls import HLSPlanError, HLSResource
from .media_hls_assembly import local_resource_opener
from .media_hls_jobs import assembly_file
from .media_merge import MediaMergeError
from .media_process import WorkerError
from .media_segment_verify import verify_segment_bytes
from .media_segment_store import SegmentInventory
from .media_segments import SegmentProvider, SegmentReferenceExpired
from .provider import ProviderTemporaryError
from .storage import SafeRoot


_DASH_TRANSFER_DIAGNOSTICS = {
    'dash_init_metadata_invalid': 'media_dash_configuration_unsupported',
    'dash_init_incompatible': 'media_dash_configuration_unsupported',
    'dash_final_audio_configuration_changed': 'media_dash_configuration_unsupported',
    'dash_final_colour_changed': 'media_dash_configuration_unsupported',
    'dash_final_gap_unsupported': 'media_dash_timing_unsupported',
    'dash_final_trim_unsupported': 'media_dash_timing_unsupported',
    'dash_final_schedule_packet_mismatch': 'media_dash_timing_unsupported',
    'dash_final_track_schedule_mismatch': 'media_dash_timing_unsupported',
    'dash_index_source_changed': 'media_dash_resource_changed',
    'dash_resource_changed': 'media_dash_resource_changed',
    'dash_final_input_changed': 'media_dash_resource_changed',
}


def _dash_open_anonymous(parent):
    flag = getattr(os, 'O_TMPFILE', None)
    if flag is None:
        return None
    try:
        return os.open('.', flag | os.O_RDWR | os.O_CLOEXEC, 0o600, dir_fd=parent)
    except OSError as error:
        if error.errno in (errno.EOPNOTSUPP, errno.EISDIR, errno.EINVAL, errno.ENOSYS):
            return None
        raise


@contextmanager
def _dash_staging_file(root, path, *, remote):
    if remote:
        with root.parent(path) as (parent, name):
            fd = _dash_open_anonymous(parent)
            if fd is not None:
                try:
                    yield parent, name, fd, True
                finally:
                    os.close(fd)
                return
    with assembly_file(root, path) as (parent, name, fd):
        yield parent, name, fd, False


class _LocalDASHResponse:
    def __init__(self, fd, start, size, etag):
        self.fd, self.start, self.size = fd, start, size
        self.status_code = 206 if start else 200
        self.headers = {'Content-Length': str(size - start), 'ETag': etag}
        if start:
            self.headers['Content-Range'] = f'bytes {start}-{size - 1}/{size}'

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def iter_content(self, chunk_size):
        offset = self.start
        while offset < self.size:
            chunk = os.pread(self.fd, min(chunk_size, self.size - offset), offset)
            if not chunk:
                break
            offset += len(chunk)
            yield chunk


class _LocalDASHResource:
    def __init__(self, fd, digest):
        self.fd, self.digest = fd, digest
        self.size = os.fstat(fd).st_size
        self.etag = '"' + digest + '"'

    def open_file(self, source_id, resource_key, *, headers):
        start = 0
        requested = headers.get('Range')
        if requested and headers.get('If-Range') == self.etag:
            start = int(requested.removeprefix('bytes=').removesuffix('-'))
        response = _LocalDASHResponse(self.fd, min(start, self.size), self.size, self.etag)
        if start >= self.size:
            response.status_code = 416
        return response


class _DASHJobCancellation:
    def __init__(self, engine, job_id):
        self.engine, self.job_id = engine, job_id

    def is_set(self):
        return self.engine.stop.is_set() or self.engine.get(self.job_id)['state'] != 'running'


class _DASHTransferBudget:
    """One dispatch's media body budget, shared across tracks and revalidation."""
    def __init__(self, limit):
        self.remaining = limit

    def require(self, count):
        if count > self.remaining:
            raise AppError('media_dash_resource_limit')

    def consume(self, count):
        self.require(count)
        self.remaining -= count


class DASHJobs:
    def _dash_job(self, job):
        if not job['source'].startswith('media:'):
            return None
        rows = self.db.rows(
            'SELECT d.evidence, m.catalog, m.selection, m.source FROM media_dash_video_jobs d '
            'LEFT JOIN media_jobs m ON m.job_id=d.job_id WHERE d.job_id=?', (job['id'],))
        return rows[0] if rows else None

    def _download_dash_track(self, job, file, loaded, track_key, client, *, max_bytes=None, body_budget=None):
        self._continue(job['id'])
        resources, _, _ = layout(loaded)
        identities = {}
        for index in loaded.indices:
            previous = identities.get(index.final_url)
            if previous is not None and (previous.total, previous.etag) != (index.total, index.etag):
                raise DASHPlanError('dash_index_source_changed')
            identities[index.final_url] = index
        # Validate every transport binding before persisting a plan or fetching.
        def provider(identifier, resource, transport=client):
            identity = identities.get(resource.url)
            if identity is not None:
                return indexed_segment_provider(identifier, resource, identity, transport)
            return SegmentProvider(identifier, HLSResource(resource.url, resource.offset, resource.length), transport)
        for resource in resources:
            provider('preflight', resource)

        inventory = DASHInventory(self.db)
        cancel = _DASHJobCancellation(self, job['id'])
        verified = {}

        def check():
            self._continue(job['id'])

        def count_verified_bytes(count):
            with self.guard:
                self.network[job['id']] = self.network.get(job['id'], 0) + count
            if body_budget is not None:
                body_budget.consume(count)

        def verify(row, resource):
            if body_budget is not None:
                body_budget.require(row['bytes'])
            try:
                etag, response_url = verify_segment_bytes(row, provider(row['source_id'], resource),
                    cancel_event=cancel, on_bytes=count_verified_bytes)
            except HLSPlanError:
                raise DASHPlanError('dash_resource_changed') from None
            except WorkerError:
                check()
                raise
            validator = _strong_etag(etag) if response_url is not None else None
            verified[resource] = validator, response_url
            return validator

        try:
            bindings = inventory.bind(file['id'], track_key, loaded)
        except DASHPlanError as error:
            if str(error) != 'dash_plan_changed':
                raise
            bindings = inventory.revalidate(file['id'], track_key, loaded, verify, check)
        for row, resource in bindings:
            check()
            indexed = resource.url in identities
            may_resume = row['bytes'] > 0 and (
                indexed or body_budget is None or _strong_etag(row['etag']) is not None)
            if max_bytes is not None:
                if max_bytes <= 0 or row['bytes'] > max_bytes:
                    raise AppError('media_dash_resource_limit')
                if (row['state'] == 'completed' or may_resume) and resource not in verified:
                    verify(row, resource)
            if indexed:
                bound = provider(row['source_id'], resource)
            else:
                # HTTP validators are scoped to the resource that issued them.
                # A non-indexed partial with no saved strong validator can
                # restart directly when the plan has not changed.
                if row['bytes'] and row['state'] != 'completed':
                    if resource not in verified and may_resume:
                        verify(row, resource)
                    validator, response_url = verified.get(resource, (None, None))
                    row = dict(row, etag=validator)
                    transport = VerifiedDASHClient(client, validator, response_url) if validator else client
                else:
                    transport = client
                bound = provider(row['source_id'], resource, transport)
            self._transfer(job, row, provider=bound, table='media_segments', activity_id=file['id'],
                           max_bytes=max_bytes, body_budget=body_budget)
            if max_bytes is not None:
                max_bytes -= self.db.rows('SELECT bytes FROM media_segments WHERE id=?', (row['id'],))[0]['bytes']
                if row['state'] != 'completed':
                    SegmentInventory(self.db).reset_reference_refresh(file['id'])
        return inventory.bind(file['id'], track_key, loaded)

    def _write_dash_resources(self, job, file, loaded, track_key, provider_factory,
                              source_digests=None):
        self._continue(job['id'])
        inventory = DASHInventory(self.db)
        bindings = inventory.bind(file['id'], track_key, loaded)
        for row, resource in bindings:
            self._continue(job['id'])
            if source_digests is not None:
                row = dict(row, source_sha256=source_digests[resource])
            self._transfer(job, row, provider=provider_factory(row['source_id'], resource),
                           table='media_segments', activity_id=file['id'])
        return inventory.bind(file['id'], track_key, loaded)

    def _transfer_dash_video_job(self, job, file, binding):
        from .engine import Interrupted, TransferError

        gate = self.media.dash_video_gate
        remote = self.media.dash_remote
        if not (self.dash_video_queue or remote) or gate is None:
            raise AppError('media_dash_queue_unavailable')
        try:
            catalog = MediaItem.from_dict(json.loads(binding['catalog']))
            selection = MediaSelection.from_dict(json.loads(binding['selection']))
            persisted = json.loads(binding['evidence'])
        except (KeyError, TypeError, ValueError, RecursionError):
            raise AppError('media_dash_evidence_stale') from None
        cancel = _DASHJobCancellation(self, job['id'])
        self._continue(job['id'])
        try:
            if remote and self._recover_remote_dash_output(job, file, persisted):
                return
            options = {'source': binding['source']} if remote else {}
            with gate.open_for_transfer(catalog, selection, persisted, cancel, **options) as inputs:
                if file['source_id'] != 'dash-video:' + inputs.verified.fingerprint:
                    raise AppError('media_dash_evidence_stale')
                self._assemble_dash_job(job, file, inputs, cancel)
        except (SegmentReferenceExpired, DASHFetchError, MediaDiscoveryHTTPError) as error:
            self._continue(job['id'])
            expired = isinstance(error, SegmentReferenceExpired) or error.status in (403, 410)
            if expired:
                if not SegmentInventory(self.db).claim_reference_refresh(file['id']):
                    raise AppError('media_reference_refused') from None
                raise ProviderTemporaryError(AppError('media_reference_refresh'),
                                             retry_after=max(30, error.retry_after)) from None
            if error.status in (429, 500, 502, 503, 504):
                raise ProviderTemporaryError(AppError('media_failed'),
                                             retry_after=max(30, error.retry_after)) from None
            raise AppError('media_dash_assembly_failed') from None
        except MediaDiscoveryError as error:
            self._continue(job['id'])
            if error.code == 'media_worker_timeout':
                raise ProviderTemporaryError(AppError('media_timeout'), retry_after=30) from None
            raise AppError('media_dash_assembly_failed') from None
        except WorkerError as error:
            if cancel.is_set():
                raise Interrupted() from None
            raise TransferError(AppError('media_timeout' if error.code == 'timeout'
                                         else 'media_dash_assembly_failed'),
                                retry=error.code == 'timeout') from None
        except DASHPlanError as error:
            raise AppError(_DASH_TRANSFER_DIAGNOSTICS.get(str(error), 'media_dash_assembly_failed')) from None
        except MediaMergeError:
            raise AppError('media_dash_assembly_failed') from None

    def _recover_remote_dash_output(self, job, file, persisted):
        """Complete a verified publication without reopening expired origin URLs."""
        if file['verification'] != 'local-assembly' or not file['local_hash']:
            return False
        capability = persisted.get('capability') if isinstance(persisted, dict) else None
        fingerprint = persisted.get('fingerprint') if capability is not None else None
        if (not isinstance(capability, dict) or not isinstance(fingerprint, str)
                or not re.fullmatch('[0-9a-f]{64}', fingerprint)
                or persisted.get('schema_version') != 1 or capability.get('schema_version') != 1
                or capability.get('state') != 'verified'
                or capability.get('review_sha256') != fingerprint
                or capability.get('candidate_id') not in ('supervised-remote-video-v1',
                                                           'supervised-remote-audio-video-v1')
                or file['source_id'] != 'dash-video:' + fingerprint):
            raise AppError('media_dash_evidence_stale')
        return self._recover_dash_output(job, file, MAX_DASH_REMOTE_ASSEMBLY_BYTES)

    def _recover_dash_output(self, job, file, max_bytes):
        with (SafeRoot(job['destination'], (job['device'], job['inode'])) as root,
              root.parent(file['path'], create=False) as (parent, name)):
            try:
                descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            except FileNotFoundError:
                return False
            with os.fdopen(descriptor, 'rb', buffering=0) as output:
                info = os.fstat(descriptor)
                identity = self._media_track_identity(info)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink not in (1, 2)
                        or not 0 < info.st_size <= max_bytes
                        or info.st_size != file['size'] or info.st_size != file['bytes']):
                    raise AppError('transfer_target_exists')
                receipts = self.db.rows('SELECT path FROM media_staging_receipts WHERE file_id=? '
                                        'AND device=? AND inode=? AND size=? AND mtime_ns=? AND sha256=?',
                                        (file['id'], *identity[:4], file['local_hash']))
                pattern = rf"\.gdd-dash-output-{file['id']}-[0-9a-f]{{32}}\.part"
                names = [row['path'] for row in receipts if re.fullmatch(pattern, row['path'])]
                if len(names) != 1:
                    raise AppError('transfer_target_exists')
                digest = hashlib.sha256()
                while chunk := output.read(1024 * 1024):
                    self._continue(job['id'])
                    digest.update(chunk)
                if digest.hexdigest() != file['local_hash']:
                    raise AppError('transfer_target_exists')
                with self.guard:
                    self._continue(job['id'])
                    root.check_parent(file['path'], parent)
                    if (self._media_track_identity(os.fstat(descriptor)) != identity
                            or self._media_track_identity(os.stat(name, dir_fd=parent,
                                                                  follow_symlinks=False)) != identity):
                        raise AppError('transfer_final_changed')
                    if info.st_nlink == 2:
                        # The link fallback can leave its known staging name after a crash.
                        with root.parent(names[0], create=False) as (stage_parent, stage_name):
                            try:
                                staged = os.stat(stage_name, dir_fd=stage_parent, follow_symlinks=False)
                            except FileNotFoundError:
                                raise AppError('transfer_final_changed') from None
                            if staged.st_nlink != 2 or self._media_track_identity(staged) != identity:
                                raise AppError('transfer_final_changed')
                            os.unlink(stage_name, dir_fd=stage_parent)
                            os.fsync(stage_parent)
                    os.fsync(parent)
                    published = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    published_identity = self._media_track_identity(published)
                    if (published.st_nlink != 1 or published_identity[:4] != identity[:4]
                            or published_identity != self._media_track_identity(os.fstat(descriptor))):
                        raise AppError('transfer_final_changed')
                    root.check_parent(file['path'], parent)
                    self.db.execute("UPDATE files SET state='completed',error=NULL WHERE id=?", (file['id'],))
                    self.event(job['id'], 'completed', 'local-assembly', file['id'])
            self._cleanup_segment_resources(root, file['id'], 'dash')
        return True

    def _assemble_dash_job(self, job, file, inputs, cancel):
        remote = inputs.expected is None
        expected_sha = None if remote else inputs.expected.output_sha256
        if remote:
            assembly_limit = MAX_DASH_REMOTE_ASSEMBLY_BYTES
        else:
            from .v1_video_candidate import MAX_TOTAL_BYTES
            assembly_limit = MAX_TOTAL_BYTES
        scope = inputs.verified.capability['scope']
        with SafeRoot(job['destination'], (job['device'], job['inode'])) as root:
            with root.parent(file['path'], create=False) as (parent, final):
                try:
                    os.stat(final, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    if (remote or file['verification'] != 'local-assembly'
                            or file['local_hash'] != expected_sha
                            or not self._recover_dash_output(job, file, assembly_limit)):
                        raise AppError('transfer_target_exists')
                    return

            previous_staging = self.db.rows('SELECT * FROM media_staging_receipts WHERE file_id=?',
                                            (file['id'],))
            self._cleanup_media_receipt_rows(root, previous_staging)
            tracks = [(scope['format_id'], inputs.loaded, inputs.schedule, b'vide', b'avc1')]
            if inputs.audio is not None:
                tracks.append((scope['audio_format_id'], inputs.audio.loaded, inputs.audio.schedule,
                               b'soun', b'mp4a'))
            bound_tracks = []
            stored_bytes_remaining = MAX_DASH_REMOTE_TRANSFER_BYTES
            body_budget = _DASHTransferBudget(MAX_DASH_REMOTE_TRANSFER_BYTES) if remote else None
            staging_bytes = 0
            for track_key, loaded, schedule, handler, codec in tracks:
                if remote:
                    bindings = self._download_dash_track(job, file, loaded, track_key,
                                                         self.provider.http_client,
                                                         max_bytes=stored_bytes_remaining, body_budget=body_budget)
                    stored_bytes_remaining -= sum(row['bytes'] for row, _ in bindings)
                else:
                    bindings = self._write_dash_resources(
                        job, file, loaded, track_key,
                        lambda _, resource: _LocalDASHResource(*inputs.resources[resource]),
                        {resource: digest for resource, (_, digest) in inputs.resources.items()})
                sizes = {resource: row['bytes'] for row, resource in bindings}
                track_bytes = sum(sizes[plan.segments[0].initialization] +
                                  sum(sizes[item.resource] for item in plan.segments)
                                  for plan in loaded.plans)
                staging_bytes += track_bytes
                bound_tracks.append((loaded, schedule, handler, codec, bindings, track_bytes))
            self._continue(job['id'])
            if staging_bytes > assembly_limit:
                raise AppError('media_dash_resource_limit')
            if remote:
                space = os.fstatvfs(root.fd)
                if space.f_bavail * space.f_frsize < staging_bytes * 2 + 1024 * 1024:
                    raise OSError('Espacio insuficiente')
            suffix = uuid.uuid4().hex
            with ExitStack() as stack:
                proofs = []
                receipts = []
                for loaded, schedule, handler, codec, bindings, track_bytes in bound_tracks:
                    proof, track_receipts = self._stage_dash_track(
                        stack, root, file['id'], inputs, loaded, schedule, bindings, handler,
                        track_bytes, cancel)
                    if (proof.compatibility.track.handler, proof.compatibility.track.format) != (handler, codec):
                        raise AppError('media_dash_video_unsupported')
                    proofs.append(proof)
                    receipts.extend(track_receipts)
                with self.db.transaction() as connection:
                    connection.executemany('INSERT OR REPLACE INTO media_segment_receipts '
                                           '(resource_id,device,inode,size,mtime_ns,ctime_ns,sha256) '
                                           'VALUES (?,?,?,?,?,?,?)', receipts)
                output = f'.gdd-dash-output-{file["id"]}-{suffix}.part'
                parent, part, fd, anonymous = stack.enter_context(
                    _dash_staging_file(root, output, remote=remote))
                assemble = assemble_dash_track if len(proofs) == 1 else assemble_dash_presentation
                result = assemble(*proofs, inputs.backend, fd, max_output_bytes=assembly_limit + 1,
                                  cancel_event=cancel, output_links=0 if anonymous else 1)
                if expected_sha is not None and result['sha256'] != expected_sha:
                    raise AppError('media_dash_assembly_failed')
                self._record_media_staging(file['id'], output, fd, result)
                with self.guard:
                    self._continue(job['id'])
                    self.db.execute("UPDATE files SET state='verifying',local_hash=?,size=?,bytes=?,"
                                    "verification='local-assembly' WHERE id=?",
                                    (result['sha256'], result['bytes'], result['bytes'], file['id']))
                self._publish_completed(root, parent, part, file['path'], fd, job, file,
                                        'files', file['id'], result['bytes'], 'local-assembly',
                                        anonymous=anonymous)
            self._cleanup_segment_resources(root, file['id'], 'dash')

    def _stage_dash_track(self, stack, root, file_id, inputs, loaded, schedule, bindings,
                          handler, assembly_limit, cancel):
        open_resource = local_resource_opener(root, bindings)

        @contextmanager
        def descriptors(resource):
            with open_resource(resource) as (fd, digest):
                if inputs.expected is not None and digest != inputs.resources[resource][1]:
                    raise AppError('media_dash_evidence_stale')
                yield fd, digest

        staged_fds = []
        suffix = uuid.uuid4().hex
        for index, plan in enumerate(loaded.plans):
            path = f'.gdd-dash-{file_id}/{handler.decode("ascii")}-{index}-{suffix}.part'
            parent, name, fd, anonymous = stack.enter_context(
                _dash_staging_file(root, path, remote=inputs.expected is None))
            result = stage_dash_group(DASHAssemblyGroup(plan), descriptors, fd,
                                      max_bytes=assembly_limit, cancel_event=cancel,
                                      output_links=0 if anonymous else 1)
            assembly_limit -= result['bytes']
            if anonymous:
                read_fd = os.open(f'/proc/self/fd/{fd}', os.O_RDONLY | os.O_CLOEXEC)
            else:
                self._record_media_staging(file_id, path, fd, result)
                read_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            stack.callback(os.close, read_fd)
            if self._media_track_identity(os.fstat(read_fd)) != self._media_track_identity(os.fstat(fd)):
                raise AppError('transfer_temp_changed')
            staged_fds.append(read_fd)
        proof = prove_dash_continuous_inputs(loaded.plans, schedule, descriptors, staged_fds,
                                            cancel_event=cancel, allow_nominal=inputs.expected is None)
        resources = {}
        for plan, period in zip(loaded.plans, proof.periods):
            sequence = [plan.segments[0].initialization, *(segment.resource for segment in plan.segments)]
            resources.update(zip(sequence, period.resources))
        return proof, [(row['id'], *resources[resource].identity, resources[resource].sha256)
                       for row, resource in bindings]
