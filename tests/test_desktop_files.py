import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from drive_downloader import desktop_files
from drive_downloader.desktop_files import import_link_file, publish_report
from drive_downloader.storage import publish_noreplace


class DesktopFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.stage = self.base / 'stage'
        self.stage.mkdir(mode=0o700)
        self.destination = self.base / 'destination'
        self.destination.mkdir()
        self.source = self.base / 'links.txt'
        self.source.write_bytes(b'https://example.test/a\r\n# Caf\xc3\xa9\n')

    def test_import_exact_bytes_private_name_and_independent_copy(self):
        raw = self.source.read_bytes()
        result = import_link_file(self.source, self.stage)
        self.assertEqual(result.parent, self.stage)
        self.assertTrue(result.name.startswith('.dla-import-'))
        self.assertEqual(result.suffix, '.txt')
        self.assertNotIn('links', result.name)
        self.assertEqual(result.read_bytes(), raw)
        self.assertEqual(result.stat().st_mode & 0o777, 0o600)
        self.source.write_bytes(b'replaced after chooser selection')
        self.assertEqual(result.read_bytes(), raw)
        self.assertNotEqual(result, import_link_file(self.source, self.stage))

    def test_import_limit_is_bytes_and_read_is_bounded(self):
        self.source.write_bytes(b'a' * 65536)
        self.assertEqual(import_link_file(self.source, self.stage).stat().st_size, 65536)
        self.source.write_bytes(b'a' * 65537)
        with patch.object(desktop_files.os, 'read', side_effect=AssertionError('must not read oversized input')):
            with self.assertRaises(ValueError):
                import_link_file(self.source, self.stage)

    def test_import_growth_cannot_read_more_than_limit_plus_one(self):
        self.source.write_bytes(b'')
        requests = []

        def growing_read(fd, size):
            requests.append(size)
            return b'a' * size

        with patch.object(desktop_files.os, 'read', side_effect=growing_read):
            with self.assertRaises(ValueError):
                import_link_file(self.source, self.stage)
        self.assertEqual(sum(requests), 65537)
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_import_rejects_invalid_content_without_staging(self):
        for data in (b'bad\xff', b'a\x00b', b'\xc3' * 32769):
            with self.subTest(data=data[:4]):
                self.source.write_bytes(data)
                with self.assertRaises(ValueError):
                    import_link_file(self.source, self.stage)
                self.assertEqual(list(self.stage.iterdir()), [])

    def test_import_requires_private_staging(self):
        self.stage.chmod(0o755)
        with self.assertRaises(ValueError):
            import_link_file(self.source, self.stage)
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_import_source_and_staging_symlinks_refused(self):
        alias = self.base / 'alias'
        alias.symlink_to(self.source)
        with self.assertRaises(OSError):
            import_link_file(alias, self.stage)
        folder_alias = self.base / 'folder-alias'
        folder_alias.symlink_to(self.base, target_is_directory=True)
        with self.assertRaises(OSError):
            import_link_file(folder_alias / self.source.name, self.stage)
        with self.assertRaises(OSError):
            import_link_file(self.source, folder_alias / self.stage.name)

    def test_inputs_must_be_regular_files_without_fifo_blocking(self):
        fifo = self.base / 'fifo'
        os.mkfifo(fifo)
        for source in (self.base, fifo):
            with self.subTest(source=source):
                with self.assertRaises(ValueError):
                    import_link_file(source, self.stage)
                with self.assertRaises(ValueError):
                    publish_report(source, self.destination / 'report')
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_report_streams_large_exact_bytes_and_leaves_source(self):
        data = b'{}\n' * 700000
        self.source.write_bytes(data)
        chosen = self.destination / 'report.jsonl'
        reads = []
        original_read = os.read

        def bounded_read(fd, size):
            reads.append(size)
            return original_read(fd, size)

        with patch.object(desktop_files.os, 'read', side_effect=bounded_read):
            result = publish_report(self.source, chosen)
        self.assertEqual(result, chosen)
        self.assertEqual(chosen.read_bytes(), data)
        self.assertEqual(self.source.read_bytes(), data)
        self.assertEqual(chosen.stat().st_mode & 0o777, 0o600)
        self.assertGreater(len(reads), 2)
        self.assertLessEqual(max(reads), 1024 * 1024)
        self.assertEqual(list(self.destination.iterdir()), [chosen])

    def test_report_existing_file_symlink_and_directory_preserved(self):
        victim = self.destination / 'victim'
        victim.write_bytes(b'preserve')
        alias = self.destination / 'alias'
        alias.symlink_to(victim)
        folder = self.destination / 'folder'
        folder.mkdir()
        for chosen in (victim, alias, folder):
            with self.subTest(chosen=chosen), self.assertRaises(FileExistsError):
                publish_report(self.source, chosen)
        self.assertEqual(victim.read_bytes(), b'preserve')
        self.assertTrue(alias.is_symlink())
        self.assertTrue(folder.is_dir())
        self.assertEqual(set(self.destination.iterdir()), {victim, alias, folder})

    def test_report_source_and_destination_ancestor_symlinks_refused(self):
        alias = self.base / 'alias'
        alias.symlink_to(self.source)
        with self.assertRaises(OSError):
            publish_report(alias, self.destination / 'report')
        folder_alias = self.base / 'folder-alias'
        folder_alias.symlink_to(self.base, target_is_directory=True)
        with self.assertRaises(OSError):
            publish_report(folder_alias / self.source.name, self.destination / 'report')
        with self.assertRaises(OSError):
            publish_report(self.source, folder_alias / 'destination' / 'report')
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_report_requires_absolute_name_and_existing_parent(self):
        with self.assertRaises(ValueError):
            publish_report(self.source, 'relative-report')
        with self.assertRaises(FileNotFoundError):
            publish_report(self.source, self.destination / 'missing' / 'report')
        with self.assertRaises(ValueError):
            publish_report(self.source, str(self.destination) + '/../report')

    def test_report_copy_failure_cleans_only_temporary_entries(self):
        chosen = self.destination / 'report'
        with patch.object(desktop_files.os, 'write', side_effect=OSError(errno.ENOSPC, 'full')):
            with self.assertRaises(OSError):
                publish_report(self.source, chosen)
        self.assertEqual(list(self.destination.iterdir()), [])
        self.assertTrue(self.source.exists())

    def test_report_destination_created_during_copy_is_preserved(self):
        chosen = self.destination / 'report'

        def raced_publish(parent, part, final, *, source_parent):
            chosen.write_bytes(b'other report')
            return publish_noreplace(parent, part, final, source_parent=source_parent)

        with patch.object(desktop_files, 'publish_noreplace', side_effect=raced_publish):
            with self.assertRaises(FileExistsError):
                publish_report(self.source, chosen)
        self.assertEqual(chosen.read_bytes(), b'other report')
        self.assertEqual(list(self.destination.iterdir()), [chosen])

    def test_report_hardlink_fallback_cleans_payload(self):
        chosen = self.destination / 'report'

        def link_publish(parent, part, final, *, source_parent):
            os.link(part, final, src_dir_fd=source_parent, dst_dir_fd=parent, follow_symlinks=False)
            return False

        with patch.object(desktop_files, 'publish_noreplace', side_effect=link_publish):
            publish_report(self.source, chosen)
        self.assertEqual(chosen.read_bytes(), self.source.read_bytes())
        self.assertEqual(list(self.destination.iterdir()), [chosen])

    def test_report_publication_uses_the_owned_directory_descriptor_after_rename(self):
        chosen = self.destination / 'report'
        moved = self.destination / 'moved-stage'

        def replace_directory(parent, part, final, *, source_parent):
            staging = next(self.destination.iterdir())
            staging.rename(moved)
            staging.mkdir()
            (staging / 'payload').write_bytes(b'foreign payload')
            return publish_noreplace(parent, part, final, source_parent=source_parent)

        with patch.object(desktop_files, 'publish_noreplace', side_effect=replace_directory):
            publish_report(self.source, chosen)
        self.assertEqual(chosen.read_bytes(), self.source.read_bytes())
        self.assertEqual(list(moved.iterdir()), [])
        replacement = next(self.destination.glob('.dla-report-*')) / 'payload'
        self.assertEqual(replacement.read_bytes(), b'foreign payload')

    def test_report_replaced_temporary_payload_is_not_deleted(self):
        chosen = self.destination / 'report'

        def replace_payload(fd, data):
            directory = next(self.destination.iterdir())
            payload = directory / 'payload'
            payload.unlink()
            payload.write_bytes(b'replacement')
            raise OSError('copy failed')

        with patch.object(desktop_files, '_write_all', side_effect=replace_payload):
            with self.assertRaises(OSError):
                publish_report(self.source, chosen)
        directory = next(self.destination.iterdir())
        self.assertEqual((directory / 'payload').read_bytes(), b'replacement')
        self.assertFalse(chosen.exists())

    def test_import_copy_failure_cleans_own_file(self):
        with patch.object(desktop_files.os, 'write', side_effect=OSError('write failed')):
            with self.assertRaises(OSError):
                import_link_file(self.source, self.stage)
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_import_replaced_temporary_file_is_not_deleted(self):
        def replace_staged(fd, data):
            staged = next(self.stage.iterdir())
            staged.unlink()
            staged.write_bytes(b'replacement')
            raise OSError('write failed')

        with patch.object(desktop_files, '_write_all', side_effect=replace_staged):
            with self.assertRaises(OSError):
                import_link_file(self.source, self.stage)
        staged = next(self.stage.iterdir())
        self.assertEqual(staged.read_bytes(), b'replacement')

    def test_report_source_replaced_during_copy_keeps_open_descriptor(self):
        expected = self.source.read_bytes()
        original_write = desktop_files._write_all

        def replace_source(fd, data):
            self.source.unlink()
            self.source.write_bytes(b'replacement source')
            original_write(fd, data)

        with patch.object(desktop_files, '_write_all', side_effect=replace_source):
            report = publish_report(self.source, self.destination / 'report')
        self.assertEqual(report.read_bytes(), expected)
        self.assertEqual(self.source.read_bytes(), b'replacement source')

    def test_partial_descriptor_writes_are_completed(self):
        original_write = os.write

        def partial_write(fd, data):
            return original_write(fd, data[:3])

        with patch.object(desktop_files.os, 'write', side_effect=partial_write):
            staged = import_link_file(self.source, self.stage)
            report = publish_report(staged, self.destination / 'report')
        self.assertEqual(report.read_bytes(), self.source.read_bytes())


if __name__ == '__main__':
    unittest.main()
