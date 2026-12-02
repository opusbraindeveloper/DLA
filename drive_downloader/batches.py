"""Bounded, reviewable URL batches; no transfer begins during creation."""
import os
import re
import time
import uuid
from collections import Counter
from urllib.parse import parse_qsl, urlsplit

from .errors import AppError, error_payload
from .diagnostics import write_diagnostic, enrich_rows
from .storage import SafeRoot


class Batches:
    def preview_batch(self, sources):
        if not isinstance(sources, list) or not 1 <= len(sources) <= 50:
            raise AppError('batch_sources_invalid')
        if any(not isinstance(s, str) or not s.strip() or len(s) > 16384 for s in sources):
            raise AppError('batch_source_invalid')
        items, seen = [], {}
        for index, value in enumerate(sources):
            source = value.strip()
            item = dict(index=index, source=source, valid=False, error=None,
                        provider=None, kind=None, duplicate_of=None, existing_job_id=None)
            try:
                info = self.provider.parse(source)
                item.update(provider=info.get('provider', 'google-drive'), kind=info.get('kind', 'folder'), valid=True)
                identity = (item['provider'], item['kind'], info['id'], info.get('resource_key'))
                if identity in seen:
                    item['duplicate_of'] = seen[identity]
                else:
                    seen[identity] = index
                matches = self.match_source(source)
                if matches:
                    item['existing_job_id'] = matches[0]['id']
            except (ValueError, RuntimeError) as exc:
                item.update(error_payload(exc))
                item['error'] = str(exc)[:500]
            items.append(item)
        return {'items': items, 'valid_count': sum(i['valid'] and i['duplicate_of'] is None for i in items)}

    def create_batch(self, sources, destination, concurrency=4, name=None):
        if type(concurrency) is not int or not 1 <= concurrency <= 8:
            raise AppError('concurrency_invalid')
        if not isinstance(destination, str) or not destination.strip():
            raise AppError('destination_required')
        destination = os.path.expanduser(destination)
        if not os.path.isabs(destination):
            raise AppError('destination_absolute')
        destination = os.path.abspath(destination)
        if name is not None and (not isinstance(name, str) or len(name.strip()) > 140):
            raise AppError('batch_name_invalid')
        with self.guard:
            preview = self.preview_batch(sources)
            invalid = [str(i['index'] + 1) for i in preview['items'] if not i['valid']]
            if invalid:
                raise AppError('batch_links_invalid', positions=', '.join(invalid))
            with SafeRoot(destination):
                pass
            reuse = {}
            for item in preview['items']:
                if item['duplicate_of'] is None:
                    reuse[item['index']] = next((j for j in self.match_source(item['source'])
                        if destination in (j['destination'], os.path.dirname(j['destination']))), None)
            if len(self.db.rows('SELECT id FROM jobs')) + sum(j is None for j in reuse.values()) > 100:
                raise AppError('batch_project_limit')
            batch_id = uuid.uuid4().hex
            with self.db.transaction() as c:
                c.execute('INSERT INTO batches(id,name,created,destination,concurrency) VALUES(?,?,?,?,?)',
                          (batch_id, name.strip() if name and name.strip() else 'Lote',
                           time.time(), destination, concurrency))
                # Unfinished creation survives a process interruption as retryable.
                c.executemany('INSERT INTO batch_items(batch_id,ordinal,source,status,error) VALUES(?,?,?,?,?)',
                              [(batch_id, i['index'], i['source'], 'error', 'Creación pendiente de reintento')
                               for i in preview['items']])
                for row in c.execute('SELECT rowid FROM batch_items WHERE batch_id=?', (batch_id,)).fetchall():
                    write_diagnostic(c, 'batch_items', row[0], 'error', AppError('batch_creation_pending'))
            results = []
            for item in preview['items']:
                result = {'index': item['index']}
                original = item['duplicate_of']
                if original is not None:
                    prior = results[original]
                    result.update(status='duplicate' if prior.get('job_id') else 'error')
                    if prior.get('job_id'):
                        result['job_id'] = prior['job_id']
                    else:
                        result.update(error_payload(AppError('batch_duplicate_failed')))
                        result['_diagnostic'] = AppError('batch_duplicate_failed')
                elif reuse[item['index']] is not None:
                    result.update(status='reused', job_id=reuse[item['index']]['id'])
                else:
                    try:
                        label = f'{name.strip()} · {item["index"] + 1}' if name and name.strip() else None
                        job = self.create(item['source'], destination, concurrency=concurrency, name=label)
                        result.update(status='created', job_id=job['id'])
                    except (OSError, ValueError, RuntimeError) as exc:
                        # Preserve successes; retries reuse them. Never pretend a
                        # multi-filesystem/SQLite operation is globally atomic.
                        result.update(status='error', **error_payload(exc))
                        result['_diagnostic'] = exc
                results.append(result)
                self._save_batch_item(batch_id, result)
        return self._batch_result(batch_id, results)

    def _save_batch_item(self, batch_id, result):
        value = result.pop('_diagnostic', result.get('error'))
        with self.db.transaction() as c:
            c.execute('UPDATE batch_items SET job_id=?,status=? WHERE batch_id=? AND ordinal=?',
                      (result.get('job_id'), result['status'], batch_id, result['index']))
            row = c.execute('SELECT rowid FROM batch_items WHERE batch_id=? AND ordinal=?',
                            (batch_id, result['index'])).fetchone()
            if row:
                write_diagnostic(c, 'batch_items', row[0], 'error', value, limit=500)
        if result.get('error'):
            result['error'] = result['error'][:500]

    @staticmethod
    def _batch_result(batch_id, items):
        return {'batch_id': batch_id, 'items': items,
                'created_count': sum(i['status'] == 'created' for i in items),
                'partial': any(i['status'] == 'error' for i in items)}

    def _batch(self, batch_id):
        rows = self.db.rows('SELECT * FROM batches WHERE id=?', (batch_id,))
        if not rows:
            raise AppError('batch_not_found')
        return rows[0]

    def _batch_rows(self, batch_id):
        rows = self.db.rows('SELECT rowid AS diagnostic_rowid,* FROM batch_items WHERE batch_id=? ORDER BY ordinal', (batch_id,))
        rows = enrich_rows(self.db, 'batch_items', rows, ('error',))
        return rows

    def _batch_reuse(self, source, destination):
        return next((j for j in self.match_source(source)
                     if destination in (j['destination'], os.path.dirname(j['destination']))), None)

    def retry_batch(self, batch_id):
        """Retry creation only; existing transfers keep their exact current state."""
        with self.guard:
            batch = self._batch(batch_id)
            rows = self._batch_rows(batch_id)
            pending = [r for r in rows if r['status'] == 'error' and not r['job_id']]
            if pending:
                with SafeRoot(batch['destination']):
                    pass
                identities = set()
                for row in pending:
                    info = self.provider.parse(row['source'])
                    if self._batch_reuse(row['source'], batch['destination']) is None:
                        identities.add((info.get('provider', 'google-drive'), info.get('kind', 'folder'),
                                        info['id'], info.get('resource_key')))
                if len(self.db.rows('SELECT id FROM jobs')) + len(identities) > 100:
                    raise AppError('batch_project_limit')
            results = []
            created_count = 0
            for row in rows:
                result = {'index': row['ordinal'], 'status': row['status']}
                if row['job_id']:
                    result['job_id'] = row['job_id']
                if row['error']:
                    result['error'] = row['error']
                    for key in ('error_code', 'error_translations'):
                        if key in row:
                            result[key] = row[key]
                if row in pending:
                    try:
                        existing = self._batch_reuse(row['source'], batch['destination'])
                        if existing:
                            result = dict(index=row['ordinal'], status='reused', job_id=existing['id'])
                        else:
                            label = f'{batch["name"]} · {row["ordinal"] + 1}'
                            job = self.create(row['source'], batch['destination'],
                                              concurrency=batch['concurrency'], name=label)
                            result = dict(index=row['ordinal'], status='created', job_id=job['id'])
                            created_count += 1
                    except (OSError, ValueError, RuntimeError) as exc:
                        result = dict(index=row['ordinal'], status='error', **error_payload(exc))
                        result['_diagnostic'] = exc
                    self._save_batch_item(batch_id, result)
                results.append(result)
            result = self._batch_result(batch_id, results)
            result['created_count'] = created_count
            return result

    @staticmethod
    def _display_source(source):
        try:
            parsed = urlsplit(source)
            if not parsed.hostname or parsed.hostname.lower() in ('drive.google.com', 'docs.google.com'):
                return 'Google Drive'
            # Paths can also carry signed credentials. The host is sufficient to
            # identify the provider without publishing private transfer references.
            return parsed.hostname[:253]
        except ValueError:
            return 'Origen guardado'

    @staticmethod
    def _batch_text(value, batch, rows):
        """Keep UI messages useful while removing stored transfer credentials."""
        if value is None:
            return None
        text = str(value)
        for row in rows:
            text = text.replace(row['source'], '[origen privado]')
            try:
                for _, secret in parse_qsl(urlsplit(row['source']).query):
                    if secret:
                        text = text.replace(secret, '[privado]')
            except ValueError:
                pass
        text = text.replace(batch['destination'], '[destino privado]')
        return re.sub(r'https?://[^\s<>"\']+', '[origen privado]', text)[:500]

    def get_batch(self, batch_id):
        with self.guard, self.db.mutex:
            batch = self._batch(batch_id)
            rows = self._batch_rows(batch_id)
            items = []
            for row in rows:
                jobs = self.db.rows('SELECT id,name,state,index_complete FROM jobs WHERE id=?', (row['job_id'],))
                job = jobs[0] if jobs else None
                items.append(dict(index=row['ordinal'], status=row['status'], job_id=row['job_id'],
                                  state=job['state'] if job else 'creation_error' if row['status'] == 'error' else 'missing',
                                  label=self._batch_text(job['name'], batch, rows) if job else f'Origen {row["ordinal"] + 1}',
                                  display_source=self._display_source(row['source']),
                                  error=self._batch_text(row['error'], batch, rows)))
                if 'error_translations' in row:
                    items[-1]['error_code'] = row['error_code']
                    items[-1]['error_translations'] = {locale:self._batch_text(value, batch, rows) for locale,value in row['error_translations'].items()}
            return {'id': batch_id, 'batch_id': batch_id, 'name': self._batch_text(batch['name'], batch, rows),
                    'created': batch['created'], 'items': items}

    def list_batches(self):
        with self.guard, self.db.mutex:
            summaries = []
            for batch in self.db.rows('SELECT id FROM batches ORDER BY created DESC,id'):
                detail = self.get_batch(batch['id'])
                jobs = {i['job_id']: i['state'] for i in detail['items'] if i['job_id']}
                states = dict(Counter(jobs.values()))
                errors = sum(i['status'] == 'error' for i in detail['items'])
                summaries.append(dict(id=detail['id'], batch_id=detail['id'], name=detail['name'],
                                      created=detail['created'], item_count=len(detail['items']),
                                      job_count=len(jobs), states=states, completed_count=states.get('completed', 0),
                                      failed_count=states.get('failed', 0), creation_error_count=errors,
                                      partial=bool(errors)))
            return summaries

    def batch_report(self, batch_id):
        """Bounded manifest summary, explicitly not a complete per-file export.

        Arbitrary names, paths and exception text are deliberately excluded:
        provider errors and user filenames can themselves contain credentials.
        """
        with self.guard, self.db.mutex:
            batch = self._batch(batch_id)
            rows = self._batch_rows(batch_id)
            job_ids = list(dict.fromkeys(r['job_id'] for r in rows if r['job_id']))
            jobs, failures, all_states, state_bytes = [], [], Counter(), Counter()
            total_bytes = total_known = unknown = failed_count = missing_jobs = 0
            for job_id in job_ids:
                matches = self.db.rows('SELECT id,state,index_complete FROM jobs WHERE id=?', (job_id,))
                if not matches:
                    missing_jobs += 1
                    continue
                job = matches[0]
                stats = self.db.rows('''SELECT state,count(*) count,coalesce(sum(bytes),0) bytes,
                    coalesce(sum(size),0) known_bytes,sum(size IS NULL) unknown_sizes
                    FROM files WHERE job_id=? GROUP BY state''', (job_id,))
                counts = {s['state']: s['count'] for s in stats}
                bytes_by_state = {s['state']: s['bytes'] for s in stats}
                all_states.update(counts)
                state_bytes.update(bytes_by_state)
                done_bytes = sum(s['bytes'] for s in stats)
                known_bytes = sum(s['known_bytes'] for s in stats)
                unknown_sizes = sum(s['unknown_sizes'] for s in stats)
                total_bytes += done_bytes
                total_known += known_bytes
                unknown += unknown_sizes
                count_failed = counts.get('failed', 0) + counts.get('skipped', 0)
                failed_count += count_failed
                if len(failures) < 100:
                    failures.extend(self.db.rows('''SELECT id file_id,job_id,state,size,bytes,
                        (error IS NOT NULL) error_present FROM files
                        WHERE job_id=? AND state IN ('failed','skipped') ORDER BY id LIMIT ?''',
                                                 (job_id, 100 - len(failures))))
                jobs.append(dict(job_id=job_id, state=job['state'], index_complete=bool(job['index_complete']),
                                 files_by_state=counts, file_count=sum(counts.values()), bytes=done_bytes,
                                 bytes_by_state=bytes_by_state,
                                 known_total_bytes=known_bytes, unknown_size_count=unknown_sizes))
            creation_errors = sum(r['status'] == 'error' for r in rows)
            return dict(report_version=1, report_type='batch_summary', batch_id=batch_id,
                        created_at=batch['created'], generated_at=time.time(),
                        completeness=dict(all_manifest_counts=True, manifest_includes_retired=True,
                                          indexing_complete=not creation_errors and not missing_jobs and
                                          all(j['index_complete'] for j in jobs),
                                          transfers_complete=not creation_errors and not missing_jobs and
                                          all(j['state'] == 'completed' for j in jobs),
                                          per_file_export_complete=False, failure_sample_limit=100),
                        summary=dict(item_count=len(rows), job_count=len(jobs), missing_job_count=missing_jobs,
                                     creation_error_count=creation_errors, file_count=sum(all_states.values()),
                                     files_by_state=dict(all_states), bytes=total_bytes,
                                     bytes_by_state=dict(state_bytes),
                                     known_total_bytes=total_known, unknown_size_count=unknown),
                        jobs=jobs, failed_file_count=failed_count, failed_files=failures,
                        failed_files_truncated=failed_count > len(failures))

    def group_action(self, batch_id, action):
        if action not in ('start', 'pause', 'cancel', 'retry'):
            raise AppError('batch_action_invalid')
        with self.guard:
            self._batch(batch_id)
            job_ids = list(dict.fromkeys(r['job_id'] for r in self._batch_rows(batch_id) if r['job_id']))
            results = []
            for job_id in job_ids:
                try:
                    job = self.get(job_id)
                    # Cancellation is retained until the explicit transfer retry.
                    if action == 'start' and job['state'] == 'cancelled':
                        results.append(dict(job_id=job_id, status='skipped', state='cancelled'))
                        continue
                    job = self.action(job_id, action)
                    results.append(dict(job_id=job_id, status='ok', state=job['state']))
                except (OSError, ValueError, RuntimeError):
                    results.append(dict(job_id=job_id, status='error', **error_payload(AppError('batch_action_failed'))))
            return dict(batch_id=batch_id, action=action, items=results,
                        partial=any(r['status'] == 'error' for r in results))
