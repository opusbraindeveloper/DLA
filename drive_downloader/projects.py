"""Saved project reconciliation. Remote absence never deletes local content."""
import hashlib
import json
import math
import random
import re
from email.utils import parsedate_to_datetime

import requests

from .provider import ProviderTemporaryError
from .errors import AppError
from .diagnostics import write_diagnostic
import os
import stat
import time
from pathlib import Path, PurePosixPath

from .storage import SafeRoot, safe_name
from .http_transport import strong_etag
from .media_catalog import MediaItem, MediaSelection
from .plans import DownloadItem, DownloadPlan, ExecutionSettings
from .request_pacing import HTTPHostDeferred, request_cancellation_check


class ScanStopped(Exception):
    pass


class Projects:
    def download_plan(self, job_id):
        """Export saved public metadata without network access or access keys.

        This is a snapshot of currently observed items, not proof of remote
        completeness or a credential-bearing executable transfer request.
        """
        with self.db.transaction() as c:
            job = c.execute('SELECT j.*,coalesce(p.priority,0) AS priority FROM jobs j '
                            'LEFT JOIN job_policy p ON p.job_id=j.id WHERE j.id=?', (job_id,)).fetchone()
            if job is None:
                raise AppError('project_not_found')
            job = dict(job)
            folders = c.execute("SELECT source_id,path,resource_key IS NOT NULL AS keyed FROM folders "
                                "WHERE job_id=? AND seen_revision=? AND path<>''",
                                (job_id, job['revision'])).fetchall()
            files = c.execute("SELECT source_id,path,size,md5,source_sha256,selected,state,bytes,etag,prefix_hash,"
                              "resource_key IS NOT NULL AS keyed FROM files WHERE job_id=? AND retired=0 "
                              "AND source_status NOT IN ('missing','unsupported') ORDER BY id", (job_id,)).fetchall()
            if job['source'].startswith('media:'):
                info, transfer_mode = self._media_plan_source(c, job_id)
            else:
                info, transfer_mode = self._saved_source(job), 'direct'

        provider = info.get('provider', 'google-drive')
        default_access = 'link' if provider in ('http', 'media', 'dropbox', 'page-gallery') else 'public'
        access_mode = 'public-resource-key' if info.get('resource_key') else default_access
        selected_parents = set()
        for row in files:
            if row['selected']:
                parts = row['path'].split('/')
                selected_parents.update('/'.join(parts[:n]) for n in range(1, len(parts)))
        items = [DownloadItem(r['source_id'], Path(r['path']).name, r['path'], kind='folder',
                              access_mode='public-resource-key' if r['keyed'] else default_access,
                              selected=r['path'] in selected_parents) for r in folders]
        for row in files:
            hashes = {kind: digest for kind, digest in (('md5', row['md5']), ('sha256', row['source_sha256']))
                      if digest}
            checkpoint = None
            if (transfer_mode == 'direct' and row['state'] != 'completed' and row['bytes'] > 0
                    and (row['size'] is None or row['bytes'] < row['size'])
                    and strong_etag(row['etag']) and re.fullmatch(r'[0-9a-f]{64}', row['prefix_hash'] or '')):
                checkpoint = row['bytes']
            items.append(DownloadItem(row['source_id'], Path(row['path']).name, row['path'],
                                      size=row['size'], selected=bool(row['selected']), hashes=hashes or None,
                                      access_mode='public-resource-key' if row['keyed'] else default_access,
                                      transfer_mode=transfer_mode, resume_checkpoint_bytes=checkpoint))
        warnings = ['El inventario observado no certifica la exhaustividad del origen.']
        if not job['index_complete']:
            warnings.append('Indexación sin finalizar; el inventario es provisional.')
        return DownloadPlan(provider, info['id'], info.get('kind', 'folder'), access_mode, tuple(items),
                            display_name=job['name'], warnings=tuple(warnings),
                            execution=ExecutionSettings(job['concurrency'], job['priority']),
                            inventory_revision=job['revision'], index_complete=bool(job['index_complete']))

    @staticmethod
    def _media_plan_source(connection, job_id):
        # Use saved activation evidence. Export works with the media backend off
        # and never resolves an extractor URL or copies the catalog to the wire.
        binding = connection.execute("SELECT f.source_id, m.catalog, m.selection, d.job_id IS NOT NULL AS dash "
                                     "FROM folders f JOIN media_jobs m ON m.job_id=f.job_id "
                                     "LEFT JOIN media_dash_video_jobs d ON d.job_id=f.job_id "
                                     "WHERE f.job_id=? AND f.path=''", (job_id,)).fetchone()
        if binding is None:
            raise AppError('media_invalid')
        if binding['dash']:
            mode = 'dash-assembly'
        else:
            catalog = MediaItem.from_dict(json.loads(binding['catalog']))
            selection = MediaSelection.from_dict(json.loads(binding['selection']))
            tracks = selection.resolve(catalog)
            hls = any(track.delivery == 'hls' for track in tracks)
            if len(tracks) > 1:
                mode = 'paired-hls-assembly' if hls else 'paired-assembly'
            else:
                mode = 'hls-assembly' if hls else 'direct'
        return {'provider': 'media', 'id': binding['source_id'], 'kind': 'file'}, mode

    def match_source(self, source):
        info = self.provider.parse(source)
        identity = (info.get('provider', 'google-drive'), info['id'], info.get('resource_key'))
        matches = []
        for job in self.db.rows('SELECT * FROM jobs ORDER BY created DESC'):
            try:
                saved = self._saved_source(job)
                if (saved.get('provider', 'google-drive'), saved['id'], saved.get('resource_key')) == identity:
                    matches.append(job)
            except ValueError:
                continue
        return matches

    def rename(self, job_id, name):
        self.get(job_id)
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 160:
            raise AppError('project_name_invalid')
        self.db.execute('UPDATE jobs SET name=?,name_custom=1 WHERE id=?', (name.strip(), job_id))
        return self.get(job_id)

    def refresh_index(self, job_id):
        job = self.get(job_id)
        with self.guard:
            if job_id in self.indexing or job_id in self.checking:
                raise AppError('project_review_busy')
            revision = job['revision'] + 1
            root = self._saved_source(job)
            with self.db.transaction() as c:
                c.execute("UPDATE folders SET state='unseen',error=NULL WHERE job_id=?", (job_id,))
                c.execute("UPDATE folders SET state='pending',seen_revision=?,resource_key=? WHERE job_id=? AND source_id=?",
                          (revision, root.get('resource_key'), job_id, root['id']))
                c.execute('UPDATE jobs SET state=?,index_complete=0,revision=?,error=NULL WHERE id=?',
                          ('running' if job['state'] == 'running' else 'indexing', revision, job_id))
            self._queue_index(job_id)
        self.event(job_id, 'index', f'Revisión rápida {revision}')
        return self.get(job_id)

    @staticmethod
    def _available_path(c, job_id, proposed, ident, *, preserve_extension=False):
        path = proposed
        stem, extension = os.path.splitext(proposed) if preserve_extension else (proposed, '')
        suffix = hashlib.sha256(str(ident).encode()).hexdigest()[:10]
        count = 0
        while (c.execute('SELECT 1 FROM files WHERE job_id=? AND path_key=?', (job_id, path.casefold())).fetchone()
               or c.execute('SELECT 1 FROM folders WHERE job_id=? AND path_key=?', (job_id, path.casefold())).fetchone()):
            count += 1
            path = stem + '~' + suffix + (f'-{count}' if count > 1 else '') + extension
        return path

    def _new_version(self, c, old, revision, *, size=None, md5=None, source_sha256=None,
                     source_status='changed'):
        # Keep the completed original as history; do not overwrite or rename its bytes.
        c.execute("UPDATE files SET retired=1,source_status='superseded' WHERE id=?", (old['id'],))
        p = PurePosixPath(old['path'])
        stem = safe_name(p.stem)[:120]
        proposed = str(p.with_name(f'{stem}~v{revision}{p.suffix}'))
        path = self._available_path(c, old['job_id'], proposed, str(old['id']) + str(revision))
        cursor = c.execute("""INSERT INTO files(job_id,source_id,resource_key,path,path_key,size,md5,source_sha256,
          source_parent,source_name,seen_revision,selected,source_status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (old['job_id'], old['source_id'], old['resource_key'], path, path.casefold(), size, md5, source_sha256,
                   old['source_parent'], old['source_name'], revision, old.get('selected', 1), source_status))
        return cursor.lastrowid

    def _replace_inventory_revision(self, c, old, entry, parent, revision, entry_size):
        old.update(source_id=entry['id'], source_name=entry['name'],
                   source_parent=parent, resource_key=entry.get('resource_key'))
        if old['state'] in ('completed', 'downloading', 'verifying') or old['local_hash'] is not None:
            self._new_version(c, old, revision, size=entry_size)
            return
        # A partial from an earlier revision must not supply bytes to the new one.
        c.execute("""UPDATE files SET source_id=?,source_name=?,source_parent=?,resource_key=?,
            seen_revision=?,source_status='changed',state='pending',size=?,md5=NULL,source_sha256=NULL,
            bytes=0,etag=NULL,prefix_hash=NULL,local_hash=NULL,verification=NULL,remote_modified=NULL,
            checked_at=NULL,attempts=0,next_attempt=0,error=NULL,check_error=NULL WHERE id=?""",
                  (old['source_id'], old['source_name'], parent, old['resource_key'], revision, entry_size, old['id']))

    def _redownload_recipe(self, job, provider=None):
        if (job['state'] != 'completed' or not job['index_complete'] or job['id'] in self.indexing
                or job['id'] in self.checking or self.stop.is_set()):
            return None
        if job['source'].startswith('media:'):
            return self._media_redownload_recipe(job)
        if provider is None:
            provider = self._saved_source(job).get('provider', 'google-drive')
        return () if provider in ('google-drive', 'http', 'github-release', 'dropbox', 'wikimedia-commons', 'rss-media') else None

    def redownload_project(self, job_id, expected_version):
        if not isinstance(expected_version, str) or not re.fullmatch(r'[1-9][0-9]{0,18}', expected_version):
            raise AppError('redownload_stale')
        with self.guard, self.db.transaction() as c:
            job = self.get(job_id)
            recipe = self._redownload_recipe(job)
            if recipe is None or any(
                    transfer['job_id'] == job_id for transfer in self.active.values()):
                raise AppError('redownload_stale')
            files = c.execute("""SELECT * FROM files WHERE job_id=? AND selected=1 AND retired=0
                                  AND state='completed' AND source_status NOT IN ('missing','unsupported')
                                  ORDER BY id""", (job_id,)).fetchall()
            if not files or str(files[-1]['id']) != expected_version:
                raise AppError('redownload_stale')
            if recipe:
                source_id, media_size, tracks = recipe
                if len(files) != 1 or files[0]['source_id'] != source_id:
                    raise AppError('media_invalid')
            for row in files:
                old = dict(row)
                size = media_size if recipe else old['size']
                file_id = self._new_version(c, old, job['revision'], size=size, md5=old['md5'],
                                            source_sha256=old['source_sha256'], source_status=old['source_status'])
                if recipe:
                    self._insert_media_tracks(c, file_id, tracks)
            c.execute("UPDATE jobs SET state='running',error=NULL WHERE id=?", (job_id,))
            c.execute('INSERT INTO job_policy(job_id,last_scheduled) VALUES(?,?) '
                      'ON CONFLICT(job_id) DO UPDATE SET last_scheduled=excluded.last_scheduled',
                      (job_id, time.time()))
        self.event(job_id, 'action', 'redownload')
        self.wake.set()
        return self.get(job_id)

    def _scan_allowed(self, job_id):
        job = self.get(job_id)
        if (self.stop.is_set() or job['state'] not in ('running', 'indexing')
                or self._provider_wait_until(job) > time.time()):
            raise ScanStopped()

    def _index_retry(self, job_id, exc):
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
        temporary = isinstance(exc, (ProviderTemporaryError, requests.ConnectionError,
                                     requests.Timeout, requests.exceptions.ChunkedEncodingError))
        if not temporary and status not in (429, 500, 502, 503, 504):
            return False
        key = 'index_attempts:' + job_id
        with self.db.transaction() as c:
            row = c.execute('SELECT value FROM recovery WHERE key=?', (key,)).fetchone()
            attempts = min(10, int(row[0]) + 1) if row else 1
            c.execute('INSERT INTO recovery(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                      (key, attempts))
        delay = max(30, min(300, 2 ** attempts)) + random.random()
        if isinstance(exc, (ProviderTemporaryError, HTTPHostDeferred)):
            delay = max(delay, exc.retry_after)
        elif status is not None:
            raw = exc.response.headers.get('Retry-After', '')
            try:
                server_delay = float(raw)
            except ValueError:
                try:
                    server_delay = parsedate_to_datetime(raw).timestamp() - time.time()
                except (ValueError, TypeError, OverflowError):
                    server_delay = 0
            if math.isfinite(server_delay):
                delay = max(delay, server_delay)
        self._defer_provider(time.time() + delay, self.get(job_id))
        waiting = RuntimeError('Espera temporal del origen: ' + str(exc)[:500])
        waiting.diagnostic = getattr(exc, 'diagnostic', None) or AppError('source_wait', detail=str(exc)[:500])
        self._diagnostic_update('jobs', 'error', waiting,
                                "id=? AND state IN ('indexing','running')", (job_id,))
        self.event(job_id, 'index_wait', exc)
        return True

    def _index_project(self, job_id):
        try:
            job = self.get(job_id)
            revision = job['revision']
            with SafeRoot(job['destination'], (job['device'], job['inode'])) as root:
                while True:
                    self._scan_allowed(job_id)
                    rows = self.db.rows("SELECT * FROM folders WHERE job_id=? AND state='pending' LIMIT 1", (job_id,))
                    if not rows:
                        with self.db.transaction() as c:
                            self._scan_allowed(job_id)
                            # Absence is recorded only after ALL observed folders succeed.
                            c.execute("UPDATE files SET source_status='missing' WHERE job_id=? AND retired=0 AND seen_revision<>?", (job_id, revision))
                            c.execute("UPDATE jobs SET index_complete=1,last_indexed_at=?,state=CASE WHEN state='indexing' THEN 'ready' ELSE state END,error=NULL WHERE id=?",
                                      (time.time(), job_id))
                        self.db.execute('DELETE FROM recovery WHERE key=?', ('index_attempts:' + job_id,))
                        self.wake.set()
                        return
                    folder = rows[0]
                    self.db.execute("UPDATE folders SET state='indexing' WHERE job_id=? AND source_id=?", (job_id, folder['source_id']))
                    provider = self._provider_for(job)
                    size_is_estimate = getattr(provider, 'inventory_size_is_estimate', False)
                    file_revision_bounds = getattr(provider, 'file_revision_bounds', None)
                    checked_listing = getattr(provider, 'list_folder_checked', None)
                    if checked_listing is None:
                        listing = provider.list_folder(folder['source_id'], folder['resource_key'])
                    else:
                        listing = checked_listing(folder['source_id'], folder['resource_key'],
                                                  check=lambda: self._scan_allowed(job_id))
                    self._scan_allowed(job_id)
                    if not listing.get('complete'):
                        raise AppError('listing_incomplete', detail=str(listing.get('warning') or 'no verificable'))
                    with self.db.transaction() as c:
                        self._scan_allowed(job_id)
                        if listing.get('warning'):
                            rowid = c.execute('SELECT rowid FROM jobs WHERE id=?', (job_id,)).fetchone()[0]
                            write_diagnostic(c, 'jobs', rowid, 'warning', listing.get('warning_diagnostic') or listing['warning'])
                        if not folder['path']:
                            c.execute('UPDATE jobs SET name=? WHERE id=? AND name_custom=0', (listing.get('name') or 'Carpeta de Drive', job_id))
                        seen = set()
                        for entry in listing['entries']:
                            entry_size = entry.get('size')
                            source_sha256 = entry.get('source_sha256')
                            if source_sha256 is not None:
                                if not isinstance(source_sha256, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', source_sha256):
                                    raise AppError('source_sha256_invalid')
                                source_sha256 = source_sha256.lower()
                            if entry['id'] in seen:
                                continue
                            seen.add(entry['id'])
                            name = safe_name(entry['name'])
                            proposed = '/'.join(filter(None, [folder['path'], name]))
                            kind = entry.get('kind', 'file')
                            if kind == 'folder':
                                existing = c.execute('SELECT * FROM folders WHERE job_id=? AND source_id=?', (job_id, entry['id'])).fetchone()
                                if existing:
                                    # A stable source ID keeps its mapped local path, even after rename.
                                    if existing['seen_revision'] != revision:
                                        c.execute("UPDATE folders SET state='pending',seen_revision=?,resource_key=? WHERE job_id=? AND source_id=?",
                                                  (revision, entry.get('resource_key'), job_id, entry['id']))
                                    continue
                                path = self._available_path(c, job_id, proposed, entry['id'])
                                root.mkdir(path)
                                c.execute('INSERT INTO folders(job_id,source_id,path,path_key,resource_key,seen_revision) VALUES(?,?,?,?,?,?)',
                                          (job_id, entry['id'], path, path.casefold(), entry.get('resource_key'), revision))
                                continue
                            if file_revision_bounds is not None and kind == 'file':
                                lower, upper = file_revision_bounds(entry['id'])
                                old = c.execute("""SELECT * FROM files WHERE job_id=? AND source_id>=? AND source_id<?
                                    AND source_parent=? AND retired=0 ORDER BY seen_revision DESC,id DESC LIMIT 1""",
                                                (job_id, lower, upper, folder['source_id'])).fetchone()
                            else:
                                old = c.execute('SELECT * FROM files WHERE job_id=? AND source_id=? AND source_parent=? AND retired=0',
                                                (job_id, entry['id'], folder['source_id'])).fetchone()
                                # A move into another folder is also identity-preserving.
                                if old is None:
                                    candidates = c.execute('SELECT * FROM files WHERE job_id=? AND source_id=? AND retired=0 AND seen_revision<>?',
                                                           (job_id, entry['id'], revision)).fetchall()
                                    if len(candidates) == 1:
                                        old = candidates[0]
                            if old:
                                old = dict(old)
                                if kind != 'file':
                                    state = old['state'] if old['state'] in ('completed', 'downloading', 'verifying') else 'skipped'
                                    c.execute("""UPDATE files SET seen_revision=?,source_name=?,source_parent=?,
                                        resource_key=?,source_status='unsupported',state=? WHERE id=?""",
                                              (revision, entry['name'], folder['source_id'],
                                               entry.get('resource_key'), state, old['id']))
                                    if state == 'skipped' and entry.get('diagnostic'):
                                        write_diagnostic(c, 'files', old['id'], 'error', entry['diagnostic'])
                                    continue
                                if old['state'] == 'skipped' and old['source_status'] == 'unsupported':
                                    c.execute("UPDATE files SET state='pending',error=NULL,next_attempt=0 WHERE id=?",
                                              (old['id'],))
                                    old['state'] = 'pending'
                                if old['state'] == 'completed':
                                    try:
                                        with root.parent(old['path'], create=False) as (parent, filename):
                                            local = root.stat_file(parent, filename)
                                            if not stat.S_ISREG(local.st_mode):
                                                raise AppError('local_not_regular_path', path=old['path'])
                                    except FileNotFoundError:
                                        c.execute("UPDATE files SET state='pending',bytes=0,local_hash=NULL,prefix_hash=NULL,etag=NULL,verification=NULL,size=?,md5=?,source_sha256=coalesce(?,source_sha256) WHERE id=?", (entry_size, entry.get('md5'), source_sha256, old['id']))
                                        old['state'] = 'pending'
                                if old['source_id'] != entry['id']:
                                    self._replace_inventory_revision(c, old, entry, folder['source_id'], revision, entry_size)
                                    continue
                                renamed = old['source_name'] != entry['name'] or old['source_parent'] != folder['source_id']
                                changed = (source_sha256 is not None and
                                           (old['source_sha256'] is not None and source_sha256 != old['source_sha256'].lower() or
                                            old['local_hash'] is not None and source_sha256 != old['local_hash'].lower()) or
                                           entry.get('md5') is not None and old['md5'] is not None and entry['md5'] != old['md5'] or
                                           not size_is_estimate and entry_size is not None and
                                           old['size'] is not None and entry_size != old['size'])
                                c.execute('UPDATE files SET seen_revision=?,source_name=?,source_parent=?,resource_key=?,source_status=? WHERE id=?',
                                          (revision, entry['name'], folder['source_id'], entry.get('resource_key'),
                                           'renamed' if renamed else 'new' if old['state'] != 'completed' else 'unverified', old['id']))
                                if changed and old['state'] == 'completed':
                                    old.update(source_name=entry['name'], source_parent=folder['source_id'], resource_key=entry.get('resource_key'))
                                    self._new_version(c, old, revision, size=entry_size, md5=entry.get('md5'), source_sha256=source_sha256)
                                elif old['state'] in ('pending','failed','cancelled'):
                                    # Keep the actual HTTP total for a retained partial.
                                    size = None if size_is_estimate and old['bytes'] else entry_size
                                    c.execute('UPDATE files SET size=coalesce(?,size),md5=coalesce(?,md5),source_sha256=coalesce(?,source_sha256) WHERE id=?',
                                              (size, entry.get('md5'), source_sha256, old['id']))
                                elif old['state'] == 'completed' and source_sha256 is not None:
                                    c.execute('UPDATE files SET source_sha256=? WHERE id=?', (source_sha256, old['id']))
                                continue
                            path = self._available_path(c, job_id, proposed, entry['id'],
                                                        preserve_extension=getattr(provider, 'provider_id', None) == 'page-gallery')
                            unsupported = kind != 'file'
                            inserted = c.execute("""INSERT INTO files(job_id,source_id,resource_key,path,path_key,size,md5,source_sha256,state,error,
                              source_parent,source_name,seen_revision,source_status,selected) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                      (job_id, entry['id'], entry.get('resource_key'), path, path.casefold(), entry_size, entry.get('md5'), source_sha256,
                                       'skipped' if unsupported else 'pending', 'Formato no soportado' if unsupported else None,
                                       folder['source_id'], entry['name'], revision, 'unsupported' if unsupported else 'new',
                                       0 if unsupported else int(self.inherited_selection(c, job_id, path))))
                            if unsupported and entry.get('diagnostic'):
                                write_diagnostic(c, 'files', inserted.lastrowid, 'error', entry['diagnostic'])
                            if path != proposed or name != entry['name']:
                                c.execute('INSERT INTO events(job_id,time,kind,message) VALUES(?,?,?,?)', (job_id, time.time(), 'name', f"{entry['name']} → {path}"))
                        c.execute("UPDATE folders SET state='completed',seen_revision=?,error=NULL WHERE job_id=? AND source_id=?", (revision, job_id, folder['source_id']))
                    self.wake.set()
        except ScanStopped:
            self.db.execute("UPDATE folders SET state='pending' WHERE job_id=? AND state='indexing'", (job_id,))
        except Exception as exc:
            self._diagnostic_update('folders', 'error', exc, "job_id=? AND state='indexing'", (job_id,), state='pending')
            if not self._index_retry(job_id, exc):
                self._diagnostic_update('jobs', 'error', exc, "id=? AND state IN ('indexing','running')", (job_id,), state='failed')
                self.event(job_id, 'index_error', exc)
        finally:
            with self.guard:
                self.indexing.discard(job_id)
            job = self.get(job_id)
            if not self.stop.is_set() and not job['index_complete'] and job['state'] in ('indexing','running'):
                self._queue_index(job_id)

    def verify_project(self, job_id):
        job = self.get(job_id)
        with self.guard:
            if job['state'] in ('running','indexing','checking') or job_id in self.indexing or job_id in self.checking or any(a['job_id'] == job_id for a in self.active.values()):
                raise AppError('verification_pause_required')
            if not job['index_complete']:
                raise AppError('index_required')
            self.db.execute("UPDATE jobs SET state='checking',error=NULL WHERE id=?", (job_id,))
            self.checking.add(job_id)
            self.index_pool.submit(self._verify_project, job_id, completed_before=job['state'] == 'completed')
        return self.get(job_id)

    def _verify_project(self, job_id, *, completed_before=False):
        def allowed():
            if self.stop.is_set() or self.get(job_id)['state'] != 'checking':
                raise ScanStopped()
        try:
            cursor = 0
            while True:
                allowed()
                rows = self.db.rows("SELECT * FROM files WHERE job_id=? AND selected=1 AND retired=0 AND state='completed' AND source_status<>'missing' AND id>? ORDER BY id LIMIT 1", (job_id, cursor))
                if not rows:
                    self.db.execute("""UPDATE jobs
                        SET state=CASE WHEN ? AND NOT EXISTS (
                            SELECT 1 FROM files WHERE files.job_id=jobs.id AND selected=1 AND retired=0
                            AND source_status NOT IN ('missing','unsupported') AND state<>'completed'
                        ) THEN 'completed' ELSE 'ready' END, last_verified_at=?
                        WHERE id=? AND state='checking'""", (completed_before, time.time(), job_id))
                    return
                old = rows[0]; cursor = old['id']
                try:
                    provider = self._provider_for(self.get(job_id), old)
                    with (request_cancellation_check(allowed),
                          provider.open_file(old['source_id'], old['resource_key'],
                                             headers={'Accept-Encoding': 'identity'}) as response):
                        allowed()
                        response.raise_for_status()
                        if response.status_code != 200:
                            raise AppError('check_partial')
                        if not getattr(provider, 'accept_html', False) and 'text/html' in response.headers.get('Content-Type','').lower() and 'attachment' not in response.headers.get('Content-Disposition','').lower():
                            raise AppError(getattr(provider, 'unexpected_html_code', 'check_google_html'))
                        length = response.headers.get('Content-Length')
                        size = int(length) if length is not None else None
                        etag = strong_etag(response.headers.get('ETag'))
                        job = self.get(job_id)
                        local_digest = hashlib.sha256()
                        local_missing = False
                        with SafeRoot(job['destination'], (job['device'], job['inode'])) as root:
                            try:
                                with root.parent(old['path'], create=False) as (parent, filename):
                                    fd = root.open_file(parent, filename)
                                    try:
                                        if not stat.S_ISREG(root.fstat_file(fd).st_mode):
                                            raise AppError('local_not_regular')
                                        while chunk := os.read(fd, 1024*1024):
                                            allowed(); root.check(); local_digest.update(chunk)
                                    finally:
                                        os.close(fd)
                            except FileNotFoundError:
                                local_missing = True
                        saved_etag = strong_etag(old['etag'])
                        changed = size is not None and old['size'] is not None and size != old['size']
                        if etag and saved_etag:
                            changed = changed or etag != saved_etag
                        elif not changed:
                            if not old['local_hash']:
                                raise AppError('check_no_hash')
                            digest = hashlib.sha256(); count = 0
                            for chunk in response.iter_content(256*1024):
                                allowed()
                                if not getattr(provider, 'accept_html', False) and count == 0 and 'attachment' not in response.headers.get('Content-Disposition','').lower() and chunk.lstrip()[:40].lower().startswith((b'<!doctype html', b'<html')):
                                    raise AppError(getattr(provider, 'unexpected_html_code', 'transfer_unexpected_html'))
                                digest.update(chunk); count += len(chunk)
                            if size is not None and count != size:
                                raise AppError('check_incomplete')
                            size = count
                            changed = digest.hexdigest() != old['local_hash']
                        changed = changed or local_missing or (old['local_hash'] and local_digest.hexdigest() != old['local_hash'])
                        with self.db.transaction() as c:
                            allowed()
                            if changed:
                                self._new_version(c, old, self.get(job_id)['revision'], size=size, source_sha256=old['source_sha256'])
                            else:
                                c.execute("UPDATE files SET source_status='unchanged',checked_at=?,check_error=NULL WHERE id=?", (time.time(), old['id']))
                    self.event(job_id, 'content_check', 'Cambio detectado' if changed else 'Contenido sin cambios', old['id'])
                except ScanStopped:
                    raise
                except Exception as exc:
                    self._diagnostic_update('files', 'check_error', exc, 'id=?', (old['id'],), source_status='unverified')
        except ScanStopped:
            pass
        except Exception as exc:
            self._diagnostic_update('jobs', 'error', exc, "id=? AND state='checking'", (job_id,), state='failed')
        finally:
            with self.guard:
                self.checking.discard(job_id)
