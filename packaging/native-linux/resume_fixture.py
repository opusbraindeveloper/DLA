"""Opt-in small public GitHub fixture for an unmodified frozen desktop.

Seeds a validated partial and running intent in disposable XDG data. It never
patches the frozen application or relaxes its public-network policy.
"""
import hashlib
import time
from pathlib import Path


class FixtureUnavailable(RuntimeError):
    def __init__(self, engine, job):
        super().__init__('Public fixture inventory unavailable; do not retry automatically')
        from drive_downloader.errors import ERROR_MESSAGES

        # Use persisted, validated metadata, never classify or export raw errors.
        current = next(row for row in engine.jobs() if row['id'] == job['id'])
        codes = {field: current[field] for field in ('error_code', 'index_error_code')
                 if isinstance(current.get(field), str) and current[field] in ERROR_MESSAGES}
        self.fixture_state = {'job_state': engine.get(job['id'])['state'],
                              'provider_retry_at': engine._provider_wait_until(job),
                              'diagnostic_codes': codes}


def prepare(data_home):
    from drive_downloader.engine import Engine
    from drive_downloader.providers import ProviderRegistry

    root = Path(data_home)
    state = root / 'dla/tasks.db'
    if state.exists():
        raise RuntimeError('Resume fixture requires a fresh private database')
    destination = root / 'fixture-downloads'
    destination.mkdir()
    registry = ProviderRegistry()
    engine = Engine(state, registry)
    try:
        source = 'https://github.com/cli/cli/releases/tag/v2.103.3'
        job = engine.create(source, str(destination))
        until = time.monotonic() + 20
        while job['id'] in engine.indexing and time.monotonic() < until:
            time.sleep(.02)
        current = engine.get(job['id'])
        if not current['index_complete']:
            raise FixtureUnavailable(engine, job)
        rows = engine.db.rows('SELECT * FROM files WHERE job_id=?', (job['id'],))
        candidates = [row for row in rows if row['path'] == 'gh_2.103.3_checksums.txt'
                      and row['size'] == 1971 and row['source_sha256']]
        if len(candidates) != 1:
            raise RuntimeError('Public fixture changed')
        item = candidates[0]
        engine.set_selection(job['id'], {'selected': False,
                                        'file_ids': [row['id'] for row in rows if row['id'] != item['id']]})
        provider = registry.select(source)
        with provider.open_file(item['source_id']) as response:
            etag = response.headers.get('ETag', '')
            if response.status_code != 200 or not (etag.startswith('"') and etag.endswith('"')):
                raise RuntimeError('Public fixture requires initial 200 and strong ETag')
            prefix = next(response.iter_content(512))
            if len(prefix) != 512:
                raise RuntimeError('Public fixture did not provide the expected prefix')
        partial = Path(current['destination']) / f'.gdd-{item["id"]}.part'
        with partial.open('xb') as stream:
            stream.write(prefix)
        engine.db.execute('UPDATE files SET bytes=?,etag=?,prefix_hash=? WHERE id=?',
                          (len(prefix), etag, hashlib.sha256(prefix).hexdigest(), item['id']))
        engine.action(job['id'], 'start')
        return {'job_id': job['id'], 'file_id': item['id'], 'asset_id': item['source_id'],
                'destination': current['destination'], 'job_name': current['name'], 'path': item['path'], 'size': item['size'],
                'source_sha256': item['source_sha256'], 'prefix_bytes': len(prefix),
                'prepared_running_intent': engine.get(job['id'])['state'] == 'running',
                'scope': 'prepared partial recovery, not a frozen mid-transfer crash or wire-level Range observation'}
    finally:
        engine.close()


def verify(connection, fixture):
    state, verification, local_hash = connection.execute(
        'SELECT state,verification,local_hash FROM files WHERE id=?', (fixture['file_id'],)).fetchone()
    path = Path(fixture['destination']) / fixture['path']
    exact = path.is_file() and path.stat().st_size == fixture['size']
    digest = hashlib.sha256(path.read_bytes()).hexdigest() if exact else None
    return {'completed': state == 'completed', 'source_verification': verification == 'source-sha256',
            'exact_publisher_hash': exact and digest == fixture['source_sha256'] == local_hash,
            'only_selected_published': len(list(Path(fixture['destination']).glob('*'))) == 1,
            'database_integrity': connection.execute('PRAGMA integrity_check').fetchone()[0]}
