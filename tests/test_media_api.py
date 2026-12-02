import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from drive_downloader.engine import Engine
from drive_downloader.media_catalog import MediaFormat, MediaItem
from drive_downloader.media_service import MediaBackend
from drive_downloader.server import LocalServer


class MediaAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.engine = Engine(self.root / 'tasks.db', media_backend=MediaBackend(Path('/trusted/backend.whl')))
        self.server = LocalServer(0, self.engine, 'fixture-token', self.root)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.item = MediaItem('Generic', 'clip', 'Clip', (MediaFormat('0', 'mp4', 'https'),))
        self.backend = patch('drive_downloader.media_service.discover', return_value=self.item)
        self.discover = self.backend.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        self.engine.close()
        self.backend.stop()
        self.temp.cleanup()

    def request(self, path, body=None, *, token=True, origin=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        headers = {'Host': self.server.expected_host}
        if token:
            headers['X-App-Token'] = 'fixture-token'
        if origin is not None:
            headers['Origin'] = origin
        if body is not None:
            headers['Content-Type'] = 'application/json'
        connection.request('POST' if body is not None else 'GET', path,
                           None if body is None else json.dumps(body), headers)
        response = connection.getresponse()
        result = response.status, json.loads(response.read())
        connection.close()
        return result

    def test_preview_select_refresh_and_remove_over_authenticated_http(self):
        status, caps = self.request('/api/media/capabilities')
        self.assertEqual(status, 200)
        self.assertTrue(caps['discovery'])
        self.assertTrue(caps['transfers'])
        status, draft = self.request('/api/media/preview', {'source': 'https://example.org/page?PRIVATE_SOURCE'})
        self.assertEqual(status, 200)
        self.assertNotIn('PRIVATE_SOURCE', json.dumps(draft))
        base = '/api/media/drafts/' + draft['id']
        self.assertEqual(self.request(base), (200, draft))
        self.assertEqual(len(self.request('/api/media/drafts')[1]), 1)
        selection = {'schema_version': 1, 'extractor': 'Generic', 'media_id': 'clip', 'mode': 'original', 'format_ids': ['0']}
        status, selected = self.request(base + '/selection', {'expected_revision': 1, 'selection': selection})
        self.assertEqual(status, 200)
        self.assertEqual(selected['status'], 'selected')
        status, refreshed = self.request(base + '/refresh', {'expected_revision': 2})
        self.assertEqual((status, refreshed['revision']), (200, 3))
        self.assertEqual(self.request(base + '/delete', {'expected_revision': 3}), (200, {'removed': True}))
        self.assertEqual(self.engine.jobs(), [])

    def test_activation_requires_auth_exact_payload_and_saved_revision(self):
        _, draft = self.request('/api/media/preview', {'source': 'https://example.org/page'})
        base = '/api/media/drafts/' + draft['id']
        selection = {'schema_version': 1, 'extractor': 'Generic', 'media_id': 'clip', 'mode': 'original', 'format_ids': ['0']}
        self.request(base + '/selection', {'expected_revision': 1, 'selection': selection})
        payload = {'expected_revision': 2, 'destination': str(self.root)}
        self.assertEqual(self.request(base + '/activate', payload, token=False)[0], 401)
        self.assertEqual(self.request(base + '/activate', payload, origin='https://evil.example')[0], 403)
        self.assertEqual(self.request(base + '/activate', dict(payload, source='https://evil.example'))[0], 400)
        self.assertEqual(self.request(base + '/activate', dict(payload, expected_revision=1))[0], 400)
        self.assertEqual(self.engine.jobs(), [])
        status, job = self.request(base + '/activate', payload)
        self.assertEqual((status, job['state']), (200, 'ready'))
        self.assertEqual(self.request(base + '/activate', payload)[1]['id'], job['id'])
        self.assertEqual(len(self.engine.jobs()), 1)

    def test_guards_reject_unauthenticated_and_cross_origin_before_backend(self):
        paths = [('/api/media/capabilities', None), ('/api/media/drafts', None),
                 ('/api/media/preview', {'source': 'https://example.org/'}), ('/api/media/cancel', {})]
        for path, body in paths:
            with self.subTest(path=path):
                self.assertEqual(self.request(path, body, token=False)[0], 401)
                self.assertEqual(self.request(path, body, origin='https://external.example')[0], 403)
        self.discover.assert_not_called()

    def test_api_cannot_override_backend_or_inject_catalog(self):
        for extra in ({'backend_wheel': '/tmp/evil.whl'}, {'interpreter': '/tmp/evil'}, {'catalog': self.item.to_dict()}):
            status, error = self.request('/api/media/preview', dict(source='https://example.org/', **extra))
            self.assertEqual(status, 400)
            self.assertEqual(error['error_code'], 'media_invalid')
            self.assertEqual(set(error['error_translations']), {'es', 'en'})
        self.discover.assert_not_called()

    def test_stale_refresh_and_unknown_actions_do_not_launch_discovery(self):
        draft = self.engine.media_drafts.create('https://example.org/', self.item)
        base = '/api/media/drafts/' + draft['id']
        status, error = self.request(base + '/refresh', {'expected_revision': 9})
        self.assertEqual((status, error['error_code']), (400, 'media_conflict'))
        self.assertEqual(self.request(base + '/launch', {'expected_revision': 1})[0], 404)
        self.discover.assert_not_called()

    def test_disabled_backend_keeps_existing_drafts_readable(self):
        self.engine.media.backend = None
        self.assertFalse(self.request('/api/media/capabilities')[1]['discovery'])
        status, error = self.request('/api/media/preview', {'source': 'https://example.org/'})
        self.assertEqual((status, error['error_code']), (400, 'media_unavailable'))
        self.assertEqual(self.request('/api/media/drafts'), (200, []))
        self.discover.assert_not_called()

    def test_cancel_http_interrupts_pending_preview_without_persisting_it(self):
        entered = threading.Event()
        completed = []
        def discovery(*args, **kwargs):
            entered.set()
            event = kwargs['cancel_event']
            for _ in range(100):
                if event.is_set():
                    return self.item
                threading.Event().wait(.02)
            raise AssertionError('Cancellation was not delivered')
        self.discover.side_effect = discovery
        thread = threading.Thread(target=lambda: completed.append(self.request('/api/media/preview', {'source': 'https://example.org/'})))
        thread.start()
        self.assertTrue(entered.wait(2))
        try:
            self.assertTrue(self.request('/api/media/capabilities')[1]['busy'])
            self.assertEqual(self.request('/api/media/cancel', {}), (200, {'cancellation_requested': True}))
        finally:
            self.engine.media.cancel()
            thread.join(4)
        self.assertFalse(thread.is_alive())
        self.assertEqual(completed[0][0], 400)
        self.assertEqual(completed[0][1]['error_code'], 'media_cancelled')
        self.assertEqual(self.engine.media.list(), [])
