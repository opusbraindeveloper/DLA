import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('runtime_inventory',
    Path(__file__).resolve().parents[1] / 'packaging/native-linux/runtime_inventory.py')
runtime = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runtime)


class RuntimeInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.proc = self.root / 'proc'
        self.proc.mkdir()
        self.bundle = self.root / 'bundle'
        self.bundle.mkdir()
        self.library = self.bundle / 'example.so'
        self.library.write_bytes(b'fixture executable bytes')
        self.proc_patch = patch.object(runtime, 'PROC', self.proc)
        self.proc_patch.start()

    def tearDown(self):
        self.proc_patch.stop()
        self.temp.cleanup()

    def process(self, pid, ppid, start=100, maps=''):
        directory = self.proc / str(pid)
        directory.mkdir(exist_ok=True)
        fields = ['S', str(ppid)] + ['0'] * 17 + [str(start)]
        (directory / 'stat').write_text(str(pid) + ' (name with ) parens) ' + ' '.join(fields))
        (directory / 'maps').write_text(maps)

    def mapping(self, path=None, inode=None):
        path = path or self.library
        info = path.stat()
        device = '%02x:%02x' % (os.major(info.st_dev), os.minor(info.st_dev))
        return f'1000-2000 r-xp 00000000 {device} {inode or info.st_ino} {path}\n'

    def capture(self):
        with patch.object(runtime, '_packages', return_value=[]):
            return runtime.capture(10, self.bundle)

    def test_stat_parses_final_parenthesis_and_starttime(self):
        self.process(10, 1, 123)
        self.assertEqual(runtime._read_identity(10), (1, 123))

    def test_transitive_ancestry_excludes_unrelated_and_cycles(self):
        identities = {10: (1, 1), 11: (10, 2), 12: (11, 3), 99: (1, 4), 20: (21, 5), 21: (20, 6)}
        self.assertEqual(runtime._descendants(10, identities), {10, 11, 12})
        self.assertEqual(runtime._descendants(1000, identities), set())

    def test_pid_reuse_and_reparented_ancestor_are_rejected(self):
        identities = {10: (1, 1), 11: (10, 2), 12: (11, 3)}
        current = dict(identities)
        self.assertTrue(runtime._still_owned(12, 10, identities, current.__getitem__))
        current[11] = (10, 999)
        self.assertFalse(runtime._still_owned(12, 10, identities, current.__getitem__))
        current[11] = (1, 2)
        self.assertFalse(runtime._still_owned(12, 10, identities, current.__getitem__))

    def test_mapping_requires_absolute_file_and_executable_permission(self):
        self.assertIsNone(runtime._mapping('1000-2000 rw-p 0 00:00 0 /private/data'))
        self.assertIsNone(runtime._mapping('1000-2000 r-xp 0 00:00 0 [vdso]'))
        parsed = runtime._mapping('1000-2000 r-xp 0 08:02 42 /usr/lib/a\\040b.so')
        self.assertEqual(parsed, {'path': '/usr/lib/a b.so', 'device': (8, 2), 'inode': 42, 'deleted': False})
        self.assertTrue(runtime._mapping('1000-2000 r-xp 0 08:02 42 /usr/lib/a (deleted)')['deleted'])

    def test_file_identity_mismatch_cannot_receive_hash(self):
        info = self.library.stat()
        with self.assertRaisesRegex(ValueError, 'device/inode'):
            runtime._file_hash(self.library, (os.major(info.st_dev), os.minor(info.st_dev)), info.st_ino + 1)

    def test_capture_only_reads_owned_maps_and_hides_bundle_root(self):
        self.process(10, 1, maps=self.mapping())
        self.process(11, 10, maps=self.mapping())
        self.process(12, 11, maps=self.mapping())
        self.process(99, 1, maps='THIS IS NOT A VALID MAP')
        original = runtime._maps
        with patch.object(runtime, '_maps', wraps=original) as maps:
            result = self.capture()
        self.assertEqual({call.args[0] for call in maps.call_args_list}, {10, 11, 12})
        self.assertEqual(result['counts']['processes'], 3)
        self.assertEqual(len(result['files']), 1)
        item = result['files'][0]
        self.assertEqual(item['path'], 'example.so')
        self.assertEqual(item['processes'], [10, 11, 12])
        self.assertEqual(item['sha256'], hashlib.sha256(self.library.read_bytes()).hexdigest())
        self.assertNotIn(str(self.root), json.dumps(result))
        self.assertFalse(result['claims']['complete_runtime_coverage'])

    def test_deleted_unowned_private_and_mismatched_maps_are_limitations(self):
        private = self.root / 'secret-host-name.so'
        private.write_bytes(b'private')
        self.process(10, 1, maps=self.mapping(inode=self.library.stat().st_ino + 1)
            + self.mapping().rstrip() + ' (deleted)\n' + self.mapping(private))
        result = self.capture()
        self.assertEqual(result['files'], [])
        self.assertEqual(len(result['limitations']), 3)
        self.assertNotIn(str(self.root), json.dumps(result))
        self.assertNotIn('secret-host-name', json.dumps(result))

    def test_symlink_outside_bundle_is_not_bundled(self):
        private = self.root / 'private.so'
        private.write_bytes(b'private')
        link = self.bundle / 'link.so'
        link.symlink_to(private)
        with self.assertRaisesRegex(ValueError, 'outside safe'):
            runtime._safe_path(str(link), self.bundle)

    def test_root_reuse_during_snapshot_does_not_read_maps(self):
        self.process(10, 1)
        with patch.object(runtime, '_read_identity', side_effect=[(1, 1), (1, 2)]), \
                patch.object(runtime, '_maps') as maps:
            result = self.capture()
        maps.assert_not_called()
        self.assertEqual(result['counts']['processes'], 0)
        self.assertTrue(result['limitations'])

    def test_pid_reuse_after_maps_discards_all_content(self):
        self.process(10, 1, maps=self.mapping())
        with patch.object(runtime, '_still_owned', side_effect=[True, False]):
            result = self.capture()
        self.assertEqual(result['files'], [])
        self.assertIn('identity changed', result['limitations'][0]['reason'])

    def test_mapping_unloaded_while_hashing_is_not_emitted(self):
        self.process(10, 1, maps=self.mapping())
        with patch.object(runtime, '_maps', side_effect=[
                [runtime._mapping(self.mapping())], []]):
            result = self.capture()
        self.assertEqual(result['files'], [])
        self.assertEqual(result['limitations'][0]['reason'], 'Executable mapping changed during hashing')

    def test_unreadable_maps_records_permission_limit(self):
        self.process(10, 1)
        with patch.object(runtime, '_maps', side_effect=PermissionError):
            result = self.capture()
        self.assertEqual(result['files'], [])
        self.assertIn('permission denied', result['limitations'][0]['reason'])

    def test_usrmerge_fallback_retains_exact_binary_and_source_versions(self):
        files = [{'path': '/usr/lib/x.so', 'scope': 'external'}]
        calls = []
        def query(args):
            calls.append(args)
            if args[0] == '-S':
                return 'libexample:amd64: /lib/x.so\n'
            return 'libexample:amd64\t1.2-3ubuntu1\texample\t1.2-3\n'
        limitations = []
        with patch.object(runtime, '_query', side_effect=query), \
                patch.object(runtime, '_file_hash', return_value='a' * 64), \
                patch.object(Path, 'resolve', return_value=Path('/usr/share/doc/libexample/copyright')), \
                patch.object(Path, 'stat', return_value=self.library.stat()):
            packages = runtime._packages(files, limitations)
        self.assertIn('/lib/x.so', calls[0])
        self.assertEqual(files[0]['packages'], ['libexample:amd64@1.2-3ubuntu1'])
        self.assertEqual(packages[0]['source_version'], '1.2-3')
        self.assertEqual(packages[0]['copyright_sha256'], 'a' * 64)
        self.assertEqual(limitations, [])

    def test_unowned_system_library_remains_explicit(self):
        files = [{'path': '/usr/lib/unowned.so', 'scope': 'external'}]
        limitations = []
        with patch.object(runtime, '_query', return_value=''):
            self.assertEqual(runtime._packages(files, limitations), [])
        self.assertEqual(files[0]['packages'], [])
        self.assertIn('no package metadata', limitations[0]['reason'])


if __name__ == '__main__':
    unittest.main()
