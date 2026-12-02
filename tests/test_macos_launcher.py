from argparse import Namespace
from contextlib import nullcontext
import ctypes
import errno
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from drive_downloader import __main__ as launcher, google_drive_api, macos_picker, macos_state, server
from drive_downloader.errors import AppError


class MacOSLauncherTests(unittest.TestCase):
    def test_macos_launch_uses_protected_state_and_no_token_file(self):
        args = Namespace(data_dir=Path('/state'), port=0)
        engine, service = Mock(), Mock()
        service.__enter__ = Mock(return_value=service)
        service.__exit__ = Mock(return_value=False)
        with (patch.object(launcher.sys, 'platform', 'darwin'),
              patch.object(macos_state, 'private_state_directory', return_value=nullcontext()) as state,
              patch.object(launcher, '_open_engine', return_value=engine) as open_engine,
              patch.object(launcher, 'LocalServer', return_value=service) as local,
              patch.object(launcher, '_serve_requests') as loop,
              patch.object(launcher, 'write_token') as token_file,
              patch.object(launcher.secrets, 'token_urlsafe', return_value='memory-only')):
            launcher.launch(args)
        state.assert_called_once_with(args.data_dir)
        open_engine.assert_called_once_with(args, notifications=False)
        local.assert_called_once_with(0, engine, 'memory-only')
        loop.assert_called_once_with(service, engine, open_browser=True, shutdown=None)
        token_file.assert_not_called()
        engine.close.assert_called_once()

    def test_macos_cli_sets_default_ephemeral_port_and_accepts_optional_drive_key(self):
        with (patch.object(launcher.sys, 'platform', 'darwin'),
              patch.object(launcher, '_macos_browser', return_value=None) as browser):
            self.assertEqual(launcher.main(['launch', '--drive-api-key-file', '/private/key']), 0)
        args = browser.call_args.args[0]
        self.assertEqual(args.port, 0)
        self.assertEqual(args.drive_api_key_file, Path('/private/key'))

    def test_opens_finder_only_after_checking_registered_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory).resolve()
            info = path.stat()
            job = {'destination': str(path), 'device': info.st_dev, 'inode': info.st_ino}
            with (patch.object(server.sys, 'platform', 'darwin'),
                  patch.object(server.subprocess, 'Popen') as start):
                self.assertEqual(server.open_destination(job), {'opened': True})
                start.assert_called_once()
                self.assertEqual(start.call_args.args[0], ['/usr/bin/open', '-b', 'com.apple.finder', str(path)])
                start.reset_mock()
                with self.assertRaises(OSError):
                    server.open_destination(dict(job, inode=info.st_ino + 1))
                start.assert_not_called()


class MacOSPickerTests(unittest.TestCase):
    def test_initial_path_is_an_argument_and_unicode_result_is_revalidated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            initial = root / 'inicio "seguro"'
            selected = root / 'vídeo\ncarpeta '
            initial.mkdir()
            selected.mkdir()
            picker = macos_picker.MacOSFolderPicker()
            result_bytes = (str(selected) + '/\n').encode('utf-8')
            with patch.object(picker, 'run', return_value=result_bytes) as run:
                result = picker.pick(str(initial))
            self.assertEqual(result, {'path': str(selected), 'cancelled': False})
            command, script = run.call_args.args
            self.assertEqual(command, ['/usr/bin/osascript', '-s', 'h', '-', str(initial)])
            self.assertIn(b'choose folder', script)
            self.assertNotIn(str(initial).encode(), script)

    def test_cancel_and_invalid_result_are_distinct(self):
        picker = macos_picker.MacOSFolderPicker()
        with patch.object(picker, 'run', side_effect=[b'\n', b'relative\n', b'/invalid\xff\n']):
            self.assertEqual(picker.pick(), {'path': None, 'cancelled': True})
            for _ in range(2):
                with self.assertRaises(AppError) as caught:
                    picker.pick()
                self.assertEqual(caught.exception.code, 'directory_picker_invalid')

    def test_does_not_open_dialog_for_symlink_initial_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            alias = root / 'alias'
            alias.symlink_to(root, target_is_directory=True)
            picker = macos_picker.MacOSFolderPicker()
            with patch.object(picker, 'run') as run:
                with self.assertRaises(AppError) as caught:
                    picker.pick(str(alias))
                self.assertEqual(caught.exception.code, 'initial_directory_missing')
            run.assert_not_called()


class MacOSStateTests(unittest.TestCase):
    def test_uses_private_mode_and_refuses_a_public_existing_state_file(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(macos_state, 'check_private_acl'):
            root = Path(directory).resolve() / 'DLA'
            with macos_state.private_state_directory(root):
                self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            state = root / 'tasks.db-wal'
            state.write_bytes(b'preserved')
            state.chmod(0o644)
            with self.assertRaises(AppError):
                with macos_state.private_state_directory(root):
                    self.fail('unsafe state file was accepted')
            self.assertEqual(state.read_bytes(), b'preserved')

    def test_acl_allows_only_the_owner_and_releases_native_objects(self):
        libc = Mock()
        libc.acl_get_fd_np.return_value = 123
        owner = b'owner-identifier'
        acl_user = ctypes.create_string_buffer(owner, 16)
        libc.acl_get_qualifier.return_value = ctypes.addressof(acl_user)

        def entry(_acl, index, output):
            if index == macos_state._ACL_FIRST_ENTRY:
                ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))[0] = 17
                return 0
            ctypes.set_errno(errno.EINVAL)
            return -1

        def tag(_entry, output):
            ctypes.cast(output, ctypes.POINTER(ctypes.c_int))[0] = macos_state._ACL_ALLOW
            return 0

        def uid(_owner, output):
            ctypes.memmove(output, owner, 16)
            return 0

        libc.acl_get_entry.side_effect = entry
        libc.acl_get_tag_type.side_effect = tag
        libc.mbr_uid_to_uuid.side_effect = uid
        with patch.object(macos_state.ctypes, 'CDLL', return_value=libc):
            macos_state.check_private_acl(42, 501)
            acl_user.raw = bytes(16)
            with self.assertRaises(AppError):
                macos_state.check_private_acl(42, 501)
        self.assertEqual([call.args[0] for call in libc.acl_free.call_args_list],
                         [ctypes.addressof(acl_user), 123] * 2)

    def test_no_acl_and_failed_acl_lookup_are_distinct(self):
        libc = Mock()

        def missing(fd, kind):
            self.assertEqual((fd, kind), (12, 0x100))
            ctypes.set_errno(errno.ENOENT)
            return None

        libc.acl_get_fd_np.side_effect = missing
        with patch.object(macos_state.ctypes, 'CDLL', return_value=libc):
            macos_state.check_private_acl(12, 501)
            libc.acl_get_fd_np.side_effect = None
            libc.acl_get_fd_np.return_value = None
            ctypes.set_errno(errno.EACCES)
            with self.assertRaises(AppError):
                macos_state.check_private_acl(12, 501)
        libc.acl_free.assert_not_called()

    def test_drive_key_rejects_an_acl_grant_even_with_mode_0600(self):
        with tempfile.TemporaryDirectory() as directory:
            key = Path(directory) / 'key'
            key.write_text('A' * 30, encoding='ascii')
            key.chmod(0o600)
            with (patch.object(google_drive_api.sys, 'platform', 'darwin'),
                  patch.object(macos_state, 'check_private_acl',
                               side_effect=AppError('macos_private_state_required')) as acl):
                with self.assertRaises(google_drive_api.ProviderError) as caught:
                    google_drive_api.read_drive_api_key(key)
            self.assertEqual(caught.exception.diagnostic.code, 'provider_drive_api_key_file_invalid')
            acl.assert_called_once()


@unittest.skipUnless(sys.platform == 'darwin', 'requires native macOS ACLs')
class MacOSNativeStateTests(unittest.TestCase):
    def test_reopens_private_state_and_rejects_acl_grant_to_everyone(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / 'DLA'
            with macos_state.private_state_directory(root):
                pass
            with macos_state.private_state_directory(root):
                pass
            subprocess.run(['/bin/chmod', '+a', 'everyone allow list,search', str(root)],
                           capture_output=True, check=True, timeout=10)
            with self.assertRaises(AppError):
                with macos_state.private_state_directory(root):
                    self.fail('ACL granting access to everyone was accepted')
