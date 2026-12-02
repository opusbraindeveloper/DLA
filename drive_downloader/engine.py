"""Bounded indexing, durable queue, conservative Range recovery and safe publication."""
import concurrent.futures
import errno
import hashlib
import math
import os
import random
import re
import shutil
import stat
import subprocess
import threading
import time
import uuid
from collections import Counter, deque
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

from .storage import Database, DestinationUnavailable, SafeRoot, safe_name
from .projects import Projects
from .batches import Batches
from .page_gallery import GalleryReviews, GalleryFileProvider, PageGalleryProvider
from .preferences import MAX_TRANSFERS, Preferences
from .selection import Selection
from .media_drafts import MediaDraftStore
from .media_service import MediaService
from .media_jobs import MediaJobs
from .media_segments import iter_segment_body
from .provider import ProviderTemporaryError
from .errors import AppError
from .diagnostics import write_diagnostic, enrich_rows
from .http_transport import strong_etag
from .request_pacing import HTTPHostDeferred, request_cancellation_check


_DESTINATION_PAUSE = {
    errno.EIO: 'destination_io_error',
    errno.ENODEV: 'destination_disconnected',
    errno.ENOSPC: 'destination_full',
    errno.ENXIO: 'destination_disconnected',
    errno.EROFS: 'destination_read_only',
}
if hasattr(errno, 'EDQUOT'):
    _DESTINATION_PAUSE[errno.EDQUOT] = 'destination_quota'
if hasattr(errno, 'ESTALE'):
    _DESTINATION_PAUSE[errno.ESTALE] = 'destination_disconnected'

_WINDOWS_DESTINATION_PAUSE = {
    21: 'destination_disconnected',  # ERROR_NOT_READY
    55: 'destination_disconnected',  # ERROR_DEV_NOT_EXIST
    1112: 'destination_disconnected',  # ERROR_NO_MEDIA_IN_DRIVE
    1117: 'destination_io_error',  # ERROR_IO_DEVICE
    1167: 'destination_disconnected',  # ERROR_DEVICE_NOT_CONNECTED
}


class Interrupted(Exception):
    pass


class TransferError(Exception):
    def __init__(self, message, retry=False, delay=0, throttled=False):
        self.diagnostic = message if isinstance(message, AppError) else None
        super().__init__(str(message))
        self.retry, self.delay, self.throttled = retry, delay, throttled


def _transfer_identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_nlink)


class Engine(Projects, Batches, Preferences, Selection, MediaJobs):
    def __init__(self, db_path, provider=None, notifications=False, *, media_backend=None,
                 media_merge_backend=None, dash_video_evidence=(), dash_video_queue=False,
                 dash_remote_video_queue=False):
        if type(dash_video_queue) is not bool or (dash_video_queue and not dash_video_evidence):
            raise ValueError('DASH queue requires explicit trusted video evidence')
        self.dash_video_queue = dash_video_queue
        if (type(dash_remote_video_queue) is not bool or
                (dash_remote_video_queue and (dash_video_evidence or media_backend is None
                                               or media_merge_backend is None))):
            raise ValueError('Remote DASH requires explicit media backends and exclusive configuration')
        if provider is None:
            from .providers import ProviderRegistry
            provider = ProviderRegistry()
        self.provider = provider
        self.notifications = notifications
        self.db = Database(db_path)
        self.gallery_reviews = GalleryReviews()
        self.media_drafts = MediaDraftStore(self.db)
        self.stop = threading.Event()
        self.media = MediaService(self.media_drafts, self.stop, media_backend,
                                  dash_video_evidence)
        self.media.merge_backend = media_merge_backend
        if dash_remote_video_queue:
            self.media.configure_remote_dash()
        self._init_media_jobs()
        self.wake = threading.Event()
        self.guard = threading.RLock()
        self.index_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix='index')
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_TRANSFERS, thread_name_prefix='transfer')
        self.active = {}
        self._active_scopes = {}
        self.indexing = set()
        self.checking = set()
        self.samples = {}
        self.network = {}
        self.history = {}
        self.thread = None
        self.cleanup_future = None
        # Additive table remains readable by the previous application for rollback.
        self.db.execute("CREATE TABLE IF NOT EXISTS recovery (key TEXT PRIMARY KEY, value REAL NOT NULL)")
        with self.db.transaction() as c:
            c.execute("UPDATE files SET state='pending' WHERE state IN ('downloading','verifying')")
            c.execute("UPDATE folders SET state='pending' WHERE state='indexing'")
            for row in c.execute("SELECT rowid FROM jobs WHERE state='checking'").fetchall():
                write_diagnostic(c, 'jobs', row[0], 'error', AppError('session_interrupted'))
            c.execute("UPDATE jobs SET state='paused' WHERE state='checking'")

    def _diagnostic_update(self, table, field, value, where, args=(), **changes):
        # Internal callers supply fixed SQL predicates; never accept these from API input.
        if table not in ('jobs', 'files', 'folders') or set(changes) - {'state', 'source_status', 'next_attempt'}:
            raise ValueError('Invalid diagnostic update')
        with self.db.transaction() as c:
            rows = c.execute(f'SELECT rowid FROM {table} WHERE {where}', args).fetchall()
            if changes:
                assignments = ','.join(f'{key}=?' for key in changes)
                c.execute(f'UPDATE {table} SET {assignments} WHERE {where}', (*changes.values(), *args))
            for row in rows:
                write_diagnostic(c, table, row[0], field, value, limit=500 if field == 'check_error' else 1000)

    def _provider_for(self, job, file=None):
        if job['source'].startswith('gallery:'):
            if file is None:
                return PageGalleryProvider(job, self.db)
            url = file.get('gallery_url')
            if url is None:
                assets = self.db.rows("SELECT url FROM gallery_assets WHERE job_id=? AND source_id=?",
                                      (job['id'], file['source_id']))
                if not assets:
                    raise AppError('provider_transfer_reference_invalid')
                url = assets[0]['url']
            return GalleryFileProvider(url, self.provider.http_client)
        if hasattr(self.provider, 'select_saved'):
            def saved_as_http(identity):
                return bool(job.get('id') and self.db.rows(
                    "SELECT 1 FROM folders WHERE job_id=? AND source_id=? AND path=''",
                    (job['id'], identity)))
            return self.provider.select_saved(job['source'], saved_as_http)
        return self.provider.select(job["source"]) if hasattr(self.provider, "select") else self.provider

    def _saved_source(self, job):
        return self._provider_for(job).parse(job['source'].strip())

    def _transfer_scope(self, job=None, file=None):
        dash = self._dash_job(job) if job else None
        if dash:
            if self.media.dash_remote and isinstance(dash['source'], str):
                key = 'provider_retry_at:media:dash:' + hashlib.sha256(dash['source'].encode()).hexdigest()
            else:
                key = 'provider_retry_at:media:dash-local'
            return 'media', key, None
        provider = self._provider_for(job, file) if job else None
        provider_id = getattr(provider, 'provider_id', 'google-drive')
        if provider_id == 'google-drive':
            return provider_id, 'provider_retry_at', None
        key = 'provider_retry_at:' + provider_id + ':' + getattr(provider, 'retry_scope', 'shared')
        return provider_id, key, getattr(provider, 'admission_host', None)

    def _provider_key(self, job=None, file=None):
        return self._transfer_scope(job, file)[1]

    def event(self, job, kind, message, file=None):
        self.db.execute('INSERT INTO events(job_id,file_id,time,kind,message) VALUES(?,?,?,?,?)',
                        (job, file, time.time(), kind, str(message)[:2000]))

    def get(self, job_id):
        rows = self.db.rows('SELECT * FROM jobs WHERE id=?', (job_id,))
        if not rows:
            raise AppError('project_not_found')
        return rows[0]

    def create(self, source, destination, concurrency=4, *, auto_start=False, name=None, reuse=True):
        with self.guard:
            return self._create(source, destination, concurrency, auto_start=auto_start, name=name, reuse=reuse)

    def _create(self, source, destination, concurrency=4, *, auto_start=False, name=None, reuse=True):
        if isinstance(source, str) and source.strip().startswith('media:') and hasattr(self.provider, 'media_factory'):
            # Media jobs require a snapshot binding in the activation transaction.
            raise AppError('media_invalid')
        info = self.provider.parse(source)
        existing = self.match_source(source) if reuse else []
        return self._create_job(info, source, destination, concurrency, auto_start, name, existing)

    def create_gallery(self, review, indices, destination, concurrency=4, name=None):
        if type(concurrency) is not int or not 1 <= concurrency <= 8:
            raise AppError('concurrency_invalid')
        if not isinstance(destination, str):
            raise AppError('destination_invalid')
        if name is not None and (not isinstance(name, str) or len(name.strip()) > 160):
            raise AppError('project_name_invalid')
        identity, title, assets = self.gallery_reviews.select(review, indices)
        source = 'gallery:' + identity
        info = {'provider': 'page-gallery', 'id': identity}
        with self.guard:
            existing = self.db.rows("SELECT * FROM jobs WHERE source=?", (source,))
            return self._create_job(info, source, destination, concurrency, True, name.strip() if name else None, existing,
                                    gallery_assets=assets, title=title or 'Archivos de la página')

    def _create_job(self, info, source, destination, concurrency, auto_start, name, existing,
                    *, gallery_assets=(), title=None):
        if not 1 <= int(concurrency) <= 8:
            raise AppError('concurrency_invalid')
        destination = os.path.expanduser(destination)
        if not os.path.isabs(destination):
            raise AppError('destination_absolute')
        destination = os.path.abspath(destination)
        for job in existing:
            if destination in (job['destination'], os.path.dirname(job['destination'])):
                if gallery_assets:
                    return self._action(job['id'], 'retry' if job['state'] == 'failed' else 'start')
                return job
        if self.db.rows('SELECT count(*) AS n FROM jobs')[0]['n'] >= 100:
            raise AppError('project_limit')
        with SafeRoot(destination) as base:
            ident = uuid.uuid4().hex
            child = ('DLA-' if info.get('provider') in ('http', 'dropbox', 'wikimedia-commons', 'rss-media', 'page-gallery') else 'Drive-') + ident[:12]
            base.create_directory(child)
        target = os.path.join(destination, child)
        with SafeRoot(target) as root:
            device, inode = root.identity
        with self.db.transaction() as c:
            c.execute('INSERT INTO jobs(id,source,name,destination,device,inode,state,concurrency,created) VALUES(?,?,?,?,?,?,?,?,?)',
                      (ident, source, title or {'dropbox': 'Dropbox', 'wikimedia-commons': 'Wikimedia Commons', 'rss-media': 'RSS'}.get(
                          info.get('provider'), 'Carpeta de Drive'),
                       target, device, inode, 'running' if auto_start else 'indexing', int(concurrency), time.time()))
            c.execute('INSERT INTO folders(job_id,source_id,path,path_key,resource_key,seen_revision) VALUES(?,?,?,?,?,1)',
                      (ident, info['id'], '', '', info.get('resource_key')))
            if gallery_assets:
                c.executemany('INSERT INTO gallery_assets(job_id,source_id,url,name,ordinal) VALUES(?,?,?,?,?)',
                              ((ident, hashlib.sha256(url.encode()).hexdigest(), url, label, index)
                               for index, (url, label) in enumerate(gallery_assets)))
        if name:
            self.rename(ident, name)
        self._queue_index(ident)
        return self.get(ident)

    def _queue_index(self, job_id):
        with self.guard:
            if (job_id not in self.indexing and not self.stop.is_set()
                    and self._provider_wait_until(self.get(job_id)) <= time.time()):
                self.indexing.add(job_id)
                self.index_pool.submit(self._index, job_id)

    def _index(self, job_id):
        with request_cancellation_check(lambda: self._scan_allowed(job_id)):
            self._index_project(job_id)

    def action(self, job_id, action):
        with self.guard:
            return self._action(job_id, action)

    def _action(self, job_id, action):
        if action == 'index':
            return self.refresh_index(job_id)
        if action == 'verify':
            return self.verify_project(job_id)
        job = self.get(job_id)
        state = job['state']
        if action in ('start', 'resume', 'retry'):
            if state == 'running':
                return job
            if state == 'checking':
                raise AppError('verification_busy')
            if state == 'completed' and action != 'retry':
                return job
            if not (self.dash_video_queue or self.media.dash_remote) and self._dash_job(job):
                raise AppError('media_dash_queue_unavailable')
            if (job['index_complete']
                    and self.db.rows("SELECT id FROM files WHERE job_id=? AND retired=0 AND source_status NOT IN ('missing','unsupported') LIMIT 1", (job_id,))
                    and not self.db.rows("SELECT id FROM files WHERE job_id=? AND selected=1 AND retired=0 AND source_status NOT IN ('missing','unsupported') LIMIT 1", (job_id,))):
                raise AppError('selection_required')
            if action == 'retry':
                self.db.execute("UPDATE files SET state='pending',attempts=0,next_attempt=0,error=NULL WHERE job_id=? AND state='failed'", (job_id,))
            self.db.execute("UPDATE files SET state='pending' WHERE job_id=? AND state='cancelled' AND retired=0 AND source_status NOT IN ('missing','unsupported')", (job_id,))
            next_state = 'running'
            self.db.execute('INSERT INTO job_policy(job_id,last_scheduled) VALUES(?,?) '
                            'ON CONFLICT(job_id) DO UPDATE SET last_scheduled=excluded.last_scheduled',
                            (job_id, time.time()))
            self.db.execute('UPDATE jobs SET state=?,error=NULL WHERE id=?', (next_state, job_id))
            if not job['index_complete']:
                self.db.execute('UPDATE folders SET error=NULL WHERE job_id=?', (job_id,))
                self._queue_index(job_id)
        elif action == 'pause':
            if state in ('indexing', 'running', 'ready', 'checking'):
                self.db.execute("UPDATE jobs SET state='paused' WHERE id=?", (job_id,))
        elif action == 'cancel':
            self.db.execute("UPDATE jobs SET state='cancelled' WHERE id=?", (job_id,))
            self.db.execute("UPDATE files SET state='cancelled' WHERE job_id=? AND state='pending'", (job_id,))
        else:
            raise AppError('action_invalid')
        self.event(job_id, 'action', action)
        self.wake.set()
        return self.get(job_id)

    def start(self):
        if self.thread is None:
            self.cleanup_future = self.pool.submit(self._reconcile_completed_media)
            for job in self.db.rows("SELECT id FROM jobs WHERE state IN ('running','indexing') AND index_complete=0"):
                self._queue_index(job['id'])
            self.thread = threading.Thread(target=self._schedule, daemon=True, name='scheduler')
            self.thread.start()

    def set_priority(self, job_id, priority):
        if type(priority) is not int or not 0 <= priority <= 10:
            raise AppError('priority_invalid')
        self.get(job_id)
        self.db.execute('INSERT INTO job_policy(job_id,priority,last_scheduled) VALUES(?,?,?) '
                        'ON CONFLICT(job_id) DO UPDATE SET priority=excluded.priority',
                        (job_id, priority, time.time()))
        self.wake.set()
        return {'id': job_id, 'priority': priority}

    def _scheduled_jobs(self):
        # Each 30 seconds without admission earns a priority point. No cap:
        # a waiting low-priority job eventually outranks continuously served work.
        return self.db.rows('''SELECT j.*,coalesce(p.priority,0) priority FROM jobs j
            LEFT JOIN job_policy p ON p.job_id=j.id
            WHERE j.state IN ('running','indexing')
            ORDER BY coalesce(p.priority,0) + max(0,? -
                coalesce(nullif(p.last_scheduled,0),j.created))/30.0 DESC,j.created,j.id''',
                            (time.time(),))

    def _retry_at(self, scope_key):
        rows = self.db.rows("SELECT value FROM recovery WHERE key=?", (scope_key,))
        return rows[0]['value'] if rows else 0

    def _provider_wait_until(self, job=None):
        return self._retry_at(self._provider_key(job))

    def _defer_provider(self, until, job=None, file=None):
        with self.guard:
            self.db.execute("INSERT INTO recovery(key,value) VALUES(?,?) "
                            "ON CONFLICT(key) DO UPDATE SET value=max(value,excluded.value)",
                            (self._provider_key(job, file), until))

    def _claim_transfer(self, job_id, now, eligible=None):
        with self.db.transaction() as c:
            where = ("WHERE f.job_id=? AND f.state='pending' AND f.selected=1 AND f.retired=0 "
                     "AND f.source_status NOT IN ('missing','unsupported') AND f.next_attempt<=? "
                     "ORDER BY f.attempts,f.id")
            if eligible is None:
                row = c.execute('SELECT f.* FROM files f ' + where + ' LIMIT 1', (job_id, now)).fetchone()
            else:
                rows = c.execute('SELECT f.*,a.url AS gallery_url FROM files f JOIN gallery_assets a '
                                 'ON f.job_id=a.job_id AND f.source_id=a.source_id ' + where, (job_id, now))
                row = next((row for row in map(dict, rows) if eligible(row)), None)
                rows.close()
            if row is None:
                return None
            c.execute("UPDATE files SET state='downloading',attempts=attempts+1 WHERE id=?", (row['id'],))
            c.execute('INSERT INTO job_policy(job_id,last_scheduled) VALUES(?,?) '
                      'ON CONFLICT(job_id) DO UPDATE SET last_scheduled=excluded.last_scheduled', (job_id, now))
            return dict(row)

    def _settle_idle_job(self, job):
        if not job['index_complete']:
            return
        live = ("SELECT 1 FROM files WHERE job_id=? AND selected=1 AND retired=0 "
                "AND source_status NOT IN ('missing','unsupported')")
        if self.db.rows(live + " AND state IN ('pending','downloading','verifying') LIMIT 1", (job['id'],)):
            return
        failed = self.db.rows(live + " AND state IN ('failed','skipped') LIMIT 1", (job['id'],))
        final = 'failed' if failed else 'completed'
        self._diagnostic_update('jobs', 'error', AppError('files_failed') if final == 'failed' else None,
                                "id=? AND state='running'", (job['id'],), state=final)
        self.event(job['id'], 'finished', final)
        if self.notifications:
            self.pool.submit(self._notify, job['name'], final)

    def _admit_transfers(self):
        """One admission per eligible project per round, under the engine guard."""
        scheduled = self._scheduled_jobs()
        if not scheduled:
            return
        limits = self.preferences()['transfer_limits']
        jobs = Counter(active['job_id'] for active in self.active.values())
        providers = Counter(provider for provider, _ in self._active_scopes.values())
        hosts = Counter(host for _, host in self._active_scopes.values() if host is not None)
        now = time.time()
        waits = {}
        candidates = deque()
        for job in scheduled:
            try:
                provider, key, host = self._transfer_scope(job)
            except ValueError as error:
                self._diagnostic_update('jobs', 'error', error, 'id=?', (job['id'],), state='paused')
                continue
            if key not in waits:
                waits[key] = self._retry_at(key) > now
            if not waits[key] and not job['index_complete']:
                self._queue_index(job['id'])
            if job['state'] == 'running':
                candidates.append((job, provider, host, waits[key]))

        while candidates:
            job, provider, host, waiting = candidates.popleft()
            job_id = job['id']
            file = None
            if not waiting and len(self.active) < limits['global'] and jobs[job_id] < job['concurrency']:
                if provider == 'page-gallery':
                    def eligible(row):
                        _, item_key, item_host = self._transfer_scope(job, row)
                        if item_key not in waits:
                            waits[item_key] = self._retry_at(item_key) > now
                        return not waits[item_key] and hosts[item_host] < limits['http_host']

                    if providers['http'] < limits.get('http', limits['global']):
                        file = self._claim_transfer(job_id, now, eligible)
                elif (providers[provider] < limits.get(provider, limits['global'])
                      and (host is None or hosts[host] < limits['http_host'])):
                    file = self._claim_transfer(job_id, now)
            if file is None:
                if not jobs[job_id]:
                    self._settle_idle_job(job)
                continue
            file_id = file['id']
            active_provider, active_host = provider, host
            if provider == 'page-gallery':
                active_provider, _, active_host = self._transfer_scope(job, file)
            self.active[file_id] = {'id': file_id, 'job_id': job_id, 'path': file['path'], 'bytes': file['bytes'],
                                    'size': file['size'], 'speed': 0, 'state': 'downloading'}
            self._active_scopes[file_id] = active_provider, active_host
            self.pool.submit(self._worker, job, file)
            jobs[job_id] += 1
            providers[active_provider] += 1
            if active_host is not None:
                hosts[active_host] += 1
            candidates.append((job, provider, host, waiting))

    def _schedule(self):
        while not self.stop.is_set():
            self.wake.wait(.05)
            self.wake.clear()
            try:
                with self.guard:
                    self._admit_transfers()
                    self._sample()
            except Exception as exc:
                # Surface scheduler failures; keep service alive for inspection/recovery.
                self._diagnostic_update('jobs', 'error', AppError('scheduler_failed', detail=str(exc)[:500]), "state='running'", state='paused')

    @staticmethod
    def _notify(name, state):
        executable = shutil.which('notify-send')
        if not executable:
            return
        try:
            icon = Path(__file__).with_name('static') / 'brand.svg'
            subprocess.run([executable, '--app-name=DLA', '--icon=' + str(icon), '--',
                            'Descarga completada' if state == 'completed' else 'Descarga con incidencias',
                            str(name)[:200]], timeout=3, check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            # Desktop notification availability must never affect file state.
            pass

    def _sample(self):
        now = time.monotonic()
        for job_id, total in self.network.items():
            history = self.history.setdefault(job_id, deque(maxlen=120))
            last = self.samples.get(job_id, (now, total))
            if now - last[0] >= .5:
                speed = max(0, total-last[1]) / (now-last[0])
                history.append({'t': time.time(), 'speed': speed})
                self.samples[job_id] = (now, total)
            elif job_id not in self.samples:
                self.samples[job_id] = (now, total)

    def _continue(self, job_id):
        if self.stop.is_set() or self.get(job_id)['state'] != 'running':
            raise Interrupted()

    def _worker(self, job, file):
        try:
            with request_cancellation_check(lambda: self._continue(job['id'])):
                dash = self._dash_job(job)
                if dash is not None:
                    self._transfer_dash_video_job(job, file, dash)
                    return
                provider = self._provider_for(job, file)
                if getattr(provider, 'segmented', False):
                    self._transfer_media_hls(job, file, provider)
                elif getattr(provider, 'paired', False):
                    if provider.has_hls:
                        self._transfer_media_hls_pair(job, file, provider)
                    else:
                        self._transfer_media_pair(job, file, provider)
                else:
                    self._transfer(job, file, provider=provider)
        except Interrupted:
            state = 'cancelled' if self.get(job['id'])['state'] == 'cancelled' else 'pending'
            self.db.execute('UPDATE files SET state=? WHERE id=?', (state, file['id']))
        except DestinationUnavailable:
            self._pause_destination(job['id'], file['id'], AppError('destination_disconnected'))
        except Exception as exc:
            if getattr(exc, 'code', None) == 'media_cancelled' and (self.stop.is_set() or self.get(job['id'])['state'] != 'running'):
                state = 'cancelled' if self.get(job['id'])['state'] == 'cancelled' else 'pending'
                self.db.execute('UPDATE files SET state=? WHERE id=?', (state, file['id']))
                return
            if isinstance(exc, OSError) and not isinstance(exc, requests.RequestException):
                code = (_WINDOWS_DESTINATION_PAUSE.get(getattr(exc, 'winerror', None))
                        or _DESTINATION_PAUSE.get(exc.errno))
                if code:
                    self._pause_destination(job['id'], file['id'], AppError(code))
                    return
            temporary = isinstance(exc, (requests.RequestException, TimeoutError, ProviderTemporaryError)) or isinstance(exc, TransferError) and exc.throttled
            retry = temporary or isinstance(exc, TransferError) and exc.retry
            attempts = self.db.rows('SELECT attempts FROM files WHERE id=?', (file['id'],))[0]['attempts']
            delay = min(1800 if temporary else 120, 2 ** min(attempts, 11)) + random.random()
            if isinstance(exc, TransferError):
                delay = max(delay, exc.delay if math.isfinite(exc.delay) else 0)
                if exc.throttled:
                    delay = max(30, delay)
            if isinstance(exc, (ProviderTemporaryError, HTTPHostDeferred)):
                delay = max(delay, exc.retry_after)
            if temporary and not isinstance(exc, HTTPHostDeferred):
                self._defer_provider(time.time() + delay, job, file)
            state = 'pending' if retry and (temporary or attempts < 6) else 'failed'
            job_state = self.get(job['id'])['state']
            if job_state == 'cancelled':
                state = 'cancelled'
            self._diagnostic_update('files', 'error', exc, 'id=?', (file['id'],), state=state, next_attempt=time.time()+delay)
            self.event(job['id'], 'transfer_error', exc, file['id'])
            if isinstance(exc, OSError) and not isinstance(exc, requests.RequestException):
                self._diagnostic_update('jobs', 'error', AppError('destination_problem', detail=str(exc)[:500]),
                                        "id=? AND state IN ('running','indexing')", (job['id'],), state='paused')
        finally:
            with self.guard:
                self.active.pop(file['id'], None)
                self._active_scopes.pop(file['id'], None)
            self.wake.set()

    def _pause_destination(self, job_id, file_id, diagnostic):
        with self.guard, self.db.transaction() as c:
            job = c.execute('SELECT rowid,state FROM jobs WHERE id=?', (job_id,)).fetchone()
            file_state = 'cancelled' if job['state'] == 'cancelled' else 'pending'
            c.execute('UPDATE files SET state=?,next_attempt=0 WHERE id=?', (file_state, file_id))
            write_diagnostic(c, 'files', file_id, 'error', diagnostic)
            if job['state'] in ('running', 'indexing', 'paused'):
                c.execute("UPDATE jobs SET state='paused' WHERE id=?", (job_id,))
                write_diagnostic(c, 'jobs', job['rowid'], 'error', diagnostic)
        self.event(job_id, 'transfer_error', diagnostic, file_id)

    def _transfer(self, job, file, *, provider=None, table='files', activity_id=None, max_bytes=None,
                  body_budget=None):
        if table not in ('files', 'media_tracks', 'media_segments'):
            raise ValueError('Invalid internal transfer table')
        activity_id = file['id'] if activity_id is None else activity_id
        self._continue(job['id'])
        provider = provider or self._provider_for(job)
        source_digest = getattr(provider, 'expected_source_sha1', None)
        expected_sha1 = source_digest(file['source_id']) if source_digest is not None else None
        with (SafeRoot(job['destination'], (job['device'], job['inode'])) as root,
              root.parent(file['path'], writable=True) as (parent, final)):
            part = '.gdd-' + str(file['id']) + '.part'
            if self._adopt_published(root, parent, part, final, job, file, table, max_bytes, expected_sha1):
                return
            fd = root.open_file(parent, part, writable=True)
            try:
                st = root.fstat_file(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise TransferError(AppError('transfer_temp_unsafe'))
                if st.st_nlink != 1:
                    raise TransferError(AppError('transfer_temp_linked'))
                if max_bytes is not None and st.st_size > max_bytes:
                    raise AppError('media_dash_resource_limit')
                sha, md5 = hashlib.sha256(), hashlib.md5()
                offset = 0
                while offset < st.st_size:
                    self._continue(job['id'])
                    chunk = os.read(fd, min(1024 * 1024, st.st_size - offset))
                    if not chunk:
                        break
                    sha.update(chunk); md5.update(chunk); offset += len(chunk)
                if _transfer_identity(root.fstat_file(fd)) != _transfer_identity(st) or offset != st.st_size:
                    raise TransferError(AppError('transfer_temp_changed'))
                etag = strong_etag(file.get('etag'))
                checkpoint = file.get('bytes')
                # Commons revalidates the indexed revision before opening the
                # original. Its published SHA-1 must match before publication,
                # including when the server supplies no usable entity tag.
                resume_identity = etag is not None or (
                    expected_sha1 is not None and type(checkpoint) is int and
                    type(file['size']) is int and 0 < checkpoint < file['size'])
                if (type(checkpoint) is int and 0 < checkpoint < offset and
                        file.get('prefix_hash') and resume_identity):
                    # A crash can leave bytes after the last durable DB checkpoint.
                    # Recover only the independently verified prefix, never the tail.
                    os.lseek(fd, 0, os.SEEK_SET)
                    saved_sha, saved_md5 = hashlib.sha256(), hashlib.md5()
                    remaining = checkpoint
                    while remaining:
                        self._continue(job['id'])
                        root.check_parent(file['path'], parent)
                        chunk = os.read(fd, min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        saved_sha.update(chunk); saved_md5.update(chunk)
                        remaining -= len(chunk)
                    if not remaining and saved_sha.hexdigest() == file['prefix_hash']:
                        os.ftruncate(fd, checkpoint); os.fsync(fd)
                        offset, sha, md5 = checkpoint, saved_sha, saved_md5
                        os.lseek(fd, checkpoint, os.SEEK_SET)
                can_resume = (offset > 0 and offset == checkpoint and
                              sha.hexdigest() == file['prefix_hash'] and resume_identity)
                # A verified segment may have been fully checkpointed before
                # the worker recorded its hash or published it.
                if (table == 'media_segments' and can_resume and file['size'] == offset
                        and file.get('source_sha256') == sha.hexdigest()):
                    verification = 'source-sha256'
                    self._verify_and_publish_transfer(root, parent, part, final, fd, job, file, table,
                                                      activity_id, offset, verification, sha.hexdigest())
                    return
                if offset and not can_resume:
                    self.event(job['id'], 'restart', 'Parcial reiniciado: no hay identidad remota y prefijo verificables', activity_id)
                if not can_resume:
                    offset = 0; sha = hashlib.sha256(); md5 = hashlib.md5()
                    os.ftruncate(fd, 0); os.lseek(fd, 0, os.SEEK_SET)
                headers = {'Accept-Encoding': 'identity'}
                if offset:
                    headers['Range'] = f'bytes={offset}-'
                    if etag is not None:
                        headers['If-Range'] = etag
                response = provider.open_file(file['source_id'], file.get('resource_key'), headers=headers)
                with response:
                    status = response.status_code
                    redirected_delay = getattr(response, 'redirect_host_retry_after', None)
                    if status in (429, 503) and type(redirected_delay) in (int, float) and redirected_delay > 0:
                        raise HTTPHostDeferred(redirected_delay)
                    if status == 416:
                        os.ftruncate(fd, 0)
                        self.db.execute(f'UPDATE {table} SET bytes=0,etag=NULL,prefix_hash=NULL WHERE id=?', (file['id'],))
                        raise TransferError(AppError('transfer_range_rejected'), retry=True)
                    if status == 403:
                        body = bytearray()
                        for chunk in response.iter_content(8192):
                            body.extend(chunk)
                            if len(body) >= 65536:
                                break
                        if any(reason in body for reason in (b'rateLimitExceeded', b'userRateLimitExceeded', b'downloadQuotaExceeded')):
                            raise TransferError(AppError('transfer_quota_transfer'), True, 60, True)
                    if status in (429, 500, 502, 503, 504):
                        delay = 0
                        retry_after = response.headers.get('Retry-After', '')
                        try:
                            delay = float(retry_after)
                        except ValueError:
                            try:
                                delay = max(0, parsedate_to_datetime(retry_after).timestamp()-time.time())
                            except (ValueError, TypeError):
                                pass
                        raise TransferError(AppError('transfer_http_retry', status=status), True, delay, True)
                    if status not in (200, 206):
                        raise TransferError(AppError('transfer_http_denied', status=status))
                    if response.headers.get('Content-Encoding', 'identity').lower() not in ('identity',''):
                        raise TransferError(AppError('transfer_compressed_range'))
                    mime = response.headers.get('Content-Type', '').lower()
                    attachment = 'attachment' in response.headers.get('Content-Disposition', '').lower()
                    if 'text/html' in mime and not attachment and not getattr(provider, 'accept_html', False):
                        raise TransferError(AppError(getattr(provider, 'unexpected_html_code', 'transfer_google_html')))
                    new_etag = strong_etag(response.headers.get('ETag'))
                    total = file['size']
                    length_header = response.headers.get('Content-Length')
                    length = int(length_header) if length_header is not None else None
                    if length is not None and length < 0:
                        raise TransferError(AppError('transfer_length_invalid'))
                    restart = status == 200 and offset > 0
                    if status == 206:
                        match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers.get('Content-Range',''))
                        if not match:
                            raise TransferError(AppError('transfer_content_range_invalid'))
                        start, end, remote_total = map(int, match.groups())
                        if start != offset or end < start or end >= remote_total or (length is not None and length != end-start+1):
                            raise TransferError(AppError('transfer_range_mismatch'))
                        if offset and etag is not None and new_etag != etag:
                            os.ftruncate(fd, 0)
                            self.db.execute(f'UPDATE {table} SET bytes=0,etag=NULL,prefix_hash=NULL WHERE id=?', (file['id'],))
                            raise TransferError(AppError('transfer_remote_changed'), retry=True)
                        if total is not None and total != remote_total:
                            raise TransferError(AppError('transfer_remote_size_changed'))
                        total = remote_total
                    elif getattr(provider, 'inventory_size_is_estimate', False):
                        # A full response replaces RSS metadata or a previous response's size.
                        total = length
                    else:
                        if total is not None and length is not None and total != length:
                            raise TransferError(AppError('transfer_length_manifest_mismatch'))
                        total = total if total is not None else length
                    if max_bytes is not None and total is not None and total > max_bytes:
                        raise AppError('media_dash_resource_limit')
                    body_start = 0 if restart else offset
                    if body_budget is not None and total is not None:
                        body_budget.require(total - body_start)
                    if total is not None:
                        free = root.free_bytes(fd, reclaim_partial=restart)
                        if total - body_start > free:
                            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
                    if restart:
                        self.event(job['id'], 'restart', 'Servidor ignoró Range; reinicio seguro', activity_id)
                        os.ftruncate(fd, 0)
                        os.lseek(fd, 0, os.SEEK_SET)
                        offset, sha, md5 = 0, hashlib.sha256(), hashlib.md5()
                        self.db.execute(f'UPDATE {table} SET bytes=0,etag=NULL,prefix_hash=NULL WHERE id=?', (file['id'],))
                    self.db.execute(f'UPDATE {table} SET etag=?,size=?,remote_modified=? WHERE id=?', (new_etag, total, response.headers.get('Last-Modified'), file['id']))
                    last = time.monotonic(); window_bytes = 0; received = 0
                    try:
                        # Allow one byte to distinguish EOF from oversized bodies
                        # when the response has no declared length.
                        read_limit = body_budget.remaining + 1 if body_budget is not None else None
                        for chunk in iter_segment_body(response, 256*1024, read_limit):
                            if not chunk:
                                continue
                            if body_budget is not None:
                                body_budget.consume(len(chunk))
                            self._continue(job['id'])
                            root.check_parent(file['path'], parent)
                            if max_bytes is not None and offset + len(chunk) > max_bytes:
                                raise AppError('media_dash_resource_limit')
                            if not getattr(provider, 'accept_html', False) and not attachment and offset == 0 and chunk.lstrip()[:40].lower().startswith((b'<!doctype html',b'<html')):
                                raise TransferError(AppError(getattr(provider, 'unexpected_html_code', 'transfer_unexpected_html')))
                            view = memoryview(chunk)
                            while view:
                                written = os.write(fd, view)
                                if written <= 0:
                                    raise OSError(errno.EIO, os.strerror(errno.EIO))
                                sha.update(view[:written])
                                md5.update(view[:written])
                                offset += written
                                view = view[written:]
                            received += len(chunk); window_bytes += len(chunk)
                            if total is not None and offset > total:
                                raise TransferError(AppError('transfer_excess_size'))
                            now = time.monotonic()
                            with self.guard:
                                self.network[job['id']] = self.network.get(job['id'], 0) + len(chunk)
                                self.active[activity_id].update(bytes=offset, size=total, speed=window_bytes/max(.001, now-last))
                            if now-last >= 1:
                                os.fsync(fd)
                                self.db.execute(f'UPDATE {table} SET bytes=?,prefix_hash=? WHERE id=?', (offset, sha.hexdigest(), file['id']))
                                last = now; window_bytes = 0
                    finally:
                        os.fsync(fd)
                        self.db.execute(f'UPDATE {table} SET bytes=?,prefix_hash=? WHERE id=?', (offset, sha.hexdigest(), file['id']))
                    if length is not None and received != length or total is not None and offset != total:
                        raise TransferError(AppError('transfer_download_incomplete'), retry=True)
                    if file.get('source_sha256') and sha.hexdigest() != file['source_sha256'].lower():
                        os.ftruncate(fd, 0)
                        self.db.execute(f'UPDATE {table} SET bytes=0,prefix_hash=NULL,etag=NULL WHERE id=?', (file['id'],))
                        raise TransferError(AppError('transfer_sha256_mismatch'), retry=True)
                    if file['md5'] and md5.hexdigest().lower() != file['md5'].lower():
                        os.ftruncate(fd, 0)
                        self.db.execute(f'UPDATE {table} SET bytes=0,prefix_hash=NULL,etag=NULL WHERE id=?', (file['id'],))
                        raise TransferError(AppError('transfer_md5_mismatch'), retry=True)
                    verification = 'source-sha256' if file.get('source_sha256') else 'source-md5' if file['md5'] else 'size-only' if total is not None else 'unverified'
                    self._verify_and_publish_transfer(root, parent, part, final, fd, job, file, table,
                                                      activity_id, offset, verification, sha.hexdigest(),
                                                      expected_sha1=expected_sha1)
            finally:
                os.close(fd)

    def _verify_and_publish_transfer(self, root, parent, part, final, fd, job, file, table,
                                     activity_id, offset, verification, expected, *, expected_sha1=None):
        staged = root.fstat_file(fd)
        if staged.st_size != offset or staged.st_nlink != 1:
            raise TransferError(AppError('transfer_temp_changed'))
        identity = _transfer_identity(staged)
        with self.guard:
            self._continue(job['id'])
            self.db.execute(f"UPDATE {table} SET state='verifying',local_hash=NULL,verification=NULL WHERE id=?",
                            (file['id'],))
            active = self.active.get(activity_id)
            if table == 'files' and active is not None:
                active.update(state='verifying', speed=0)
        digest, _, sha1 = self._hash_local_transfer(root, fd, identity, job['id'], 'transfer_temp_changed',
                                                   check_sha1=bool(expected_sha1))
        if digest != expected:
            raise TransferError(AppError('transfer_temp_changed'))
        if expected_sha1:
            if sha1 != expected_sha1:
                root.check_parent(file['path'], parent)
                os.ftruncate(fd, 0)
                os.fsync(fd)
                self.db.execute(f'UPDATE {table} SET bytes=0,prefix_hash=NULL,etag=NULL WHERE id=?', (file['id'],))
                raise TransferError(AppError('transfer_sha1_mismatch'), retry=True)
            if verification in ('size-only', 'unverified'):
                verification = 'source-sha1'
        self.db.execute(f"UPDATE {table} SET local_hash=?,verification=? WHERE id=?",
                        (digest, verification, file['id']))
        self._publish_completed(root, parent, part, final, fd, job, file, table,
                                activity_id, offset, verification, verified_identity=identity)

    def _hash_local_transfer(self, root, fd, identity, job_id, changed_code, *, check_md5=False, check_sha1=False):
        digest = hashlib.sha256()
        md5 = hashlib.md5() if check_md5 else None
        sha1 = hashlib.sha1() if check_sha1 else None
        os.lseek(fd, 0, os.SEEK_SET)
        remaining = identity[2]
        while remaining:
            self._continue(job_id)
            root.check()
            chunk = os.read(fd, min(1024 * 1024, remaining))
            if not chunk:
                raise TransferError(AppError(changed_code))
            digest.update(chunk)
            if md5 is not None:
                md5.update(chunk)
            if sha1 is not None:
                sha1.update(chunk)
            remaining -= len(chunk)
        if _transfer_identity(root.fstat_file(fd)) != identity:
            raise TransferError(AppError(changed_code))
        return digest.hexdigest(), md5.hexdigest() if md5 is not None else None, sha1.hexdigest() if sha1 is not None else None

    def _adopt_published(self, root, parent, part, final, job, file, table, max_bytes, expected_sha1):
        """Recover a stable published file from its saved hash and known link."""
        try:
            fd = root.open_file(parent, final)
        except FileNotFoundError:
            return False
        try:
            initial = root.fstat_file(fd)
            if not stat.S_ISREG(initial.st_mode):
                raise TransferError(AppError('transfer_target_not_regular'))
            valid_links = (1, 2) if root.allows_link_recovery else (1,)
            if (not file['local_hash'] or initial.st_nlink not in valid_links
                    or file['size'] not in (None, initial.st_size)):
                raise TransferError(AppError('transfer_target_exists'))
            if max_bytes is not None and initial.st_size > max_bytes:
                raise AppError('media_dash_resource_limit')
            identity = _transfer_identity(initial)
            digest, md5, sha1 = self._hash_local_transfer(root, fd, identity, job['id'], 'transfer_final_changed',
                                                         check_md5=bool(file['md5']), check_sha1=bool(expected_sha1))
            if digest != file['local_hash']:
                raise TransferError(AppError('transfer_target_exists'))
            if file.get('source_sha256') and digest != file['source_sha256'].lower():
                raise TransferError(AppError('transfer_sha256_mismatch'))
            if file['md5'] and md5 != file['md5'].lower():
                raise TransferError(AppError('transfer_md5_mismatch'))
            if expected_sha1 and sha1 != expected_sha1:
                raise TransferError(AppError('transfer_sha1_mismatch'))
            self._continue(job['id'])
            root.check_parent(file['path'], parent)
            named = root.stat_file(parent, final)
            if _transfer_identity(named) != identity or _transfer_identity(root.fstat_file(fd)) != identity:
                raise TransferError(AppError('transfer_final_changed'))
            if initial.st_nlink == 2:
                try:
                    temporary = root.stat_file(parent, part)
                except FileNotFoundError:
                    raise TransferError(AppError('transfer_final_changed')) from None
                if _transfer_identity(temporary) != identity:
                    raise TransferError(AppError('transfer_final_changed'))
                root.unlink_file(parent, part)
            # Directory I/O can block on a slow volume for seconds.
            root.sync_parent(parent)
            named = _transfer_identity(root.stat_file(parent, final))
            if named[:4] != identity[:4] or named[-1] != 1 or named != _transfer_identity(root.fstat_file(fd)):
                raise TransferError(AppError('transfer_final_changed'))
            root.check_parent(file['path'], parent)
            with self.guard:
                self._continue(job['id'])
                self.db.execute(f"UPDATE {table} SET state='completed',bytes=?,error=NULL,verification=coalesce(?,verification) WHERE id=?",
                                (initial.st_size, 'source-sha256' if file.get('source_sha256') else
                                 'source-sha1' if expected_sha1 and not file['md5'] else None, file['id']))
            return True
        finally:
            os.close(fd)

    def _publish_completed(self, root, parent, part, final, fd, job, file, table,
                           activity_id, offset, verification, *, anonymous=False, verified_identity=None):
        self._continue(job['id'])
        root.check_parent(file['path'], parent)
        opened = root.fstat_file(fd)
        if (opened.st_size != offset or
                (verified_identity is not None and _transfer_identity(opened) != verified_identity)):
            raise TransferError(AppError('transfer_temp_changed'))
        identity = _transfer_identity(opened)
        if anonymous:
            if opened.st_nlink != 0:
                raise TransferError(AppError('transfer_temp_changed'))
        else:
            staged = root.stat_file(parent, part)
            if staged.st_nlink != 1 or _transfer_identity(staged) != identity:
                raise TransferError(AppError('transfer_temp_changed'))
        moved = root.publish_file(parent, part, final, fd, anonymous=anonymous)
        root.check_parent(file['path'], parent)
        published = root.stat_file(parent, final)
        if _transfer_identity(published)[:4] != identity[:4]:
            raise TransferError(AppError('transfer_final_changed'))
        if not moved:
            root.sync_parent(parent)
            temporary = root.stat_file(parent, part)
            if temporary.st_nlink != 2 or _transfer_identity(temporary) != _transfer_identity(root.fstat_file(fd)):
                raise TransferError(AppError('transfer_temp_changed'))
            root.unlink_file(parent, part)
        root.sync_parent(parent)
        published = _transfer_identity(root.stat_file(parent, final))
        if published[:4] != identity[:4] or published[-1] != 1 or published != _transfer_identity(root.fstat_file(fd)):
            raise TransferError(AppError('transfer_final_changed'))
        root.check_parent(file['path'], parent)
        with self.guard:
            self._continue(job['id'])
            self.db.execute(f"UPDATE {table} SET state='completed',bytes=?,error=NULL WHERE id=?", (offset, file['id']))
        self.event(job['id'], 'completed' if table == 'files' else 'media_segment_completed' if table == 'media_segments' else 'media_track_completed', verification, activity_id)

    def jobs(self):
        # State, selected totals and file counters form one local snapshot.
        # Selection and scheduling must not interleave between these queries.
        with self.guard, self.db.mutex:
            return self._jobs()

    def _jobs(self):
        jobs = self.db.rows('SELECT j.rowid AS diagnostic_rowid,j.*,coalesce(p.priority,0) priority FROM jobs j '
                            'LEFT JOIN job_policy p ON p.job_id=j.id ORDER BY j.created DESC LIMIT 100')
        jobs = enrich_rows(self.db, 'jobs', jobs, ('error', 'warning'))
        for job in jobs:
            mode = None
            try:
                if job['source'].startswith('media:'):
                    identity, mode = self._media_plan_source(self.db.conn, job['id'])
                else:
                    identity = self._saved_source(job)
                job['provider'] = identity.get('provider', 'google-drive')
                job['source_kind'] = identity.get('kind', 'folder')
            except (ValueError, RuntimeError):
                job['provider'], job['source_kind'] = 'unknown', 'unknown'
            stats = self.db.rows("""SELECT count(*) total_files, coalesce(sum(size),0) known_total_bytes,
              sum(CASE WHEN size IS NULL THEN 1 ELSE 0 END) unknown_files,
              max(CASE WHEN state='completed' THEN id END) latest_completed,
              coalesce(sum(CASE WHEN state='completed' THEN 1 ELSE 0 END),0) completed_files,
              coalesce(sum(CASE WHEN state='completed' THEN bytes ELSE 0 END),0) completed_bytes,
              coalesce(sum(bytes),0) downloaded_bytes FROM files WHERE job_id=? AND selected=1 AND retired=0 AND source_status NOT IN ('missing','unsupported')""", (job['id'],))[0]
            latest_completed = stats.pop('latest_completed')
            job['redownload_version'] = (str(latest_completed) if latest_completed is not None
                                         and self._redownload_recipe(job, job['provider']) is not None else None)
            job.update(stats)
            job.update(self.db.rows("SELECT count(*) all_files, coalesce(sum(selected=0 OR source_status='unsupported'),0) excluded_files FROM files WHERE job_id=? AND retired=0 AND source_status<>'missing'", (job['id'],))[0])
            source_counts = self.db.rows('SELECT source_status,count(*) n FROM files WHERE job_id=? AND retired=0 GROUP BY source_status', (job['id'],))
            job['source_counts'] = {r['source_status']: r['n'] for r in source_counts}
            folders = self.db.rows("""SELECT count(*) folders_discovered,
              coalesce(sum(CASE WHEN state='completed' THEN 1 ELSE 0 END),0) folders_indexed,
              max(error) index_error FROM folders WHERE job_id=? AND seen_revision=?""", (job['id'],job['revision']))[0]
            job.update(folders)
            index_errors = self.db.rows("SELECT rowid AS diagnostic_rowid,error FROM folders WHERE job_id=? AND seen_revision=? AND error IS NOT NULL ORDER BY error DESC LIMIT 1", (job['id'], job['revision']))
            index_errors = enrich_rows(self.db, 'folders', index_errors, ('error',))
            if index_errors:
                for key, value in index_errors[0].items():
                    job['index_' + key] = value
            job['index_state'] = ('completed' if job['index_complete'] else 'waiting'
                                  if job['state'] in ('indexing', 'running') and self._provider_wait_until(job) > time.time()
                                  else 'failed' if folders['index_error']
                                  else 'indexing' if job['state'] in ('running','indexing') else 'pending')
            job['total_bytes'] = None if stats['unknown_files'] else stats['known_total_bytes']
            if mode == 'paired-assembly' and not stats['completed_files']:
                tracks = self.db.rows("""SELECT count(*) n, sum(t.bytes) bytes,
                  CASE WHEN count(t.size)=count(*) THEN sum(t.size) END total_bytes,
                  min(t.state='completed') all_ready FROM media_tracks t
                  JOIN files f ON f.id=t.file_id WHERE f.job_id=? AND f.selected=1
                  AND f.retired=0 AND f.state<>'verifying'""", (job['id'],))[0]
                if tracks['n'] == 2:
                    job['track_progress'] = {'bytes': tracks['bytes'], 'total_bytes': tracks['total_bytes'],
                                             'assembling': job['state'] == 'running' and bool(tracks['all_ready'])}
            with self.guard:
                job['index_active'] = job['id'] in self.indexing
                job['active'] = [dict(a) for a in self.active.values() if a['job_id'] == job['id']]
                job['history'] = list(self.history.get(job['id'], []))
                job['network_bytes_session'] = self.network.get(job['id'], 0)
            job['retry_at'] = self._provider_wait_until(job) if job['state'] in ('running', 'indexing') else 0
            job['speed'] = sum(a['speed'] for a in job['active'])
        return jobs

    def files(self, job_id, offset=0, limit=100, search='', state=''):
        self.get(job_id)
        offset = max(0, int(offset)); limit = max(1, min(100, int(limit)))
        where, args = 'job_id=?', [job_id]
        if search:
            where += " AND instr(lower(path),lower(?))>0"; args.append(search[:500])
        if state:
            where += ' AND state=?'; args.append(state)
        total = self.db.rows('SELECT count(*) n FROM files WHERE '+where, args)[0]['n']
        rows = self.db.rows('SELECT rowid AS diagnostic_rowid,id,path,size,bytes,state,error,verification,source_status,source_name,checked_at,check_error,retired,selected FROM files WHERE '+where+' ORDER BY id LIMIT ? OFFSET ?', args+[limit,offset])
        rows = enrich_rows(self.db, 'files', rows, ('error', 'check_error'))
        return {'items': rows, 'total': total}

    def close(self):
        self.stop.set()
        self.media.close()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=5)
        self.pool.shutdown(wait=True)
        self.index_pool.shutdown(wait=True)
        # Preserve download intent across service/OS restarts. Explicit pause/cancel
        # remains durable and is never changed by startup.
        self.db.execute("UPDATE jobs SET state='paused' WHERE state='checking'")
        self.db.close()
