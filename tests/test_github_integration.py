"""Real loopback HTTP transfers through GitHub discovery and the durable engine."""
import hashlib
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from drive_downloader.engine import Engine
from drive_downloader.github_releases import GitHubReleaseProvider
from drive_downloader.provider import ProviderError
from drive_downloader.providers import DirectHTTPProvider, ProviderRegistry
from drive_downloader.request_pacing import HostPacer
from tests.github_fixture import GitHubFixtureClient, GitHubFixtureServer, SOURCE, TAG_SOURCE
from tests.test_engine import PAYLOAD, wait_for


class GitHubIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.pacing_clock_offset = 0
        pacer = HostPacer(clock=lambda: time.monotonic() + self.pacing_clock_offset)
        pacer_override = patch('drive_downloader.request_pacing._PACER', pacer)
        pacer_override.start()
        self.addCleanup(pacer_override.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.server = GitHubFixtureServer()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.client = GitHubFixtureClient(self.server)
        self.registry = ProviderRegistry(http_client=self.client)
        self.path = self.base / 'tasks.db'
        self.engine = Engine(self.path, self.registry)
        self.expected = hashlib.sha256(PAYLOAD).hexdigest()

    def tearDown(self):
        self.engine.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        self.temp.cleanup()

    def create(self, source=SOURCE):
        job = self.engine.create(source, str(self.base))
        wait_for(lambda: self.engine.get(job['id'])['index_complete']
                 and job['id'] not in self.engine.indexing)
        return self.engine.get(job['id'])

    def rows(self, job):
        return self.engine.db.rows('SELECT * FROM files WHERE job_id=? ORDER BY source_id', (job['id'],))

    def row(self, item):
        return self.engine.db.rows('SELECT * FROM files WHERE id=?', (item['id'],))[0]

    def prepare_worker(self, *, prefix=None, attempts=1):
        job = self.create()
        items = self.rows(job)
        self.engine.set_selection(job['id'], {'selected': False, 'file_ids': [items[1]['id']]})
        self.engine.action(job['id'], 'start')
        item = items[0]
        if prefix is not None:
            (Path(job['destination']) / f'.gdd-{item["id"]}.part').write_bytes(prefix)
            self.engine.db.execute('UPDATE files SET bytes=?,etag=?,prefix_hash=? WHERE id=?',
                                   (len(prefix), '"v1"', hashlib.sha256(prefix).hexdigest(), item['id']))
        self.engine.db.execute("UPDATE files SET state='downloading',attempts=? WHERE id=?", (attempts, item['id']))
        item = self.row(item)
        self.engine.active[item['id']] = dict(job_id=job['id'], bytes=item['bytes'], size=item['size'], speed=0)
        return self.engine.get(job['id']), item

    def test_registry_routes_explicit_releases_and_preserves_direct_asset_links(self):
        for source in (SOURCE, TAG_SOURCE, 'https://github.com/owner/repo/releases/tag/group%2Fv1'):
            with self.subTest(source=source):
                self.assertIsInstance(self.registry.select(source), GitHubReleaseProvider)
                self.assertEqual(self.registry.parse(source)['kind'], 'folder')
        for source in ('https://github.com/owner/repo/releases/download/v1/package.zip',
                       'https://github.com/owner/repo/releases/latest/download/package.zip'):
            with self.subTest(source=source):
                self.assertIsInstance(self.registry.select(source), DirectHTTPProvider)
                self.assertEqual(self.registry.parse(source)['kind'], 'file')
        self.assertEqual(self.server.api_requests, [])
        self.assertEqual(self.server.requests_seen, [])

    def test_registry_rejects_malformed_release_sources_locally_and_shares_metadata_lock(self):
        for source in (SOURCE + '?x=1', SOURCE + '#part', SOURCE + '/',
                       SOURCE.replace('https:', 'http:'), SOURCE.replace('github.com', 'u@github.com'),
                       SOURCE.replace('github.com', 'github.com:444'),
                       SOURCE.replace('/latest', ''), SOURCE.replace('/latest', '/tag/')):
            with self.subTest(source=source):
                with self.assertRaises(ProviderError):
                    self.registry.parse(source)
        one = self.registry.select(SOURCE)
        two = self.registry.select('https://github.com/other/project/releases/tag/v2')
        self.assertIs(one.metadata_lock, two.metadata_lock)
        self.assertIs(one.metadata_lock, self.registry.github_metadata_lock)
        self.assertEqual(one.retry_scope, two.retry_scope)
        self.assertEqual(self.server.api_requests, [])

    def test_inventory_persists_publisher_sha256_and_exports_no_transfer_urls(self):
        job = self.create(TAG_SOURCE)
        self.assertEqual(job['state'], 'ready')
        rows = self.rows(job)
        self.assertEqual([(row['source_id'], row['path'], row['size'], row['md5'], row['source_sha256'])
                          for row in rows], [('101', 'a.txt', len(PAYLOAD), None, self.expected),
                                             ('102', 'b.bin', len(PAYLOAD), None, self.expected)])
        self.assertTrue(all(row['local_hash'] is None for row in rows))
        plan = self.engine.download_plan(job['id']).to_dict()
        self.assertEqual((plan['provider'], plan['source_kind']), ('github-release', 'folder'))
        self.assertEqual([item['hashes'] for item in plan['items']], [{'sha256': self.expected}] * 2)
        self.assertNotIn('http', str(plan))
        self.assertEqual([path for path, _ in self.server.api_requests], [
            '/repos/owner/repo/releases/tags/v1', '/repos/owner/repo/releases/7/assets?per_page=100&page=1'])
        self.assertEqual(self.server.requests_seen, [])
        self.engine.close()
        self.engine = Engine(self.path, ProviderRegistry(http_client=GitHubFixtureClient(self.server)))
        self.assertEqual([row['source_sha256'] for row in self.rows(job)], [self.expected] * 2)
        self.assertEqual(len(self.server.api_requests), 2)

    def test_selection_downloads_exactly_one_asset_and_labels_publisher_hash(self):
        job = self.create()
        rows = self.rows(job)
        self.engine.set_selection(job['id'], {'selected': False, 'file_ids': [rows[1]['id']]})
        self.engine.action(job['id'], 'start')
        self.engine.start()
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'completed')
        self.assertEqual((Path(job['destination']) / 'a.txt').read_bytes(), PAYLOAD)
        self.assertFalse((Path(job['destination']) / 'b.bin').exists())
        self.assertEqual([(row['state'], row['selected']) for row in self.rows(job)],
                         [('completed', 1), ('pending', 0)])
        complete = self.rows(job)[0]
        self.assertEqual((complete['verification'], complete['local_hash']), ('source-sha256', self.expected))
        self.assertEqual([ident for ident, _ in self.server.requests_seen], ['101'])
        binary = [(path, headers) for path, headers in self.server.api_requests if '/releases/assets/' in path]
        self.assertEqual([path for path, _ in binary], ['/repos/owner/repo/releases/assets/101'])
        self.assertEqual(binary[0][1]['Accept'], 'application/octet-stream')
        self.assertEqual(binary[0][1]['User-Agent'], 'DLA')

    def test_restart_resumes_range_through_asset_redirect_and_hashes_entire_file(self):
        prefix = PAYLOAD[:300000]
        job, item = self.prepare_worker(prefix=prefix)
        before = len(self.server.api_requests)
        self.engine.close()
        self.registry = ProviderRegistry(http_client=GitHubFixtureClient(self.server))
        self.engine = Engine(self.path, self.registry)
        item = self.row(item)
        self.assertEqual(item['source_sha256'], self.expected)
        self.engine.active[item['id']] = dict(job_id=job['id'], bytes=item['bytes'], size=item['size'], speed=0)
        self.engine._worker(self.engine.get(job['id']), item)
        final = self.row(item)
        self.assertEqual((final['state'], final['verification'], final['local_hash']),
                         ('completed', 'source-sha256', self.expected))
        self.assertEqual((Path(job['destination']) / final['path']).read_bytes(), PAYLOAD)
        self.assertEqual(len(self.server.api_requests), before + 1)
        api_headers = self.server.api_requests[-1][1]
        transfer_headers = self.server.requests_seen[-1][1]
        for headers in (api_headers, transfer_headers):
            self.assertEqual(headers['Range'], 'bytes=300000-')
            self.assertEqual(headers['If-Range'], '"v1"')
        self.assertEqual(self.engine.network[job['id']], len(PAYLOAD) - len(prefix))

    def test_wrong_publisher_digest_never_publishes_even_same_size_asset(self):
        self.server.assets[0]['digest'] = 'sha256:' + '0' * 64
        job, item = self.prepare_worker(attempts=6)
        self.engine._worker(job, item)
        final = self.row(item)
        self.assertEqual((final['state'], final['bytes'], final['etag']), ('failed', 0, None))
        self.assertIn('SHA-256', final['error'])
        self.assertFalse((Path(job['destination']) / final['path']).exists())
        self.assertEqual((Path(job['destination']) / f'.gdd-{item["id"]}.part').stat().st_size, 0)
        self.assertEqual([ident for ident, _ in self.server.requests_seen], ['101'])

    def test_same_etag_changed_source_cannot_publish_mixed_resumed_asset(self):
        replacement = b'Z' * len(PAYLOAD)
        self.server.assets[0]['digest'] = 'sha256:' + hashlib.sha256(replacement).hexdigest()
        self.server.payloads['101'] = replacement
        job, item = self.prepare_worker(prefix=PAYLOAD[:300000], attempts=6)
        self.engine._worker(job, item)
        self.assertEqual(self.server.requests_seen[-1][1]['Range'], 'bytes=300000-')
        self.assertEqual(self.row(item)['state'], 'failed')
        self.assertFalse((Path(job['destination']) / item['path']).exists())

    def test_metadata_quota_survives_restart_is_shared_between_repos_and_spares_http(self):
        self.server.github_status = 429
        self.server.github_retry_after = '7200'
        requested_at = time.time()
        job = self.engine.create(SOURCE, str(self.base))
        wait_for(lambda: self.engine._provider_wait_until(job) > requested_at)
        wait_for(lambda: job['id'] not in self.engine.indexing)
        deadline = self.engine._provider_wait_until(job)
        self.assertGreaterEqual(deadline, requested_at + 7200)
        self.assertEqual(self.engine.jobs()[0]['index_state'], 'waiting')
        second = self.engine.create('https://github.com/other/project/releases/tag/v1', str(self.base))
        self.assertEqual(self.engine._provider_wait_until(second), deadline)
        self.assertEqual(len(self.server.api_requests), 1)
        direct = self.create(self.server.origin + '/file?id=direct')
        self.assertEqual(self.engine._provider_wait_until(direct), 0)
        self.assertEqual(self.engine._provider_wait_until(), 0)
        self.engine.close()
        self.registry = ProviderRegistry(http_client=GitHubFixtureClient(self.server))
        self.engine = Engine(self.path, self.registry)
        self.assertEqual(self.engine._provider_wait_until(job), deadline)
        self.engine.action(direct['id'], 'start')
        self.engine.start()
        wait_for(lambda: self.engine.get(direct['id'])['state'] == 'completed')
        self.assertEqual([ident for ident, _ in self.server.requests_seen], ['direct'])
        self.assertEqual(len(self.server.api_requests), 1)
        self.assertFalse(self.engine.get(job['id'])['index_complete'])
        self.server.github_status = 200
        self.pacing_clock_offset += 7201
        key = self.engine._provider_key(job)
        self.engine.db.execute('UPDATE recovery SET value=0 WHERE key=?', (key,))
        self.engine.wake.set()
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'ready'
                 and self.engine.get(second['id'])['state'] == 'ready')
        self.assertEqual([ident for ident, _ in self.server.requests_seen], ['direct'])

    def test_binary_quota_is_durable_and_does_not_fetch_release_metadata_again(self):
        job, item = self.prepare_worker()
        self.server.github_binary_status['101'] = 403
        self.server.github_retry_after = '7200'
        started = time.time()
        self.engine._worker(job, item)
        self.assertEqual(self.row(item)['state'], 'pending')
        deadline = self.engine._provider_wait_until(job)
        self.assertGreaterEqual(deadline, started + 7200)
        self.assertEqual(len(self.server.api_requests), 3)
        self.assertEqual(self.server.api_requests[-1][0], '/repos/owner/repo/releases/assets/101')
        self.assertEqual(self.server.requests_seen, [])
        self.engine.close()
        self.engine = Engine(self.path, ProviderRegistry(http_client=GitHubFixtureClient(self.server)))
        self.assertEqual(self.engine._provider_wait_until(job), deadline)
        self.assertEqual(len(self.server.api_requests), 3)


if __name__ == '__main__':
    unittest.main()
