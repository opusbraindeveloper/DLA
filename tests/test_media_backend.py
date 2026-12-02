import hashlib
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
import unittest
import zipfile
from unittest.mock import patch

from drive_downloader.errors import AppError
from drive_downloader.__main__ import _open_engine
from drive_downloader.media_backend import bundled_backend, BACKEND_FILENAME
from drive_downloader.media_merge import MergeBackend
from drive_downloader.media_service import MediaBackend


class BundledMediaTests(unittest.TestCase):
    def test_launcher_opt_in_reaches_engine_with_both_trusted_backends(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            backend = MediaBackend(directory / 'backend.whl')
            merge = MergeBackend(directory / 'ffmpeg', directory / 'ffprobe')
            with (patch('drive_downloader.__main__.bundled_backend', return_value=backend),
                  patch('drive_downloader.__main__.bundled_merge_backend', return_value=merge)):
                for enabled in (False, True):
                    args = SimpleNamespace(data_dir=directory, enable_supervised_dash=enabled)
                    engine = _open_engine(args, notifications=False)
                    try:
                        self.assertEqual(engine.media.dash_remote, enabled)
                        self.assertIs(engine.media.backend, backend)
                        self.assertIs(engine.media.merge_backend, merge)
                    finally:
                        engine.close()

    def test_launcher_requires_both_backends_before_opening_database_for_dash(self):
        with tempfile.TemporaryDirectory() as root:
            args = SimpleNamespace(data_dir=Path(root), enable_supervised_dash=True)
            with (patch('drive_downloader.__main__.bundled_backend', return_value=None),
                  patch('drive_downloader.__main__.bundled_merge_backend', return_value=None),
                  self.assertRaisesRegex(RuntimeError, 'DASH requiere')):
                _open_engine(args, notifications=False)
            self.assertFalse((args.data_dir / 'tasks.db').exists())

    def test_absent_backend_keeps_source_install_optional(self):
        with tempfile.TemporaryDirectory() as root, patch('drive_downloader.media_backend.__file__', str(Path(root)/'media_backend.py')):
            self.assertIsNone(bundled_backend())

    def test_fixed_location_and_hash_are_required(self):
        with tempfile.TemporaryDirectory() as root:
            wheel = Path(root)/'backends'/BACKEND_FILENAME
            wheel.parent.mkdir(); wheel.write_bytes(b'fixture')
            with patch('drive_downloader.media_backend.__file__', str(Path(root)/'media_backend.py')):
                with self.assertRaises(AppError):
                    bundled_backend()
                with patch('drive_downloader.media_backend.BACKEND_SHA256', hashlib.sha256(b'fixture').hexdigest()):
                    self.assertEqual(bundled_backend().wheel, wheel)
                    with patch('drive_downloader.media_backend.sys.version_info', (3, 10)):
                        with self.assertRaises(AppError):
                            bundled_backend()

    def test_frozen_launcher_dispatches_worker_before_desktop_import(self):
        launcher = Path(__file__).resolve().parents[1]/'packaging/native-linux/launcher.py'
        with patch.object(sys, 'argv', ['dla', '--media-worker', '--backend-wheel', '/trusted/backend.whl']), patch('drive_downloader.media_worker.main', return_value=0) as worker, patch('drive_downloader.__main__.main') as desktop:
            with self.assertRaises(SystemExit) as result:
                runpy.run_path(str(launcher), run_name='__main__')
        self.assertEqual(result.exception.code, 0)
        worker.assert_called_once_with(['--backend-wheel', '/trusted/backend.whl'])
        desktop.assert_not_called()

    def test_frozen_backend_bytecode_cannot_override_verified_wheel(self):
        namespace = runpy.run_path(str(Path(__file__).resolve().parents[1]/'packaging/native-linux/media_bundle.py'))
        entries = [('yt_dlp', 'bad', 'PYMODULE'), ('yt_dlp.foo', 'bad', 'PYMODULE'), ('yt_dlp_other', 'keep', 'PYMODULE'), ('ssl', 'keep', 'PYMODULE')]
        self.assertEqual(namespace['without_backend_bytecode'](entries), entries[2:])
        self.assertEqual(namespace['media_inputs'](None), ([], [], []))
        with tempfile.TemporaryDirectory() as root:
            wheel = Path(root)/BACKEND_FILENAME; wheel.write_bytes(b'bad')
            with self.assertRaisesRegex(ValueError, 'integrity'):
                namespace['media_inputs'](wheel)

    def test_analysis_uses_real_files_but_ships_original_wheel(self):
        namespace = runpy.run_path(str(Path(__file__).resolve().parents[1]/'packaging/native-linux/media_bundle.py'))
        inputs = namespace['media_inputs']
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);wheel=root/BACKEND_FILENAME
            with zipfile.ZipFile(wheel,'w') as archive:
                archive.writestr('yt_dlp/__init__.py','')
                archive.writestr('yt_dlp/__pyinstaller/__init__.py','')
                archive.writestr('yt_dlp/__pyinstaller/hook-yt_dlp.py','# hook')
                archive.writestr('yt_dlp/example.py','value = 1')
            with patch.dict(inputs.__globals__,BACKEND_SHA256=hashlib.sha256(wheel.read_bytes()).hexdigest()):
                paths,data,modules=inputs(wheel,root/'analysis')
                self.assertEqual(paths,[str(root/'analysis')])
                self.assertTrue((Path(paths[0])/'yt_dlp/__pyinstaller/hook-yt_dlp.py').is_file())
                self.assertEqual(data,[(str(wheel),'drive_downloader/backends')])
                self.assertIn('yt_dlp.example',modules)
                self.assertNotIn('yt_dlp.__pyinstaller.hook-yt_dlp',modules)
                with self.assertRaises(FileExistsError):inputs(wheel,root/'analysis')

    def test_invalid_hash_never_creates_analysis_directory(self):
        inputs=runpy.run_path(str(Path(__file__).resolve().parents[1]/'packaging/native-linux/media_bundle.py'))['media_inputs']
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);wheel=root/BACKEND_FILENAME;wheel.write_bytes(b'bad')
            with self.assertRaisesRegex(ValueError,'integrity'):inputs(wheel,root/'analysis')
            self.assertFalse((root/'analysis').exists())

    def test_even_verified_archive_cannot_escape_analysis_directory(self):
        inputs=runpy.run_path(str(Path(__file__).resolve().parents[1]/'packaging/native-linux/media_bundle.py'))['media_inputs']
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);wheel=root/BACKEND_FILENAME
            with zipfile.ZipFile(wheel,'w') as archive:archive.writestr('../escaped','bad')
            with patch.dict(inputs.__globals__,BACKEND_SHA256=hashlib.sha256(wheel.read_bytes()).hexdigest()):
                with self.assertRaisesRegex(ValueError,'archive path'):inputs(wheel,root/'analysis')
            self.assertFalse((root/'escaped').exists())
