"""Discovery and transfers overlap; terminal states require discovery to finish."""
import tempfile
import threading
import time
import unittest
from pathlib import Path

from drive_downloader.engine import Engine
from test_engine import TransferServer, FakeProvider, ROOT_ID, entry, wait_for

CHILD = 'child_12345678901234567890'


class StagedProvider(FakeProvider):
    def __init__(self, server):
        super().__init__(server, [])
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block_root = False
        self.fail_child = False

    def list_folder(self, folder_id, resource_key=None):
        if (folder_id == ROOT_ID and self.block_root) or folder_id == CHILD:
            self.entered.set()
            if not self.release.wait(10):
                raise RuntimeError('Test listing timed out')
        if folder_id == CHILD and self.fail_child:
            raise RuntimeError('Temporary listing failure')
        entries = ([entry(), dict(id=CHILD, name='nested', kind='folder')]
                   if folder_id == ROOT_ID else [entry('late_12345678901234567890', 'late.exr')])
        return {'name': 'Pipeline fixture', 'entries': entries, 'complete': True, 'warning': 'Fixture'}


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.server = TransferServer()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.provider = StagedProvider(self.server)
        self.engine = Engine(self.base/'state.db', self.provider)
        self.engine.start()

    def tearDown(self):
        self.provider.release.set()
        self.engine.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        self.temp.cleanup()

    def create(self):
        return self.engine.create(ROOT_ID, str(self.base), auto_start=True)

    def test_download_finishes_before_nested_listing_is_available(self):
        job = self.create()
        self.assertTrue(self.provider.entered.wait(3))
        wait_for(lambda: self.engine.jobs()[0]['completed_files'] == 1)
        live = self.engine.jobs()[0]
        self.assertEqual(live['state'], 'running')
        self.assertFalse(live['index_complete'])
        self.assertEqual(live['index_state'], 'indexing')
        self.assertEqual((live['folders_indexed'], live['folders_discovered']), (1, 2))
        self.provider.release.set()
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'completed')
        self.assertEqual(self.engine.jobs()[0]['completed_files'], 2)

    def test_empty_transfer_queue_during_first_listing_is_not_completion(self):
        self.provider.block_root = True
        job = self.create()
        self.assertTrue(self.provider.entered.wait(3))
        time.sleep(.15)
        self.assertEqual(self.engine.get(job['id'])['state'], 'running')
        self.assertEqual(self.engine.jobs()[0]['total_files'], 0)

    def test_cancel_discards_inflight_listing_and_does_not_resurrect(self):
        self.provider.block_root = True
        job = self.create()
        self.assertTrue(self.provider.entered.wait(3))
        self.engine.action(job['id'], 'cancel')
        self.assertTrue(self.engine.jobs()[0]['index_active'])
        self.provider.release.set()
        wait_for(lambda: job['id'] not in self.engine.indexing)
        self.assertEqual(self.engine.get(job['id'])['state'], 'cancelled')
        self.assertFalse(self.engine.jobs()[0]['index_active'])
        self.assertEqual(self.engine.files(job['id'])['total'], 0)
        self.assertFalse(self.server.requests_seen)

    def test_pause_stops_discovery_then_resume_continues_both(self):
        job = self.create()
        self.assertTrue(self.provider.entered.wait(3))
        self.engine.action(job['id'], 'pause')
        self.provider.release.set()
        wait_for(lambda: job['id'] not in self.engine.indexing)
        self.assertEqual(self.engine.get(job['id'])['state'], 'paused')
        self.assertEqual(self.engine.files(job['id'])['total'], 1)
        self.engine.action(job['id'], 'resume')
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'completed')
        self.assertEqual(self.engine.jobs()[0]['completed_files'], 2)

    def test_index_failure_cannot_be_reported_as_download_completion(self):
        self.provider.fail_child = True
        job = self.create()
        self.assertTrue(self.provider.entered.wait(3))
        wait_for(lambda: self.engine.jobs()[0]['completed_files'] == 1)
        self.provider.release.set()
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'failed')
        self.assertEqual(self.engine.jobs()[0]['index_state'], 'failed')
        self.assertFalse(self.engine.jobs()[0]['index_complete'])
        self.provider.fail_child = False
        self.engine.action(job['id'], 'retry')
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'completed')
        self.assertEqual(self.engine.files(job['id'])['total'], 2)

    def test_old_ready_project_is_not_started_by_scheduler(self):
        self.provider.release.set()
        job = self.engine.create(ROOT_ID, str(self.base), auto_start=False)
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'ready')
        time.sleep(.1)
        self.assertFalse(self.server.requests_seen)
        self.engine.action(job['id'], 'start')
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'completed')

    def test_destination_must_be_absolute(self):
        with self.assertRaisesRegex(ValueError, 'absoluta'):
            self.engine.create(ROOT_ID, 'relative-directory')
