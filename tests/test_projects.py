import hashlib
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from drive_downloader.engine import Engine
from drive_downloader.storage import Database, SCHEMA
from test_engine import TransferServer, FakeProvider, ROOT_ID, entry, wait_for, PAYLOAD


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.server = TransferServer()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.provider = FakeProvider(self.server, [entry()])
        self.engine = Engine(self.base/'state.db', self.provider)
        self.engine.start()
        self.job = self.engine.create(ROOT_ID, str(self.base), name='Saved sequence')
        self.ident = self.job['id']
        wait_for(lambda: self.engine.get(self.ident)['state'] == 'ready')

    def tearDown(self):
        self.engine.close()
        self.server.shutdown(); self.server.server_close(); self.thread.join(3)
        self.temp.cleanup()

    def complete(self):
        self.engine.action(self.ident, 'start')
        wait_for(lambda: self.engine.get(self.ident)['state'] == 'completed')

    def refresh(self):
        self.engine.action(self.ident, 'index')
        wait_for(lambda: self.engine.get(self.ident)['state'] != 'indexing')

    def current(self):
        return self.engine.db.rows('SELECT * FROM files WHERE job_id=? AND retired=0', (self.ident,))

    def test_saved_plan_uses_local_metadata_and_omits_access_material(self):
        import json
        from drive_downloader.plans import DownloadPlan
        self.provider.source_error = RuntimeError('must not consult network')
        self.engine.db.execute("UPDATE files SET resource_key='secret-key',local_hash=? WHERE job_id=?",
                               ('a' * 64, self.ident))
        result = self.engine.download_plan(self.ident)
        data = result.to_dict()
        self.assertEqual(DownloadPlan.from_dict(data), result)
        self.assertEqual(data['provider'], 'google-drive')
        self.assertEqual(data['items'][0]['relative_path'], self.current()[0]['path'])
        text = json.dumps(data)
        self.assertNotIn('secret-key', text)
        self.assertNotIn('a' * 64, text)  # local receipt must not become a source hash
        self.assertNotIn(str(self.base), text)
        self.assertFalse(self.server.requests_seen)
        self.engine.db.execute('UPDATE jobs SET index_complete=0 WHERE id=?', (self.ident,))
        self.assertEqual(len(self.engine.download_plan(self.ident).warnings), 2)

    def test_saved_project_reuses_name_index_date_and_does_not_download(self):
        self.assertEqual(self.engine.get(self.ident)['name'], 'Saved sequence')
        self.assertIsNotNone(self.engine.get(self.ident)['last_indexed_at'])
        existing = self.engine.create('another-url-same-id', str(self.base))
        self.assertEqual(existing['id'], self.ident)
        self.assertEqual(len(self.engine.match_source('same-id')), 1)
        self.assertFalse(self.server.requests_seen)

    def test_refresh_queues_only_new_files_and_keeps_completed_unchanged(self):
        self.complete()
        self.server.requests_seen.clear()
        self.provider.entries.append(entry('new_12345678901234567890', 'new.exr'))
        self.refresh()
        self.assertEqual(len(self.current()), 2)
        self.assertEqual(sorted(r['state'] for r in self.current()), ['completed','pending'])
        self.assertFalse(self.server.requests_seen)
        self.complete()
        self.assertEqual([r[0] for r in self.server.requests_seen], ['new_12345678901234567890'])
        self.refresh()
        self.assertEqual(len(self.current()), 2)

    def test_missing_source_preserves_local_and_does_not_schedule(self):
        self.complete()
        path = Path(self.job['destination'])/self.current()[0]['path']
        self.provider.entries = []
        self.refresh()
        self.assertEqual(self.current()[0]['source_status'], 'missing')
        self.assertEqual(path.read_bytes(), PAYLOAD)
        self.server.requests_seen.clear()
        self.complete()
        self.assertFalse(self.server.requests_seen)

    def test_failed_scan_does_not_infer_remote_deletion(self):
        self.complete()
        self.provider.source_error = RuntimeError('listing offline')
        self.refresh()
        self.assertEqual(self.engine.get(self.ident)['state'], 'failed')
        self.assertNotEqual(self.current()[0]['source_status'], 'missing')
        self.assertEqual(self.current()[0]['state'], 'completed')

    def test_renamed_source_keeps_local_path_and_no_duplicate_download(self):
        self.complete()
        old_path = self.current()[0]['path']
        self.provider.entries[0]['name'] = 'renamed.exr'
        self.refresh()
        row = self.current()[0]
        self.assertEqual(row['path'], old_path)
        self.assertEqual(row['source_name'], 'renamed.exr')
        self.assertEqual(row['source_status'], 'renamed')
        self.assertEqual(row['state'], 'completed')

    def test_changed_metadata_queues_new_version_without_overwrite(self):
        self.complete()
        old_path = Path(self.job['destination'])/self.current()[0]['path']
        content = b'new version'
        item = self.provider.entries[0]
        item['size'] = len(content); item['md5'] = hashlib.md5(content).hexdigest()
        self.server.payloads[item['id']] = content
        self.refresh()
        new = self.current()[0]
        self.assertEqual(new['source_status'], 'changed')
        self.assertNotEqual(new['path'], old_path.name)
        self.complete()
        self.assertEqual(old_path.read_bytes(), PAYLOAD)
        self.assertEqual((Path(self.job['destination'])/new['path']).read_bytes(), content)

    def test_deep_uses_remote_version_and_preserves_previous_file(self):
        self.complete()
        self.server.modes[self.provider.entries[0]['id']] = 'changed-etag'
        self.engine.action(self.ident, 'verify')
        wait_for(lambda: self.engine.get(self.ident)['state'] != 'checking')
        self.assertEqual(self.current()[0]['state'], 'pending')
        self.assertEqual(self.current()[0]['source_status'], 'changed')
        self.assertIsNotNone(self.engine.get(self.ident)['last_verified_at'])

    def test_deep_hashes_when_no_stored_validator_and_detects_same_size_change(self):
        self.complete()
        row = self.current()[0]
        self.engine.db.execute('UPDATE files SET etag=NULL WHERE id=?', (row['id'],))
        self.server.payloads[row['source_id']] = b'Z'*len(PAYLOAD)
        self.engine.action(self.ident, 'verify')
        wait_for(lambda: self.engine.get(self.ident)['state'] != 'checking')
        self.assertEqual(self.current()[0]['source_status'], 'changed')

    def test_unchanged_content_and_corrupted_local_copy_are_distinguished(self):
        self.complete()
        self.engine.action(self.ident, 'verify')
        wait_for(lambda: self.engine.get(self.ident)['state'] != 'checking')
        row = self.current()[0]
        self.assertEqual(row['source_status'], 'unchanged')
        (Path(self.job['destination'])/row['path']).write_bytes(b'user edited copy')
        self.engine.action(self.ident, 'verify')
        wait_for(lambda: self.engine.get(self.ident)['state'] != 'checking')
        self.assertEqual(self.current()[0]['source_status'], 'changed')
        self.assertEqual((Path(self.job['destination'])/row['path']).read_bytes(), b'user edited copy')

    def test_missing_local_file_is_queued_by_fast_scan(self):
        self.complete()
        row = self.current()[0]
        (Path(self.job['destination'])/row['path']).unlink()
        self.refresh()
        self.assertEqual(self.current()[0]['state'], 'pending')
        self.complete()
        self.assertEqual((Path(self.job['destination'])/row['path']).read_bytes(), PAYLOAD)

    def test_cancelled_entries_return_to_queue_after_refresh_and_download(self):
        self.engine.action(self.ident, 'cancel')
        self.assertEqual(self.current()[0]['state'], 'cancelled')
        self.refresh()
        self.complete()
        self.assertEqual(self.current()[0]['state'], 'completed')

    def test_reopening_saved_project_needs_no_remote_listing(self):
        timestamp = self.engine.get(self.ident)['last_indexed_at']
        self.engine.close()
        self.provider.source_error = RuntimeError('Network unavailable')
        self.engine = Engine(self.base/'state.db', self.provider)
        saved = self.engine.match_source(ROOT_ID)[0]
        self.assertEqual(saved['id'], self.ident)
        self.assertEqual(saved['name'], 'Saved sequence')
        self.assertEqual(saved['last_indexed_at'], timestamp)
        self.assertEqual(saved['state'], 'ready')
        self.assertEqual(len(self.current()), 1)

    def test_pause_during_deep_scan_does_not_publish_or_resurrect(self):
        self.complete()
        row = self.current()[0]
        self.engine.db.execute('UPDATE files SET etag=NULL WHERE id=?', (row['id'],))
        self.server.modes[row['source_id']] = 'slow'
        self.server.request_started.clear()
        self.engine.action(self.ident, 'verify')
        self.assertTrue(self.server.request_started.wait(3))
        self.engine.action(self.ident, 'pause')
        wait_for(lambda: self.ident not in self.engine.checking)
        self.assertEqual(self.engine.get(self.ident)['state'], 'paused')
        self.assertEqual(len(self.current()), 1)
        self.assertEqual(self.current()[0]['state'], 'completed')


class MigrationTests(unittest.TestCase):
    def test_v1_manifest_preserved_without_reindex_and_migration_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory)/'old.db'
            with sqlite3.connect(db) as c:
                c.executescript(SCHEMA)
                c.execute('PRAGMA user_version=1')
                c.execute("INSERT INTO jobs(id,source,name,destination,device,inode,state,concurrency,index_complete,created) VALUES('j','source','saved','/tmp',1,2,'ready',4,1,123)")
                c.execute("INSERT INTO folders(job_id,source_id,path,state) VALUES('j','root','','completed')")
                c.execute("INSERT INTO files(job_id,source_id,path,path_key,state) VALUES('j','f','a.exr','a.exr','completed')")
            for _ in range(2):
                state = Database(db)
                try:
                    job = state.rows('SELECT * FROM jobs')[0]
                    self.assertEqual((job['name'],job['state'],job['index_complete']), ('saved','ready',1))
                    file = state.rows('SELECT * FROM files')[0]
                    self.assertEqual((file['source_parent'],file['source_name'],file['state']), ('root','a.exr','completed'))
                    self.assertEqual(state.rows('PRAGMA user_version')[0]['user_version'], 4)
                finally:
                    state.close()
