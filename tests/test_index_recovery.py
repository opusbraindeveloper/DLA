import tempfile
import threading
import time
import unittest
from pathlib import Path

from drive_downloader.engine import Engine
from drive_downloader.provider import ProviderTemporaryError
from tests.test_engine import TransferServer, FakeProvider, ROOT_ID, entry, wait_for


class IndexRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.base = Path(self.temp.name)
        self.server = TransferServer(); self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.provider = FakeProvider(self.server, [entry()])
        self.engine = Engine(self.base/'tasks.db', self.provider)

    def tearDown(self):
        self.engine.close(); self.server.shutdown(); self.server.server_close(); self.thread.join(3)
        self.temp.cleanup()

    def test_quota_during_index_survives_restart_without_downloading(self):
        self.provider.source_error = ProviderTemporaryError('Temporary quota', retry_after=3600)
        self.engine.start()
        job = self.engine.create(ROOT_ID, str(self.base))
        wait_for(lambda: self.engine._provider_wait_until() > time.time())
        wait_for(lambda: job['id'] not in self.engine.indexing)
        self.assertEqual(self.engine.get(job['id'])['state'], 'indexing')
        self.assertEqual(self.engine.jobs()[0]['index_state'], 'waiting')
        self.engine.close()
        self.engine = Engine(self.base/'tasks.db', self.provider)
        self.engine.start()
        self.assertEqual(self.engine.get(job['id'])['state'], 'indexing')
        self.assertGreater(self.engine._provider_wait_until(), time.time())
        self.provider.source_error = None
        self.engine.db.execute("UPDATE recovery SET value=0 WHERE key='provider_retry_at'")
        self.engine.wake.set()
        wait_for(lambda: self.engine.get(job['id'])['state']=='ready')
        self.assertFalse(self.server.requests_seen)
        self.assertIsNone(self.engine.get(job['id'])['error'])

    def test_already_queued_index_does_not_contact_waiting_provider(self):
        from unittest.mock import patch
        job = self.engine.create(ROOT_ID, str(self.base))
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'ready')
        self.engine.db.execute("UPDATE jobs SET state='indexing',index_complete=0 WHERE id=?", (job['id'],))
        self.engine.db.execute("UPDATE folders SET state='pending' WHERE job_id=?", (job['id'],))
        self.engine._defer_provider(time.time()+3600)
        with patch.object(self.provider, 'list_folder', side_effect=AssertionError('must not request during wait')) as listing:
            self.engine._index_project(job['id'])  # emulate work submitted before wait began
            listing.assert_not_called()
        self.assertEqual(self.engine.get(job['id'])['state'], 'indexing')

    def test_permanent_index_error_does_not_retry(self):
        self.provider.source_error = RuntimeError('Access denied')
        self.engine.start()
        job = self.engine.create(ROOT_ID, str(self.base))
        wait_for(lambda: self.engine.get(job['id'])['state']=='failed')
        # The persisted terminal state precedes the worker's finally cleanup.
        wait_for(lambda: job['id'] not in self.engine.indexing)
        self.assertEqual(self.engine._provider_wait_until(), 0)
        self.assertNotIn(job['id'], self.engine.indexing)

    def test_manual_pause_during_index_wait_stays_paused(self):
        self.provider.source_error = ProviderTemporaryError('quota')
        self.engine.start(); job = self.engine.create(ROOT_ID, str(self.base))
        wait_for(lambda: self.engine._provider_wait_until()>time.time())
        self.engine.action(job['id'], 'pause')
        self.engine.close(); self.engine=Engine(self.base/'tasks.db', self.provider)
        self.engine.start()
        self.provider.source_error=None
        self.engine.db.execute("UPDATE recovery SET value=0")
        time.sleep(.1)
        self.assertEqual(self.engine.get(job['id'])['state'], 'paused')
        self.assertFalse(self.server.requests_seen)
