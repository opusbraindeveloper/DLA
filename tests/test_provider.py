import unittest
from unittest.mock import Mock

import requests

from drive_downloader.provider import Provider, ProviderError, ProviderTemporaryError, PUBLIC_WARNING


ROOT = "folder_12345678901234567890"
FILE = "file_1234567890123456789012"
CHILD = "child_123456789012345678901"


def response(body=b"", *, status=200, headers=None):
    result = Mock()
    result.status_code = status
    result.headers = headers or {"Content-Type": "text/html; charset=utf-8"}
    result.encoding = "utf-8"
    result.iter_content.return_value = iter([body])
    if status >= 400:
        result.raise_for_status.side_effect = requests.HTTPError(str(status))
    return result


def page(contents, title="Proyecto"):
    return f"<html><head><title>{title}</title></head><body>{contents}</body></html>".encode()


def provider_with(*responses, **kwargs):
    session = Mock()
    session.headers = {}
    session.get.side_effect = responses
    return Provider(session_factory=lambda: session, **kwargs), session


class SourceParsingTests(unittest.TestCase):
    def test_standard_nested_and_id_preserve_resource_key(self):
        for path in [f"/drive/folders/{ROOT}", f"/drive/u/0/folders/{ROOT}",
                     f"/folders/{ROOT}", f"/open?id={ROOT}&x=y"]:
            separator = "&" if "?" in path else "?"
            parsed = Provider.parse("https://drive.google.com" + path + separator + "resourcekey=0-key")
            self.assertEqual(parsed, {"id": ROOT, "resource_key": "0-key"})
        self.assertEqual(Provider.parse(ROOT)["id"], ROOT)

    def test_unsafe_or_ambiguous_sources_rejected(self):
        for source in ["http://drive.google.com/drive/folders/" + ROOT,
                       "https://drive.google.com.evil.test/drive/folders/" + ROOT,
                       "https://user@drive.google.com/drive/folders/" + ROOT,
                       "https://drive.google.com:8443/drive/folders/" + ROOT,
                       "https://docs.google.com/drive/folders/" + ROOT,
                       "https://drive.google.com/file/d/" + FILE + "/view",
                       "https://drive.google.com/open?id=" + ROOT + "&id=" + FILE,
                       "https://drive.google.com/drive/folders/" + ROOT + "?resourcekey=a&resourcekey=b",
                       "../etc/passwd", "https://drive.google.com\\@evil.test/" + ROOT]:
            with self.subTest(source=source), self.assertRaises(ProviderError):
                Provider.parse(source)


class ListingTests(unittest.TestCase):
    def test_binary_folder_native_and_keys(self):
        content = (f'<a href="https://drive.google.com/file/d/{FILE}/view?resourcekey=file-key">frame.exr</a>'
                   f'<a href="https://drive.google.com/drive/u/0/folders/{CHILD}?resourcekey=child-key">plates</a>'
                   f'<a href="https://docs.google.com/spreadsheets/d/{ROOT}/edit">Budget</a>')
        r = response(page(content))
        provider, session = provider_with(r)
        listing = provider.list_folder(ROOT, "root-key")
        self.assertEqual([e["kind"] for e in listing["entries"]], ["file", "folder", "unsupported"])
        self.assertEqual(listing["entries"][1]["resource_key"], "child-key")
        self.assertEqual(listing["entries"][2]["mime_type"], "application/vnd.google-apps.spreadsheet")
        self.assertTrue(listing["complete"])
        self.assertEqual(listing["warning"], PUBLIC_WARNING)
        self.assertIn("resourcekey=root-key", session.get.call_args.args[0])
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])
        r.close.assert_called()

    def test_more_than_fifty_and_empty_folders(self):
        links = "".join(f'<a href="https://drive.google.com/file/d/file_number_{i:020d}/view">{i}.exr</a>'
                        for i in range(101))
        provider, _ = provider_with(response(page(links)), response(page('<div class="flip-entries"></div>')))
        self.assertEqual(len(provider.list_folder(ROOT)["entries"]), 101)
        self.assertEqual(provider.list_folder(ROOT)["entries"], [])

    def test_truncated_and_unknown_empty_are_errors(self):
        for body in [b'<html><title>Folder</title>', page("", "Sign in"),
                     page('<form action="https://accounts.google.com/login"></form>')]:
            provider, _ = provider_with(response(body))
            with self.subTest(body=body), self.assertRaises(ProviderError):
                provider.list_folder(ROOT)

    def test_continuation_and_unknown_link_not_complete(self):
        for extra in ['<a rel="next" href="?page=2">Next</a>',
                      '<div data-next-page-token="a"></div>',
                      '<div data-total-count="100"></div>',
                      '<a href="https://drive.google.com/mystery">Unsupported item</a>']:
            links = f'<a href="https://drive.google.com/file/d/{FILE}/view">one</a>'
            provider, _ = provider_with(response(page(links + extra)))
            self.assertFalse(provider.list_folder(ROOT)["complete"])

    def test_bounded_html_even_when_decoded_size_exceeds_header(self):
        r = response(page("x" * 300), headers={"Content-Length": "10"})
        provider, _ = provider_with(r, max_html_bytes=100)
        with self.assertRaises(ProviderError):
            provider.list_folder(ROOT)
        r.close.assert_called()

    def test_redirect_to_non_google_never_requested(self):
        redirect = response(status=302, headers={"Location": "https://127.0.0.1/private"})
        provider, session = provider_with(redirect)
        with self.assertRaises(ProviderError):
            provider.list_folder(ROOT)
        self.assertEqual(session.get.call_count, 1)


class DownloadTests(unittest.TestCase):
    def test_stream_and_range_headers_preserved(self):
        binary = response(headers={"Content-Type": "application/octet-stream"}, status=206)
        provider, session = provider_with(binary)
        result = provider.open_file(FILE, "0-key", {"Range": "bytes=123-", "If-Range": '"abc"'})
        self.assertIs(result, binary)
        binary.iter_content.assert_not_called()
        binary.close.assert_not_called()
        self.assertIn("resourcekey=0-key", session.get.call_args.args[0])
        self.assertEqual(session.get.call_args.kwargs["headers"]["Range"], "bytes=123-")

    def test_confirmation_form_keeps_id_and_resource_key(self):
        html = page(f'<form id="download-form" action="https://drive.usercontent.google.com/download">'
                    f'<input type="hidden" name="id" value="{FILE}">'
                    '<input type="hidden" name="confirm" value="t"></form>')
        binary = response(headers={"Content-Type": "application/octet-stream"})
        provider, session = provider_with(response(html), binary)
        self.assertIs(provider.open_file(FILE, "0-key"), binary)
        requested = session.get.call_args.args[0]
        self.assertIn("confirm=t", requested)
        self.assertIn("resourcekey=0-key", requested)

    def test_html_attachment_is_file_not_confirmation(self):
        attachment = response(page("valid html file"), headers={"Content-Type": "text/html",
                                                               "Content-Disposition": 'attachment; filename="index.html"'})
        provider, _ = provider_with(attachment)
        self.assertIs(provider.open_file(FILE), attachment)
        attachment.iter_content.assert_not_called()

    def test_captcha_and_malicious_confirmation_fail(self):
        for content in ['<div class="g-recaptcha"></div>',
                        '<form id="download-form" action="https://evil.test/download"></form>',
                        f'<form id="download-form" action="https://drive.google.com/uc"><input type="hidden" name="id" value="{ROOT}"></form>']:
            provider, session = provider_with(response(page(content)))
            with self.subTest(content=content), self.assertRaises(ProviderError):
                provider.open_file(FILE)
            self.assertEqual(session.get.call_count, 1)

    def test_unsafe_headers_never_sent(self):
        provider, session = provider_with()
        with self.assertRaises(ProviderError):
            provider.open_file(FILE, headers={"Host": "evil.test"})
        session.get.assert_not_called()

    def test_http_errors_returned_for_scheduler(self):
        for status in (403, 416, 429, 503):
            error = response(page("Google error"), status=status)
            provider, _ = provider_with(error)
            self.assertIs(provider.open_file(FILE), error)
            error.iter_content.assert_not_called()

    def test_quota_after_confirmation_is_temporary_and_closes_html(self):
        confirmation = response(page(
            '<form id="download-form" action="https://drive.usercontent.google.com/download">'
            '<input type="hidden" name="confirm" value="t"></form>'))
        quota = response(page(
            'Too many users have viewed or downloaded this file recently. '
            'Please try accessing the file again later.', 'Google Drive - Quota exceeded'))
        provider, session = provider_with(confirmation, quota)
        with self.assertRaises(ProviderTemporaryError) as caught:
            provider.open_file(FILE)
        self.assertEqual(caught.exception.retry_after, 3600)
        self.assertTrue(caught.exception.throttled)
        self.assertEqual(session.get.call_count, 2)
        confirmation.close.assert_called_once()
        quota.close.assert_called_once()

    def test_permanent_html_and_auth_remain_terminal(self):
        quota_text = 'Too many users have viewed or downloaded this file recently.'
        for content, title in [
            ('You need access', 'Google Drive'),
            (quota_text, 'Unknown page'),
            ('Unrecognized error', 'Google Drive - Quota exceeded'),
            ('<div class="g-recaptcha"></div>' + quota_text, 'Google Drive - Quota exceeded'),
            ('<form action="https://accounts.google.com/login"></form>' + quota_text,
             'Google Drive - Quota exceeded'),
        ]:
            r = response(page(content, title))
            provider, session = provider_with(r)
            with self.subTest(title=title, content=content), self.assertRaises(ProviderError) as caught:
                provider.open_file(FILE)
            self.assertNotIsInstance(caught.exception, ProviderTemporaryError)
            self.assertEqual(session.get.call_count, 1)
            r.close.assert_called_once()

    def test_quota_html_remains_size_bounded(self):
        r = response(page('Too many users have viewed or downloaded this file recently.' * 20,
                          'Google Drive - Quota exceeded'))
        provider, _ = provider_with(r, max_html_bytes=100)
        with self.assertRaises(ProviderError) as caught:
            provider.open_file(FILE)
        self.assertNotIsInstance(caught.exception, ProviderTemporaryError)
        r.close.assert_called_once()

    def test_cookies_survive_confirmation_but_not_next_resolution(self):
        provider, session = provider_with()
        session.cookies = requests.cookies.RequestsCookieJar()
        session.cookies.set('old-file', 'old', domain='drive.google.com')
        binary = response(headers={'Content-Type': 'application/octet-stream'})
        seen = []

        def get(url, **kwargs):
            seen.append(session.cookies.get_dict())
            if len(seen) == 1:
                session.cookies.set('confirmation', 'token', domain='drive.google.com')
                return response(page('<form id="download-form" action="/uc"></form>'))
            session.cookies.set('download', 'token', domain='drive.google.com')
            return binary

        session.get.side_effect = get
        provider.open_file(FILE)
        provider.open_file(FILE)
        self.assertEqual(seen, [{}, {'confirmation': 'token'}, {}])
        session.get.side_effect = [response(page('<div class="flip-empty"></div>'))]
        provider.list_folder(ROOT)
        self.assertEqual(session.cookies.get_dict(), {})


if __name__ == "__main__":
    unittest.main()
