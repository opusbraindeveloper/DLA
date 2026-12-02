"""End-to-end transfer tests use real streamed responses from a loopback server.

These fixtures verify protocol/recovery behavior; they are not Google validation.
"""
import hashlib
import json
import os
import socket
import tempfile
import threading
import time
import tracemalloc
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import requests

from drive_downloader.engine import Engine, TransferError


ROOT_ID = 'root_1234567890123456789012'
PAYLOAD = b'EXR-frame-data\x00' * 45000


def entry(ident='file_123456789012345678901', name='frame.exr', body=PAYLOAD, **overrides):
    return dict(id=ident, name=name, kind='file', size=len(body), md5=hashlib.md5(body).hexdigest(),
                resource_key=None, **overrides)


def wait_for(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.01)
    raise AssertionError('Timed out waiting for expected state')


class TransferServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(('127.0.0.1', 0), TransferHandler)
        self.payloads = {}
        self.modes = {}
        self.requests_seen = []
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()
        self.request_started = threading.Event()

    def handle_error(self, request, client_address):
        # Closing an intentionally rejected partial response can reset keepalive.
        import sys
        if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            super().handle_error(request, client_address)


class TransferHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def do_GET(self):
        server = self.server
        ident = parse_qs(urlsplit(self.path).query)['id'][0]
        body = server.payloads.get(ident, PAYLOAD)
        mode = server.modes.get(ident, 'normal')
        with server.lock:
            server.requests_seen.append((ident, dict(self.headers)))
            server.active += 1
            server.max_active = max(server.max_active, server.active)
        server.request_started.set()
        try:
            if mode in ('403', '404', '410', '429', '503'):
                self.send_response(int(mode))
                self.send_header('Content-Length', '0')
                self.send_header('Retry-After', '1')
                self.end_headers()
                return
            offset = 0
            if self.headers.get('Range') and mode != 'ignore-range':
                offset = int(self.headers['Range'].removeprefix('bytes=').removesuffix('-'))
            if mode == 'range416' and offset:
                self.send_response(416)
                self.send_header('Content-Range', f'bytes */{len(body)}')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            status = 206 if offset else 200
            self.send_response(status)
            self.send_header('ETag', '"v2"' if mode == 'changed-etag' else '"v1"')
            self.send_header('Content-Type', 'text/html' if mode in ('html', 'html-attachment') else 'application/octet-stream')
            if mode == 'html-attachment':
                self.send_header('Content-Disposition', 'attachment; filename="index.html"')
            if status == 206:
                start = offset + 1 if mode == 'bad-range' else offset
                self.send_header('Content-Range', f'bytes {start}-{len(body)-1}/{len(body)}')
            outgoing = body[offset:]
            self.send_header('Content-Length', str(len(outgoing)))
            self.end_headers()
            if mode == 'interrupted':
                self.wfile.write(outgoing[:len(outgoing)//2])
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            for start in range(0, len(outgoing), 65536):
                if mode == 'slow':
                    time.sleep(.02)
                self.wfile.write(outgoing[start:start+65536])
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with server.lock:
                server.active -= 1


class FakeProvider:
    def __init__(self, server, entries, complete=True):
        self.server = server
        self.entries = entries
        self.complete = complete
        self.source_error = None

    def parse(self, source):
        return {'id': ROOT_ID, 'resource_key': 'root-key'}

    def list_folder(self, folder_id, resource_key=None):
        if self.source_error:
            raise self.source_error
        return {'name': 'Fixture', 'entries': self.entries if folder_id == ROOT_ID else [],
                'complete': self.complete, 'warning': 'Synthetic listing; no Google request'}

    def open_file(self, file_id, resource_key=None, headers=None):
        port = self.server.server_address[1]
        return requests.get(f'http://127.0.0.1:{port}/file?id={file_id}', headers=headers,
                            stream=True, timeout=(2, 4))


class EngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = TransferServer()
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join(timeout=3)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.server.payloads.clear()
        self.server.modes.clear()
        self.server.requests_seen.clear()
        self.server.max_active = 0
        self.server.request_started.clear()
        self.provider = FakeProvider(self.server, [entry()])
        self.engine = Engine(self.base / 'state.sqlite', self.provider)

    def tearDown(self):
        self.engine.close()
        self.temp.cleanup()

    def create_job(self):
        job = self.engine.create(ROOT_ID, str(self.base), auto_start=False, reuse=False)
        wait_for(lambda: self.engine.get(job['id'])['state'] != 'indexing', timeout=45)
        return self.engine.get(job['id'])

    def prepare_transfer(self, job=None, *, prefix=None, attempts=1):
        job = job or self.create_job()
        self.assertEqual(job['state'], 'ready')
        self.engine.action(job['id'], 'start')
        file = self.engine.db.rows('SELECT * FROM files WHERE job_id=? ORDER BY id LIMIT 1', (job['id'],))[0]
        if prefix is not None:
            path = Path(job['destination']) / f'.gdd-{file["id"]}.part'
            path.write_bytes(prefix)
            self.engine.db.execute('UPDATE files SET bytes=?,etag=?,prefix_hash=? WHERE id=?',
                                   (len(prefix), '"v1"', hashlib.sha256(prefix).hexdigest(), file['id']))
        self.engine.db.execute("UPDATE files SET state='downloading',attempts=? WHERE id=?", (attempts, file['id']))
        file = self.engine.db.rows('SELECT * FROM files WHERE id=?', (file['id'],))[0]
        self.engine.active[file['id']] = dict(job_id=job['id'], bytes=file['bytes'], size=file['size'], speed=0)
        return self.engine.get(job['id']), file

    def row(self, file):
        return self.engine.db.rows('SELECT * FROM files WHERE id=?', (file['id'],))[0]

    def test_transfer_hash_publication_and_statistics(self):
        job, file = self.prepare_transfer()
        self.engine._worker(job, file)
        final = Path(job['destination']) / file['path']
        self.assertEqual(final.read_bytes(), PAYLOAD)
        record = self.row(file)
        self.assertEqual((record['state'], record['verification']), ('completed', 'source-md5'))
        self.assertEqual(record['local_hash'], hashlib.sha256(PAYLOAD).hexdigest())
        self.assertFalse(list(final.parent.glob('.gdd-*.part')))
        self.assertEqual(self.engine.jobs()[0]['network_bytes_session'], len(PAYLOAD))

    def test_resume_validated_prefix_uses_206_and_only_remaining_network_bytes(self):
        prefix = PAYLOAD[:300000]
        job, file = self.prepare_transfer(prefix=prefix)
        self.engine._worker(job, file)
        self.assertEqual(self.row(file)['state'], 'completed')
        self.assertEqual((Path(job['destination']) / file['path']).read_bytes(), PAYLOAD)
        headers = self.server.requests_seen[-1][1]
        self.assertEqual(headers['Range'], f'bytes={len(prefix)}-')
        self.assertEqual(headers['If-Range'], '"v1"')
        self.assertEqual(self.engine.network[job['id']], len(PAYLOAD)-len(prefix))

    def test_ignored_range_restarts_without_appending(self):
        self.server.modes[self.provider.entries[0]['id']] = 'ignore-range'
        job, file = self.prepare_transfer(prefix=PAYLOAD[:100000])
        self.engine._worker(job, file)
        self.assertEqual(self.row(file)['state'], 'completed')
        self.assertEqual((Path(job['destination']) / file['path']).read_bytes(), PAYLOAD)

    def test_416_and_changed_remote_identity_reset_partial(self):
        for mode in ('range416', 'changed-etag'):
            with self.subTest(mode=mode):
                self.server.modes[self.provider.entries[0]['id']] = mode
                job, file = self.prepare_transfer(prefix=PAYLOAD[:100000])
                self.engine._worker(job, file)
                record = self.row(file)
                self.assertEqual((record['state'], record['bytes'], record['etag']), ('pending', 0, None))
                self.assertFalse((Path(job['destination']) / file['path']).exists())
                self.assertEqual((Path(job['destination']) / f'.gdd-{file["id"]}.part').stat().st_size, 0)

    def test_stale_or_corrupt_prefix_restarts_without_range(self):
        for corrupt in ('hash', 'length', 'weak-etag'):
            with self.subTest(corrupt=corrupt):
                job, file = self.prepare_transfer(prefix=PAYLOAD[:100000])
                if corrupt == 'hash':
                    self.engine.db.execute('UPDATE files SET prefix_hash=? WHERE id=?', ('bad', file['id']))
                elif corrupt == 'length':
                    self.engine.db.execute('UPDATE files SET bytes=1 WHERE id=?', (file['id'],))
                else:
                    self.engine.db.execute('UPDATE files SET etag=? WHERE id=?', ('W/"v1"', file['id']))
                file = self.row(file)
                self.engine._worker(job, file)
                self.assertEqual(self.row(file)['state'], 'completed')
                self.assertNotIn('Range', self.server.requests_seen[-1][1])

    def test_bad_range_rejected_without_publication(self):
        self.server.modes[self.provider.entries[0]['id']] = 'bad-range'
        job, file = self.prepare_transfer(prefix=PAYLOAD[:100000])
        self.engine._worker(job, file)
        self.assertEqual(self.row(file)['state'], 'failed')
        self.assertFalse((Path(job['destination']) / file['path']).exists())

    def test_interruption_checkpoints_and_never_publishes(self):
        self.server.modes[self.provider.entries[0]['id']] = 'interrupted'
        job, file = self.prepare_transfer()
        self.engine._worker(job, file)
        record = self.row(file)
        self.assertEqual(record['state'], 'pending')
        self.assertGreater(record['bytes'], 0)
        part = Path(job['destination']) / f'.gdd-{file["id"]}.part'
        self.assertEqual(record['prefix_hash'], hashlib.sha256(part.read_bytes()).hexdigest())
        self.assertFalse((Path(job['destination']) / file['path']).exists())

    def test_manifest_length_mismatch_and_html_fail_visibly(self):
        for mode in ('wrong-length', 'html'):
            with self.subTest(mode=mode):
                job, file = self.prepare_transfer()
                if mode == 'wrong-length':
                    self.engine.db.execute('UPDATE files SET size=1 WHERE id=?', (file['id'],))
                    file = self.row(file)
                else:
                    self.server.modes[file['source_id']] = 'html'
                self.engine._worker(job, file)
                self.assertEqual(self.row(file)['state'], 'failed')
                self.assertFalse((Path(job['destination']) / file['path']).exists())

    def test_hash_mismatch_resets_and_retries_are_bounded(self):
        job, file = self.prepare_transfer(attempts=6)
        self.engine.db.execute('UPDATE files SET md5=? WHERE id=?', ('0' * 32, file['id']))
        self.engine._worker(job, self.row(file))
        record = self.row(file)
        self.assertEqual((record['state'], record['bytes'], record['etag']), ('failed', 0, None))
        self.assertIn('MD5', record['error'])
        self.assertFalse((Path(job['destination']) / file['path']).exists())

    def test_429_503_backoff_survives_attempt_limit(self):
        for status in ('429', '503'):
            for attempts in (1, 6):
                with self.subTest(status=status, attempts=attempts):
                    # Independent policy cases: previous case's provider-wide wait
                    # now intentionally also blocks discovery of newly created jobs.
                    self.engine.db.execute("DELETE FROM recovery WHERE key='provider_retry_at'")
                    self.server.modes[self.provider.entries[0]['id']] = status
                    job, file = self.prepare_transfer(attempts=attempts)
                    before = time.time()
                    self.engine._worker(job, file)
                    record = self.row(file)
                    self.assertEqual(record['state'], 'pending')
                    self.assertGreater(record['next_attempt'], before)
                    self.assertFalse((Path(job['destination']) / file['path']).exists())
        self.assertGreater(self.engine._provider_wait_until(), time.time())

    def test_quota_wait_is_persistent_and_blocks_other_requests(self):
        from drive_downloader.provider import ProviderTemporaryError
        from unittest.mock import patch
        job, file = self.prepare_transfer(attempts=10000)
        with patch.object(self.provider, 'open_file', side_effect=ProviderTemporaryError('Cuota temporal')):
            self.engine._worker(job, file)
        self.assertEqual(self.row(file)['state'], 'pending')
        until = self.engine._provider_wait_until()
        self.assertGreaterEqual(until, time.time() + 3590)
        self.engine.close()
        self.engine = Engine(self.base / 'state.sqlite', self.provider)
        self.assertEqual(self.engine._provider_wait_until(), until)
        self.engine.start()
        time.sleep(.15)
        self.assertEqual(len(self.server.requests_seen), 0)
        self.assertEqual(self.engine.get(job['id'])['state'], 'running')
        self.engine.db.execute("UPDATE recovery SET value=0")
        self.engine.db.execute("UPDATE files SET next_attempt=0")
        self.engine.wake.set()
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'completed')
        self.assertEqual((Path(job['destination']) / file['path']).read_bytes(), PAYLOAD)

    def test_manual_pause_and_cancel_survive_restart(self):
        for action, expected in [('pause', 'paused'), ('cancel', 'cancelled')]:
            prefix = PAYLOAD[:100000]
            job, file = self.prepare_transfer(prefix=prefix)
            part = Path(job['destination']) / f'.gdd-{file["id"]}.part'
            before = (part.stat().st_ino, part.read_bytes(), self.row(file)['prefix_hash'])
            self.engine.action(job['id'], action)
            self.engine.close()
            self.engine = Engine(self.base / 'state.sqlite', self.provider)
            self.assertEqual(self.engine.get(job['id'])['state'], expected)
            self.assertEqual((part.stat().st_ino, part.read_bytes(), self.row(file)['prefix_hash']), before)
            # Repeating the saved intent after reopening is idempotent and must
            # not schedule a transfer or discard its independently hashed prefix.
            self.engine.action(job['id'], action)
            self.engine.close()
            self.engine = Engine(self.base / 'state.sqlite', self.provider)
            self.assertEqual(self.engine.get(job['id'])['state'], expected)
            self.assertEqual((part.stat().st_ino, part.read_bytes(), self.row(file)['prefix_hash']), before)
        scheduler_pass = threading.Event()
        original_sample = self.engine._sample
        def observed_sample():
            original_sample()
            scheduler_pass.set()
        self.engine._sample = observed_sample
        self.engine.start()
        self.engine.wake.set()
        self.assertTrue(scheduler_pass.wait(2), 'scheduler did not complete an observable pass')
        self.assertEqual(len(self.server.requests_seen), 0)

    def test_http_404_fails_safely_with_persisted_diagnostic(self):
        job, file = self.prepare_transfer()
        self.server.modes[file['source_id']] = '404'
        self.engine._worker(job, file)
        record = self.row(file)
        self.assertEqual(record['state'], 'failed')
        self.assertEqual(record['bytes'], 0)
        self.assertFalse((Path(job['destination']) / file['path']).exists())
        self.engine.close()
        self.engine = Engine(self.base / 'state.sqlite', self.provider)
        public = self.engine.files(job['id'])['items'][0]
        self.assertEqual(public['error_code'], 'transfer_http_denied')
        self.assertIn('404', public['error_translations']['en'])

    def test_long_retry_after_is_not_shortened(self):
        from unittest.mock import patch
        job, file = self.prepare_transfer()
        before = time.time()
        with patch.object(self.engine, '_transfer', side_effect=TransferError('Rate limit', True, 86400, True)):
            self.engine._worker(job, file)
        self.assertGreaterEqual(self.engine._provider_wait_until(), before + 86400)

    def test_existing_destination_preserved(self):
        job, file = self.prepare_transfer()
        final = Path(job['destination']) / file['path']
        final.write_bytes(b'user-original')
        self.engine._worker(job, file)
        self.assertEqual(final.read_bytes(), b'user-original')
        self.assertEqual(self.row(file)['state'], 'failed')
        self.assertEqual(self.server.requests_seen, [])

    def test_existing_fifo_does_not_block_worker(self):
        job, file = self.prepare_transfer()
        final = Path(job['destination']) / file['path']
        os.mkfifo(final)
        worker = threading.Thread(target=self.engine._worker, args=(job, file), daemon=True)
        worker.start()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive(), 'opening a pre-existing FIFO must never block')
        self.assertEqual(self.row(file)['state'], 'failed')
        self.assertEqual(self.server.requests_seen, [])

    def test_crash_after_publication_recovers_without_network_or_overwrite(self):
        job, file = self.prepare_transfer(prefix=PAYLOAD)
        destination = Path(job['destination'])
        part = destination / f'.gdd-{file["id"]}.part'
        final = destination / file['path']
        self.engine.db.execute('UPDATE files SET local_hash=?,verification=? WHERE id=?',
                               (hashlib.sha256(PAYLOAD).hexdigest(), 'source-md5', file['id']))
        os.link(part, final)
        self.assertEqual(part.stat().st_nlink, 2)
        self.engine._worker(job, self.row(file))
        self.assertEqual(self.row(file)['state'], 'completed')
        self.assertEqual(final.read_bytes(), PAYLOAD)
        self.assertEqual(self.server.requests_seen, [])

    def test_crash_after_rename_recovers_without_network(self):
        from drive_downloader.storage import publish_noreplace
        job, file = self.prepare_transfer(prefix=PAYLOAD)
        destination = Path(job['destination'])
        self.engine.db.execute('UPDATE files SET local_hash=?,verification=? WHERE id=?',
                               (hashlib.sha256(PAYLOAD).hexdigest(), 'source-md5', file['id']))
        parent = os.open(destination, os.O_RDONLY | os.O_DIRECTORY)
        try:
            self.assertTrue(publish_noreplace(parent, f'.gdd-{file["id"]}.part', file['path']))
        finally:
            os.close(parent)
        self.engine._worker(job, self.row(file))
        self.assertEqual(self.row(file)['state'], 'completed')
        self.assertEqual((destination / file['path']).read_bytes(), PAYLOAD)
        self.assertEqual(self.server.requests_seen, [])

    def test_legitimate_html_attachment_is_downloaded(self):
        body = b'<!doctype html><html><body>User website source</body></html>'
        self.provider.entries = [entry(name='index.html', body=body)]
        ident = self.provider.entries[0]['id']
        self.server.payloads[ident] = body
        self.server.modes[ident] = 'html-attachment'
        job, file = self.prepare_transfer()
        self.engine._worker(job, file)
        self.assertEqual(self.row(file)['state'], 'completed')
        self.assertEqual((Path(job['destination']) / file['path']).read_bytes(), body)

    def test_disguised_html_error_is_not_published(self):
        body = b'<html><body>Permission denied</body></html>'
        self.provider.entries = [entry(body=body)]
        self.server.payloads[self.provider.entries[0]['id']] = body
        job, file = self.prepare_transfer()
        self.engine._worker(job, file)
        self.assertEqual(self.row(file)['state'], 'failed')
        self.assertFalse((Path(job['destination']) / file['path']).exists())

    def test_symlink_temporary_file_preserves_target(self):
        job, file = self.prepare_transfer()
        victim = self.base / 'outside'
        victim.write_bytes(b'user-original')
        (Path(job['destination']) / f'.gdd-{file["id"]}.part').symlink_to(victim)
        self.engine._worker(job, file)
        self.assertEqual(victim.read_bytes(), b'user-original')
        self.assertEqual(self.engine.get(job['id'])['state'], 'paused')

    def test_pause_and_cancel_in_flight(self):
        for action in ('pause', 'cancel'):
            with self.subTest(action=action):
                self.server.request_started.clear()
                self.server.modes[self.provider.entries[0]['id']] = 'slow'
                job, file = self.prepare_transfer()
                worker = threading.Thread(target=self.engine._worker, args=(job, file))
                worker.start()
                self.assertTrue(self.server.request_started.wait(3))
                self.engine.action(job['id'], action)
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())
                self.assertEqual(self.row(file)['state'], 'pending' if action == 'pause' else 'cancelled')
                self.assertFalse((Path(job['destination']) / file['path']).exists())

    def test_source_errors_and_incomplete_listing_fail_without_download(self):
        for incomplete in (True, False):
            with self.subTest(incomplete=incomplete):
                self.provider.complete = not incomplete
                self.provider.source_error = None if incomplete else RuntimeError('permission denied fixture')
                job = self.create_job()
                self.assertEqual(job['state'], 'failed')
                self.assertFalse(job['index_complete'])
                self.assertTrue(job['error'])
        self.assertEqual(self.server.requests_seen, [])

    def test_index_names_cycles_duplicates_and_unsupported_are_explicit(self):
        self.provider.entries = [entry(name='../../plate.exr'), entry('second_12345678901234567890', name='.._.._plate.exr'),
                                 dict(id=ROOT_ID, name='cycle', kind='folder'),
                                 dict(id='doc_1234567890123456789012', name='Notes', kind='unsupported')]
        job = self.create_job()
        self.assertEqual(job['state'], 'ready')
        files = self.engine.db.rows('SELECT * FROM files WHERE job_id=?', (job['id'],))
        self.assertEqual(len(files), 3)
        self.assertEqual(len({row['path_key'] for row in files}), 3)
        self.assertEqual(sum(row['state'] == 'skipped' for row in files), 1)
        for row in files:
            self.assertNotIn('/', row['path'])
        self.assertEqual(len(self.engine.db.rows('SELECT * FROM folders WHERE job_id=?', (job['id'],))), 1)

    def test_real_source_name_cannot_collide_with_generated_suffix(self):
        duplicate_id = 'duplicate_12345678901234567'
        generated = 'same.exr~' + hashlib.sha256(duplicate_id.encode()).hexdigest()[:10]
        self.provider.entries = [entry('literal_123456789012345678', generated),
                                 entry('original_12345678901234567', 'same.exr'),
                                 entry(duplicate_id, 'same.exr')]
        job = self.create_job()
        self.assertEqual(job['state'], 'ready', job.get('error'))
        files = self.engine.db.rows('SELECT path_key FROM files WHERE job_id=?', (job['id'],))
        self.assertEqual(len(files), 3)
        self.assertEqual(len({row['path_key'] for row in files}), 3)

    def test_restart_recovers_active_state_then_validated_partial(self):
        job, file = self.prepare_transfer(prefix=PAYLOAD[:100000])
        self.engine.close()
        # Emulate database states left by a process crash, without killing tests.
        import sqlite3
        with sqlite3.connect(self.base / 'state.sqlite') as connection:
            connection.execute("UPDATE jobs SET state='running' WHERE id=?", (job['id'],))
            connection.execute("UPDATE files SET state='downloading' WHERE id=?", (file['id'],))
        self.engine = Engine(self.base / 'state.sqlite', self.provider)
        self.assertEqual(self.engine.get(job['id'])['state'], 'running')
        self.assertEqual(self.row(file)['state'], 'pending')
        self.engine.start()
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'completed')
        self.assertEqual((Path(job['destination']) / file['path']).read_bytes(), PAYLOAD)
        self.assertEqual(self.server.requests_seen[-1][1]['Range'], 'bytes=100000-')

    def test_parallel_actual_200_tiny_files_and_stats(self):
        tiny = b'EXR\0' * 64
        self.provider.entries = [entry(f'tiny_{i:024d}', f'{i:04d}.exr', tiny) for i in range(200)]
        self.server.payloads.update({item['id']: tiny for item in self.provider.entries})
        job = self.create_job()
        started = time.monotonic()
        self.engine.start()
        self.engine.action(job['id'], 'start')
        wait_for(lambda: self.engine.get(job['id'])['state'] in ('completed', 'failed'), timeout=45)
        duration = time.monotonic() - started
        stats = self.engine.jobs()[0]
        self.assertEqual(stats['state'], 'completed')
        self.assertEqual(stats['completed_files'], 200)
        self.assertEqual(stats['completed_bytes'], 200 * len(tiny))
        self.assertEqual(stats['network_bytes_session'], 200 * len(tiny))
        self.assertEqual(len(list(Path(job['destination']).glob('*.exr'))), 200)
        print('BENCHMARK tiny-transfer', json.dumps({'files': 200, 'bytes': 200 * len(tiny),
                                                     'seconds': round(duration, 3), 'concurrency': 4}))

    def test_parallel_connections_actually_overlap(self):
        self.provider.entries = [entry(f'overlap_{i:024d}', f'{i}.exr') for i in range(8)]
        self.server.modes.update({item['id']: 'slow' for item in self.provider.entries})
        job = self.create_job()
        self.engine.start()
        self.engine.action(job['id'], 'start')
        wait_for(lambda: self.engine.get(job['id'])['state'] == 'completed', timeout=15)
        self.assertGreaterEqual(self.server.max_active, 2)
        self.assertLessEqual(self.server.max_active, 4)

    def test_20001_manifest_is_durable_and_paginated(self):
        count = 20001
        self.provider.entries = [entry(f'scale_{i:024d}', f'{i:06d}.exr', b'x') for i in range(count)]
        started = time.monotonic()
        tracemalloc.start()
        try:
            job = self.create_job()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        duration = time.monotonic() - started
        self.assertEqual(job['state'], 'ready')
        self.assertEqual(self.engine.files(job['id'], offset=19990, limit=100)['total'], count)
        self.assertEqual(len(self.engine.files(job['id'], offset=19990, limit=100)['items']), 11)
        self.assertEqual(len(self.engine.files(job['id'], limit=100000)['items']), 100)
        self.assertLess(peak, 160 * 1024 * 1024)
        self.assertLess(duration, 45)
        print('BENCHMARK index', json.dumps({'files': count, 'seconds': round(duration, 3),
                                           'python_peak_mib': round(peak / 1024**2, 2),
                                           'scope': 'synthetic listing; no Google network'}))


if __name__ == '__main__':
    unittest.main()
