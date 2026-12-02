import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from drive_downloader.engine import Engine
from drive_downloader.preferences import TRANSFER_LIMITS
from drive_downloader.server import LocalServer


class PreferencesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.engine = Engine(self.base / 'state.db')

    def tearDown(self):
        self.engine.close()
        self.temp.cleanup()

    def test_persistence_partial_update_and_no_transfer_mutations(self):
        self.assertEqual(self.engine.preferences(), dict(default_destination='', default_concurrency=4,
                                                         reduced_motion=False, locale='en', transfer_limits=TRANSFER_LIMITS))
        self.engine.save_preferences(dict(default_destination=str(self.base), default_concurrency=2))
        self.engine.save_preferences(dict(reduced_motion=True))
        self.engine.close()
        self.engine = Engine(self.base / 'state.db')
        self.assertEqual(self.engine.preferences(), dict(default_destination=str(self.base), default_concurrency=2,
                                                         reduced_motion=True, locale='en', transfer_limits=TRANSFER_LIMITS))
        self.assertEqual(self.engine.jobs(), [])
        self.assertEqual(self.engine.save_preferences(dict(default_destination=''))['default_destination'], '')

    def test_validation_is_atomic_and_rejects_symlink_or_missing_destination(self):
        (self.base / 'link').symlink_to(self.base, target_is_directory=True)
        original = self.engine.preferences()
        for invalid in [dict(default_concurrency=x) for x in [True, 0, 9, '4', 1.5]] + [
            dict(reduced_motion='false'), dict(unknown='value'),
            dict(default_destination='relative'), dict(default_destination=str(self.base/'absent')),
            dict(default_destination=str(self.base/'link')), dict(default_destination='\x00'),
            dict(default_concurrency=8, default_destination=str(self.base/'absent'))]:
            with self.subTest(invalid=invalid), self.assertRaises((ValueError, OSError)):
                self.engine.save_preferences(invalid)
            self.assertEqual(self.engine.preferences(), original)
        self.assertFalse((self.base/'absent').exists())

    def test_language_is_explicit_persistent_and_invalid_changes_are_atomic(self):
        self.engine.save_preferences({'locale': 'en'})
        for value in ('fr', 'EN', '', None, True, ['en']):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.engine.save_preferences({'locale': value, 'default_concurrency': 8})
            self.assertEqual(self.engine.preferences()['default_concurrency'], 4)
            self.assertEqual(self.engine.preferences()['locale'], 'en')
        self.engine.close()
        self.engine = Engine(self.base/'state.db')
        self.assertEqual(self.engine.preferences()['locale'], 'en')
        self.assertEqual(self.engine.jobs(), [])

    def test_authenticated_api_and_invalid_save_does_not_reset_preferences(self):
        server = LocalServer(0, self.engine, 'fixture-token')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def request(method, body=None, token=True):
            conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            headers = {'Content-Type': 'application/json'}
            if token:
                headers['X-App-Token'] = 'fixture-token'
            try:
                conn.request(method, '/api/preferences', json.dumps(body) if body is not None else None, headers)
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()
        try:
            self.assertEqual(request('GET', token=False)[0], 401)
            self.assertEqual(request('POST', {'default_concurrency': 8}, token=False)[0], 401)
            self.assertEqual(request('POST', {'default_concurrency': 3})[1]['default_concurrency'], 3)
            self.assertEqual(request('POST', {'default_concurrency': 8, 'reduced_motion': 1})[0], 400)
            status, error = request('POST', {'locale': 'fr'})
            self.assertEqual(status, 400)
            self.assertEqual(error['error_code'], 'locale_invalid')
            self.assertEqual(error['error_translations']['en'], 'Language must be Spanish or English')
            self.assertEqual(request('POST', {'locale': 'en'})[1]['locale'], 'en')
            self.assertEqual(request('GET')[1]['default_concurrency'], 3)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)
