import ctypes
import errno
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from drive_downloader.storage import Database, DestinationUnavailable, SafeRoot, safe_name, publish_noreplace


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'state.sqlite'
        self.db = Database(self.path)
        self.addCleanup(self.db.close)

    def test_transaction_rollback_and_backup(self):
        with self.assertRaisesRegex(RuntimeError, 'rollback'):
            with self.db.transaction() as c:
                c.execute("INSERT INTO events(time,kind,message) VALUES(1,'test','rollback')")
                raise RuntimeError('rollback')
        self.assertEqual(self.db.rows('SELECT * FROM events'), [])
        self.db.execute("INSERT INTO events(time,kind,message) VALUES(2,'test','durable')")
        backup = self.path.with_name('backup.sqlite')
        self.db.backup(backup)
        with sqlite3.connect(backup) as connection:
            self.assertEqual(connection.execute('SELECT message FROM events').fetchone()[0], 'durable')
        with self.assertRaises(FileExistsError):
            self.db.backup(backup)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_second_writer_refused(self):
        with self.assertRaises(RuntimeError):
            Database(self.path)

    def test_backup_and_database_symlinks_refused(self):
        victim = self.path.with_name('victim')
        victim.write_bytes(b'preserve')
        link = self.path.with_name('alias')
        link.symlink_to(victim)
        with self.assertRaises(FileExistsError):
            self.db.backup(link)
        with self.assertRaises(ValueError):
            Database(link)
        self.assertEqual(victim.read_bytes(), b'preserve')


class SafeFilesystemTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.dest = self.base / 'destination'
        self.dest.mkdir()

    def test_publish_without_hardlinks(self):
        from unittest.mock import patch
        part = self.dest / '.part'
        part.write_bytes(b'verified')
        with SafeRoot(self.dest) as root, root.parent('final') as (parent, name):
            with patch('os.link', side_effect=AssertionError('hard links unavailable')):
                self.assertTrue(publish_noreplace(parent, '.part', name))
        self.assertFalse(part.exists())
        self.assertEqual((self.dest / 'final').read_bytes(), b'verified')

    def test_publish_preserves_existing_file_and_symlink(self):
        (self.dest / 'victim').write_bytes(b'preserve')
        (self.dest / 'alias').symlink_to('victim')
        part = self.dest / '.part'
        part.write_bytes(b'new')
        for name in ('victim', 'alias'):
            with SafeRoot(self.dest) as root, root.parent(name) as (parent, final):
                with self.assertRaises(FileExistsError):
                    publish_noreplace(parent, '.part', final)
            self.assertEqual(part.read_bytes(), b'new')
            self.assertEqual((self.dest / 'victim').read_bytes(), b'preserve')
        self.assertTrue((self.dest / 'alias').is_symlink())

    def test_publish_cannot_use_paths_outside_the_directory(self):
        with SafeRoot(self.dest) as root:
            for name in ('/absolute', 'subdir/name', '../outside', '..', 'a\\b', 'a\0b'):
                with self.subTest(name=name):
                    with self.assertRaises(ValueError):
                        publish_noreplace(root.fd, name, 'final')
                    with self.assertRaises(ValueError):
                        publish_noreplace(root.fd, '.part', name)

    def test_darwin_passes_exclusive_flag_and_does_not_fallback_on_conflict(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        rename = Mock(return_value=0)
        with (patch('drive_downloader.storage.sys.platform', 'darwin'),
              patch('drive_downloader.storage.ctypes.CDLL', return_value=SimpleNamespace(renameatx_np=rename)),
              patch('drive_downloader.storage.os.link', side_effect=AssertionError('unexpected fallback'))):
            self.assertTrue(publish_noreplace(42, '.part', 'result.bin', source_parent=41))
            rename.assert_called_once_with(41, b'.part', 42, b'result.bin', 0x00000004)

            def conflict(*args):
                ctypes.set_errno(errno.EEXIST)
                return -1

            rename.side_effect = conflict
            with self.assertRaises(FileExistsError):
                publish_noreplace(42, '.part', 'result.bin')

    def test_darwin_uses_hard_link_only_for_unsupported_exclusive_rename(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        part = self.dest / '.part'
        part.write_bytes(b'verified')

        def fail(code):
            def rename(*args):
                ctypes.set_errno(code)
                return -1
            return rename

        rename = Mock(side_effect=fail(errno.ENOENT))
        with (SafeRoot(self.dest) as root,
              patch('drive_downloader.storage.sys.platform', 'darwin'),
              patch('drive_downloader.storage.ctypes.CDLL', return_value=SimpleNamespace(renameatx_np=rename))):
            for code in (errno.EPERM, errno.EXDEV):
                rename.side_effect = fail(code)
                with self.assertRaises(OSError) as rejected:
                    publish_noreplace(root.fd, '.part', 'result.bin')
                self.assertEqual(rejected.exception.errno, code)
                self.assertFalse((self.dest / 'result.bin').exists())
            rename.side_effect = fail(errno.ENOTSUP)
            self.assertFalse(publish_noreplace(root.fd, '.part', 'result.bin'))
        self.assertEqual(part.stat().st_ino, (self.dest / 'result.bin').stat().st_ino)

    def test_names_cannot_escape_and_unicode_is_stable(self):
        for name in ['../../etc/passwd', '/', '\\evil', '\0abc', '.', '..', '']:
            result = safe_name(name)
            self.assertNotIn('/', result)
            self.assertNotIn('\\', result)
            self.assertNotIn(result, ('', '.', '..'))
        self.assertEqual(safe_name('e\u0301'), 'é')
        self.assertLessEqual(len(safe_name('é' * 200).encode()), 180)

    def test_names_are_portable_for_windows_devices_and_after_byte_truncation(self):
        for original in ('AUX', 'nul.tar.gz', 'Com¹.log', 'LPT9.txt', 'CONIN$', 'CONOUT$.bin', 'PRN .pdf'):
            with self.subTest(original=original):
                self.assertEqual(safe_name(original), '_' + original)
        self.assertEqual(safe_name('AUX backup.bin'), 'AUX backup.bin')
        self.assertEqual(safe_name('a.txt:stream'), 'a.txt_stream')
        self.assertEqual(safe_name('x' * 179 + '.bin'), 'x' * 179)
        self.assertEqual(safe_name('x' * 179 + ' folder'), 'x' * 179)
        self.assertLessEqual(len(safe_name('NUL.' + 'é' * 200).encode()), 180)

    def test_traversal_paths_refused(self):
        with SafeRoot(self.dest) as root:
            for name in ['../victim', '/absolute', 'a//b', 'a/./b', 'a/../b', 'a\\b', '\0bad']:
                with self.subTest(name=name), self.assertRaises(ValueError):
                    with root.parent(name):
                        pass

    def test_symlink_in_destination_or_child_refused(self):
        outside = self.base / 'outside'
        outside.mkdir()
        alias = self.base / 'alias'
        alias.symlink_to(self.dest, target_is_directory=True)
        with self.assertRaises(OSError):
            SafeRoot(alias)
        (self.dest / 'escape').symlink_to(outside, target_is_directory=True)
        with SafeRoot(self.dest) as root:
            with self.assertRaises(OSError):
                with root.parent('escape/stolen'):
                    pass
        self.assertFalse((outside / 'stolen').exists())

    def test_replaced_destination_identity_refused(self):
        with SafeRoot(self.dest) as root:
            self.dest.rename(self.base / 'old')
            self.dest.mkdir()
            with self.assertRaises(DestinationUnavailable):
                root.check()
        with self.assertRaises(DestinationUnavailable):
            SafeRoot(self.dest, root.identity)

    def test_missing_registered_destination_identified_without_weakening_open(self):
        missing = self.base / 'missing'
        with SafeRoot(self.dest) as root:
            self.dest.rename(missing)
            with self.assertRaises(DestinationUnavailable):
                root.check()
            with self.assertRaises(DestinationUnavailable):
                SafeRoot(self.dest, root.identity)
            with self.assertRaises(FileNotFoundError):
                SafeRoot(self.dest)
            missing.rename(self.dest)
            root.check()

    def test_check_rejects_ancestor_symlink_to_same_destination(self):
        ancestor = self.dest / 'ancestor'
        nested = ancestor / 'target'
        nested.mkdir(parents=True)
        moved = self.dest / 'moved'
        with SafeRoot(nested) as root:
            ancestor.rename(moved)
            ancestor.symlink_to(moved, target_is_directory=True)
            self.assertEqual(nested.stat().st_ino, root.identity[1])
            with self.assertRaises(OSError):
                root.check()


if __name__ == '__main__':
    unittest.main()
