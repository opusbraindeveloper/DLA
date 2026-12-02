"""Source SHA-256 is independent of local receipts and checked before publication."""
import hashlib
import unittest
from pathlib import Path

from drive_downloader.engine import Engine
from drive_downloader.reports import batch_records
import test_engine as fixture


class SourceSHA256Tests(unittest.TestCase):
    setUpClass = classmethod(fixture.EngineTests.setUpClass.__func__)
    tearDownClass = classmethod(fixture.EngineTests.tearDownClass.__func__)
    tearDown = fixture.EngineTests.tearDown
    create_job = fixture.EngineTests.create_job
    prepare_transfer = fixture.EngineTests.prepare_transfer
    row = fixture.EngineTests.row

    def setUp(self):
        fixture.EngineTests.setUp(self)
        self.expected = hashlib.sha256(fixture.PAYLOAD).hexdigest()
        self.provider.entries[0].update(md5=None, source_sha256=self.expected.upper())

    def refresh(self, job):
        job_id = job['id']

        def previous_index_finished():
            with self.engine.guard:
                return job_id not in self.engine.indexing

        fixture.wait_for(previous_index_finished)
        self.engine.action(job_id, 'index')
        fixture.wait_for(lambda: self.engine.get(job_id)['index_complete'])

    def test_exact_source_hash_persists_and_exports_separately_from_receipt(self):
        job, item = self.prepare_transfer()
        self.assertEqual(item['source_sha256'], self.expected)
        self.engine._worker(job, item)
        row = self.row(item)
        self.assertEqual((row['state'], row['verification']), ('completed', 'source-sha256'))
        self.assertEqual((Path(job['destination']) / row['path']).read_bytes(), fixture.PAYLOAD)
        self.engine.db.execute('UPDATE files SET local_hash=? WHERE id=?', ('b' * 64, row['id']))
        plan = self.engine.download_plan(job['id']).to_dict()
        self.assertEqual(plan['items'][0]['hashes'], {'sha256': self.expected})
        self.engine.db.execute("INSERT INTO batches(id,name,destination,concurrency,created) VALUES('sha','fixture','unused',1,0)")
        self.engine.db.execute("INSERT INTO batch_items(batch_id,ordinal,source,job_id,status) VALUES('sha',0,'fixture',?,'created')", (job['id'],))
        record = next(x for x in batch_records(self.engine.db.path, 'sha') if x['type'] == 'file')
        self.assertEqual(record['source_sha256'], self.expected)
        self.assertEqual(record['local_hash'], 'b' * 64)

    def test_mismatch_never_publishes_and_retries_are_bounded(self):
        self.provider.entries[0]['source_sha256'] = '0' * 64
        for attempts, state in ((1, 'pending'), (6, 'failed')):
            with self.subTest(attempts=attempts):
                job, item = self.prepare_transfer(attempts=attempts)
                self.engine._worker(job, item)
                row = self.row(item)
                self.assertEqual((row['state'], row['bytes'], row['etag']), (state, 0, None))
                self.assertIn('SHA-256', row['error'])
                self.assertFalse((Path(job['destination']) / row['path']).exists())
                self.assertEqual((Path(job['destination']) / f'.gdd-{row["id"]}.part').stat().st_size, 0)

    def test_resume_after_engine_reopen_verifies_entire_file(self):
        prefix = fixture.PAYLOAD[:300000]
        job, item = self.prepare_transfer(prefix=prefix)
        path = self.engine.db.path
        self.engine.close()
        self.engine = Engine(path, self.provider)
        item = self.row(item)
        self.assertEqual(item['source_sha256'], self.expected)
        self.engine.active[item['id']] = dict(job_id=job['id'], bytes=item['bytes'], size=item['size'], speed=0)
        self.engine._worker(self.engine.get(job['id']), item)
        self.assertEqual(self.row(item)['verification'], 'source-sha256')
        self.assertEqual(self.server.requests_seen[-1][1]['Range'], 'bytes=300000-')
        self.assertEqual((Path(job['destination']) / item['path']).read_bytes(), fixture.PAYLOAD)

    def test_changed_same_etag_source_cannot_publish_mixed_resume(self):
        replacement = b'Z' * len(fixture.PAYLOAD)
        self.provider.entries[0]['source_sha256'] = hashlib.sha256(replacement).hexdigest()
        self.server.payloads[self.provider.entries[0]['id']] = replacement
        job, item = self.prepare_transfer(prefix=fixture.PAYLOAD[:300000], attempts=6)
        self.engine._worker(job, item)
        self.assertEqual(self.server.requests_seen[-1][1]['Range'], 'bytes=300000-')
        self.assertEqual(self.row(item)['state'], 'failed')
        self.assertFalse((Path(job['destination']) / item['path']).exists())

    def test_same_size_new_digest_versions_completed_bytes_and_preserves_choice(self):
        job, item = self.prepare_transfer()
        self.engine._worker(job, item)
        self.engine.db.execute('UPDATE files SET selected=0 WHERE id=?', (item['id'],))
        replacement = b'Z' * len(fixture.PAYLOAD)
        newer = hashlib.sha256(replacement).hexdigest()
        self.provider.entries[0]['source_sha256'] = newer
        self.refresh(job)
        rows = self.engine.db.rows('SELECT * FROM files WHERE job_id=? ORDER BY id', (job['id'],))
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0]['retired'], rows[0]['source_sha256']), (1, self.expected))
        self.assertEqual((rows[1]['selected'], rows[1]['source_sha256']), (0, newer))
        self.assertEqual((Path(job['destination']) / rows[0]['path']).read_bytes(), fixture.PAYLOAD)

    def test_missing_metadata_does_not_erase_known_source_digest(self):
        job = self.create_job()
        self.provider.entries[0].pop('source_sha256')
        self.refresh(job)
        row = self.engine.db.rows('SELECT * FROM files WHERE job_id=?', (job['id'],))[0]
        self.assertEqual(row['source_sha256'], self.expected)

    def test_malformed_source_metadata_fails_index_without_partial_rows(self):
        self.provider.entries[0]['source_sha256'] = 'not-a-digest'
        job = self.create_job()
        self.assertEqual(job['state'], 'failed')
        self.assertIn('SHA-256', job['error'])
        self.assertEqual(self.engine.db.rows('SELECT id FROM files'), [])

    def test_all_declared_source_hashes_must_match(self):
        self.provider.entries[0]['md5'] = '0' * 32
        job, item = self.prepare_transfer(attempts=6)
        self.engine._worker(job, item)
        self.assertEqual(self.row(item)['state'], 'failed')
        self.assertIn('MD5', self.row(item)['error'])
        self.assertFalse((Path(job['destination']) / item['path']).exists())

    def test_post_publication_receipt_and_source_match_recovers_without_network(self):
        job, item = self.prepare_transfer()
        final = Path(job['destination']) / item['path']
        final.write_bytes(fixture.PAYLOAD)
        self.engine.db.execute('UPDATE files SET local_hash=? WHERE id=?', (self.expected, item['id']))
        self.engine._worker(job, self.row(item))
        self.assertEqual((self.row(item)['state'], self.row(item)['verification']), ('completed', 'source-sha256'))
        self.assertFalse(self.server.requests_seen)

    def test_post_publication_recovery_checks_source_digest_without_overwrite(self):
        job, item = self.prepare_transfer()
        final = Path(job['destination']) / item['path']
        final.write_bytes(fixture.PAYLOAD)
        self.engine.db.execute('UPDATE files SET local_hash=?,source_sha256=? WHERE id=?', (self.expected, '0' * 64, item['id']))
        self.engine._worker(job, self.row(item))
        self.assertEqual(self.row(item)['state'], 'failed')
        self.assertEqual(final.read_bytes(), fixture.PAYLOAD)
        self.assertFalse(self.server.requests_seen)

    def test_deep_check_repair_retains_source_digest(self):
        job, item = self.prepare_transfer()
        self.engine._worker(job, item)
        (Path(job['destination']) / item['path']).write_bytes(b'local corruption')
        self.engine.db.execute("UPDATE jobs SET state='checking' WHERE id=?", (job['id'],))
        self.engine._verify_project(job['id'])
        current = self.engine.db.rows('SELECT * FROM files WHERE job_id=? AND retired=0', (job['id'],))[0]
        self.assertNotEqual(current['id'], item['id'])
        self.assertEqual(current['source_sha256'], self.expected)

    def test_refresh_cannot_replace_active_worker_digest(self):
        job, item = self.prepare_transfer()
        self.provider.entries[0]['source_sha256'] = '0' * 64
        self.refresh(job)
        self.assertEqual(self.row(item)['source_sha256'], self.expected)
        self.engine._worker(self.engine.get(job['id']), item)
        self.assertEqual(self.row(item)['verification'], 'source-sha256')
        self.assertEqual(self.row(item)['source_sha256'], self.expected)


if __name__ == '__main__':
    unittest.main()
