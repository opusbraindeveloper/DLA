import errno
import hashlib
import json
import os
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from drive_downloader.engine import Engine
from drive_downloader.storage import publish_noreplace
from drive_downloader.errors import AppError
from drive_downloader.provider import Provider
from drive_downloader.providers import ProviderRegistry
from drive_downloader.plans import DownloadPlan
from drive_downloader.server import Handler
from tests.test_google_drive_api import CHILD, FILE, ROOT, response, wait_for_job


PAYLOAD = b'original bytes'
CHANGED = b'modified bytes'
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()


class MemoryDrive(Provider):
    def __init__(self, nested):
        self.nested = nested

    def list_folder(self, folder_id, resource_key=None):
        if self.nested and folder_id == ROOT:
            return {'name': 'Transfer fixture', 'complete': True, 'entries': [
                {'id': CHILD, 'kind': 'folder', 'name': 'nested'},
            ]}
        return {'name': 'Transfer fixture', 'complete': True, 'entries': [
            {'id': FILE, 'kind': 'file', 'name': 'data.bin', 'size': len(PAYLOAD),
             'source_sha256': DIGEST},
        ]}


class TransferIntegrityTests(unittest.TestCase):
    @contextmanager
    def prepare(self, root, *, nested=False):
        drive = MemoryDrive(nested)
        engine = Engine(root / 'tasks.db', ProviderRegistry(drive=drive))
        try:
            job = engine.create(ROOT, str(root))
            wait_for_job(engine, job, 'ready')
            engine.action(job['id'], 'start')
            job = engine.get(job['id'])
            file = engine.db.rows('SELECT * FROM files WHERE job_id=?', (job['id'],))[0]
            final = Path(job['destination']) / file['path']
            part = final.with_name(f'.gdd-{file["id"]}.part')
            yield engine, drive, job, file, final, part
        finally:
            engine.close()

    def _published_receipt(self, engine, file):
        engine.db.execute("UPDATE files SET local_hash=?,verification='source-sha256' WHERE id=?",
                          (DIGEST, file['id']))
        return engine.db.rows('SELECT * FROM files WHERE id=?', (file['id'],))[0]

    def _failure(self, engine, file, code):
        state = engine.db.rows('SELECT state FROM files WHERE id=?', (file['id'],))[0]['state']
        self.assertEqual(state, 'failed')
        diagnostic = engine.db.rows("SELECT code FROM diagnostic_records WHERE table_name='files' AND row_id=?",
                                    (file['id'],))
        self.assertEqual(diagnostic, [{'code': code}])

    def test_library_verify_keeps_unchanged_project_completed_and_queues_changed_version(self):
        with tempfile.TemporaryDirectory() as directory, self.prepare(Path(directory)) as fixture:
            engine, drive, job, item, original, _ = fixture
            job_id = job['id']
            engine.active[item['id']] = {'job_id': job_id, 'bytes': 0, 'speed': 0}
            with patch.object(drive, 'open_file', return_value=response(PAYLOAD)):
                engine._worker(job, item)
            engine._settle_idle_job(engine.get(job_id))

            def verify(payload, etag, expected):
                submit = engine.index_pool.submit
                futures = []

                def capture(*args, **kwargs):
                    future = submit(*args, **kwargs)
                    futures.append(future)
                    return future

                with (patch.object(drive, 'open_file', return_value=response(payload, headers={'ETag': etag})),
                      patch.object(engine.index_pool, 'submit', side_effect=capture)):
                    engine.action(job_id, 'verify')
                    completed, = futures
                    completed.result(timeout=3)
                self.assertEqual(engine.get(job_id)['state'], expected)

            verify(PAYLOAD, '"current"', 'completed')
            row = engine.db.rows('SELECT id,state,source_status FROM files WHERE job_id=?', (job_id,))
            self.assertEqual(row, [{'id': item['id'], 'state': 'completed', 'source_status': 'unchanged'}])
            self.assertEqual(engine.jobs()[0]['redownload_version'], str(item['id']))

            # Historical rows can contain a validator that is not an entity-tag.
            engine.db.execute('UPDATE files SET etag=? WHERE id=?', ('malformed', item['id']))
            verify(CHANGED, 'malformed', 'ready')
            rows = engine.db.rows('SELECT path,state,retired FROM files WHERE job_id=? ORDER BY id', (job_id,))
            self.assertEqual(rows, [{'path': 'data.bin', 'state': 'completed', 'retired': 1},
                                    {'path': 'data~v1.bin', 'state': 'pending', 'retired': 0}])
            self.assertEqual(original.read_bytes(), PAYLOAD)

    def test_library_redownload_queues_safe_new_copy_via_authenticated_api(self):
        with tempfile.TemporaryDirectory() as directory, self.prepare(Path(directory), nested=True) as fixture:
            engine, drive, job, item, old_path, _ = fixture
            engine.active[item['id']] = {'job_id': job['id'], 'bytes': 0, 'size': len(PAYLOAD), 'speed': 0}
            with patch.object(drive, 'open_file', return_value=response(PAYLOAD)):
                engine._worker(job, item)
            engine._settle_idle_job(engine.get(job['id']))
            version = engine.jobs()[0]['redownload_version']
            self.assertEqual(version, str(item['id']))
            old_path.write_bytes(CHANGED)
            engine.db.execute("""INSERT INTO files(job_id,source_id,path,path_key,state,selected)
                                 VALUES(?,?,?,?,'completed',0)""",
                              (job['id'], 'excluded', 'excluded.bin', 'excluded.bin'))

            service = SimpleNamespace(engine=engine, token='fixture-token', expected_host='127.0.0.1:18789',
                                      expected_origin='http://127.0.0.1:18789')

            def redownload(data, *, authenticated=True):
                body = json.dumps(data).encode()
                token = 'X-App-Token: fixture-token\r\n' if authenticated else ''
                request = (f"POST /api/jobs/{job['id']}/redownload HTTP/1.1\r\n"
                           f'Host: {service.expected_host}\r\nConnection: close\r\n'
                           f'{token}Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n')
                received = BytesIO()
                socket = SimpleNamespace(makefile=lambda *args: BytesIO(request.encode() + body),
                                         settimeout=lambda _: None, sendall=received.write)
                Handler(socket, ('127.0.0.1', 0), service)
                header, result = received.getvalue().split(b'\r\n\r\n', 1)
                return int(header.split()[1]), json.loads(result)

            self.assertEqual(redownload({'version': version}, authenticated=False)[0], 401)
            self.assertEqual(redownload({'version': version, 'path': '/ignored'})[0], 400)
            with patch.object(drive, 'open_file', side_effect=AssertionError('origin contacted')) as network:
                self.assertEqual(redownload({'version': version})[0], 200)
                network.assert_not_called()
            rows = engine.db.rows('SELECT * FROM files WHERE job_id=? ORDER BY id', (job['id'],))
            original, excluded, queued = rows
            self.assertEqual((original['retired'], original['local_hash']), (1, DIGEST))
            self.assertEqual((excluded['retired'], excluded['selected']), (0, 0))
            self.assertEqual((queued['state'], queued['source_sha256']), ('pending', DIGEST))
            self.assertEqual(queued['path'], 'nested/data~v1.bin')
            self.assertEqual(redownload({'version': version})[0], 400)
            with patch.object(drive, 'open_file', return_value=response(PAYLOAD)):
                engine.start()
                wait_for_job(engine, job, 'completed')
                self.assertEqual(redownload({'version': version})[0], 400)
            self.assertEqual(old_path.read_bytes(), CHANGED)
            self.assertEqual((Path(job['destination']) / queued['path']).read_bytes(), PAYLOAD)
            self.assertEqual(engine.jobs()[0]['redownload_version'], str(queued['id']))

    def test_plan_route_exports_saved_checkpoint_and_execution_without_credentials(self):
        with tempfile.TemporaryDirectory() as directory, self.prepare(Path(directory), nested=True) as fixture:
            engine, drive, job, file, _, _ = fixture
            engine.set_priority(job['id'], 7)
            prefix = hashlib.sha256(PAYLOAD[:4]).hexdigest()
            engine.db.execute("UPDATE files SET bytes=4,etag=?,prefix_hash=?,resource_key=?,local_hash=? WHERE id=?",
                              ('"private-validator"', prefix, 'private-file-key', 'bb' * 32, file['id']))
            handler = object.__new__(Handler)
            handler.server = SimpleNamespace(engine=engine)
            handler.send = Mock()
            endpoint = f"/api/jobs/{job['id']}/plan"
            with patch.object(drive, 'open_file', side_effect=AssertionError('origin contacted')) as network:
                handler.api_get(endpoint, {})
                status, data = handler.send.call_args.args
                self.assertEqual(status, 200)
                self.assertEqual(data['execution'], {'concurrency': 4, 'priority': 7, 'existing_files': 'preserve'})
                self.assertEqual((data['inventory_revision'], data['index_complete']), (1, True))
                self.assertEqual(DownloadPlan.from_dict(data).to_dict(), data)
                row = next(row for row in data['items'] if row['kind'] == 'file')
                self.assertEqual((row['source_version'], row['transfer_mode'], row['access_mode'],
                                  row['resume_checkpoint_bytes']),
                                 ('sha256:' + DIGEST, 'direct', 'public-resource-key', 4))
                serialized = json.dumps(data)
                for private in ('private-validator', 'private-file-key', prefix, 'bb' * 32, directory):
                    self.assertNotIn(private, serialized)
                handler.api_get(endpoint, {'schema_version': ['2']})
                _, legacy = handler.send.call_args.args
                self.assertEqual(legacy['schema_version'], 2)
                self.assertNotIn('execution', legacy)
                self.assertNotIn('resume_checkpoint_bytes', legacy['items'][-1])
                with self.assertRaises(AppError) as failure:
                    handler.api_get(endpoint, {'schema_version': ['2', '3']})
                self.assertEqual(failure.exception.code, 'plan_version_invalid')
            network.assert_not_called()

    def test_signed_http_plan_uses_link_mode_and_keeps_query_private(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = Engine(Path(directory) / 'state.db')
            try:
                job = engine.create('https://example.org/report.bin?signature=private-ticket', directory)
                wait_for_job(engine, job, 'ready')
                data = engine.download_plan(job['id']).to_dict()
                self.assertEqual((data['access_mode'], data['items'][0]['access_mode']), ('link', 'link'))
                self.assertEqual(data['items'][0]['relative_path'], 'report.bin')
                self.assertIsNone(data['items'][0]['source_version'])
                self.assertNotIn('private-ticket', json.dumps(data))
                self.assertEqual(engine.download_plan(job['id']).to_dict(schema_version=2)['access_mode'], 'public')
            finally:
                engine.close()

    def test_malformed_validator_restarts_without_range(self):
        with tempfile.TemporaryDirectory() as directory, self.prepare(Path(directory)) as fixture:
            engine, drive, job, file, final, part = fixture
            part.write_bytes(PAYLOAD[:4])
            prefix = hashlib.sha256(PAYLOAD[:4]).hexdigest()
            engine.db.execute('UPDATE files SET bytes=4,etag=?,prefix_hash=? WHERE id=?',
                              ('unquoted', prefix, file['id']))
            file = engine.db.rows('SELECT * FROM files WHERE id=?', (file['id'],))[0]
            self.assertIsNone(engine.download_plan(job['id']).items[0].resume_checkpoint_bytes)
            binary = response(PAYLOAD, headers={'Content-Length': str(len(PAYLOAD))})
            engine.active[file['id']] = {'job_id': job['id']}
            with patch.object(drive, 'open_file', return_value=binary) as open_file:
                engine._worker(job, file)
            self.assertEqual(open_file.call_args.kwargs['headers'], {'Accept-Encoding': 'identity'})
            self.assertEqual(final.read_bytes(), PAYLOAD)

    def test_recovers_original_path_and_removes_only_known_hard_link(self):
        for mode in ('renamed', 'linked', 'foreign'):
            with (self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory,
                  self.prepare(Path(directory)) as fixture):
                engine, drive, job, file, final, part = fixture
                final.write_bytes(PAYLOAD)
                if mode == 'linked':
                    os.link(final, part)
                elif mode == 'foreign':
                    part.write_bytes(b'unrelated partial')
                identity = final.stat().st_ino
                file = self._published_receipt(engine, file)
                with patch.object(drive, 'open_file', side_effect=AssertionError('origin contacted')) as network:
                    engine._worker(job, file)
                network.assert_not_called()
                result = engine.db.rows('SELECT state,bytes FROM files WHERE id=?', (file['id'],))
                self.assertEqual(result, [{'state':'completed', 'bytes':len(PAYLOAD)}])
                self.assertEqual((final.stat().st_ino, final.stat().st_nlink), (identity, 1))
                self.assertEqual(final.read_bytes(), PAYLOAD)
                if mode == 'foreign':
                    self.assertEqual(part.read_bytes(), b'unrelated partial')
                else:
                    self.assertFalse(part.exists())

    def test_in_place_change_during_recovery_keeps_destination_and_rejects_receipt(self):
        with tempfile.TemporaryDirectory() as directory, self.prepare(Path(directory)) as fixture:
            engine, drive, job, file, final, part = fixture
            final.write_bytes(PAYLOAD)
            file = self._published_receipt(engine, file)
            inode = final.stat().st_ino
            read = os.read

            def mutate_after_read(fd, size):
                data = read(fd, size)
                if data and os.fstat(fd).st_ino == inode:
                    final.write_bytes(CHANGED)
                return data

            with (patch('drive_downloader.engine.os.read', side_effect=mutate_after_read),
                  patch.object(drive, 'open_file', side_effect=AssertionError('origin contacted')) as network):
                engine._worker(job, file)
            network.assert_not_called()
            self._failure(engine, file, 'transfer_final_changed')
            self.assertEqual(final.read_bytes(), CHANGED)
            self.assertFalse(part.exists())

    def test_staging_bytes_changed_after_streaming_are_not_published(self):
        with tempfile.TemporaryDirectory() as directory, self.prepare(Path(directory)) as fixture:
            engine, drive, job, file, final, part = fixture

            def chunks(_size):
                yield PAYLOAD
                part.write_bytes(CHANGED)

            binary = response(PAYLOAD, headers={'Content-Length': str(len(PAYLOAD))})
            binary.iter_content = chunks
            engine.active[file['id']] = {'job_id': job['id']}
            with patch.object(drive, 'open_file', return_value=binary):
                engine._worker(job, file)
            self._failure(engine, file, 'transfer_temp_changed')
            self.assertFalse(final.exists())
            self.assertEqual(part.read_bytes(), CHANGED)

    def test_destination_errors_at_fsync_preserve_only_the_previous_checkpoint(self):
        windows_io = OSError(errno.EINVAL, 'I/O device error')
        windows_io.winerror = 1117
        windows_disconnected = OSError(errno.EINVAL, 'device is not connected')
        windows_disconnected.winerror = 1167
        cases = [
            (OSError(errno.EIO, 'I/O error'), 'destination_io_error'),
            (OSError(errno.ENODEV, 'device removed'), 'destination_disconnected'),
            (windows_io, 'destination_io_error'),
            (windows_disconnected, 'destination_disconnected'),
        ]
        if hasattr(errno, 'EDQUOT'):
            cases.append((OSError(errno.EDQUOT, 'quota'), 'destination_quota'))
        for error, diagnostic in cases:
            with self.subTest(errno=error.errno, winerror=getattr(error, 'winerror', None)):
                with tempfile.TemporaryDirectory() as directory, self.prepare(Path(directory)) as fixture:
                    engine, drive, job, file, final, part = fixture
                    cut = 4
                    prefix = PAYLOAD[:cut]
                    prefix_hash = hashlib.sha256(prefix).hexdigest()
                    etag = '"old"'
                    part.write_bytes(prefix)
                    engine.db.execute('UPDATE files SET bytes=?,prefix_hash=?,etag=? WHERE id=?',
                                      (cut, prefix_hash, etag, file['id']))
                    file, = engine.db.rows('SELECT * FROM files WHERE id=?', (file['id'],))
                    headers = {'Content-Length': str(len(PAYLOAD) - cut), 'ETag': etag,
                               'Content-Range': f'bytes {cut}-{len(PAYLOAD)-1}/{len(PAYLOAD)}'}
                    engine.active[file['id']] = {'job_id': job['id']}
                    binary = response(PAYLOAD[cut:], status=206, headers=headers)
                    with (patch.object(drive, 'open_file', return_value=binary),
                          patch('drive_downloader.engine.os.fsync', side_effect=error)):
                        engine._worker(job, file)
                    paused, = engine.jobs()
                    self.assertEqual((paused['state'], paused.get('error_code')), ('paused', diagnostic))
                    visible, = engine.files(job['id'])['items']
                    self.assertEqual((visible['state'], visible.get('error_code')), ('pending', diagnostic))
                    self.assertFalse(final.exists())
                    self.assertEqual(part.read_bytes(), PAYLOAD)
                    file, = engine.db.rows('SELECT * FROM files WHERE id=?', (file['id'],))
                    self.assertEqual((file['bytes'], file['prefix_hash'], file['next_attempt']), (cut, prefix_hash, 0))

                    engine.action(job['id'], 'resume')
                    engine.active[file['id']] = {'job_id': job['id']}
                    binary = response(PAYLOAD[cut:], status=206, headers=headers)
                    with patch.object(drive, 'open_file', return_value=binary) as origin:
                        engine._worker(job, file)
                    self.assertEqual(origin.call_args.kwargs['headers']['Range'], f'bytes={cut}-')
                    self.assertEqual(final.read_bytes(), PAYLOAD)
                    self.assertFalse(part.exists())

    def test_stream_stops_when_nested_parent_is_replaced(self):
        with tempfile.TemporaryDirectory() as directory, self.prepare(Path(directory), nested=True) as fixture:
            engine, drive, job, file, final, part = fixture
            moved = final.parent.with_name('moved')

            def chunks(_size):
                yield PAYLOAD[:4]
                final.parent.rename(moved)
                final.parent.mkdir()
                yield PAYLOAD[4:]

            binary = response(PAYLOAD, headers={'Content-Length': str(len(PAYLOAD))})
            binary.iter_content = chunks
            engine.active[file['id']] = {'job_id': job['id']}
            with patch.object(drive, 'open_file', return_value=binary):
                engine._worker(job, file)
            self.assertEqual(engine.db.rows('SELECT state,bytes FROM files WHERE id=?', (file['id'],)),
                             [{'state': 'failed', 'bytes': 4}])
            self.assertEqual(engine.get(job['id'])['state'], 'paused')
            self.assertFalse(final.exists())
            self.assertFalse(part.exists())
            self.assertEqual((moved / part.name).read_bytes(), PAYLOAD[:4])

    def test_parent_move_during_publication_does_not_register_completion(self):
        with tempfile.TemporaryDirectory() as directory, self.prepare(Path(directory), nested=True) as fixture:
            engine, drive, job, file, final, _ = fixture
            moved = final.parent.with_name('moved')

            def publish(parent, staging, target):
                result = publish_noreplace(parent, staging, target)
                final.parent.rename(moved)
                final.parent.mkdir()
                return result

            binary = response(PAYLOAD, headers={'Content-Length': str(len(PAYLOAD))})
            engine.active[file['id']] = {'job_id': job['id']}
            with (patch.object(drive, 'open_file', return_value=binary),
                  patch('drive_downloader.storage.publish_noreplace', side_effect=publish)):
                engine._worker(job, file)
            self.assertEqual(engine.db.rows('SELECT state FROM files WHERE id=?', (file['id'],)),
                             [{'state': 'failed'}])
            self.assertEqual(engine.get(job['id'])['state'], 'paused')
            self.assertFalse(final.exists())
            self.assertEqual((moved / final.name).read_bytes(), PAYLOAD)

    def test_pause_during_publication_sync_leaves_the_receipt_for_resume(self):
        with tempfile.TemporaryDirectory() as directory, self.prepare(Path(directory)) as fixture:
            engine, drive, job, file, final, _ = fixture
            parent = final.parent.stat()
            reached = threading.Event()
            release = threading.Event()
            sync = os.fsync

            def hold_directory_sync(fd):
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) == (parent.st_dev, parent.st_ino):
                    reached.set()
                    if not release.wait(10):
                        raise AssertionError('The fixture did not release the destination')
                sync(fd)

            engine.active[file['id']] = {'job_id': job['id']}
            worker = threading.Thread(target=engine._worker, args=(job, file))
            with (patch.object(drive, 'open_file', return_value=response(PAYLOAD)),
                  patch('drive_downloader.engine.os.fsync', side_effect=hold_directory_sync)):
                worker.start()
                try:
                    self.assertTrue(reached.wait(4))
                    self.assertEqual(final.read_bytes(), PAYLOAD)
                    engine.action(job['id'], 'pause')
                finally:
                    release.set()
                    worker.join(4)
            self.assertFalse(worker.is_alive())
            file, = engine.db.rows('SELECT * FROM files WHERE id=?', (file['id'],))
            self.assertEqual((file['state'], file['local_hash']), ('pending', DIGEST))
            engine.action(job['id'], 'resume')
            with patch.object(drive, 'open_file', side_effect=AssertionError('origin contacted')) as origin:
                engine._worker(job, file)
            origin.assert_not_called()
            self.assertEqual(engine.files(job['id'])['items'][0]['state'], 'completed')

    def test_publication_barrier_failure_keeps_receipt_until_successful_recovery(self):
        with tempfile.TemporaryDirectory() as directory, self.prepare(Path(directory)) as fixture:
            engine, drive, job, file, final, part = fixture
            engine.active[file['id']] = {'job_id': job['id']}
            with (patch.object(drive, 'open_file', return_value=response(PAYLOAD)),
                  patch('drive_downloader.storage.SafeRoot.sync_parent',
                        side_effect=OSError(errno.EIO, 'volume flush failed'))):
                engine._worker(job, file)
            file, = engine.db.rows('SELECT * FROM files WHERE id=?', (file['id'],))
            self.assertEqual((file['state'], file['local_hash']), ('pending', DIGEST))
            self.assertEqual(engine.get(job['id'])['state'], 'paused')
            self.assertEqual(final.read_bytes(), PAYLOAD)
            self.assertFalse(part.exists())
            engine.action(job['id'], 'resume')
            with patch.object(drive, 'open_file', side_effect=AssertionError('origin contacted')) as origin:
                engine._worker(job, file)
            origin.assert_not_called()
            self.assertEqual(engine.files(job['id'])['items'][0]['state'], 'completed')

    def test_recovery_preserves_both_links_if_the_parent_moves_during_readback(self):
        with tempfile.TemporaryDirectory() as directory, self.prepare(Path(directory), nested=True) as fixture:
            engine, drive, job, file, final, part = fixture
            final.parent.mkdir(exist_ok=True)
            final.write_bytes(PAYLOAD)
            os.link(final, part)
            file = self._published_receipt(engine, file)
            moved = final.parent.with_name('moved')
            inode = final.stat().st_ino
            read = os.read

            def move_on_read(fd, size):
                data = read(fd, size)
                if data and os.fstat(fd).st_ino == inode:
                    final.parent.rename(moved)
                    final.parent.mkdir()
                return data

            with (patch('drive_downloader.engine.os.read', side_effect=move_on_read),
                  patch.object(drive, 'open_file', side_effect=AssertionError('origin contacted')) as network):
                engine._worker(job, file)
            network.assert_not_called()
            self.assertEqual(engine.db.rows('SELECT state FROM files WHERE id=?', (file['id'],)),
                             [{'state': 'failed'}])
            self.assertEqual(engine.get(job['id'])['state'], 'paused')
            self.assertFalse(final.exists())
            for path in (moved / final.name, moved / part.name):
                self.assertEqual(path.stat().st_nlink, 2)
                self.assertEqual(path.read_bytes(), PAYLOAD)
