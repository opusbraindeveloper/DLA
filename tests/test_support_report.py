from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from drive_downloader import __version__
from drive_downloader.desktop import NativeWindow
from drive_downloader.diagnostics import write_diagnostic
from drive_downloader.errors import AppError
from drive_downloader.reports import support_summary
from drive_downloader.report_download import ReportDownloads
from drive_downloader.server import Handler
from drive_downloader.storage import Database


class SupportReportTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Database(Path(temporary.name) / 'state.db')
        self.addCleanup(self.db.close)
        self.private = 'private-fixture-marker'
        source = 'https://downloads.example/?sig=' + self.private
        with self.db.transaction() as db:
            job = db.execute("""INSERT INTO jobs(id,source,name,destination,device,inode,state,concurrency,created)
                VALUES(?,?,?,?,1,1,'paused',4,0)""", (self.private, source, self.private, '/' + self.private))
            db.executemany("""INSERT INTO files(job_id,source_id,path,path_key,state,local_hash)
                VALUES(?,?,?,?,?,?)""", ((self.private, self.private, f'{self.private}/{i}', str(i),
                                          'pending' if i else self.private, self.private) for i in range(20001)))
            db.execute('INSERT INTO events(time,kind,message) VALUES(1,?,?)', (self.private, source))
            db.execute('INSERT INTO preferences(key,value) VALUES(?,?)', (self.private, source))
            write_diagnostic(db, 'jobs', job.lastrowid, 'error', AppError('destination_problem', detail=source))
            db.execute("INSERT INTO diagnostic_records VALUES('files',1,'error',?,?,?)",
                       (self.private, json.dumps({'detail': source}), source))

    def request(self, token=None, origin=None):
        handler = object.__new__(Handler)
        local = 'http://127.0.0.1:18789'
        handler.server = SimpleNamespace(engine=SimpleNamespace(db=self.db), token='fixture-token',
                                         expected_host=local.removeprefix('http://'), expected_origin=local)
        handler.path = '/api/support'
        handler.headers = Message()
        handler.headers['Host'] = handler.server.expected_host
        if token:
            handler.headers['X-App-Token'] = token
        if origin:
            handler.headers['Origin'] = origin
        handler.send = Mock()
        handler.do_GET()
        return handler.send.call_args.args

    def test_large_snapshot_contains_only_fixed_labels_and_counts(self):
        report = support_summary(self.db.path)
        self.assertEqual(report['schema_version'], 1)
        self.assertEqual(report['application_version'], __version__)
        self.assertEqual(report['states'], {'jobs': {'paused': 1}, 'files': {'pending': 20000, 'other': 1}})
        self.assertEqual(report['diagnostics'], {'destination_problem': 1})
        encoded = json.dumps(report)
        self.assertLess(len(encoded), 400)
        self.assertNotIn(self.private, encoded)
        self.assertNotIn('downloads.example', encoded)
        self.assertNotIn(str(self.db.path.parent), encoded)

    def test_endpoint_applies_existing_token_and_origin_guards(self):
        self.assertEqual(self.request()[0], 401)
        self.assertEqual(self.request('fixture-token', 'https://outside.example')[0], 403)
        self.assertEqual(self.request('fixture-token'), (200, support_summary(self.db.path)))

    def test_attachment_uses_authenticated_ticket_and_never_exposes_private_fields(self):
        service = SimpleNamespace(engine=SimpleNamespace(db=self.db), token='fixture-token',
                                  expected_host='127.0.0.1:18789',
                                  expected_origin='http://127.0.0.1:18789',
                                  report_downloads=ReportDownloads())

        def exchange(method, path, headers=(), body=b''):
            request = f'{method} {path} HTTP/1.1\r\nHost: {service.expected_host}\r\nConnection: close\r\n'
            request += ''.join(f'{name}: {value}\r\n' for name, value in headers)
            received = BytesIO()
            socket = SimpleNamespace(makefile=lambda *args: BytesIO(request.encode() + b'\r\n' + body),
                                     settimeout=lambda _: None, sendall=received.write)
            Handler(socket, ('127.0.0.1', 0), service)
            head, body = received.getvalue().split(b'\r\n\r\n', 1)
            status, *lines = head.decode().split('\r\n')
            return int(status.split()[1]), dict(line.split(': ', 1) for line in lines), body

        endpoint = '/api/support/export-ticket'
        post = [('Content-Type', 'application/json'), ('Content-Length', '2')]
        self.assertEqual(exchange('POST', endpoint, post, b'{}')[0], 401)
        status, headers, body = exchange('POST', endpoint, post + [('X-App-Token', service.token)], b'{}')
        self.assertEqual(status, 201)
        path = json.loads(body)['path']
        self.assertRegex(path, r'^/exports/support/[0-9a-f]{48}$')
        cookie = headers['Set-Cookie']
        self.assertIn(f'; Path={path};', cookie)
        self.assertIn('; HttpOnly; SameSite=Strict', cookie)
        auth = [('Cookie', cookie.split(';')[0])]
        for method, url, credentials in (
            ('GET', path, []),
            ('GET', path.replace('/support/', '/'), auth),
            ('GET', path + '?query', auth),
            ('GET', path, auth + [('Cookie', cookie.split(';')[0])]),
            ('HEAD', path, auth),
        ):
            self.assertEqual(exchange(method, url, credentials)[0], 404)
        status, headers, body = exchange('GET', path, auth)
        self.assertEqual(status, 200)
        self.assertEqual(headers['Content-Type'], 'application/json; charset=utf-8')
        self.assertEqual(headers['Content-Disposition'], 'attachment; filename="dla-support.json"')
        self.assertEqual(headers['Content-Length'], str(len(body)))
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertEqual(json.loads(body), support_summary(self.db.path))
        self.assertNotIn(self.private.encode(), body)
        self.assertEqual(exchange('GET', path, auth)[0], 404)

        if not sys.platform.startswith('linux'):
            return
        window = NativeWindow.__new__(NativeWindow)
        window.origin = service.expected_origin
        window.events, window._downloads, window._closed = [], {}, False
        window._trusted, window.view = Mock(return_value=True), Mock()
        window._cleanup_if_idle = Mock()
        window.temporary_path = self.db.path.parent
        (window.temporary_path / 'exports').mkdir()
        saved = window.temporary_path / 'saved-diagnostic.json'
        window._choose_export = Mock(return_value=saved)
        download = Mock()
        download.get_web_view.return_value = window.view
        download.get_request.return_value.get_uri.return_value = window.origin + path
        response = download.get_response.return_value
        response.get_uri.return_value = window.origin + path
        response.get_status_code.return_value = status
        response.get_mime_type.return_value = headers['Content-Type'].split(';')[0]
        response.get_http_headers.return_value.get_one.side_effect = headers.get
        window._download_started(None, download)
        self.assertTrue(window._destination(download, 'dla-support.json'))
        window._choose_export.assert_called_once_with('dla-support.json')
        temporary = window._downloads[download]['temporary']
        temporary.write_bytes(body)
        window._download_finished(download)
        self.assertEqual(saved.read_bytes(), body)
        self.assertFalse(temporary.exists())
        self.assertEqual(window.events, ['export_started', 'export_finished'])
