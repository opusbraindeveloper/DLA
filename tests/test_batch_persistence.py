import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from drive_downloader.engine import Engine
from drive_downloader.providers import ProviderRegistry


class BatchPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.sources = ['https://example.org/a?token=SIGNED_SECRET',
                        'https://example.org/b', 'https://example.org/c']
        self.open_engine()

    def open_engine(self):
        self.engine = Engine(self.base / 'state.db', ProviderRegistry())
        # These tests exercise saved manifests; no indexing or network calls.
        self.queue = patch.object(self.engine, '_queue_index')
        self.queue.start()

    def tearDown(self):
        self.queue.stop()
        self.engine.close()
        self.temp.cleanup()

    def create(self, sources=None):
        return self.engine.create_batch(sources or self.sources, str(self.base), name='Saved batch')

    def set_state(self, job_id, state):
        self.engine.db.execute('UPDATE jobs SET state=?,index_complete=1 WHERE id=?', (state, job_id))

    def add_file(self, job_id, index, state='pending', size=10, byte_count=0, retired=0):
        self.engine.db.execute('''INSERT INTO files(job_id,source_id,path,path_key,state,size,bytes,
            resource_key,error,retired) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                               (job_id, f'f{index}', f'file{index}', f'file{index}', state, size, byte_count,
                                'PRIVATE_RESOURCE_KEY', 'HTTP https://secret.example/?token=SIGNED_SECRET', retired))

    def test_restart_keeps_membership_and_reuses_projects_without_starting(self):
        result = self.create(self.sources + self.sources[:1])
        ident = result['batch_id']
        job_ids = [r['job_id'] for r in result['items']]
        self.assertEqual(result['created_count'], 3)
        self.assertEqual(job_ids[0], job_ids[3])
        self.set_state(job_ids[0], 'completed')
        self.queue.stop()
        self.engine.close()
        self.open_engine()
        saved = self.engine.get_batch(ident)
        self.assertEqual([r['job_id'] for r in saved['items']], job_ids)
        self.assertEqual(saved['items'][0]['state'], 'completed')
        self.assertNotIn('source', saved['items'][0])
        self.assertEqual(saved['items'][0]['display_source'], 'example.org')
        self.assertNotIn('SIGNED_SECRET', json.dumps(saved))
        summary = self.engine.list_batches()[0]
        self.assertEqual((summary['item_count'], summary['job_count'], summary['completed_count']), (4, 3, 1))
        repeated = self.create()
        self.assertEqual(repeated['created_count'], 0)
        self.assertEqual(len(self.engine.db.rows('SELECT id FROM jobs')), 3)
        self.assertEqual(self.engine.get(job_ids[0])['state'], 'completed')

    def test_partial_retry_creates_only_errors_and_preserves_manual_states(self):
        sources = self.sources + [self.sources[1]]
        create = self.engine.create

        def fail(source, *args, **kwargs):
            if source == self.sources[1]:
                raise OSError('creation failed for ' + source)
            return create(source, *args, **kwargs)

        with patch.object(self.engine, 'create', side_effect=fail):
            result = self.create(sources)
        self.assertTrue(result['partial'])
        self.assertEqual([r['status'] for r in result['items']], ['created', 'error', 'created', 'error'])
        first, third = result['items'][0]['job_id'], result['items'][2]['job_id']
        self.set_state(first, 'completed')
        self.set_state(third, 'paused')
        retry = self.engine.retry_batch(result['batch_id'])
        self.assertEqual(retry['created_count'], 1)
        self.assertFalse(retry['partial'])
        self.assertEqual(retry['items'][1]['job_id'], retry['items'][3]['job_id'])
        self.assertEqual(self.engine.get(first)['state'], 'completed')
        self.assertEqual(self.engine.get(third)['state'], 'paused')
        second = retry['items'][1]['job_id']
        self.set_state(second, 'cancelled')
        with patch.object(self.engine, 'create', side_effect=AssertionError('must not create again')):
            again = self.engine.retry_batch(result['batch_id'])
        self.assertEqual(self.engine.get(second)['state'], 'cancelled')
        self.assertFalse(again['partial'])
        self.assertEqual(len(self.engine.db.rows('SELECT id FROM jobs')), 3)

    def test_all_error_batch_retries_after_restart_with_saved_config(self):
        with patch.object(self.engine, 'create', side_effect=OSError('disk unavailable')):
            result = self.create()
        self.assertEqual(result['created_count'], 0)
        self.queue.stop()
        self.engine.close()
        self.open_engine()
        retry = self.engine.retry_batch(result['batch_id'])
        self.assertEqual(retry['created_count'], 3)
        self.assertFalse(retry['partial'])
        self.assertTrue(all(self.engine.get(r['job_id'])['state'] == 'indexing' for r in retry['items']))

    def test_retry_reuses_job_created_later_and_respects_saved_job_limit(self):
        with patch.object(self.engine, 'create', side_effect=OSError('unavailable ' + self.sources[0])):
            batch = self.create(self.sources[:1])
        display = json.dumps(self.engine.get_batch(batch['batch_id']))
        self.assertNotIn('SIGNED_SECRET', display)
        created = self.engine.create(self.sources[0], str(self.base))
        self.set_state(created['id'], 'cancelled')
        for n in range(99):
            self.engine.db.execute('''INSERT INTO jobs(id,source,name,destination,device,inode,state,concurrency,created)
                SELECT ?,source,name,destination,device,inode,state,concurrency,created FROM jobs WHERE id=?''',
                                   (f'capacity-{n}', created['id']))
        retry = self.engine.retry_batch(batch['batch_id'])
        self.assertEqual(retry['created_count'], 0)
        self.assertEqual(retry['items'][0]['status'], 'reused')
        self.assertEqual(self.engine.get(created['id'])['state'], 'cancelled')
        count = len(self.engine.list_batches())
        with self.assertRaisesRegex(ValueError, '100 proyectos'):
            self.create(self.sources[1:2])
        self.assertEqual(len(self.engine.list_batches()), count)

    def test_report_counts_every_manifest_row_but_bounds_failure_sample_and_hides_secrets(self):
        batch = self.create(self.sources[:1])
        job_id = batch['items'][0]['job_id']
        self.set_state(job_id, 'failed')
        for n in range(105):
            self.add_file(job_id, n, state='failed', byte_count=2)
        self.add_file(job_id, 105, state='completed', byte_count=10, retired=1)
        self.add_file(job_id, 106, state='pending', size=None, byte_count=3)
        report = self.engine.batch_report(batch['batch_id'])
        self.assertEqual(report['summary']['file_count'], 107)
        self.assertEqual(report['summary']['bytes'], 223)
        self.assertEqual(report['summary']['known_total_bytes'], 1060)
        self.assertEqual(report['summary']['unknown_size_count'], 1)
        self.assertEqual(report['failed_file_count'], 105)
        self.assertEqual(len(report['failed_files']), 100)
        self.assertTrue(report['failed_files_truncated'])
        self.assertTrue(report['completeness']['all_manifest_counts'])
        self.assertFalse(report['completeness']['per_file_export_complete'])
        self.assertTrue(report['completeness']['indexing_complete'])
        text = json.dumps(report)
        for secret in ('SIGNED_SECRET', 'PRIVATE_RESOURCE_KEY', 'secret.example', str(self.base), self.sources[0]):
            self.assertNotIn(secret, text)
        self.assertEqual(self.engine.list_batches()[0]['failed_count'], 1)
        self.engine.db.execute('UPDATE jobs SET index_complete=0 WHERE id=?', (job_id,))
        self.assertFalse(self.engine.batch_report(batch['batch_id'])['completeness']['indexing_complete'])

    def test_missing_batch_and_invalid_action_reject_without_mutation(self):
        for call in (self.engine.get_batch, self.engine.retry_batch, self.engine.batch_report):
            with self.assertRaisesRegex(ValueError, 'Lote no encontrado'):
                call('missing')
        with self.assertRaises(ValueError):
            self.engine.group_action('missing', 'pause')
        batch = self.create()
        with patch.object(self.engine, 'action') as action, self.assertRaises(ValueError):
            self.engine.group_action(batch['batch_id'], 'verify')
        action.assert_not_called()

    def test_group_action_targets_unique_members_and_retains_cancelled_until_retry(self):
        batch = self.create(self.sources[:1] * 2)
        ident = batch['items'][0]['job_id']
        outside = self.engine.create(self.sources[1], str(self.base))['id']
        self.set_state(ident, 'cancelled')
        self.set_state(outside, 'paused')
        result = self.engine.group_action(batch['batch_id'], 'start')
        self.assertEqual(result['items'], [dict(job_id=ident, status='skipped', state='cancelled')])
        self.assertEqual(self.engine.get(ident)['state'], 'cancelled')
        with patch.object(self.engine, 'action', wraps=self.engine.action) as action:
            self.engine.group_action(batch['batch_id'], 'retry')
            action.assert_called_once_with(ident, 'retry')
        self.assertEqual(self.engine.get(ident)['state'], 'running')
        self.assertEqual(self.engine.get(outside)['state'], 'paused')
        self.engine.group_action(batch['batch_id'], 'pause')
        self.assertEqual(self.engine.get(ident)['state'], 'paused')
        with patch.object(self.engine, 'action', side_effect=ValueError('private destination')):
            failed = self.engine.group_action(batch['batch_id'], 'cancel')
        self.assertTrue(failed['partial'])
        self.assertNotIn('private destination', json.dumps(failed))

    def test_preflight_failure_does_not_persist_batch(self):
        with self.assertRaises(ValueError):
            self.create(['ftp://example.org/a'])
        self.assertEqual(self.engine.list_batches(), [])


if __name__ == '__main__':
    unittest.main()
