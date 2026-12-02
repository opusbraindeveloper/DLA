import ctypes
import errno
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from drive_downloader import windows_storage as writer


class WindowsPathAndBindingTests(unittest.TestCase):
    def test_drive_root_and_components_are_validated_before_an_open(self):
        self.assertEqual(writer._local_path('C:/datos/é'), ('C:\\', ('datos', 'é')))
        for path in ('C:relative', '/rooted', '//server/share/folder', '//?/C:/folder',
                     '//./C:/folder', 'C:/new/../other', 'C:/Downloads/aux.txt',
                     'C:/Downloads/title:alternate', 'C:/Downloads/trailing.'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                writer._local_path(path)
        for leaf in ('', '.', '..', 'nested/name', r'nested\name', 'clip:stream', 'nul.mp4',
                     'COM¹.log', 'LPT9 .txt', 'CONOUT$.data', 'x ', 'x.', 'a\0b', '💾' * 128):
            with self.subTest(leaf=leaf), self.assertRaises(ValueError):
                writer._name_bytes(leaf)
        self.assertEqual(len(writer._name_bytes('💾' * 127 + 'a')), 510)

    def test_rename_encodes_utf16_length_and_disallows_replacement(self):
        name = 'vídeo-💾.mp4'
        encoded = name.encode('utf-16-le')
        data = writer._rename_buffer(name)
        header = writer._FileRename.from_buffer(data)
        self.assertEqual(header.replace, 0)
        self.assertIsNone(header.root)
        self.assertEqual(header.length, len(encoded))
        self.assertGreaterEqual(len(data), ctypes.sizeof(writer._FileRename) + len(encoded))
        offset = 20 if ctypes.sizeof(ctypes.c_void_p) == 8 else 12
        self.assertEqual(writer._FileRename.name.offset, offset)
        self.assertEqual(data.raw[offset:offset + header.length], encoded)

    def test_native_open_is_relative_and_never_follows_reparse_points(self):
        native = writer._Native.__new__(writer._Native)

        def nt_open(output, access, attrs, status, allocation, file_attrs,
                    share, disposition, options, extra, length):
            attributes = ctypes.cast(attrs, ctypes.POINTER(writer._ObjectAttributes)).contents
            self.assertEqual(attributes.root, 17)
            self.assertEqual(attributes.attributes, writer._OBJ_CASE_INSENSITIVE)
            name = attributes.name.contents
            self.assertEqual(ctypes.string_at(name.buffer, name.length), 'chapter'.encode('utf-16-le'))
            self.assertEqual(share, writer._SHARE_READ | writer._SHARE_WRITE)
            self.assertEqual(disposition, writer._OPEN)
            self.assertEqual(options, writer._DIRECTORY_FILE | writer._OPEN_REPARSE_POINT |
                             writer._SYNCHRONOUS_IO_NONALERT)
            ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))[0] = 18
            return 0

        native.create_relative = nt_open
        native.close_handle = Mock()
        native._info = Mock(return_value=SimpleNamespace(attributes=writer._REPARSE_POINT |
                                                           writer._DIRECTORY))
        with self.assertRaises(OSError) as caught:
            native.directory(17, 'chapter', writer._OPEN)
        self.assertEqual(caught.exception.errno, errno.ELOOP)
        native.close_handle.assert_called_once_with(18)

    def test_handle_to_each_ancestor_is_retained_until_its_scope_exits(self):
        native = Mock()
        native.drive_root.side_effect = [100, 200]
        native.directory.side_effect = [101, 102, 201, 202, 203]
        native.identity.return_value = (b'volume', b'file-id')
        with patch.object(writer, '_Native', return_value=native), writer.WindowsDestination('C:/a/b') as root:
            self.assertEqual(root.identity, (b'volume', b'file-id'))
            with root.parent('child/file', create=True, writable=True) as (handle, leaf):
                self.assertEqual((handle, leaf), (203, 'file'))
                native.close_handle.assert_not_called()
            self.assertEqual([call.args[0] for call in native.close_handle.call_args_list],
                             [203, 202, 201, 200])
        self.assertEqual([call.args[0] for call in native.close_handle.call_args_list],
                         [203, 202, 201, 200, 102, 101, 100])
        self.assertEqual([call.args for call in native.directory.call_args_list],
                         [(100, 'a', writer._OPEN), (101, 'b', writer._OPEN),
                          (200, 'a', writer._OPEN), (201, 'b', writer._OPEN),
                          (202, 'child', writer._OPEN_IF)])
        self.assertEqual([call.kwargs['writable'] for call in native.directory.call_args_list],
                         [False, False, False, False, True])

    def test_publish_uses_the_open_handle_and_rechecks_its_link_count(self):
        native = writer._Native.__new__(writer._Native)
        native.crt = Mock()
        native.crt.get_osfhandle.return_value = 4938
        native.set_info = Mock(return_value=0)
        native._info = Mock(side_effect=[SimpleNamespace(links=2, directory=False),
                                         SimpleNamespace(links=1, directory=False)])
        with self.assertRaises(OSError) as caught:
            native.rename_noreplace(42, 'result')
        self.assertEqual(caught.exception.errno, errno.EMLINK)
        native.set_info.assert_not_called()
        native.rename_noreplace(42, 'result')
        native.set_info.assert_called_once()
        handle, _, data, size, kind = native.set_info.call_args.args
        self.assertEqual((handle, size, kind), (4938, len(data), writer._FILE_RENAME_INFORMATION))
        self.assertEqual(data.raw, writer._rename_buffer('result').raw)

    def test_root_check_refuses_a_rebound_drive_and_releases_only_new_handles(self):
        native = Mock()
        native.drive_root.side_effect = [100, 300]
        native.directory.side_effect = [101, 301]
        native.identity.side_effect = [('win-volume:first', 'win-file:same'),
                                       ('win-volume:second', 'win-file:same')]
        with patch.object(writer, '_Native', return_value=native), writer.WindowsDestination('C:/a') as root:
            with self.assertRaises(writer.DestinationUnavailable):
                root.check()
            self.assertEqual([call.args for call in native.close_handle.call_args_list], [(301,), (300,)])
        self.assertEqual([call.args for call in native.close_handle.call_args_list],
                         [(301,), (300,), (101,), (100,)])

    def test_barrier_flushes_the_held_directory_and_reports_failure(self):
        native = writer._Native.__new__(writer._Native)
        native.flush = Mock(return_value=-1)
        native._check = Mock(side_effect=OSError(errno.EIO, 'volume flush failed'))
        with self.assertRaises(OSError):
            native.sync_directory(300)
        self.assertEqual(native.flush.call_args.args[:4], (300, 0, None, 0))

    def test_volume_identity_keeps_all_bits_across_sqlite_integer_affinity(self):
        native = writer._Native.__new__(writer._Native)
        identity = writer._FileId()
        identity.volume = 0xFFFFFFFFFFFFFFFF
        identity.identifier[:] = bytes(range(16))
        native._info = Mock(return_value=identity)
        stored = native.identity(49)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'identity.sqlite'
            connection = sqlite3.connect(path)
            try:
                with connection:
                    connection.execute('CREATE TABLE job (device INTEGER, inode INTEGER)')
                    connection.execute('INSERT INTO job VALUES (?, ?)', stored)
                self.assertEqual(connection.execute('SELECT device, inode FROM job').fetchone(), stored)
                self.assertEqual(stored, ('win-volume:ffffffffffffffff',
                                          'win-file:000102030405060708090a0b0c0d0e0f'))
            finally:
                connection.close()


@unittest.skipUnless(os.name == 'nt', 'requires native Windows filesystem APIs')
class WindowsNativeDestinationTests(unittest.TestCase):
    def setUp(self):
        self.destination = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, '\\\\?\\' + str(self.destination))

    def test_same_handle_publish_keeps_existing_file_and_supports_deep_paths(self):
        parents = ['chapter-' + str(i) + 'a' * 48 for i in range(6)]
        prefix = '/'.join(parents)
        with writer.WindowsDestination(self.destination) as root:
            root.create_directory(parents[0])
            with self.assertRaises(FileExistsError):
                root.create_directory(parents[0])
            with root.parent(f'{prefix}/.gdd-1.part', create=True, writable=True) as (parent, part):
                fd = root.open_file(parent, part, writable=True)
                try:
                    os.write(fd, b'complete')
                    os.fsync(fd)
                    initial = root.fstat_file(fd)
                    self.assertGreater(root.free_bytes(fd), 0)
                    self.assertTrue(root.publish_file(parent, part, 'result.txt', fd))
                    root.sync_parent(parent)
                    published = root.stat_file(parent, 'result.txt')
                    self.assertEqual((published.st_dev, published.st_ino, published.st_size),
                                     (initial.st_dev, initial.st_ino, initial.st_size))
                finally:
                    os.close(fd)
                fd = root.open_file(parent, part, writable=True)
                try:
                    os.write(fd, b'unpublished')
                    os.fsync(fd)
                    with self.assertRaises(FileExistsError):
                        root.publish_file(parent, part, 'result.txt', fd)
                    with self.assertRaises(FileExistsError):
                        root.publish_file(parent, part, 'RESULT.TXT', fd)
                finally:
                    os.close(fd)
                fd = root.open_file(parent, 'result.txt')
                try:
                    self.assertEqual(os.read(fd, 50), b'complete')
                finally:
                    os.close(fd)
                fd = root.open_file(parent, part)
                try:
                    self.assertEqual(os.read(fd, 50), b'unpublished')
                finally:
                    os.close(fd)

    def test_junction_is_rejected_at_any_directory_level(self):
        actual = self.destination / 'actual'
        actual.mkdir()
        junction = self.destination / 'junction'
        result = subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', 'junction', 'actual'],
                                cwd=self.destination, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        with writer.WindowsDestination(self.destination) as root:
            with self.assertRaises(OSError):
                with root.parent('junction/file', create=True):
                    self.fail('junction was followed')
        with self.assertRaises(OSError):
            writer.WindowsDestination(junction)
        self.assertEqual(list(actual.iterdir()), [])

    def test_engine_restarts_and_adopts_the_verified_file_after_a_barrier_error(self):
        from drive_downloader.engine import Engine
        from drive_downloader.providers import ProviderRegistry
        from drive_downloader.storage import Database
        from tests.test_google_drive_api import ROOT, response, wait_for_job
        from tests.test_transfer_integrity_offline import DIGEST, MemoryDrive, PAYLOAD

        state = self.destination / 'state' / 'tasks.db'
        drive = MemoryDrive(nested=True)
        providers = ProviderRegistry(drive=drive)
        engine = Engine(state, providers)
        try:
            with self.assertRaises(RuntimeError):
                Database(state)
            job = engine.create(ROOT, str(self.destination))
            self.assertTrue(job['device'].startswith('win-volume:'))
            self.assertTrue(job['inode'].startswith('win-file:'))
            wait_for_job(engine, job, 'ready')
            engine.action(job['id'], 'start')
            file, = engine.db.rows('SELECT * FROM files WHERE job_id=?', (job['id'],))
            final = Path(job['destination']) / file['path']
            engine.active[file['id']] = {'job_id': job['id']}
            with (patch.object(drive, 'open_file', return_value=response(PAYLOAD)),
                  patch.object(writer.WindowsDestination, 'sync_parent',
                               side_effect=OSError(errno.EIO, 'volume flush failed'))):
                engine._worker(job, file)
            self.assertEqual(final.read_bytes(), PAYLOAD)
            saved, = engine.db.rows('SELECT state,local_hash FROM files WHERE id=?', (file['id'],))
            self.assertEqual(saved, {'state': 'pending', 'local_hash': DIGEST})
            paused, = engine.jobs()
            self.assertEqual((paused['state'], paused['error_code']), ('paused', 'destination_io_error'))
        finally:
            engine.close()

        engine = Engine(state, providers)
        try:
            engine.action(job['id'], 'resume')
            file, = engine.db.rows('SELECT * FROM files WHERE job_id=?', (job['id'],))
            with patch.object(drive, 'open_file', side_effect=AssertionError('origin contacted')) as origin:
                engine._worker(engine.get(job['id']), file)
            origin.assert_not_called()
            self.assertEqual(engine.files(job['id'])['items'][0]['state'], 'completed')
            self.assertEqual(final.read_bytes(), PAYLOAD)
        finally:
            engine.close()
