import hashlib
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

from drive_downloader.errors import AppError
from drive_downloader.media_merge_backend import bundled_merge_backend


class MergeBundleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.directory = self.root/'backends/ffmpeg-linux-x86_64'
        self.directory.mkdir(parents=True)
        self.paths = [self.directory/name for name in ('ffmpeg','ffprobe')]
        self.hashes = {}
        for path in self.paths:
            path.write_bytes(path.name.encode()); path.chmod(0o700)
            self.hashes[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
        for target, value in (('__file__',str(self.root/'media_merge_backend.py')),
                              ('MERGE_SHA256',self.hashes)):
            mock = patch('drive_downloader.media_merge_backend.'+target,value)
            mock.start(); self.addCleanup(mock.stop)

    def test_fixed_pair_and_optional_absence(self):
        backend = bundled_merge_backend()
        self.assertEqual((backend.ffmpeg,backend.ffprobe),tuple(self.paths))
        for path in self.paths: path.unlink()
        self.assertIsNone(bundled_merge_backend())

    def test_partial_pair_is_rejected(self):
        self.paths[0].unlink()
        with self.assertRaises(AppError): bundled_merge_backend()

    def test_only_the_system_package_marker_enables_the_ubuntu_pair(self):
        for path in self.paths:
            path.unlink()
        marker = self.directory.parent / 'use-ubuntu-ffmpeg'
        with patch('drive_downloader.media_merge_backend.ubuntu_merge_backend') as system:
            self.assertIsNone(bundled_merge_backend())
            system.assert_not_called()
            marker.touch()
            self.assertIs(bundled_merge_backend(), system.return_value)
            system.assert_called_once_with()
            with patch('sys.frozen', True, create=True):
                self.assertIsNone(bundled_merge_backend())

    def test_modified_binary_is_rejected(self):
        self.paths[0].write_bytes(b'changed')
        with self.assertRaises(AppError): bundled_merge_backend()

    def test_symlink_is_rejected_even_with_matching_content(self):
        path=self.paths[0]; target=self.root/'target';path.rename(target);path.symlink_to(target)
        with self.assertRaises(AppError): bundled_merge_backend()

    def test_non_executable_is_rejected(self):
        self.paths[0].chmod(0o600)
        with self.assertRaises(AppError): bundled_merge_backend()

    def test_wrong_architecture_is_rejected(self):
        with patch('drive_downloader.media_merge_backend.platform.machine',return_value='aarch64'):
            with self.assertRaises(AppError): bundled_merge_backend()

    def test_packaging_requires_verified_explicit_pair(self):
        bundle=runpy.run_path(str(Path(__file__).resolve().parents[1]/'packaging/native-linux/media_bundle.py'))
        inputs=bundle['merge_inputs']
        self.assertEqual(inputs(None,None),[])
        with self.assertRaises(ValueError): inputs(self.paths[0],None)
        entries=inputs(*self.paths)
        self.assertEqual([entry[2] for entry in entries],['BINARY','BINARY'])
        self.paths[1].write_bytes(b'changed')
        with self.assertRaises(AppError): inputs(*self.paths)
