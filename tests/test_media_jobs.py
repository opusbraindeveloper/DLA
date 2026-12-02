"""Atomic activation and reconstruction with real SQLite and safe transfer."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
import unittest

from tests.legacy_storage import legacy_storage_source
from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.media_catalog import MediaSelection
from drive_downloader.media_service import MediaBackend
from drive_downloader.providers import ProviderRegistry
from tests import test_media_provider as fixture


class MediaJobTests(unittest.TestCase):
    reference = fixture.MediaProviderTests.reference
    tearDown = fixture.MediaProviderTests.tearDown
    run_job = fixture.MediaProviderTests.run_job

    def setUp(self):
        fixture.MediaProviderTests.setUp(self)
        self.engine.close()
        self.registry = ProviderRegistry(http_client=self.provider.client)
        self.backend = MediaBackend(Path('/trusted/backend.whl'))
        self.engine = Engine(self.base/'tasks.db', self.registry, media_backend=self.backend)
        draft = self.engine.media_drafts.create('https://page.example/clip?PRIVATE_PAGE', self.catalog)
        self.draft = self.engine.media_drafts.select(draft['id'], self.selection, expected_revision=1)

    def activate(self):
        return self.engine.activate_media(self.draft['id'], self.draft['revision'], str(self.base))

    def test_activation_is_atomic_ready_and_idempotent(self):
        job = self.activate()
        self.assertEqual(job['state'], 'ready')
        self.assertNotIn('activation_accepted', job)
        self.assertEqual(self.activate()['id'], job['id'])
        self.assertEqual(len(self.engine.db.rows('SELECT * FROM jobs')), 1)
        self.assertEqual(self.resolve.call_count, 0)
        self.assertEqual(self.engine.db.rows('PRAGMA user_version'), [{'user_version': 5}])
        backups = list(self.base.glob('*.pre-media-v4-*.bak'))
        self.assertEqual(len(backups), 1)
        with sqlite3.connect(backups[0]) as old:
            self.assertEqual(old.execute('PRAGMA user_version').fetchone()[0], 4)
            self.assertEqual(old.execute('SELECT count(*) FROM jobs').fetchone()[0], 0)
        with self.assertRaises(AppError):
            self.engine.create(job['source'], str(self.base), reuse=False)

    def test_concurrent_activation_returns_one_committed_job(self):
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.activate(), range(2)))
        self.assertEqual(results[0]['id'], results[1]['id'])
        self.assertEqual(len(self.engine.db.rows('SELECT * FROM media_jobs')), 1)
        self.assertEqual(len(list(self.base.glob('DLA-*'))), 1)

    def test_reopen_reconstructs_binding_after_draft_deletion_and_transfers(self):
        job = self.activate()
        self.engine.media.remove(self.draft['id'], self.draft['revision'])
        import hashlib
        row = self.engine.db.rows('SELECT * FROM files')[0]
        prefix = fixture.PAYLOAD[:4096]
        (Path(job['destination'])/('.gdd-' + str(row['id']) + '.part')).write_bytes(prefix)
        self.engine.db.execute('UPDATE files SET bytes=?,prefix_hash=?,etag=? WHERE id=?',
            (len(prefix), hashlib.sha256(prefix).hexdigest(), '"v1"', row['id']))
        self.engine.close()
        self.engine = Engine(self.base/'tasks.db', ProviderRegistry(http_client=self.provider.client), media_backend=self.backend)
        self.assertEqual(self.engine.download_plan(job['id']).provider, 'media')
        self.assertNotIn('PRIVATE_PAGE', json.dumps(self.engine.jobs()))
        self.assertEqual(self.run_job(job)['state'], 'completed')
        self.assertEqual((Path(job['destination'])/'Clip.mp4').read_bytes(), fixture.PAYLOAD)
        self.assertEqual(self.server.requests_seen[-1][1]['Range'], 'bytes=4096-')
        self.resolve.assert_called_once()
        self.assertEqual(self.resolve.call_args.args[1], self.selection)
        with self.engine.db.mutex:
            self.assertNotIn('PRIVATE_TEMP', '\n'.join(self.engine.db.conn.iterdump()))

    def test_failed_inventory_insert_rolls_back_job_binding_schema_and_directory(self):
        self.engine.db.execute("CREATE TRIGGER reject_media BEFORE INSERT ON files BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.activate()
        for table in ('jobs', 'media_jobs', 'folders', 'files'):
            self.assertEqual(self.engine.db.rows('SELECT * FROM ' + table), [])
        self.assertEqual(self.engine.db.rows('PRAGMA user_version'), [{'user_version': 4}])
        self.assertEqual(list(self.base.glob('DLA-*')), [])
        self.assertEqual(self.engine.media.get(self.draft['id'])['revision'], 2)

    def test_stale_revision_or_missing_selection_creates_nothing(self):
        with self.assertRaises(AppError):
            self.engine.activate_media(self.draft['id'], 1, str(self.base))
        draft = self.engine.media_drafts.create('https://page.example/other', self.catalog)
        with self.assertRaises(AppError):
            self.engine.activate_media(draft['id'], 1, str(self.base))
        self.assertEqual(self.engine.jobs(), [])
        self.assertEqual(list(self.base.glob('DLA-*')), [])

    def test_disabled_backend_preserves_binding_and_can_resume_after_reconfiguration(self):
        job = self.activate()
        self.engine.close()
        self.engine = Engine(self.base/'tasks.db')
        self.assertEqual(self.engine.download_plan(job['id']).provider, 'media')
        self.assertFalse(self.engine.media.capabilities()['transfers'])
        self.assertEqual(self.run_job(job)['state'], 'failed')
        self.assertFalse(self.server.requests_seen)
        self.engine.close()
        self.engine = Engine(self.base/'tasks.db', ProviderRegistry(http_client=self.provider.client), media_backend=self.backend)
        self.engine.start(); self.engine.action(job['id'], 'retry')
        fixture.wait_for(lambda: self.engine.get(job['id'])['state'] == 'completed')
        self.assertEqual((Path(job['destination'])/'Clip.mp4').read_bytes(), fixture.PAYLOAD)

    def test_saved_binding_is_not_changed_by_later_draft_choice(self):
        job = self.activate()
        other = MediaSelection('Generic', 'clip', 'original', ('mux',))
        self.engine.media_drafts.select(self.draft['id'], other, expected_revision=2)
        self.assertEqual(self.engine._provider_for(job).selection, self.selection)

    def test_previous_engine_rejects_schema5_before_opening_jobs(self):
        self.activate()
        source = legacy_storage_source('5e60f53')
        probe = self.base/'old_storage.py'
        probe.write_text(source)
        self.engine.close()
        # Reuse package-relative imports without importing the new storage module.
        code = "ns={'__package__':'drive_downloader'}; exec(compile(open(%r).read(), 'old_storage', 'exec'), ns); ns['Database'](%r)" % (str(probe), str(self.base/'tasks.db'))
        result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
        self.engine = Engine(self.base/'tasks.db', self.registry, media_backend=self.backend)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Base de datos de una versión posterior', result.stderr)
