import errno
import http.client
import io
import json
import sqlite3
import tempfile
import threading
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from drive_downloader import reports
from drive_downloader.engine import Engine
from drive_downloader.providers import ProviderRegistry
from drive_downloader.report_download import ReportDownloads
from drive_downloader.server import Handler, LocalServer


class ReportsPriorityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.path = self.base / 'state.db'
        self.open_engine()
        self.sources = ['https://example.org/a?token=SIGNED_SECRET', 'https://example.org/b']
        self.batch = self.engine.create_batch(self.sources + self.sources[:1], str(self.base),
                                              name='PRIVATE_BATCH_NAME')
        self.batch_id = self.batch['batch_id']
        self.ids = list(dict.fromkeys(r['job_id'] for r in self.batch['items']))
        self.engine.db.execute("UPDATE jobs SET state='ready',index_complete=1,error='PRIVATE_JOB_ERROR'")

    def open_engine(self):
        self.engine = Engine(self.path, ProviderRegistry())
        self.queue = patch.object(self.engine, '_queue_index')
        self.queue.start()

    def tearDown(self):
        self.queue.stop()
        self.engine.close()
        self.temp.cleanup()

    def add_files(self, count=125):
        with self.engine.db.transaction() as connection:
            connection.executemany('''INSERT INTO files(job_id,source_id,path,path_key,size,bytes,state,
                resource_key,error,local_hash,verification,retired) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                [(self.ids[n % 2], f'PRIVATE_SOURCE_{n}', f'frames/á-{n:05}.exr',
                  f'frames/á-{n:05}.exr', 10, 10 if n % 3 else 2,
                  'completed' if n % 3 else 'failed', 'PRIVATE_RESOURCE_KEY',
                  'PRIVATE_FILE_ERROR ' + self.sources[0] + ' ' + str(self.base),
                  'a' * 64, 'size-only', int(n == 0)) for n in range(count)])

    def assert_private_metadata_absent(self, text):
        for secret in ('SIGNED_SECRET', 'PRIVATE_BATCH_NAME', 'PRIVATE_JOB_ERROR',
                       'PRIVATE_SOURCE_', 'PRIVATE_RESOURCE_KEY', 'PRIVATE_FILE_ERROR',
                       self.sources[0], str(self.base)):
            self.assertNotIn(secret, text)

    def test_full_jsonl_exports_all_files_once_and_preserves_local_receipt_meaning(self):
        self.add_files()
        output = b''.join(reports.batch_lines(self.path, self.batch_id))
        records = [json.loads(line) for line in output.splitlines()]
        files = [r for r in records if r['type'] == 'file']
        self.assertEqual(len(files), 125)
        self.assertEqual(len({r['id'] for r in files}), 125)
        self.assertEqual(sum(r['retired'] for r in files), 1)
        self.assertEqual(len([r for r in records if r['type'] == 'item']), 3)
        self.assertEqual(len([r for r in records if r['type'] == 'job']), 2)
        self.assertEqual(records[-1], dict(type='end', complete=True, file_count=125, job_count=2))
        self.assertIn('not publisher verification', records[0]['local_hash_meaning'])
        self.assertEqual(files[0]['local_hash'], 'a' * 64)
        self.assertEqual(files[0]['verification'], 'size-only')
        self.assertEqual(files[0]['path'], 'frames/á-00000.exr')
        self.assert_private_metadata_absent(output.decode())

    def test_snapshot_stays_consistent_when_live_database_changes_after_first_record(self):
        self.add_files(3)
        records = reports.batch_records(self.path, self.batch_id)
        self.assertEqual(next(records)['type'], 'manifest')
        self.engine.db.execute("UPDATE jobs SET state='cancelled' WHERE id=?", (self.ids[0],))
        self.engine.db.execute("UPDATE files SET state='cancelled',bytes=0")
        self.engine.db.execute('''INSERT INTO files(job_id,source_id,path,path_key,state)
            VALUES(?,?,?,?,?)''', (self.ids[0], 'later', 'later.txt', 'later.txt', 'pending'))
        remaining = list(records)
        self.assertEqual(next(r for r in remaining if r['type'] == 'job' and r['id'] == self.ids[0])['state'], 'ready')
        files = [r for r in remaining if r['type'] == 'file']
        self.assertEqual(len(files), 3)
        self.assertFalse(any(r['state'] == 'cancelled' or r['path'] == 'later.txt' for r in files))
        self.assertEqual(remaining[-1]['file_count'], 3)
        fresh = list(reports.batch_records(self.path, self.batch_id))
        self.assertEqual(fresh[-1]['file_count'], 4)
        self.assertEqual(next(r for r in fresh if r['type'] == 'job' and r['id'] == self.ids[0])['state'], 'cancelled')

    def test_early_close_and_invalid_batch_close_read_only_connection(self):
        connect = sqlite3.connect
        opened = []

        def capture(*args, **kwargs):
            self.assertIn('mode=ro', args[0])
            connection = connect(*args, **kwargs)
            opened.append(connection)
            return connection

        with patch.object(reports.sqlite3, 'connect', side_effect=capture):
            for make in (reports.batch_records, reports.batch_lines):
                generator = make(self.path, self.batch_id)
                next(generator)
                generator.close()
                with self.assertRaises(sqlite3.ProgrammingError):
                    opened[-1].execute('SELECT 1')
            with self.assertRaisesRegex(ValueError, 'Lote no encontrado'):
                next(reports.batch_records(self.path, 'missing'))
            with self.assertRaises(sqlite3.ProgrammingError):
                opened[-1].execute('SELECT 1')
        self.assertEqual(len(opened), 3)

    def report_handler(self, command, writer):
        handler = object.__new__(Handler)
        handler.server = SimpleNamespace(engine=self.engine)
        handler.command = command
        handler.wfile = SimpleNamespace(write=writer)
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.close_connection = False
        return handler

    def test_slow_batch_response_does_not_keep_the_wal_snapshot_open(self):
        self.add_files(20001)
        response = io.BytesIO()
        checkpoints = []

        def receive(block):
            if not checkpoints:
                with sqlite3.connect(self.path, timeout=0) as db:
                    db.execute("UPDATE files SET state='cancelled',bytes=0")
                    db.commit()
                    checkpoints.append(db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone())
            return response.write(block)

        handler = self.report_handler('GET', receive)
        handler.stream_batch(self.batch_id)
        handler.send_response.assert_called_once_with(200)
        self.assertFalse(handler.close_connection)
        self.assertEqual(checkpoints, [(0, 0, 0)])
        self.assertEqual(Path(str(self.path) + '-wal').stat().st_size, 0)
        stream = io.BytesIO(response.getvalue())
        payload = bytearray()
        while (length := int(stream.readline(), 16)):
            self.assertLessEqual(length, 64 * 1024)
            payload.extend(stream.read(length))
            self.assertEqual(stream.read(2), b'\r\n')
        self.assertEqual(stream.read(), b'\r\n')
        records = [json.loads(line) for line in payload.splitlines()]
        files = [record for record in records if record['type'] == 'file']
        self.assertEqual(len(files), 20001)
        self.assertEqual({record['state'] for record in files}, {'completed', 'failed'})
        self.assertEqual(records[-1], dict(type='end', complete=True, file_count=20001, job_count=2))
        self.assert_private_metadata_absent(payload.decode())

    def test_head_validates_the_batch_without_creating_a_spool(self):
        handler = self.report_handler('HEAD', Mock())
        with patch.object(reports, 'TemporaryFile', side_effect=AssertionError('HEAD staged a report')):
            handler.stream_batch(self.batch_id)
            with self.assertRaisesRegex(ValueError, 'Lote no encontrado'):
                handler.stream_batch('invalid')
        handler.send_response.assert_called_once_with(200)
        handler.wfile.write.assert_not_called()

    def test_ticket_route_delivers_the_existing_complete_report(self):
        self.add_files()
        tickets = ReportDownloads()
        path, cookie = tickets.issue(self.batch_id)
        transport = io.BytesIO()
        handler = self.report_handler('GET', transport.write)
        handler.path = path
        handler.server.report_downloads = tickets
        handler.server.expected_host = '127.0.0.1:18789'
        handler.server.expected_origin = 'http://' + handler.server.expected_host
        handler.headers = Message()
        handler.headers['Host'] = handler.server.expected_host
        handler.headers['Cookie'] = cookie.split(';', 1)[0]
        handler.do_GET()
        handler.send_response.assert_called_once_with(200)
        _, payload = transport.getvalue().split(b'\r\n', 1)
        records = [json.loads(line) for line in payload.split(b'\r\n', 1)[0].splitlines()]
        self.assertEqual(records[0]['batch_id'], self.batch_id)
        self.assertEqual(records[-1], dict(type='end', complete=True, file_count=125, job_count=2))
        self.assert_private_metadata_absent(payload.decode())

    def test_disconnect_closes_the_private_report(self):
        self.add_files()
        spool = tempfile.TemporaryFile(mode='w+b', dir=self.path.parent)
        handler = self.report_handler('GET', Mock(side_effect=BrokenPipeError))
        with patch.object(reports, 'TemporaryFile', return_value=spool):
            handler.stream_batch(self.batch_id)
        self.assertTrue(spool.closed and handler.close_connection)
        handler.send_response.assert_called_once_with(200)
        handler.wfile.write.assert_called_once()

    def test_staging_failure_closes_snapshot_before_sending_headers(self):
        class FullFile(io.BytesIO):
            def write(self, data):
                raise OSError(errno.ENOSPC, 'fixture capacity exhausted')

        spool = FullFile()
        handler = self.report_handler('GET', Mock())
        with patch.object(reports, 'TemporaryFile', return_value=spool):
            with self.assertRaises(OSError) as failure:
                handler.stream_batch(self.batch_id)
        self.assertEqual(failure.exception.errno, errno.ENOSPC)
        self.assertTrue(spool.closed)
        handler.send_response.assert_not_called()
        handler.wfile.write.assert_not_called()
        with sqlite3.connect(self.path, timeout=0) as db:
            self.assertEqual(db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone(), (0, 0, 0))

    def test_priority_validation_and_persistence_preserve_transfer_state(self):
        for invalid in (-1, 11, True, False, 1.5, '5', None):
            with self.subTest(priority=invalid), self.assertRaises(ValueError):
                self.engine.set_priority(self.ids[0], invalid)
        with self.assertRaisesRegex(ValueError, 'Proyecto no encontrado'):
            self.engine.set_priority('missing', 5)
        self.assertEqual(self.engine.db.rows('SELECT * FROM job_policy'), [])
        self.assertEqual(self.engine.set_priority(self.ids[0], 10), {'id': self.ids[0], 'priority': 10})
        self.engine.set_priority(self.ids[1], 0)
        self.assertTrue(all(self.engine.get(ident)['state'] == 'ready' for ident in self.ids))
        self.queue.stop()
        self.engine.close()
        self.open_engine()
        priorities = {j['id']: j['priority'] for j in self.engine.jobs()}
        self.assertEqual(priorities, dict(zip(self.ids, (10, 0))))
        self.assertEqual(self.engine.get(self.ids[0])['state'], 'ready')

    def test_priority_order_and_aging_admit_waiting_zero_before_continuously_served_ten(self):
        low, high = self.ids
        self.engine.db.execute("UPDATE jobs SET state='running',created=100")
        with patch('drive_downloader.engine.time.time', return_value=1000):
            self.engine.set_priority(low, 0)
            self.engine.set_priority(high, 10)
            self.assertEqual([j['id'] for j in self.engine._scheduled_jobs()], [high, low])
        with patch('drive_downloader.engine.time.time', return_value=1301):
            self.engine.db.execute('UPDATE job_policy SET last_scheduled=? WHERE job_id=?', (1301, high))
            self.assertEqual([j['id'] for j in self.engine._scheduled_jobs()], [low, high])
        self.engine.db.execute("UPDATE jobs SET state='paused' WHERE id=?", (low,))
        self.assertEqual([j['id'] for j in self.engine._scheduled_jobs()], [high])

    def test_local_http_exports_authenticated_chunked_jsonl_and_head_has_no_body(self):
        self.add_files()
        server = LocalServer(0, self.engine, 'test-secret')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
        path = f'/api/batches/{self.batch_id}/export'
        try:
            connection.request('GET', path)
            response = connection.getresponse()
            self.assertEqual(response.status, 401)
            response.read()
            headers = {'X-App-Token': 'test-secret'}
            connection.request('HEAD', path, headers=headers)
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader('Content-Type'), 'application/x-ndjson; charset=utf-8')
            self.assertEqual(response.getheader('Transfer-Encoding'), 'chunked')
            self.assertEqual(response.read(), b'')
            # Reuse the socket to detect any body bytes incorrectly sent for HEAD.
            connection.request('GET', path, headers=headers)
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader('Cache-Control'), 'no-store')
            self.assertIn('attachment;', response.getheader('Content-Disposition'))
            payload = response.read()
            records = [json.loads(line) for line in payload.splitlines()]
            self.assertEqual(records[-1]['file_count'], 125)
            self.assertTrue(records[-1]['complete'])
            self.assert_private_metadata_absent(payload.decode())
            connection.request('GET', '/api/batches/missing/export', headers=headers)
            response = connection.getresponse()
            self.assertEqual(response.status, 400)
            self.assertIsNone(response.getheader('Transfer-Encoding'))
            self.assertIn('Lote no encontrado', json.loads(response.read())['error'])
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            thread.join(3)

    def test_local_http_group_and_priority_endpoints_use_explicit_authenticated_actions(self):
        server = LocalServer(0, self.engine, 'test-secret')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(method, path, body=None, authenticated=True):
            connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            headers = {'Content-Type': 'application/json'}
            if authenticated:
                headers['X-App-Token'] = 'test-secret'
            try:
                connection.request(method, path, None if body is None else json.dumps(body), headers)
                response = connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                connection.close()

        try:
            prefix = f'/api/batches/{self.batch_id}'
            self.assertEqual(request('POST', prefix + '/cancel', {}, False)[0], 401)
            self.assertTrue(all(self.engine.get(ident)['state'] == 'ready' for ident in self.ids))
            self.assertEqual(request('GET', '/api/batches')[0], 200)
            self.assertEqual(request('GET', prefix)[1]['batch_id'], self.batch_id)
            self.assertEqual(request('GET', prefix + '/report')[1]['report_type'], 'batch_summary')
            status, result = request('POST', prefix + '/pause', {})
            self.assertEqual(status, 200)
            self.assertEqual(len(result['items']), 2)
            self.assertTrue(all(self.engine.get(ident)['state'] == 'paused' for ident in self.ids))
            status, result = request('POST', prefix + '/retry-creation', {})
            self.assertEqual(status, 200)
            self.assertEqual(result['created_count'], 0)
            self.assertTrue(all(self.engine.get(ident)['state'] == 'paused' for ident in self.ids))
            priority_path = f'/api/jobs/{self.ids[0]}/priority'
            self.assertEqual(request('POST', priority_path, {'priority': True})[0], 400)
            self.assertEqual(request('POST', priority_path, {'priority': 8})[1]['priority'], 8)
            self.assertEqual(self.engine.get(self.ids[0])['state'], 'paused')
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)


if __name__ == '__main__':
    unittest.main()
