import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from drive_downloader.engine import Engine
from drive_downloader.providers import ProviderRegistry
from drive_downloader.http_transport import PinnedHTTPClient
from tests.test_engine import TransferServer, PAYLOAD, wait_for


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.server = TransferServer()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True); self.thread.start()
        self.registry = ProviderRegistry(http_client=PinnedHTTPClient(allow_private=True,
                                        allowed_ports=(80, 443, self.server.server_port)))
        self.engine = Engine(self.base/'tasks.db', self.registry)
        self.sources = [f'http://127.0.0.1:{self.server.server_port}/file?id={i}' for i in range(3)]

    def tearDown(self):
        self.engine.close(); self.server.shutdown(); self.server.server_close(); self.thread.join(3)
        self.temp.cleanup()

    def test_preview_is_read_only_and_marks_duplicates_and_invalid(self):
        sources = self.sources[:1]*2 + ['javascript:alert(1)', 'https://drive.google.com/drive/folders/root_1234567890']
        preview = self.engine.preview_batch(sources)
        self.assertEqual(preview['valid_count'], 2)
        self.assertEqual(preview['items'][1]['duplicate_of'], 0)
        self.assertFalse(preview['items'][2]['valid'])
        self.assertEqual(preview['items'][3]['provider'], 'google-drive')
        self.assertEqual(self.engine.db.rows('SELECT id FROM jobs'), [])
        self.assertFalse(list(self.base.glob('DLA-*')))
        self.assertFalse(self.server.requests_seen)

    def test_distinct_resource_keys_are_not_silently_coalesced(self):
        base = 'https://drive.google.com/file/d/file_1234567890/view?resourcekey='
        preview = self.engine.preview_batch([base+'A', base+'B', base+'A'])
        self.assertEqual(preview['valid_count'], 2)
        self.assertIsNone(preview['items'][1]['duplicate_of'])
        self.assertEqual(preview['items'][2]['duplicate_of'], 0)

    def test_bad_batch_rejected_before_any_creation(self):
        for sources in ([], self.sources*17, 'not-a-list', self.sources + ['ftp://example.com/file']):
            with self.subTest(sources=sources), self.assertRaises(ValueError):
                self.engine.create_batch(sources, str(self.base))
            self.assertEqual(self.engine.db.rows('SELECT id FROM jobs'), [])
        with self.assertRaises(ValueError):
            self.engine.create_batch(self.sources, str(self.base), concurrency=True)

    def test_create_reuses_duplicates_and_never_starts_download(self):
        result = self.engine.create_batch(self.sources + self.sources[:1], str(self.base), name='Batch')
        self.assertEqual(result['created_count'], 3)
        self.assertFalse(result['partial'])
        self.assertEqual(result['items'][3]['job_id'], result['items'][0]['job_id'])
        wait_for(lambda: all(j['state']=='ready' for j in self.engine.jobs()))
        self.assertFalse(self.server.requests_seen)
        again = self.engine.create_batch(self.sources, str(self.base))
        self.assertEqual([i['status'] for i in again['items']], ['reused']*3)
        self.assertEqual(len(self.engine.jobs()), 3)

    def test_partial_failure_is_reported_and_repeat_is_safe(self):
        create = self.engine.create
        def fail_second(source, *args, **kwargs):
            if source == self.sources[1]:
                raise OSError('simulated destination failure')
            return create(source, *args, **kwargs)
        with patch.object(self.engine, 'create', side_effect=fail_second):
            result = self.engine.create_batch(self.sources, str(self.base))
        self.assertTrue(result['partial'])
        self.assertEqual([i['status'] for i in result['items']], ['created', 'error', 'created'])
        retry = self.engine.create_batch(self.sources, str(self.base))
        self.assertEqual([i['status'] for i in retry['items']], ['reused', 'created', 'reused'])
        self.assertEqual(len(self.engine.jobs()), 3)

    def test_all_created_jobs_download_original_bytes(self):
        result = self.engine.create_batch(self.sources, str(self.base))
        wait_for(lambda: all(j['state']=='ready' for j in self.engine.jobs()))
        self.engine.start()
        for item in result['items']:
            self.engine.action(item['job_id'], 'start')
        wait_for(lambda: all(j['state']=='completed' for j in self.engine.jobs()))
        for job in self.engine.jobs():
            self.assertEqual((Path(job['destination'])/'file').read_bytes(), PAYLOAD)
