import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from drive_downloader.desktop import (
    NativeWindow, is_report_attachment_response, is_report_blob, is_root_uri, report_mime_allowed, safe_report_name,
    validate_origin,
)
from drive_downloader.report_download import (ATTACHMENT, CONTENT_TYPE, SUPPORT_ATTACHMENT,
                                              SUPPORT_CONTENT_TYPE, is_report_download)


class DesktopPolicyTests(unittest.TestCase):
    origin = "http://127.0.0.1:45123"

    def test_origin_requires_exact_canonical_loopback_and_explicit_port(self):
        self.assertEqual(validate_origin(self.origin), self.origin)
        for value in ("http://localhost:45123", "https://127.0.0.1:45123",
                      "http://127.0.0.2:45123", "http://127.0.0.1",
                      "http://127.0.0.1:0", "http://127.0.0.1:65536",
                      "http://127.0.0.1:045123", "http://user@127.0.0.1:45123",
                      self.origin + "/", self.origin + "?x", self.origin + "#x",
                      "\n" + self.origin, self.origin + "\n"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_origin(value)

    def test_navigation_allows_only_own_root_with_optional_fragment(self):
        for suffix in ("/", "/#token=fixture", "/#tab"):
            self.assertTrue(is_root_uri(self.origin + suffix, self.origin))
        for uri in (None, "file:///tmp/report", "data:text/html,fixture",
                    self.origin + "/index.html", self.origin + "/?next=x",
                    self.origin + "/api/jobs", "http://127.0.0.1:45124/",
                    "http://127.0.0.1:45123@outside.test/",
                    "blob:" + self.origin + "/fixture"):
            self.assertFalse(is_root_uri(uri, self.origin))

    def test_blob_downloads_require_exact_inner_origin(self):
        self.assertTrue(is_report_blob("blob:" + self.origin + "/fixture", self.origin))
        for uri in (None, self.origin + "/fixture", "blob:null/fixture",
                    "blob:http://127.0.0.1:45124/fixture", "blob:file:///fixture",
                    "blob:" + self.origin + "/", "blob:" + self.origin + "/fixture?x",
                    "blob:" + self.origin + "/fixture#x",
                    "blob:http://127.0.0.1:45123@outside.test/fixture"):
            self.assertFalse(is_report_blob(uri, self.origin))

    def test_report_suggestions_cannot_select_paths_or_unknown_formats(self):
        self.assertEqual(safe_report_name("../../fixture.json"), "fixture.json")
        self.assertEqual(safe_report_name(r"C:\folder\fixture.jsonl"), "fixture.jsonl")
        self.assertEqual(safe_report_name("...fixture.JSON"), "fixture.json")
        self.assertNotIn("/", safe_report_name("a\x00b.json"))
        self.assertLessEqual(len(safe_report_name("a" * 500 + ".jsonl")), 126)
        for value in (None, "", "fixture.txt", "fixture.json.exe", ".json"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                safe_report_name(value)

    def test_ticket_attachment_requires_same_request_url_status_mime_and_header(self):
        uri = self.origin + '/exports/' + 'a' * 48
        self.assertTrue(is_report_download(uri, self.origin))
        for value in (uri+'?', uri+'#x', uri+'/x', self.origin+'0/exports/'+'a'*48,
                      'https://outside.test/exports/'+'a'*48):
            self.assertFalse(is_report_download(value, self.origin))
        response = Mock()
        response.get_uri.return_value = uri
        response.get_status_code.return_value = 200
        response.get_mime_type.return_value = CONTENT_TYPE
        response.get_http_headers.return_value.get_one.return_value = ATTACHMENT
        self.assertTrue(is_report_attachment_response(response, uri, self.origin))
        window = NativeWindow.__new__(NativeWindow)
        window.origin = self.origin
        window._trusted = Mock(return_value=True)
        window.events = []
        window.WebKit2 = SimpleNamespace(PolicyDecisionType=SimpleNamespace(
            NAVIGATION_ACTION=1, RESPONSE=2, NEW_WINDOW_ACTION=3))
        decision = Mock()
        decision.get_navigation_action.return_value.get_request.return_value.get_uri.return_value = uri
        self.assertTrue(window._policy(None, decision, 1))
        decision.download.assert_called_once()
        decision.reset_mock()
        decision.get_response.return_value = response
        for method, different in (('get_status_code', 404), ('get_mime_type', 'text/html'),
                                  ('get_uri', uri.replace('a'*48,'b'*48))):
            response_value = getattr(response, method)
            saved = response_value.return_value
            response_value.return_value = different
            self.assertFalse(is_report_attachment_response(response, uri, self.origin))
            response_value.return_value = saved
        response.get_status_code.return_value = 404
        self.assertTrue(window._policy(None, decision, 2))
        decision.ignore.assert_called_once()
        decision.download.assert_not_called()

    def test_support_download_requires_its_own_json_attachment(self):
        uri = self.origin + '/exports/support/' + 'f' * 48
        response = Mock()
        response.get_uri.return_value = uri
        response.get_status_code.return_value = 200
        response.get_mime_type.return_value = SUPPORT_CONTENT_TYPE
        headers = response.get_http_headers.return_value
        headers.get_one.return_value = SUPPORT_ATTACHMENT
        self.assertTrue(is_report_attachment_response(response, uri, self.origin))
        headers.get_one.return_value = ATTACHMENT
        self.assertFalse(is_report_attachment_response(response, uri, self.origin))
        headers.get_one.return_value = SUPPORT_ATTACHMENT
        response.get_mime_type.return_value = CONTENT_TYPE
        self.assertFalse(is_report_attachment_response(response, uri, self.origin))

    def test_mime_and_extension_must_both_identify_report(self):
        self.assertTrue(report_mime_allowed("fixture.json", "application/json; charset=utf-8"))
        self.assertTrue(report_mime_allowed("fixture.jsonl", "application/x-ndjson"))
        self.assertTrue(report_mime_allowed("fixture.jsonl", "application/json"))
        for name, mime in (("fixture.json", "text/html"), ("fixture.json", "text/plain"),
                           ("fixture.json", "application/x-ndjson"), ("fixture.exe", "application/json"),
                           ("fixture.jsonl", None)):
            self.assertFalse(report_mime_allowed(name, mime))

    def test_native_text_tracks_current_preference_and_falls_back_safely(self):
        window = NativeWindow.__new__(NativeWindow)
        window.locale = "es"
        preference = {"locale": "es"}
        window._locale_getter = lambda: preference["locale"]
        self.assertEqual(window._text("Español", "English"), "Español")
        preference["locale"] = "en"
        self.assertEqual(window._text("Español", "English"), "English")
        preference["locale"] = "unsupported"
        self.assertEqual(window._text("Español", "English"), "Español")
        window._locale_getter = lambda: preference["missing"]
        self.assertEqual(window._text("Español", "English"), "Español")


if __name__ == "__main__":
    unittest.main()
