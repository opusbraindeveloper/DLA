"""Public probe evidence must not leak raw provider details."""
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import Mock

spec = importlib.util.spec_from_file_location('resume_fixture', Path(__file__).resolve().parents[1] / 'packaging/native-linux/resume_fixture.py')
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


class ResumeFixtureDiagnosticsTests(unittest.TestCase):
    def failure(self, **fields):
        engine = Mock()
        engine.jobs.return_value = [dict(id='owned', error='private-url-secret', source='private-url-secret', **fields)]
        engine.get.return_value = {'state': 'indexing'}
        engine._provider_wait_until.return_value = 1234.5
        return fixture.FixtureUnavailable(engine, {'id': 'owned'})

    def test_known_persisted_code_without_raw_details(self):
        failure = self.failure(index_error_code='provider_github_http_deferred')
        self.assertEqual(failure.fixture_state['diagnostic_codes'], {'index_error_code': 'provider_github_http_deferred'})
        self.assertEqual(failure.fixture_state['provider_retry_at'], 1234.5)
        self.assertNotIn('private-url-secret', json.dumps(failure.fixture_state) + str(failure))

    def test_legacy_or_unknown_metadata_is_not_inferred(self):
        for fields in ({}, {'error_code': 'private-url-secret'}, {'index_error_code': ['unexpected']}):
            with self.subTest(fields=fields):
                self.assertEqual(self.failure(**fields).fixture_state['diagnostic_codes'], {})


class AccessibleRecordTests(unittest.TestCase):
    def test_unnamed_paragraph_text_is_captured_with_a_bound(self):
        spec = importlib.util.spec_from_file_location('rendered_ui', Path(__file__).resolve().parents[1] / 'packaging/native-linux/rendered_ui.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        obj = Mock()
        obj.get_name.return_value = ''
        obj.get_role_name.return_value = 'paragraph'
        obj.get_interfaces.return_value = ['Accessible', 'Text']
        text = obj.get_text_iface.return_value
        api = Mock()
        api.get_character_count.return_value = 9000
        api.get_text.return_value = 'GitHub Releases'
        self.assertEqual(module.accessible_record(obj, api), {'name': '', 'role': 'paragraph', 'text': 'GitHub Releases'})
        api.get_text.assert_called_once_with(text, 0, 4096)
        obj.get_interfaces.return_value = ['Accessible']
        api.get_text.reset_mock()
        self.assertEqual(module.accessible_record(obj, api), {'name': '', 'role': 'paragraph'})
        api.get_text.assert_not_called()
