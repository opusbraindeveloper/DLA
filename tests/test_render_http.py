from base64 import b64decode
from time import monotonic
import unittest
from unittest.mock import patch

from drive_downloader.render_http import RenderHTTP
from tests.test_source_review import fixture


class RendererHTTPTests(unittest.TestCase):
    def test_read_only_broker_keeps_mime_and_csp_but_omits_cookies(self):
        body = b'["image"]'
        client, response = fixture(body, mime='application/json; charset=utf-8')
        response.headers.update({'Set-Cookie': 'session=private', 'Content-Security-Policy': "default-src 'self'"})
        broker = RenderHTTP(client, monotonic() + 2)
        self.assertIsNone(broker.fetch('POST', 'fetch', response.url))
        self.assertIsNone(broker.fetch('GET', 'websocket', response.url))
        self.assertIsNone(broker.fetch('GET', 'script', 'file:///home/private'))
        client.open.assert_not_called()
        result = broker.fetch('GET', 'fetch', response.url)
        self.assertEqual(b64decode(result['body']), body)
        self.assertEqual(result['headers'], {'Content-Type': 'application/json; charset=utf-8',
                                             'Content-Security-Policy': "default-src 'self'"})
        self.assertEqual(client.open.call_args.args, (response.url,))
        self.assertEqual(broker.requests, 1)

    def test_redirect_is_rejected_before_followup_and_content_types_must_match(self):
        client, response = fixture(b'<script></script>')
        broker = RenderHTTP(client, monotonic() + 2)
        self.assertIsNone(broker.fetch('GET', 'image', response.url))
        response.iter_content.assert_not_called()

        def redirect(url, *, redirect_policy):
            redirect_policy('https://other.example/script.js')

        client.open.side_effect = redirect
        self.assertIsNone(broker.fetch('GET', 'script', response.url))
        self.assertTrue(broker.limited)

    def test_response_and_aggregate_budget_are_shared_with_the_deadline(self):
        client, response = fixture(b'12345', mime='text/plain')
        with patch.multiple('drive_downloader.render_http', RESPONSE_LIMIT=4, REVIEW_LIMIT=8, REQUEST_LIMIT=2):
            broker = RenderHTTP(client, monotonic() + 2)
            self.assertIsNone(broker.fetch('GET', 'xhr', response.url))
            self.assertTrue(broker.limited)
            self.assertEqual(broker.remaining, 3)
            self.assertIsNone(broker.fetch('GET', 'xhr', response.url))
            self.assertIsNone(broker.fetch('GET', 'xhr', response.url))
        self.assertEqual(client.open.call_count, 2)
        client.open.reset_mock()
        expired = RenderHTTP(client, monotonic() - 1)
        self.assertIsNone(expired.fetch('GET', 'document', response.url))
        self.assertTrue(expired.limited)
        client.open.assert_not_called()
