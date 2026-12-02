import socket
import unittest
from unittest.mock import Mock, patch

import requests
from requests.structures import CaseInsensitiveDict

from drive_downloader.http_transport import HTTPPolicyError, PinnedHTTPClient
from drive_downloader.media_transport import MediaMetadataTransport
from drive_downloader.youtube_source import video_id


class Response:
    def __init__(self, chunks=(b'page',), headers=None, status=200):
        self.chunks = chunks
        self.headers = CaseInsensitiveDict(headers or {})
        self.status_code = status
        self.url = 'https://final.example/page'
        self.closed = False
        self.read = False

    def iter_content(self, size):
        self.read = True
        yield from self.chunks

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True


class MediaTransportTests(unittest.TestCase):
    def test_youtube_scope_has_one_video_and_retains_public_player_headers(self):
        response = Response(headers={'Set-Cookie': 'private'})
        client = Mock(post_youtube_player=Mock(return_value=response))
        transport = MediaMetadataTransport(client, youtube_id='YE7VzlLtp-4')
        endpoint = 'https://www.youtube.com/youtubei/v1/player?prettyPrint=false'
        body = b'{"videoId":"YE7VzlLtp-4","context":{"client":{}}}'
        self.assertEqual(transport.open(endpoint, method='POST', data=body, headers={
            'Origin': 'https://www.youtube.com', 'Content-Type': 'application/json',
            'X-YouTube-Client-Name': '1', 'X-Goog-Visitor-Id': 'anonymous'}).headers, {})
        client.post_youtube_player.assert_called_once_with(endpoint, body, {
            'Accept-Encoding': 'identity', 'X-YouTube-Client-Name': '1', 'X-Goog-Visitor-Id': 'anonymous'})
        for options in ({'data': body.replace(b'YE7VzlLtp-4', b'other-video')},
                        {'data': b'[]'}, {'data': b' ' * 32769},
                        {'headers': {'Authorization': 'private'}}, {'headers': {'Cookie': 'private'}}):
            with self.subTest(options=options.keys()), self.assertRaises(HTTPPolicyError):
                transport.open(endpoint, method='POST', **({'data': body} | options))
        self.assertEqual(client.post_youtube_player.call_count, 1)

    def test_youtube_post_refuses_other_destinations_without_resolving(self):
        client = PinnedHTTPClient(resolver=Mock())
        for url in ('https://youtube.com.evil.example/youtubei/v1/player',
                    'https://www.youtube.com/youtubei/v1/next',
                    'http://www.youtube.com/youtubei/v1/player',
                    'https://www.youtube.com/youtubei/v1/player?prettyPrint=false&prettyPrint=false'):
            with self.subTest(url=url), self.assertRaises(HTTPPolicyError):
                client.post_youtube_player(url, b'{}')
        client._resolver.assert_not_called()

    def test_youtube_post_does_not_forward_request_body_on_redirect(self):
        client = PinnedHTTPClient(resolver=Mock())
        response = Mock(status_code=307)
        with (patch.object(client, '_resolve') as resolve,
              patch('drive_downloader.http_transport._PinnedConnection') as connection,
              patch('drive_downloader.http_transport.StreamingResponse', return_value=response),
              patch('drive_downloader.http_transport.wait_for_http_host'),
              self.assertRaisesRegex(HTTPPolicyError, 'redirects')):
            client.post_youtube_player('https://www.youtube.com/youtubei/v1/player', b'{}')
        resolve.assert_called_once()
        connection.return_value.request.assert_called_once_with('POST', '/youtubei/v1/player', body=b'{}', headers={
            'Accept-Encoding': 'identity', 'Content-Type': 'application/json', 'Origin': 'https://www.youtube.com'})
        response.close.assert_called_once()

    def test_canonical_youtube_forms_keep_one_video_identity(self):
        for url in ('https://youtu.be/YE7VzlLtp-4?t=4',
                    'https://www.youtube.com/watch?v=YE7VzlLtp-4&list=PL123',
                    'https://m.youtube.com/shorts/YE7VzlLtp-4',
                    'https://www.youtube-nocookie.com/embed/YE7VzlLtp-4'):
            self.assertEqual(video_id(url), 'YE7VzlLtp-4')
        self.assertIsNone(video_id('https://www.youtube.com/playlist?list=PL123'))
        self.assertIsNone(video_id('https://www.youtube.com/watch?v=YE7VzlLtp-4&v=YE7VzlLtp-4'))

    def test_safe_headers_final_url_and_status_without_cookie_propagation(self):
        response = Response(headers={'Set-Cookie': 'SECRET', 'Content-Type': 'text/html'}, status=403)
        client = Mock(open=Mock(return_value=response))
        result = MediaMetadataTransport(client).open('https://page.example/', headers={
            'Accept': 'text/html', 'User-Agent': 'DLA', 'Referer': 'SECRET',
            'Accept-Language': 'es', 'Accept-Encoding': 'gzip', 'Sec-Fetch-Mode': 'navigate'})
        self.assertEqual(client.open.call_args.args[1], {'Accept-Encoding': 'identity', 'Accept': 'text/html', 'User-Agent': 'DLA'})
        self.assertEqual((result.status, result.url, result.body), (403, response.url, b'page'))
        self.assertEqual(result.headers, {'Content-Type': 'text/html'})
        self.assertTrue(response.closed)

    def test_forbidden_request_capabilities_never_open_connection(self):
        for fields in ({'method': 'POST'}, {'method': 'HEAD'}, {'data': b''},
                       {'proxies': {'https': 'SECRET'}}, {'extensions': {'impersonate': 'SECRET'}},
                       *({'headers': {name: 'SECRET'}} for name in ('Cookie', 'Authorization', 'Host', 'X-Unknown'))):
            client = Mock()
            with self.subTest(fields=fields), self.assertRaises(HTTPPolicyError) as caught:
                MediaMetadataTransport(client).open('https://example.org/?SECRET', **fields)
            client.open.assert_not_called()
            self.assertNotIn('SECRET', str(caught.exception))

    def test_declared_size_and_encoding_fail_before_read_and_close(self):
        for headers in ({'Content-Length': '11'}, {'Content-Length': '-1'},
                        {'Content-Length': '9' * 100}, {'Content-Encoding': 'gzip'}):
            response = Response(headers=headers)
            with self.subTest(headers=headers), self.assertRaises(HTTPPolicyError):
                MediaMetadataTransport(Mock(open=Mock(return_value=response)), max_body=10).open('https://example.org/')
            self.assertTrue(response.closed)
            self.assertFalse(response.read)

    def test_streaming_size_and_cumulative_budget_cannot_be_bypassed_by_omitting_length(self):
        first, second = Response((b'1234',)), Response((b'5678',))
        client = Mock(open=Mock(side_effect=[first, second]))
        transport = MediaMetadataTransport(client, max_body=5, max_total=7)
        self.assertEqual(transport.open('https://example.org/').body, b'1234')
        with self.assertRaises(HTTPPolicyError):
            transport.open('https://example.org/')
        self.assertTrue(second.closed)
        with self.assertRaises(HTTPPolicyError):
            transport.open('https://example.org/')
        self.assertEqual(client.open.call_count, 2)
        response = Response((b'123', b'456'))
        with self.assertRaises(HTTPPolicyError):
            MediaMetadataTransport(Mock(open=Mock(return_value=response)), max_body=5).open('https://example.org/')
        self.assertTrue(response.closed)

    def test_failed_requests_count_and_private_exception_text_is_not_exposed(self):
        client = Mock(open=Mock(side_effect=requests.Timeout('SECRET')))
        transport = MediaMetadataTransport(client, max_requests=1)
        with self.assertRaises(requests.ConnectionError) as caught:
            transport.open('https://example.org/?SECRET')
        self.assertNotIn('SECRET', str(caught.exception))
        with self.assertRaises(HTTPPolicyError):
            transport.open('https://example.org/')
        self.assertEqual(client.open.call_count, 1)

    def test_private_dns_answer_rejected_before_socket(self):
        resolver = Mock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('127.0.0.1', 443))])
        client = PinnedHTTPClient(resolver=resolver)
        with patch('socket.socket') as socket_factory, self.assertRaises(HTTPPolicyError):
            MediaMetadataTransport(client).open('https://example.org/')
        socket_factory.assert_not_called()

    def test_default_client_keeps_public_policy_and_invalid_limits_fail(self):
        transport = MediaMetadataTransport()
        self.assertFalse(transport.client.allow_private)
        self.assertEqual(transport.client.allowed_ports, (80, 443))
        for name in ('max_requests', 'max_body', 'max_total'):
            for value in (True, 0, -1, 1.5):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    MediaMetadataTransport(**{name: value})
