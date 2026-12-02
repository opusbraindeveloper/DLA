"""Manifest and support exports from consistent SQLite snapshots."""
from contextlib import closing, contextmanager
import json
import sqlite3
import sys
import time
from pathlib import Path
from tempfile import TemporaryFile

from . import __version__
from .errors import ERROR_MESSAGES


def support_summary(path):
    """Aggregate fixed labels only. Never serialize identifiers or arbitrary text."""
    state_catalogs = {
        'jobs': ('ready', 'indexing', 'running', 'paused', 'checking', 'completed', 'failed', 'cancelled'),
        'files': ('pending', 'downloading', 'verifying', 'completed', 'failed', 'cancelled', 'skipped'),
    }
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as connection:
        connection.execute('BEGIN')
        db_version, = connection.execute('PRAGMA user_version').fetchone()
        counts = {}
        for table, allowed in state_catalogs.items():
            placeholders = ','.join('?' for _ in allowed)
            rows = connection.execute(f"""SELECT
                CASE WHEN state IN ({placeholders}) THEN state ELSE 'other' END AS category, count(*)
                FROM {table} GROUP BY category""", allowed)
            counts[table] = dict(sorted(rows))
        codes = sorted(ERROR_MESSAGES)
        placeholders = ','.join('?' for _ in codes)
        diagnostics = dict(connection.execute(f"""SELECT code,count(*)
            FROM diagnostic_records WHERE code IN ({placeholders})
            GROUP BY code ORDER BY code""", codes))
    return {'schema_version': 1, 'application_version': __version__, 'database_schema': db_version,
            'platform': sys.platform, 'states': counts, 'diagnostics': diagnostics}


def batch_records(path, batch_id):
    connection = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute('BEGIN')
        batch = connection.execute('SELECT id,created FROM batches WHERE id=?', (batch_id,)).fetchone()
        if batch is None:
            raise ValueError('Lote no encontrado')
        yield dict(type='manifest', version=1, batch_id=batch_id, created=batch['created'],
                   generated_at=time.time(), includes_retired=True,
                   local_hash_meaning='Local SHA-256 receipt, not publisher verification')
        job_ids = []
        for row in connection.execute('SELECT ordinal,job_id,status,(error IS NOT NULL) error_present '
                                      'FROM batch_items WHERE batch_id=? ORDER BY ordinal', (batch_id,)):
            yield dict(type='item', **dict(row))
            if row['job_id'] and row['job_id'] not in job_ids:
                job_ids.append(row['job_id'])
        count = 0
        for job_id in job_ids:
            job = connection.execute('SELECT id,state,index_complete FROM jobs WHERE id=?', (job_id,)).fetchone()
            yield dict(type='job', **dict(job)) if job else dict(type='missing_job', id=job_id)
            for row in connection.execute('''SELECT id,job_id,path,state,size,bytes,verification,
                source_status,retired,selected,local_hash,md5,source_sha256,(error IS NOT NULL) error_present
                FROM files WHERE job_id=? ORDER BY id''', (job_id,)):
                count += 1
                yield dict(type='file', **dict(row))
        yield dict(type='end', complete=True, file_count=count, job_count=len(job_ids))
    finally:
        connection.close()


def batch_lines(path, batch_id):
    records = batch_records(path, batch_id)
    try:
        for record in records:
            yield (json.dumps(record, ensure_ascii=False) + '\n').encode('utf-8')
    finally:
        records.close()


@contextmanager
def batch_spool(path, batch_id):
    """Materialize JSONL privately, releasing SQLite before transmitting it."""
    with TemporaryFile(mode='w+b', dir=Path(path).resolve().parent) as spool:
        with closing(batch_lines(path, batch_id)) as lines:
            for line in lines:
                spool.write(line)
        spool.seek(0)
        yield spool
