"""Single public Drive links, using injected responses and isolated local bytes."""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from drive_downloader.engine import Engine
from drive_downloader.provider import Provider, ProviderError, ProviderTemporaryError
from drive_downloader.providers import GoogleFileProvider, ProviderRegistry
from tests.test_engine import PAYLOAD, TransferServer, wait_for
from tests.test_provider import page, provider_with, response


FILE = 'file_1234567890123456789012'
FOLDER = 'folder_12345678901234567890'
SOURCE = f'https://drive.google.com/file/d/{FILE}/view'


class DriveFileTests(unittest.TestCase):
    def registry(self, *responses):
        drive = Mock()
        drive.open_file.side_effect = responses
        return ProviderRegistry(drive=drive), drive

    def test_standard_links_and_resource_keys_have_one_public_identity(self):
        registry, drive = self.registry()
        for suffix in ('view', 'preview', 'edit'):
            source = f'https://drive.google.com/file/d/{FILE}/{suffix}?usp=sharing&resourcekey=0-key'
            provider = registry.select(source)
            self.assertIsInstance(provider, GoogleFileProvider)
            self.assertEqual(provider.parse(source), {'id': FILE, 'resource_key': '0-key',
                                                    'provider': 'google-drive', 'kind': 'file'})
        info = registry.parse(f'https://drive.google.com/uc?export=download&id={FILE}&resourcekey=0-key')
        self.assertEqual((info['id'], info['resource_key'], info['kind']), (FILE, '0-key', 'file'))
        drive.open_file.assert_not_called()

    def test_invalid_or_ambiguous_file_links_are_rejected_without_requests(self):
        registry, drive = self.registry()
        bad = [SOURCE + '?resourcekey=', SOURCE + '?resourcekey=a&resourcekey=b',
               SOURCE + '?resourcekey=a&resourcekey=', SOURCE + '?id=' + FILE,
               SOURCE + '?usp=a&usp=b', SOURCE + '?unknown=value', SOURCE + '?usp=%0a',
               SOURCE + '?resourcekey=%ZZ', SOURCE + '?resourcekey=a/b', SOURCE + '#other',
               SOURCE + '?usp', SOURCE.replace(FILE, 'short'), SOURCE.replace('/view', '/trash'),
               SOURCE.replace('https:', 'http:'), SOURCE.replace('google.com/', 'google.com:8443/'),
               SOURCE.replace('https://', 'https://user@'),
               f'https://drive.google.com/uc?export=download&id={FILE}&id={FILE}',
               f'https://drive.google.com/uc?export=&id={FILE}',
               f'https://drive.google.com/uc?export=view&id={FILE}',
               f'https://drive.google.com/uc?export=download&id={FILE}&confirm=t',
               'https://drive.google.com/uc?export=download']
        for source in bad:
            with self.subTest(source=source), self.assertRaises(ProviderError):
                registry.select(source)
        drive.open_file.assert_not_called()

    def test_native_documents_remain_explicitly_unsupported(self):
        registry, drive = self.registry()
        for kind in ('document', 'spreadsheets', 'presentation', 'forms', 'drawings'):
            with self.subTest(kind=kind), self.assertRaisesRegex(ProviderError, 'nativos.*no son compatibles'):
                registry.select(f'https://docs.google.com/{kind}/d/{FILE}/edit')
        drive.open_file.assert_not_called()

    def test_existing_folder_provider_and_parser_are_preserved(self):
        drive = Provider()
        registry = ProviderRegistry(drive=drive)
        for source in (FOLDER, f'https://drive.google.com/drive/folders/{FOLDER}?resourcekey=folder-key',
                       f'https://drive.google.com/open?id={FOLDER}'):
            self.assertIs(registry.select(source), drive)
            self.assertEqual(registry.parse(source), drive.parse(source))
        with self.assertRaises(ProviderError):
            Provider.parse(SOURCE)  # The legacy folder-only API stays folder-only.

    def test_discovery_uses_headers_closes_without_buffering_and_hides_key(self):
        binary = response(headers={'Content-Type': 'application/octet-stream', 'Content-Length': '0',
                                   'Content-Disposition': 'attachment; filename="fallback.exr"; '
                                                          "filename*=UTF-8''caf%C3%A9.exr"})
        registry, drive = self.registry(binary)
        provider = registry.select(SOURCE + '?resourcekey=secret-key')
        plan = provider.discover()
        self.assertEqual((plan.provider, plan.source_id, plan.source_kind), ('google-drive', FILE, 'file'))
        self.assertEqual((plan.items[0].display_name, plan.items[0].relative_path, plan.items[0].size),
                         ('café.exr', 'café.exr', 0))
        self.assertEqual(plan.items[0].transfer_reference['resource_key'], 'secret-key')
        self.assertNotIn('secret-key', str(plan.to_dict()))
        self.assertNotIn('secret-key', repr(plan))
        drive.open_file.assert_called_once_with(FILE, 'secret-key', headers={'Accept-Encoding': 'identity'})
        binary.iter_content.assert_not_called()
        binary.close.assert_called_once()

    def test_names_are_safe_and_missing_metadata_has_honest_fallback(self):
        for disposition, expected in [
            ('attachment; filename="../../frame.exr"', '_.._frame.exr'),
            ('attachment; filename="..\\\\..\\\\frame.exr"', '_.._frame.exr'),
            ("attachment; filename*=UTF-8''..%2F..%2Fframe.exr", '_.._frame.exr'),
            ('attachment; filename=""', f'Drive-{FILE}.bin'),
            ('attachment; filename="a"; filename="b"', f'Drive-{FILE}.bin'),
            ('', f'Drive-{FILE}.bin'),
            ('x' * 8193, f'Drive-{FILE}.bin'),
        ]:
            binary = response(headers={'Content-Type': 'application/octet-stream',
                                       'Content-Disposition': disposition})
            registry, _ = self.registry(binary)
            with self.subTest(disposition=disposition[:100]):
                item = registry.select(SOURCE).discover().items[0]
                self.assertEqual(item.relative_path, expected)
                self.assertNotIn('/', item.relative_path)
                self.assertNotIn('\\', item.relative_path)
                self.assertIsNone(item.size)
                binary.iter_content.assert_not_called()

    def test_legacy_inventory_and_transfer_delegate_bound_reference(self):
        binary = response(headers={'Content-Disposition': 'attachment; filename="frame.exr"',
                                   'Content-Length': '123'})
        transfer = response(headers={'Content-Type': 'application/octet-stream'})
        registry, drive = self.registry(binary, transfer)
        provider = registry.select(SOURCE + '?resourcekey=0-key')
        listing = provider.list_folder(FILE, '0-key')
        self.assertTrue(listing['complete'])
        self.assertEqual(listing['entries'], [{'id': FILE, 'name': 'frame.exr', 'kind': 'file',
                                              'size': 123, 'md5': None, 'resource_key': '0-key'}])
        headers = {'Range': 'bytes=5-', 'If-Range': '"version"'}
        self.assertIs(provider.open_file(FILE, '0-key', headers), transfer)
        drive.open_file.assert_called_with(FILE, '0-key', headers=headers)
        with self.assertRaises(ProviderError):
            provider.open_file(FOLDER, '0-key')
        with self.assertRaises(ProviderError):
            provider.list_folder(FILE, 'wrong-key')

    def test_real_confirmation_and_quota_detection_are_reused(self):
        confirmation = response(page('<form id="download-form" action="/uc">'
                                     '<input type="hidden" name="confirm" value="t"></form>'))
        binary = response(headers={'Content-Type': 'application/octet-stream',
                                   'Content-Disposition': 'attachment; filename="frame.exr"'})
        drive, session = provider_with(confirmation, binary)
        plan = ProviderRegistry(drive=drive).select(SOURCE + '?resourcekey=0-key').discover()
        self.assertEqual(plan.display_name, 'frame.exr')
        self.assertEqual(session.get.call_count, 2)
        self.assertIn('resourcekey=0-key', session.get.call_args.args[0])
        self.assertTrue(session.get.call_args.kwargs['stream'])
        binary.iter_content.assert_not_called()
        binary.close.assert_called_once()
        quota = response(page('Too many users have viewed or downloaded this file recently.',
                              'Google Drive - Quota exceeded'))
        drive, _ = provider_with(quota)
        with self.assertRaises(ProviderTemporaryError):
            ProviderRegistry(drive=drive).select(SOURCE).discover()
        quota.close.assert_called_once()

    def test_temporary_discovery_error_propagates_unchanged(self):
        temporary = ProviderTemporaryError('quota fixture', retry_after=7200)
        registry, _ = self.registry(temporary)
        with self.assertRaises(ProviderTemporaryError) as caught:
            registry.select(SOURCE).list_folder(FILE)
        self.assertIs(caught.exception, temporary)
        throttled = response(status=429, headers={'Retry-After': '86400'})
        registry, _ = self.registry(throttled)
        with self.assertRaises(ProviderTemporaryError) as caught:
            registry.select(SOURCE).discover()
        self.assertEqual(caught.exception.retry_after, 86400)
        throttled.close.assert_called_once()
        throttled.iter_content.assert_not_called()

    def test_metadata_retry_after_date_is_not_shortened(self):
        throttled = response(status=503, headers={'Retry-After': 'Sun, 08 Nov 2026 00:00:00 GMT'})
        registry, _ = self.registry(throttled)
        with patch('drive_downloader.provider.time.time', return_value=1794009600):
            with self.assertRaises(ProviderTemporaryError) as caught:
                registry.select(SOURCE).discover()
        self.assertGreater(caught.exception.retry_after, 3600)
        throttled.close.assert_called_once()

    def test_permanent_metadata_error_omits_resource_url(self):
        denied = response(status=400)
        denied.url = SOURCE + '?resourcekey=secret-key'
        registry, _ = self.registry(denied)
        with self.assertRaises(ProviderError) as caught:
            registry.select(denied.url).discover()
        self.assertIn('HTTP 400', str(caught.exception))
        self.assertNotIn('secret-key', str(caught.exception))
        self.assertNotIn('https://', str(caught.exception))
        denied.close.assert_called_once()

    def test_error_and_unexpected_html_metadata_are_not_inventory(self):
        for binary in (response(status=403), response(headers={'Content-Type': 'text/html'}),
                       response(status=206, headers={'Content-Type': 'application/octet-stream'})):
            registry, _ = self.registry(binary)
            with self.subTest(status=binary.status_code), self.assertRaises((ProviderError, requests.HTTPError)):
                registry.select(SOURCE).discover()
            binary.close.assert_called_once()
            if binary.status_code == 403:
                binary.iter_content.assert_called_once_with(8192)
            else:
                binary.iter_content.assert_not_called()

    def test_discovery_403_quota_reasons_are_temporary_and_preserve_retry_after(self):
        for reason in ('rateLimitExceeded', 'userRateLimitExceeded', 'downloadQuotaExceeded'):
            quota = response(b'{"error":{"errors":[{"reason":"' + reason.encode() + b'"}]}}',
                             status=403, headers={'Content-Type': 'application/json', 'Retry-After': '86400'})
            registry, _ = self.registry(quota)
            with self.subTest(reason=reason), self.assertRaises(ProviderTemporaryError) as caught:
                registry.select(SOURCE + '?resourcekey=secret-key').discover()
            self.assertEqual(caught.exception.retry_after, 86400)
            self.assertTrue(caught.exception.throttled)
            self.assertNotIn('secret-key', str(caught.exception))
            quota.iter_content.assert_called_once_with(8192)
            quota.close.assert_called_once()

    def test_discovery_403_is_bounded_and_unknown_reasons_stay_permanent(self):
        for chunks in (
            [b'{"error":{"reason":"insufficientPermissions"}}'],
            [b'{"reason":"downloadQuotaExceededSuffix"}'],
            [b'"downloadQuotaExceeded"'],
            [b'x' * 65536, b'{"reason":"downloadQuotaExceeded"}'],
            [b'x' * 65536 + b'{"reason":"downloadQuotaExceeded"}'],
        ):
            denied = response(status=403, headers={'Content-Type': 'application/json'})
            denied.iter_content.return_value = iter(chunks)
            registry, _ = self.registry(denied)
            with self.subTest(chunks=len(chunks)), self.assertRaises(ProviderError) as caught:
                registry.select(SOURCE + '?resourcekey=secret-key').discover()
            self.assertNotIsInstance(caught.exception, ProviderTemporaryError)
            self.assertIn('HTTP 403', str(caught.exception))
            self.assertNotIn('secret-key', str(caught.exception))
            denied.close.assert_called_once()

    def test_discovery_403_reason_may_cross_chunk_boundary(self):
        quota = response(status=403, headers={'Content-Type': 'application/json'})
        quota.iter_content.return_value = iter([b'{"reason":"downloadQuota', b'Exceeded"}'])
        registry, _ = self.registry(quota)
        with self.assertRaises(ProviderTemporaryError):
            registry.select(SOURCE).discover()
        quota.close.assert_called_once()


class LocalDrive(Provider):
    """Only tests redirect the injected Drive transport to an isolated server."""
    def __init__(self, server):
        super().__init__()
        self.server = server
        self.calls = []

    def open_file(self, file_id, resource_key=None, headers=None):
        self.calls.append((file_id, resource_key, headers))
        result = requests.get(f'http://127.0.0.1:{self.server.server_port}/file?id={file_id}',
                              headers=headers, stream=True, timeout=(2, 4))
        result.headers['Content-Disposition'] = 'attachment; filename="fixture.exr"'
        return result


class DriveFileTransferTests(unittest.TestCase):
    def test_single_file_engine_persists_plan_and_exact_bytes_with_shared_drive_wait(self):
        server = TransferServer()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            drive = LocalDrive(server)
            engine = Engine(base / 'state.db', ProviderRegistry(drive=drive))
            try:
                job = engine.create(SOURCE + '?resourcekey=0-key', str(base))
                wait_for(lambda: engine.get(job['id'])['state'] in ('ready', 'failed'))
                job = engine.get(job['id'])
                self.assertEqual(job['state'], 'ready', job['error'])
                plan = engine.download_plan(job['id']).to_dict()
                self.assertEqual((plan['provider'], plan['source_kind']), ('google-drive', 'file'))
                self.assertEqual((plan['items'][0]['relative_path'], plan['items'][0]['size']),
                                 ('fixture.exr', len(PAYLOAD)))
                self.assertNotIn('0-key', str(plan))
                engine._defer_provider(time.time() + 3600)
                self.assertGreater(engine._provider_wait_until(job), time.time())
                self.assertEqual(engine._provider_key(job), engine._provider_key())
                engine.db.execute('UPDATE recovery SET value=0')
                engine.start()
                engine.action(job['id'], 'start')
                wait_for(lambda: engine.get(job['id'])['state'] in ('completed', 'failed'))
                self.assertEqual(engine.get(job['id'])['state'], 'completed')
                self.assertEqual((Path(job['destination']) / 'fixture.exr').read_bytes(), PAYLOAD)
                self.assertEqual(len(drive.calls), 2)  # One metadata GET, one streamed transfer.
                self.assertTrue(all(call[:2] == (FILE, '0-key') for call in drive.calls))
            finally:
                engine.close()
                server.shutdown()
                server.server_close()
                thread.join(3)


if __name__ == '__main__':
    unittest.main()
