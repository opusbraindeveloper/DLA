import json
from string import Formatter
import threading
import unittest

from drive_downloader.batches import Batches
from drive_downloader.errors import AppError, ERROR_MESSAGES, error_payload
from drive_downloader.selection import Selection, _filters, _folder_path


class ErrorTests(unittest.TestCase):
    def test_known_errors_preserve_legacy_message_and_add_translations(self):
        exc = AppError('selection_boolean_required')
        self.assertIsInstance(exc, ValueError)
        self.assertEqual(exc.params, {})
        self.assertEqual(str(exc), 'La selección debe ser un booleano')
        self.assertEqual(error_payload(exc), {
            'error': 'La selección debe ser un booleano',
            'error_code': 'selection_boolean_required',
            'error_translations': {
                'es': 'La selección debe ser un booleano',
                'en': 'Selection must be a boolean',
            },
        })

    def test_dynamic_parameters_are_preserved_without_html_generation(self):
        positions = '2, 4 <b>" & {literal}'
        exc = AppError('batch_links_invalid', positions=positions)
        self.assertEqual(exc.params, {'positions': positions})
        payload = error_payload(exc)
        self.assertEqual(payload['error_code'], 'batch_links_invalid')
        self.assertEqual(payload['error_translations']['en'], 'Correct the batch links: ' + positions)
        self.assertEqual(payload['error'], 'Corrige los enlaces del lote: ' + positions)
        self.assertEqual(json.loads(json.dumps(payload)), payload)
        payload['error_translations']['en'] = 'changed'
        self.assertEqual(exc.translations['en'], 'Correct the batch links: ' + positions)

    def test_unknown_diagnostics_are_not_guessed_or_translated(self):
        diagnostic = 'HTTP 503: upstream XYZ <raw> {retry} — denied'
        exc = RuntimeError(diagnostic)
        self.assertEqual(error_payload(exc), {
            'error': diagnostic, 'error_code': 'operation_failed',
        })
        self.assertEqual(error_payload(exc, fallback_code='invalid_body'), {
            'error': diagnostic, 'error_code': 'invalid_body',
        })

    def test_every_catalog_entry_has_both_explicit_translations(self):
        for code, messages in ERROR_MESSAGES.items():
            with self.subTest(code=code):
                self.assertRegex(code, r'^[a-z][a-z0-9_]*$')
                self.assertEqual(len(messages), 2)
                self.assertTrue(all(isinstance(value, str) and value for value in messages))
                self.assertTrue(all('http://' not in value and 'https://' not in value for value in messages))
                fields = {field for _, field, _, _ in Formatter().parse(messages[0]) if field}
                self.assertEqual(fields, {field for _, field, _, _ in Formatter().parse(messages[1]) if field})
                params = {field: 'sample' for field in fields}
                payload = error_payload(AppError(code, **params))
                self.assertEqual(set(payload['error_translations']), {'es', 'en'})
                self.assertEqual(payload['error_code'], code)

    def test_selection_validations_use_stable_codes(self):
        cases = [
            (lambda: _folder_path('../bad'), 'folder_invalid'),
            (lambda: _filters('x' * 201, ''), 'search_invalid'),
            (lambda: _filters('', '/bad'), 'extension_invalid'),
            (lambda: Selection().set_selection('missing', {'selected': 1}), 'selection_boolean_required'),
            (lambda: Selection().set_selection('missing', {'selected': True}), 'selection_invalid'),
            (lambda: Selection().set_selection('missing', {'selected': True, 'file_ids': []}), 'selection_file_ids_invalid'),
            (lambda: Selection().browse_tree('missing', offset=-1), 'invalid_pagination'),
            (lambda: Selection().browse_tree('missing', sort='bad'), 'sort_invalid'),
        ]
        for call, code in cases:
            with self.subTest(code=code), self.assertRaises(AppError) as raised:
                call()
            self.assertEqual(raised.exception.code, code)

    def test_batch_validation_uses_positions_without_exposing_sources(self):
        class InvalidProvider:
            def parse(self, source):
                raise ValueError('Provider diagnostic: ' + source)

        batches = Batches()
        batches.guard = threading.RLock()
        batches.provider = InvalidProvider()
        with self.assertRaises(AppError) as raised:
            batches.create_batch(['private-one', 'private-two'], '/absolute')
        exc = raised.exception
        self.assertEqual(exc.code, 'batch_links_invalid')
        self.assertEqual(exc.params, {'positions': '1, 2'})
        payload = error_payload(exc)
        self.assertEqual(payload['error_translations']['en'], 'Correct the batch links: 1, 2')
        self.assertNotIn('private', json.dumps(payload))

    def test_batch_static_validations_have_codes(self):
        batches = Batches()
        cases = [
            (lambda: batches.preview_batch([]), 'batch_sources_invalid'),
            (lambda: batches.preview_batch(['']), 'batch_source_invalid'),
            (lambda: batches.create_batch(['source'], '/path', concurrency=True), 'concurrency_invalid'),
            (lambda: batches.create_batch(['source'], ''), 'destination_required'),
            (lambda: batches.create_batch(['source'], 'relative'), 'destination_absolute'),
            (lambda: batches.create_batch(['source'], '/path', name=1), 'batch_name_invalid'),
            (lambda: batches.group_action('missing', 'invalid'), 'batch_action_invalid'),
        ]
        for call, code in cases:
            with self.subTest(code=code), self.assertRaises(AppError) as raised:
                call()
            self.assertEqual(raised.exception.code, code)


if __name__ == '__main__':
    unittest.main()
