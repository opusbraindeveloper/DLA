"""Provider diagnostics retain transport behavior and legacy Spanish text."""
import unittest
from unittest.mock import Mock

import requests

from drive_downloader.errors import AppError, error_payload
from drive_downloader.provider import Provider, ProviderError, ProviderTemporaryError, PUBLIC_WARNING
from drive_downloader.provider_messages import PROVIDER_MESSAGES
from drive_downloader.providers import DirectHTTPProvider, GoogleFileProvider, ProviderRegistry
from tests.test_provider import FILE, ROOT, page, provider_with, response


class ProviderDiagnosticTests(unittest.TestCase):
    def test_known_parsing_errors_have_explicit_codes(self):
        cases = [
            (None, 'provider_folder_source_required'),
            ('https://evil.test/private?token=secret', 'provider_google_url_forbidden'),
            ('https://docs.google.com/folders/' + ROOT, 'provider_drive_folder_required'),
            ('https://drive.google.com/open', 'provider_folder_id_ambiguous'),
            ('https://drive.google.com/file/d/' + FILE, 'provider_folder_link_unsupported'),
            ('https://drive.google.com/folders/' + ROOT + '?resourcekey=a&resourcekey=b',
             'provider_resource_key_ambiguous'),
        ]
        for source, code in cases:
            with self.subTest(code=code), self.assertRaises(ProviderError) as caught:
                Provider.parse(source)
            diagnostic = caught.exception.diagnostic
            self.assertIsInstance(diagnostic, AppError)
            self.assertEqual(diagnostic.code, code)
            self.assertEqual(str(caught.exception), PROVIDER_MESSAGES[code][0])
            self.assertEqual(error_payload(caught.exception)['error_translations']['en'],
                             PROVIDER_MESSAGES[code][1])
            self.assertNotIn('secret', str(caught.exception))

    def test_unknown_provider_text_is_not_translated_or_guessed(self):
        for text in ['HTTP 503: indexación aplazada.',
                     'https://drive.google.com/private?resourcekey=opaque',
                     'An upstream diagnostic with español and English']:
            error = ProviderError(text)
            self.assertIsNone(error.diagnostic)
            self.assertEqual(str(error), text)
            payload = error_payload(error)
            self.assertEqual(payload['error'], text)
            self.assertNotIn('error_translations', payload)

    def test_temporary_error_retains_retry_and_throttle_attributes(self):
        diagnostic = AppError('provider_index_http_deferred', status=503)
        error = ProviderTemporaryError(diagnostic, retry_after=17.5, throttled=False)
        self.assertIs(error.diagnostic, diagnostic)
        self.assertEqual(str(error), 'HTTP 503: indexación aplazada.')
        self.assertEqual((error.retry_after, error.throttled), (17.5, False))
        legacy = ProviderTemporaryError('upstream', retry_after=7)
        self.assertIsNone(legacy.diagnostic)
        self.assertEqual((str(legacy), legacy.retry_after, legacy.throttled), ('upstream', 7, True))

    def test_listing_http_error_keeps_type_response_and_sanitized_text(self):
        failed = response(status=503)
        provider, _ = provider_with(failed)
        with self.assertRaises(requests.HTTPError) as caught:
            provider.list_folder(ROOT)
        error = caught.exception
        self.assertIs(error.response, failed)
        self.assertEqual(str(error), 'HTTP 503: listado no disponible')
        self.assertEqual(error.diagnostic.code, 'provider_listing_http')
        self.assertEqual(error.diagnostic.params, {'status': 503})
        failed.close.assert_called_once()

    def test_listing_warning_codes_preserve_complete_and_incomplete_strings(self):
        for extra, code in [('', 'provider_public_listing_unverified'),
                            ('<a rel="next" href="?page=2">Next</a>',
                             'provider_public_listing_incomplete')]:
            body = f'<a href="https://drive.google.com/file/d/{FILE}/view">one</a>' + extra
            provider, _ = provider_with(response(page(body)))
            listing = provider.list_folder(ROOT)
            self.assertIsInstance(listing['warning'], str)
            self.assertEqual(listing['warning_diagnostic'].code, code)
            self.assertEqual(listing['warning'], PROVIDER_MESSAGES[code][0])
            self.assertEqual(listing['complete'], not bool(extra))
            self.assertTrue(listing['warning'].endswith(PUBLIC_WARNING))

    def test_metadata_temporary_status_keeps_server_retry_after(self):
        for status, body, code in [(503, b'', 'provider_index_http_deferred'),
                                   (403, b'{"reason":"downloadQuotaExceeded"}',
                                    'provider_index_quota')]:
            failed = response(body, status=status, headers={'Retry-After': '91'})
            drive = Mock()
            drive.open_file.return_value = failed
            provider = GoogleFileProvider('https://drive.google.com/file/d/' + FILE + '/view', drive)
            with self.subTest(status=status), self.assertRaises(ProviderTemporaryError) as caught:
                provider.discover()
            error = caught.exception
            self.assertEqual(error.diagnostic.code, code)
            self.assertEqual((error.retry_after, error.throttled), (91, True))
            failed.close.assert_called_once()

    def test_http_warning_and_validation_remain_compatible(self):
        source = 'https://example.test/file'
        client = Mock()
        client.validate_url.side_effect = lambda value: value
        provider = DirectHTTPProvider(source, client)
        listing = provider.list_folder(provider.identity)
        self.assertEqual(listing['warning_diagnostic'].code, 'provider_http_transfer_warning')
        self.assertEqual(listing['warning'], provider.discover().warnings[0])
        with self.assertRaises(ValueError) as caught:
            provider.list_folder('wrong')
        self.assertIsInstance(caught.exception, AppError)
        self.assertEqual(caught.exception.code, 'provider_http_inventory_invalid')
        with self.assertRaises(AppError) as caught:
            ProviderRegistry(http_client=client).select(None)
        self.assertEqual(caught.exception.code, 'provider_url_required')


if __name__ == '__main__':
    unittest.main()
