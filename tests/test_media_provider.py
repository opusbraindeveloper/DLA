"""Real safe-writer transfers; extraction is substituted with owned references."""
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from drive_downloader.engine import Engine
from drive_downloader.errors import AppError
from drive_downloader.http_transport import PinnedHTTPClient
from drive_downloader.media_catalog import MediaItem, MediaSelection
from drive_downloader.media_discovery import MediaDiscoveryError
from drive_downloader.media_provider import DirectMediaProvider
from drive_downloader.media_reference import DirectMediaReference
from drive_downloader.media_service import MediaBackend
from drive_downloader.provider import ProviderTemporaryError
from drive_downloader.providers import ProviderRegistry
from tests.test_engine import TransferServer, PAYLOAD, wait_for


def open_engine(database, provider):
    return Engine(database, ProviderRegistry(http_client=provider.client),
                  media_backend=provider.backend)


class MediaProviderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.server = TransferServer()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.catalog = MediaItem.from_extractor(dict(extractor_key='Generic', id='clip', title='Clip', formats=[
            dict(format_id='mux', ext='mp4', protocol='https', vcodec='avc1', acodec='aac')]))
        self.selection = MediaSelection('Generic', 'clip', 'combined', ('mux',))
        pinned = PinnedHTTPClient(allow_private=True, allowed_ports=(self.server.server_port,))
        # Owned fixture maps the validated default-port reference to its local
        # ephemeral listener. Production clients never perform this rewrite.
        class FixtureClient:
            def open(inner, url, headers=None):
                self.assertTrue(url.startswith('http://127.0.0.1/file?'))
                return pinned.open(url.replace('127.0.0.1/', f'127.0.0.1:{self.server.server_port}/'), headers=headers)
        self.provider = DirectMediaProvider('https://page.example/clip?PRIVATE_PAGE', self.catalog,
            self.selection, MediaBackend(Path('/trusted/backend.whl')), FixtureClient())
        self.resolve = patch('drive_downloader.media_provider.resolve_direct', side_effect=self.reference).start()
        self.addCleanup(patch.stopall)
        self.engine = open_engine(self.base/'tasks.db', self.provider)

    def reference(self, *args, **kwargs):
        return DirectMediaReference(self.catalog, self.selection,
                                    f'http://127.0.0.1/file?id=rotated-{self.resolve.call_count}&token=PRIVATE_TEMP')

    def tearDown(self):
        self.engine.close()
        self.server.shutdown(); self.server.server_close(); self.thread.join(3)
        self.temp.cleanup()

    def create(self):
        draft = self.engine.media_drafts.create(self.provider.page, self.catalog)
        draft = self.engine.media_drafts.select(draft['id'], self.selection, expected_revision=1)
        return self.engine.activate_media(draft['id'], draft['revision'], str(self.base))

    def run_job(self, job):
        self.engine.start(); self.engine.action(job['id'], 'start')
        wait_for(lambda: self.engine.get(job['id'])['state'] in ('completed', 'failed'))
        return self.engine.get(job['id'])

    def test_extractor_temporary_http_preserves_wait_but_refusal_stays_terminal(self):
        from drive_downloader.media_discovery import MediaDiscoveryHTTPError
        for status in (429,500,502,503,504):
            self.resolve.side_effect=MediaDiscoveryHTTPError(status,120)
            with self.assertRaises(ProviderTemporaryError) as caught:
                self.provider.open_file(self.provider.identity)
            self.assertEqual(caught.exception.retry_after,120)
        for status in (403,410):
            self.resolve.side_effect=MediaDiscoveryHTTPError(status,120)
            with self.assertRaises(AppError):self.provider.open_file(self.provider.identity)
        self.assertFalse(self.server.requests_seen)

    def test_transfer_uses_shared_writer_without_persisting_private_material(self):
        job = self.create()
        self.assertEqual(self.resolve.call_count, 0)
        self.assertEqual(self.run_job(job)['state'], 'completed')
        self.assertEqual((Path(job['destination'])/'Clip.mp4').read_bytes(), PAYLOAD)
        self.assertEqual(self.resolve.call_count, 1)
        exported = json.dumps(self.engine.download_plan(job['id']).to_dict())
        with self.engine.db.mutex:
            database = '\n'.join(self.engine.db.conn.iterdump())
        self.assertNotIn('PRIVATE_PAGE', exported)
        for secret in ('PRIVATE_TEMP', '127.0.0.1', 'rotated-1'):
            self.assertNotIn(secret, exported)
            self.assertNotIn(secret, database)

    def test_reopen_resolves_new_url_and_resumes_verified_prefix(self):
        job = self.create()
        row = self.engine.db.rows('SELECT * FROM files')[0]
        prefix = PAYLOAD[:4096]
        (Path(job['destination'])/('.gdd-' + str(row['id']) + '.part')).write_bytes(prefix)
        self.engine.db.execute('UPDATE files SET bytes=?,prefix_hash=?,etag=? WHERE id=?',
            (len(prefix), hashlib.sha256(prefix).hexdigest(), '"v1"', row['id']))
        self.provider.open_file(self.provider.identity).close()
        self.engine.close()
        self.engine = open_engine(self.base/'tasks.db', self.provider)
        self.assertEqual(self.run_job(job)['state'], 'completed')
        self.assertEqual((Path(job['destination'])/'Clip.mp4').read_bytes(), PAYLOAD)
        ident, headers = self.server.requests_seen[-1]
        self.assertEqual(ident, 'rotated-2')
        self.assertEqual(headers['Range'], 'bytes=4096-')
        self.assertEqual(headers['If-Range'], '"v1"')

    def test_changed_selection_fails_without_binary_request(self):
        job = self.create()
        self.resolve.side_effect = MediaDiscoveryError('media_selection_format_unavailable')
        self.assertEqual(self.run_job(job)['state'], 'failed')
        self.assertFalse(self.server.requests_seen)
        self.assertFalse((Path(job['destination'])/'Clip.mp4').exists())

    def test_timeout_is_retryable_and_unknown_errors_are_sanitized(self):
        self.resolve.side_effect = MediaDiscoveryError('media_worker_timeout')
        with self.assertRaises(ProviderTemporaryError):
            self.provider.open_file(self.provider.identity)
        self.resolve.side_effect = MediaDiscoveryError('PRIVATE_TOKEN')
        with self.assertRaises(AppError) as caught:
            self.provider.open_file(self.provider.identity)
        self.assertNotIn('PRIVATE_TOKEN', str(caught.exception))

    def test_wrong_reference_never_starts_extraction(self):
        for ident, key in [('wrong', None), (self.provider.identity, 'key')]:
            with self.assertRaises(AppError):
                self.provider.open_file(ident, key)
        self.assertEqual(self.resolve.call_count, 0)

    def test_html_response_is_not_published_as_media(self):
        job = self.create()
        self.server.modes['rotated-1'] = 'html'
        self.assertEqual(self.run_job(job)['state'], 'failed')
        self.assertFalse((Path(job['destination'])/'Clip.mp4').exists())
