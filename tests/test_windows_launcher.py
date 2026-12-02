import argparse
from contextlib import nullcontext
import os
from pathlib import Path
import signal
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

from drive_downloader import __main__ as launcher, google_drive_api, server, windows_state, windows_storage
from drive_downloader.errors import AppError


class WindowsLauncherTests(unittest.TestCase):
    def test_windows_launch_accepts_an_explicit_drive_key_file(self):
        key_file = Path('drive-key.txt')
        with (patch.object(launcher, 'os', SimpleNamespace(name='nt')),
              patch.object(launcher, '_windows_browser') as browser):
            browser.return_value = None
            self.assertEqual(launcher.main(['launch', '--drive-api-key-file', str(key_file)]), 0)
        args, = browser.call_args.args
        self.assertEqual((args.port, args.drive_api_key_file), (0, key_file))
        with (patch.object(windows_state, 'runtime_mutex', return_value=nullcontext()),
              patch.object(windows_state, 'private_state_directory', return_value=nullcontext()),
              patch.object(launcher, '_browser_session') as session):
            launcher._windows_browser(args)
        session.assert_called_once_with(args)

    def test_private_key_acl_is_checked_on_the_open_handle_before_reading(self):
        key = b'A' * 28
        root = Mock()
        root.parent.return_value = nullcontext((12, 'key.txt'))
        root.fstat_file.return_value = SimpleNamespace(st_nlink=1, st_size=len(key))
        root._native.file.return_value = 31
        root._native.crt.get_osfhandle.return_value = 42
        security = Mock()
        stream = Mock()

        def read(_):
            security.verify.assert_called_with(42, private_read=True)
            return key

        stream.read.side_effect = read
        with (patch.object(windows_state, 'WindowsDestination', return_value=nullcontext(root)),
              patch.object(windows_state, '_Security', return_value=security),
              patch.object(windows_state.os, 'fdopen', return_value=nullcontext(stream))):
            self.assertEqual(windows_state.read_private_file('key.txt', 132), key)
            root._native.file.assert_called_once_with(12, 'key.txt', False, read_control=True)
            stream.read.assert_called_once_with(133)
            stream.reset_mock()
            security.verify.side_effect = AppError('file_access_permissions')
            with self.assertRaises(AppError):
                windows_state.read_private_file('key.txt', 132)
            stream.read.assert_not_called()
            security.reset_mock()
            root.fstat_file.return_value = SimpleNamespace(st_nlink=2, st_size=len(key))
            with self.assertRaises(AppError):
                windows_state.read_private_file('key.txt', 132)
            security.verify.assert_not_called()
            stream.read.assert_not_called()

    def test_windows_key_loader_sanitizes_rejected_credentials(self):
        key = 'A' * 28
        with (patch.object(google_drive_api, 'os', SimpleNamespace(name='nt')),
              patch.object(windows_state, 'read_private_file', return_value=(key + '\r\n').encode()) as read):
            self.assertEqual(google_drive_api.read_drive_api_key('key.txt'), key)
            read.assert_called_once_with('key.txt', 132)
            read.side_effect = ValueError(key)
            with self.assertRaises(google_drive_api.ProviderError) as caught:
                google_drive_api.read_drive_api_key('key.txt')
        self.assertEqual(caught.exception.diagnostic.code, 'provider_drive_api_key_file_invalid')
        self.assertNotIn(key, str(caught.exception))

    def test_native_key_handle_requests_read_control_and_denies_write_and_delete_sharing(self):
        native = windows_storage._Native.__new__(windows_storage._Native)
        native._relative = Mock(return_value=21)
        native._verified = Mock()
        native.crt = Mock()
        native.crt.open_osfhandle.return_value = 17
        with patch.object(os, 'O_BINARY', 0x8000, create=True):
            self.assertEqual(native.file(12, 'key.txt', False, read_control=True), 17)
        access = (windows_storage._READ_DATA | windows_storage._READ_ATTRIBUTES |
                  windows_storage._READ_CONTROL)
        native._relative.assert_called_once_with(12, 'key.txt', access,
                                                  windows_storage._NON_DIRECTORY_FILE,
                                                  windows_storage._OPEN, windows_storage._SHARE_READ)

    def test_runtime_mutex_stays_open_until_the_session_exits(self):
        kernel = Mock()
        kernel.CreateMutexW.return_value = 123
        with patch.object(windows_state.ctypes, 'WinDLL', return_value=kernel, create=True):
            with windows_state.runtime_mutex():
                kernel.CreateMutexW.assert_called_once_with(None, False, windows_state._RUNTIME_MUTEX)
                kernel.CloseHandle.assert_not_called()
        kernel.CloseHandle.assert_called_once_with(123)

    def test_acl_requires_only_the_owner_and_system(self):
        user = 'S-1-5-21-1-2-3-1001'
        entries = [(0, 3, 0x1F01FF, user), (0, 3, 0x1F01FF, windows_state._SYSTEM)]
        check = windows_state._private_acl
        self.assertTrue(check(user, user, True, entries, directory=True))
        self.assertFalse(check(user, user, False, entries, directory=True))
        self.assertFalse(check(user, windows_state._SYSTEM, True, entries, directory=True))
        self.assertFalse(check(user, user, True, entries + [(0, 3, 0x1F01FF, 'S-1-1-0')], directory=True))
        self.assertFalse(check(user, user, True, [entries[0], entries[0]], directory=True))
        self.assertFalse(check(user, user, True, [(1, 3, 0x1F01FF, user), entries[1]], directory=True))
        inherited = [(0, 16, 0x1F01FF, principal) for _, _, _, principal in entries]
        self.assertTrue(check(user, user, False, inherited, directory=False))

    def test_key_acl_accepts_owner_only_read_and_rejects_other_readers(self):
        user = 'S-1-5-21-1-2-3-1001'
        read = [(0, 0, windows_storage._READ_DATA, user)]
        self.assertTrue(windows_state._private_read_acl(user, user, read))
        self.assertTrue(windows_state._private_read_acl(
            user, user, read + [(0, 16, 0x1F01FF, windows_state._SYSTEM)]))
        self.assertFalse(windows_state._private_read_acl(
            user, user, read + [(0, 0, windows_storage._READ_DATA, 'S-1-1-0')]))
        self.assertFalse(windows_state._private_read_acl(
            user, windows_state._SYSTEM, read))

    def test_launch_uses_an_ephemeral_token_and_closes_the_engine(self):
        args = argparse.Namespace(data_dir=Path('example-state'), port=0)
        engine, service = Mock(), Mock()
        service.__enter__ = Mock(return_value=service)
        service.__exit__ = Mock(return_value=False)
        with (patch.object(windows_state, 'runtime_mutex', return_value=nullcontext()) as mutex,
              patch.object(windows_state, 'private_state_directory', return_value=nullcontext()) as state,
              patch.object(launcher, '_open_engine', return_value=engine),
              patch.object(launcher, 'LocalServer', return_value=service) as local,
              patch.object(launcher, '_serve_requests', side_effect=RuntimeError('browser unavailable')) as run,
              patch.object(launcher, 'write_token') as write,
              patch.object(launcher, 'read_token') as read,
              patch.object(launcher.secrets, 'token_urlsafe', return_value='memory-token')):
            with self.assertRaisesRegex(RuntimeError, 'browser unavailable'):
                launcher._windows_browser(args)
        state.assert_called_once_with(args.data_dir)
        mutex.assert_called_once_with()
        local.assert_called_once_with(0, engine, 'memory-token')
        run.assert_called_once_with(service, engine, open_browser=True, shutdown=None)
        write.assert_not_called()
        read.assert_not_called()
        service.__exit__.assert_called_once()
        engine.close.assert_called_once()

    def test_browser_opens_the_bound_address_and_signal_handlers_are_restored(self):
        engine = Mock()
        service = Mock(expected_origin='http://127.0.0.1:53005', token='memory-token')
        installed = {}

        def set_handler(signum, handler):
            previous = installed.get(signum, signal.SIG_DFL)
            installed[signum] = handler
            return previous

        service.handle_request.side_effect = lambda: installed[signal.SIGINT]()
        with (patch.object(launcher.signal, 'signal', side_effect=set_handler),
              patch.object(launcher.webbrowser, 'open', return_value=True) as browse):
            launcher._serve_requests(service, engine, open_browser=True)
        engine.start.assert_called_once()
        service.handle_request.assert_called_once()
        browse.assert_called_once_with('http://127.0.0.1:53005/#token=memory-token', new=1)
        self.assertEqual(installed, {signal.SIGINT: signal.SIG_DFL, signal.SIGTERM: signal.SIG_DFL})

    def test_windows_bind_requests_exclusive_access_before_binding(self):
        instance = object.__new__(server.LocalServer)
        instance.socket = Mock()
        with (patch.object(server.os, 'name', 'nt'),
              patch.object(server.socket, 'SO_EXCLUSIVEADDRUSE', 234, create=True),
              patch.object(server.ThreadingHTTPServer, 'server_bind') as bind):
            bind.side_effect = lambda: self.assertFalse(instance.allow_reuse_address)
            instance.server_bind()
        instance.socket.setsockopt.assert_called_once_with(server.socket.SOL_SOCKET, 234, 1)
        bind.assert_called_once()


@unittest.skipUnless(os.name == 'nt', 'requires native Windows ACLs')
class WindowsNativeStateTests(unittest.TestCase):
    def test_reads_a_private_drive_key_and_refuses_multiple_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'DLA'
            with windows_state.private_state_directory(root):
                key = root / 'key.txt'
                key.write_bytes(b'A' * 28)
                self.assertEqual(google_drive_api.read_drive_api_key(key), 'A' * 28)
                os.link(key, root / 'alias')
                with self.assertRaises(google_drive_api.ProviderError):
                    google_drive_api.read_drive_api_key(key)

    def test_new_private_state_and_sqlite_files_can_be_reopened(self):
        from drive_downloader.storage import Database

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'DLA'
            with windows_state.private_state_directory(root):
                database = Database(root / 'tasks.db')
                database.close()
                (root / 'inherited').mkdir()
            with windows_state.private_state_directory(root):
                database = Database(root / 'tasks.db')
                database.close()
            with self.assertRaises(AppError):
                with windows_state.private_state_directory(root / 'inherited'):
                    self.fail('inherited directory ACL was accepted as the state root')

    def test_native_loopback_rejects_duplicate_binding_and_requires_the_session_token(self):
        with server.LocalServer(0, None, 'test-session-token') as local:
            self.assertEqual(local.server_address[0], '127.0.0.1')
            with self.assertRaises(OSError):
                server.LocalServer(local.server_port, None, 'other-token')
            worker = threading.Thread(target=local.serve_forever, daemon=True)
            worker.start()
            try:
                opener = build_opener(ProxyHandler({}))
                url = local.expected_origin + '/api/health'
                with self.assertRaises(HTTPError) as caught:
                    opener.open(url, timeout=3)
                self.assertEqual(caught.exception.code, 401)
                caught.exception.close()
                request = Request(url, headers={'X-App-Token': 'test-session-token'})
                with opener.open(request, timeout=3) as response:
                    self.assertEqual(response.status, 200)
            finally:
                local.shutdown()
                worker.join(3)
