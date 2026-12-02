import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from drive_downloader.media_catalog import MediaFormat, MediaItem
from drive_downloader.media_discovery import discover, MediaDiscoveryError
from drive_downloader.media_process import WorkerError


class MediaDiscoveryTests(unittest.TestCase):
    def test_exact_catalog_and_url_only_in_stdin_not_argv(self):
        catalog = MediaItem('Generic', 'clip', 'Clip', (MediaFormat('0', 'mp4', 'https'),))
        with patch('drive_downloader.media_discovery.run_worker', return_value=json.dumps({'ok': True, 'catalog': catalog.to_dict()}).encode()) as run:
            item = discover('https://example.org/page?token=SECRET', backend_wheel='/private/backend.whl')
        self.assertEqual(item, catalog)
        args, payload = run.call_args.args
        self.assertNotIn('SECRET', repr(args))
        self.assertEqual(json.loads(payload)['url'], 'https://example.org/page?token=SECRET')
        self.assertIn('-I', args)

    def test_invalid_source_does_not_spawn(self):
        with patch('drive_downloader.media_discovery.run_worker') as run:
            with self.assertRaises(MediaDiscoveryError) as caught:
                discover('https://user:SECRET@example.org/', backend_wheel='/unused')
        self.assertEqual(str(caught.exception), 'media_network_policy_rejected')
        run.assert_not_called()

    def test_untrusted_worker_output_is_not_exposed(self):
        payloads = [b'SECRET', b'[]', b'{"ok":true,"catalog":{"SECRET":true}}',
                    b'{"ok":false,"code":"SECRET"}', b'{"ok":false,"code":["SECRET"]}',
                    b'{"ok":true,"catalog":{},"url":"SECRET"}']
        for payload in payloads:
            with self.subTest(payload=payload), patch('drive_downloader.media_discovery.run_worker', return_value=payload):
                with self.assertRaises(MediaDiscoveryError) as caught:
                    discover('https://example.org/', backend_wheel='/unused')
                self.assertEqual(str(caught.exception), 'media_worker_response_invalid')

    def test_known_worker_codes_and_supervisor_timeout(self):
        with patch('drive_downloader.media_discovery.run_worker', return_value=b'{"ok":false,"code":"media_backend_integrity_failed"}'):
            with self.assertRaises(MediaDiscoveryError) as caught:
                discover('https://example.org/', backend_wheel='/unused')
        self.assertEqual(str(caught.exception), 'media_backend_integrity_failed')
        with patch('drive_downloader.media_discovery.run_worker', side_effect=WorkerError('timeout')):
            with self.assertRaises(MediaDiscoveryError) as caught:
                discover('https://example.org/', backend_wheel='/unused')
        self.assertEqual(str(caught.exception), 'media_worker_timeout')

    def test_actual_worker_rejects_modified_wheel_before_backend_import_or_network(self):
        with tempfile.TemporaryDirectory() as root:
            wheel = Path(root) / 'backend.whl'
            wheel.write_bytes(b'not the pinned backend SECRET')
            with self.assertRaises(MediaDiscoveryError) as caught:
                discover('https://example.org/', backend_wheel=wheel, timeout=10)
            self.assertEqual(str(caught.exception), 'media_backend_integrity_failed')

    def test_frozen_route_refuses_an_external_interpreter(self):
        with patch.object(sys, 'frozen', True, create=True), patch('drive_downloader.media_discovery.run_worker') as run:
            with self.assertRaises(MediaDiscoveryError) as caught:
                discover('https://example.org/', backend_wheel='/unused', interpreter='/external/python')
        self.assertEqual(str(caught.exception), 'media_frozen_worker_unavailable')
        run.assert_not_called()

    def test_frozen_route_uses_same_executable_without_python_flags_or_source_path(self):
        item = MediaItem('Generic', 'clip', 'Clip', (MediaFormat('0', 'mp4', 'https'),))
        response = json.dumps({'ok': True, 'catalog': item.to_dict()}).encode()
        with patch.object(sys, 'frozen', True, create=True), patch.object(sys, 'executable', '/trusted/dla'), patch('drive_downloader.media_discovery.run_worker', return_value=response) as run:
            self.assertEqual(discover('https://example.org/?SECRET', backend_wheel='/trusted/backend.whl'), item)
        self.assertEqual(run.call_args.args[0], ['/trusted/dla', '--media-worker', '--backend-wheel', '/trusted/backend.whl'])
        self.assertNotIn('SECRET', repr(run.call_args.args[0]))
