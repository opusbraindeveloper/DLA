from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from drive_downloader.report_download import LIMIT, TTL, ReportDownloads, report_cookie, report_ticket
from drive_downloader.server import Handler


class ReportDownloadTests(unittest.TestCase):
    def setUp(self):
        self.host = '127.0.0.1:18789'
        self.batch = 'fixture'
        db = SimpleNamespace(rows=Mock(return_value=[{'exists': 1}]))
        self.server = SimpleNamespace(expected_host=self.host, expected_origin='http://' + self.host,
                                      token='application-token', engine=SimpleNamespace(db=db),
                                      report_downloads=ReportDownloads())

    def handler(self, path, command='GET', **headers):
        handler = object.__new__(Handler)
        handler.server = self.server
        handler.path = path
        handler.command = command
        handler.headers = Message()
        handler.headers['Host'] = self.host
        for key, value in headers.items():
            handler.headers[key.replace('_', '-')] = value
        handler.rfile = BytesIO(b'{}')
        handler.send = Mock()
        handler.stream_batch = Mock()
        return handler

    def test_authenticated_issue_and_scoped_cookie_one_time_transfer(self):
        endpoint = f'/api/batches/{self.batch}/export-ticket'
        headers = {'Content-Type': 'application/json', 'Content-Length': '2'}
        blocked = self.handler(endpoint, 'POST', **headers)
        blocked.do_POST()
        self.assertEqual(blocked.send.call_args.args[0], 401)
        allowed = self.handler(endpoint, 'POST', **headers, X_App_Token=self.server.token)
        allowed.do_POST()
        status, payload = allowed.send.call_args.args
        cookie_header = allowed.send.call_args.kwargs['cookie']
        cookie_pair = cookie_header.split(';', 1)[0]
        self.assertEqual(status, 201)
        self.assertEqual(set(payload), {'path'})
        path = payload['path']
        self.assertIn(f'; Path={path}; Max-Age={TTL}; HttpOnly; SameSite=Strict', cookie_header)
        self.assertNotIn(self.server.token, path + cookie_header)
        self.assertNotIn(report_cookie([cookie_pair]), path)
        self.server.engine.db.rows.assert_called_once_with('SELECT 1 FROM batches WHERE id=?', (self.batch,))

        for target, method, options, status in (
            (path, 'GET', {}, 404),
            (path, 'HEAD', {'Cookie': cookie_pair}, 404),
            (path + '?', 'GET', {'Cookie': cookie_pair}, 404),
            (path, 'GET', {'Cookie': cookie_pair, 'Origin': 'https://outside.test'}, 403),
            (path, 'GET', {'Cookie': cookie_pair, 'Sec_Fetch_Site': 'cross-site'}, 403),
            (path, 'GET', {'Cookie': cookie_pair + '; ' + cookie_pair}, 404),
        ):
            with self.subTest(target=target, method=method, status=status):
                rejected = self.handler(target, method, **options)
                rejected.do_GET()
                self.assertEqual(rejected.send.call_args.args[0], status)
                rejected.stream_batch.assert_not_called()
        download = self.handler(path, Cookie=cookie_pair, Sec_Fetch_Site='same-origin')
        download.do_GET()
        download.stream_batch.assert_called_once_with(self.batch)
        repeated = self.handler(path, Cookie=cookie_pair)
        repeated.do_GET()
        self.assertEqual(repeated.send.call_args.args[0], 404)
        repeated.stream_batch.assert_not_called()

    def test_tickets_expire_and_pending_capacity_is_bounded(self):
        with patch('drive_downloader.report_download.time.monotonic', return_value=100) as time:
            path, cookie = self.server.report_downloads.issue(self.batch)
            for _ in range(LIMIT-1):
                self.assertIsNotNone(self.server.report_downloads.issue(self.batch))
            self.assertIsNone(self.server.report_downloads.issue(self.batch))
            time.return_value += TTL
            self.assertIsNone(self.server.report_downloads.take(report_ticket(path), report_cookie([cookie])))
            self.assertIsNotNone(self.server.report_downloads.issue(self.batch))

    def test_concurrent_redeem_has_one_winner(self):
        path, cookie = self.server.report_downloads.issue(self.batch)
        ticket, secret = report_ticket(path), report_cookie([cookie])
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.server.report_downloads.take(ticket, secret), range(16)))
        self.assertEqual(results.count(self.batch), 1)
