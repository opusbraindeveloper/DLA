import http.client
from io import BytesIO
import json
import os
import sqlite3
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from drive_downloader.server import Handler, LocalServer, read_token, write_token
from drive_downloader.__main__ import backup


class FakeEngine:
    def __init__(self, destination):
        self.job = {'id': 'one', 'name': 'fixture', 'destination': destination, 'state': 'paused'}
        self.calls = []

    def jobs(self):
        return [self.job]

    def files(self, job_id, **kwargs):
        self.calls.append(('files', job_id, kwargs))
        return {'items': [], 'total': 0}

    def download_plan(self, job_id):
        from drive_downloader.plans import DownloadPlan
        return DownloadPlan("google-drive", "fixture-id", "folder", "public", ())

    def create(self, source, destination, concurrency):
        self.calls.append(('create', source, destination, concurrency))
        return self.job

    def action(self, job_id, action):
        self.calls.append(('action', job_id, action))
        return self.job


class ServerDisconnectTests(unittest.TestCase):
    def setUp(self):
        self.server = SimpleNamespace(expected_host='127.0.0.1:18789', expected_origin='http://127.0.0.1:18789',
                                      token='fixture', engine=Mock())
        self.request = (b'GET /api/jobs HTTP/1.1\r\nHost: 127.0.0.1:18789\r\n'
                        b'X-App-Token: fixture\r\nConnection: close\r\n\r\n')
        self.server.engine.jobs.return_value = []

    def dispatch(self, stream, send):
        connection = SimpleNamespace(makefile=lambda *_: stream, settimeout=lambda _: None, sendall=send)
        return Handler(connection, ('127.0.0.1', 0), self.server)

    def test_disconnect_writing_response_abandons_request_without_a_second_response(self):
        for error in (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            with self.subTest(error=error.__name__):
                for failed_write in (1, 2):
                    send = Mock(side_effect=[None] * (failed_write - 1) + [error()])
                    handler = self.dispatch(BytesIO(self.request), send)
                    self.assertTrue(handler.close_connection)
                    self.assertEqual(send.call_count, failed_write)

    def test_disconnect_reading_request_line_or_post_body_does_not_send_a_response(self):
        class ResetAtLine(BytesIO):
            def readline(self, *_):
                raise ConnectionResetError()

        class ResetAtBody(BytesIO):
            def read(self, *_):
                raise ConnectionResetError()

        post = (b'POST /api/preferences HTTP/1.1\r\nHost: 127.0.0.1:18789\r\n'
                b'X-App-Token: fixture\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}')
        for stream in (ResetAtLine(), ResetAtBody(post)):
            send = Mock()
            handler = self.dispatch(stream, send)
            self.assertTrue(handler.close_connection)
            send.assert_not_called()
        self.server.engine.save_preferences.assert_not_called()

    def test_backend_broken_pipe_is_still_an_operation_failure(self):
        self.server.engine.jobs.side_effect = BrokenPipeError('backend write failed')
        response = BytesIO()
        self.dispatch(BytesIO(self.request), response.write)
        headers, body = response.getvalue().split(b'\r\n\r\n', 1)
        self.assertTrue(headers.startswith(b'HTTP/1.1 500 '))
        self.assertEqual(json.loads(body)['error_code'], 'operation_failed')


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.path = Path(cls.temp.name)
        (cls.path/'index.html').write_text('<html>test</html>')
        (cls.path/'app.js').write_text('"use strict";')
        cls.engine = FakeEngine(cls.temp.name)
        cls.server = LocalServer(0, cls.engine, 'test-secret', cls.path)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.host = cls.server.expected_host
        cls.origin = cls.server.expected_origin

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(2)
        cls.temp.cleanup()

    def request(self, method='GET', path='/api/jobs', body=None, headers=None, token=True):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        values = {'Host': self.host}
        if token:
            values['X-App-Token'] = 'test-secret'
        if body is not None:
            values['Content-Type'] = 'application/json'
            body = json.dumps(body)
        values.update(headers or {})
        connection.request(method, path, body, values)
        response = connection.getresponse()
        payload = response.read()
        result = response.status, dict(response.getheaders()), payload
        connection.close()
        return result

    def test_immediate_restart_and_duplicate_listener(self):
        server = LocalServer(0, self.engine, 'restart-test', self.path)
        port = server.server_port
        with self.assertRaises(OSError):
            LocalServer(port, self.engine, 'duplicate', self.path)
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
        connection.request('GET', '/api/health', headers={'X-App-Token': 'restart-test'})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        response.read()
        thread.join(3)
        server.server_close()
        connection.close()
        replacement = LocalServer(port, self.engine, 'replacement', self.path)
        replacement.server_close()

    def test_plan_endpoint_exports_versioned_manifest(self):
        status, headers, payload = self.request(path="/api/jobs/one/plan")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["schema_version"], 3)
        self.assertEqual(json.loads(payload)["provider"], "google-drive")
        status, _, payload = self.request(path="/api/jobs/one/plan?schema_version=2")
        self.assertEqual((status, json.loads(payload)["schema_version"]), (200, 2))

    def test_authentication_all_api_endpoints(self):
        for path in ('/api/jobs', '/api/jobs/one/files', '/api/jobs/one/plan', '/api/health', '/api/disk?path=/tmp'):
            self.assertEqual(self.request(path=path, token=False)[0], 401)
        for path in ('/api/jobs', '/api/batches', '/api/batches/preview', '/api/pick-directory', '/api/jobs/one/open'):
            self.assertEqual(self.request('POST', path, {}, token=False)[0], 401)
        self.assertEqual(self.request(headers={'X-App-Token': 'wrong'})[0], 401)
        self.assertEqual(self.request(headers={'X-App-Token': '\xe9'})[0], 401)

    def test_host_origin_fetch_metadata(self):
        for host in ('localhost:' + str(self.server.server_port), 'evil.invalid', self.host + '.evil', '127.0.0.1:1'):
            self.assertEqual(self.request(headers={'Host': host})[0], 403)
        for origin in ('https://' + self.host, 'null', 'http://evil.invalid', self.origin + '.evil'):
            self.assertEqual(self.request(headers={'Origin': origin})[0], 403)
        for site in ('cross-site', 'same-site', 'unrecognized'):
            self.assertEqual(self.request(headers={'Sec-Fetch-Site': site})[0], 403)
        self.assertEqual(self.request(headers={'Origin': self.origin, 'Sec-Fetch-Site': 'same-origin'})[0], 200)

    def test_duplicate_security_headers_rejected(self):
        for name, values in [('Host', [self.host, self.host]), ('Origin', [self.origin, self.origin]), ('X-App-Token', ['test-secret', 'test-secret'])]:
            conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
            conn.putrequest('GET', '/api/jobs', skip_host=True)
            if name != 'Host': conn.putheader('Host', self.host)
            if name != 'X-App-Token': conn.putheader('X-App-Token', 'test-secret')
            for value in values: conn.putheader(name, value)
            conn.endheaders()
            response = conn.getresponse()
            self.assertIn(response.status, (401, 403))
            response.read()
            conn.close()

    def test_static_security_and_traversal(self):
        status, headers, payload = self.request(path='/', token=False)
        self.assertEqual(status, 200)
        self.assertIn('test', payload.decode())
        self.assertIn("script-src 'self'", headers['Content-Security-Policy'])
        self.assertNotIn('unsafe-inline', headers['Content-Security-Policy'])
        self.assertNotIn('Access-Control-Allow-Origin', headers)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        for path in ('/../app-token', '/%2e%2e/app-token', '/static/../../app-token', '/etc/passwd'):
            self.assertEqual(self.request(path=path)[0], 404)
        self.assertEqual(self.request(path='/static/app.js', token=False)[0], 200)

    def test_valid_contract_and_pagination(self):
        self.assertEqual(json.loads(self.request()[2])[0]['id'], 'one')
        status, _, payload = self.request(path='/api/jobs/one/files?offset=100&limit=50&search=abc&state=failed')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload), {'items': [], 'total': 0})
        self.assertEqual(self.engine.calls[-1][2]['offset'], 100)
        for query in ('limit=1000', 'offset=-1', 'limit=oops'):
            self.assertEqual(self.request(path='/api/jobs/one/files?' + query)[0], 400)
        self.assertEqual(self.request('POST', '/api/jobs', {'source': 'url', 'destination': self.temp.name})[0], 201)
        self.assertEqual(self.request('POST', '/api/jobs', {'source': 'url', 'destination': self.temp.name, 'concurrency': True})[0], 400)
        self.assertEqual(self.request('POST', '/api/jobs/one/pause', {})[0], 200)
        self.assertEqual(self.request('POST', '/api/jobs/absent/open', {})[0], 404)

    def test_native_bridge_authenticated_and_fixed_argv(self):
        with patch('drive_downloader.server.subprocess.run') as run:
            run.return_value.returncode = 0
            run.return_value.stdout = self.temp.name + '\n'
            self.assertEqual(self.request('POST', '/api/pick-directory', {})[0], 200)
            argv = run.call_args.args[0]
            self.assertEqual(argv[0], 'zenity')
            self.assertIn('--directory', argv)
            self.assertNotIn('shell', run.call_args.kwargs)
        with patch('drive_downloader.server.shutil.which', return_value='/usr/bin/nemo'), patch('drive_downloader.server.subprocess.Popen') as popen:
            self.assertEqual(self.request('POST', '/api/jobs/one/open', {})[0], 200)
            self.assertEqual(popen.call_args.args[0], ['/usr/bin/nemo', self.temp.name])
            self.assertNotIn('shell', popen.call_args.kwargs)

    def test_content_type_and_size(self):
        self.assertEqual(self.request('POST', '/api/jobs', {}, headers={'Content-Type': 'text/plain'})[0], 415)
        self.assertEqual(self.request('POST', '/api/jobs', {'source': 'x' * 18000})[0], 413)
        self.assertEqual(self.request('OPTIONS', '/api/jobs')[0], 405)

    def test_port_collision(self):
        with self.assertRaises(OSError):
            LocalServer(self.server.server_port, self.engine, 'other-token')

    def test_token_permissions_and_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            token = write_token(root)
            self.assertEqual(read_token(root), token)
            self.assertEqual((root/'app-token').stat().st_mode & 0o777, 0o600)
            (root/'app-token').unlink()
            target = root/'untouched'
            target.write_text('safe')
            (root/'app-token').symlink_to(target)
            with self.assertRaises(OSError): write_token(root)
            self.assertEqual(target.read_text(), 'safe')

    def test_live_wal_backup_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with sqlite3.connect(root/'tasks.db') as live:
                live.execute('PRAGMA journal_mode=WAL')
                live.execute('CREATE TABLE fixture(value)')
                live.execute('INSERT INTO fixture VALUES(?)', ('negations remain intact',))
                live.commit()
                args = SimpleNamespace(data_dir=root, target=root/'backup.sqlite3')
                with patch('builtins.print'):
                    backup(args)
                with sqlite3.connect(args.target) as snapshot:
                    self.assertEqual(snapshot.execute('SELECT value FROM fixture').fetchone()[0], 'negations remain intact')
                with self.assertRaises(FileExistsError): backup(args)


if __name__ == '__main__':
    unittest.main()
