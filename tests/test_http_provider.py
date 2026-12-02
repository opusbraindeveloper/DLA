"""Real direct-HTTP transfers through the existing persistent safe writer."""
import tempfile
import threading
import time
import unittest
from pathlib import Path

from drive_downloader.engine import Engine
from drive_downloader.providers import ProviderRegistry
from drive_downloader.http_transport import PinnedHTTPClient
from tests.test_engine import TransferServer, PAYLOAD, wait_for


class HTTPProviderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.server = TransferServer()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_port}/file?id=direct'
        self.registry = ProviderRegistry(http_client=PinnedHTTPClient(
            allow_private=True, allowed_ports=(self.server.server_port,)))
        self.engine = Engine(self.base/'tasks.db', self.registry)

    def tearDown(self):
        self.engine.close()
        self.server.shutdown(); self.server.server_close(); self.thread.join(3)
        self.temp.cleanup()

    def create(self):
        job = self.engine.create(self.url, str(self.base))
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'ready')
        return self.engine.get(job['id'])

    def test_direct_resource_roundtrip_reuses_persisted_inventory(self):
        job = self.create()
        discovery = self.registry.select(self.url).discover()
        self.assertEqual(discovery.provider, 'http')
        self.assertNotIn(self.url, str(discovery.to_dict()))
        self.assertFalse(self.server.requests_seen)  # metadata does not invent a HEAD request
        plan = self.engine.download_plan(job['id']).to_dict()
        self.assertEqual((plan['provider'], plan['source_kind']), ('http', 'file'))
        self.assertIsNone(plan['items'][0]['size'])
        self.assertNotIn(self.url, str(plan))
        self.engine.start(); self.engine.action(job['id'], 'start')
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'completed')
        self.assertEqual((Path(job['destination'])/'file').read_bytes(), PAYLOAD)
        self.assertEqual(self.engine.create(self.url, str(self.base))['id'], job['id'])
        self.engine.close()
        self.engine = Engine(self.base/'tasks.db', self.registry)
        self.assertEqual(self.engine.get(job['id'])['state'], 'completed')
        self.assertEqual(len(self.server.requests_seen), 1)

    def test_authenticated_api_url_to_file_flow(self):
        import requests
        from drive_downloader.server import LocalServer
        server = LocalServer(0, self.engine, 'isolated-http-fixture')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.engine.start()
        session = requests.Session()
        session.trust_env = False
        session.headers['X-App-Token'] = 'isolated-http-fixture'
        try:
            response = session.post(server.expected_origin + '/api/jobs',
                                    json={'source': self.url, 'destination': str(self.base)}, timeout=3)
            self.assertEqual(response.status_code, 201)
            job = response.json()
            wait_for(lambda: self.engine.get(job['id'])['state'] == 'ready')
            response = session.get(server.expected_origin + '/api/jobs/' + job['id'] + '/plan', timeout=3)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['provider'], 'http')
            response = session.post(server.expected_origin + '/api/jobs/' + job['id'] + '/start', json={}, timeout=3)
            self.assertEqual(response.status_code, 200)
            wait_for(lambda: self.engine.get(job['id'])['state'] == 'completed')
            self.assertEqual((Path(job['destination'])/'file').read_bytes(), PAYLOAD)
        finally:
            session.close(); server.shutdown(); server.server_close(); thread.join(3)

    def test_other_origin_and_drive_cooldowns_do_not_block_http(self):
        job = self.create()
        self.engine._defer_provider(time.time()+3600)
        self.engine._defer_provider(time.time()+3600, {'source': f'http://other.example:{self.server.server_port}/file'})
        self.engine.start(); self.engine.action(job['id'], 'start')
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'completed')
        self.assertEqual(self.engine._provider_wait_until(job), 0)
        self.assertGreater(self.engine._provider_wait_until(), time.time())

    def test_explicit_html_resource_is_preserved(self):
        html = b'<!doctype html><html>saved page</html>'
        self.server.payloads['direct'] = html
        self.server.modes['direct'] = 'html'
        job = self.create()
        self.engine.start(); self.engine.action(job['id'], 'start')
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'completed')
        self.assertEqual((Path(job['destination'])/'file').read_bytes(), html)

    def test_pause_then_changed_source_never_mixes_bytes(self):
        original = PAYLOAD * 8
        changed = b'Z' * len(original)
        self.server.payloads['direct'] = original
        self.server.modes['direct'] = 'slow'
        job = self.create()
        self.engine.start(); self.engine.action(job['id'], 'start')
        wait_for(lambda: self.engine.db.rows('SELECT bytes FROM files')[0]['bytes'] > 0)
        self.engine.action(job['id'], 'pause')
        wait_for(lambda: not self.engine.active)
        self.assertEqual(self.engine.get(job['id'])['state'], 'paused')
        self.server.payloads['direct'] = changed
        self.server.modes['direct'] = 'changed-etag'
        self.engine.action(job['id'], 'resume')
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'completed', timeout=20)
        self.assertEqual((Path(job['destination'])/'file').read_bytes(), changed)
        self.assertTrue(any('Range' in headers for _, headers in self.server.requests_seen))

    def test_production_defaults_block_loopback_before_request(self):
        self.engine.close()
        self.engine = Engine(self.base/'tasks.db', ProviderRegistry(
            http_client=PinnedHTTPClient(allowed_ports=(self.server.server_port,))))
        job = self.create()
        self.engine.start(); self.engine.action(job['id'], 'start')
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'failed')
        self.assertFalse(self.server.requests_seen)
        self.assertFalse((Path(job['destination'])/'file').exists())
