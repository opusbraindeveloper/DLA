from contextlib import nullcontext
import ctypes
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from drive_downloader import server, windows_picker, windows_picker_worker as worker
from drive_downloader.errors import AppError


class WindowsPickerWorkerTests(unittest.TestCase):
    def test_com_method_reads_the_declared_vtable_slot(self):
        signature = ctypes.CFUNCTYPE(worker._HRESULT, worker._HANDLE, worker._UINT)
        received = []

        @signature
        def set_options(interface, options):
            received.append((interface, options))
            return 0

        table = (worker._HANDLE * 11)()
        table[worker._SET_OPTIONS] = ctypes.cast(set_options, worker._HANDLE).value
        instance = ctypes.pointer(ctypes.cast(table, ctypes.POINTER(worker._HANDLE)))
        handle = ctypes.cast(instance, worker._HANDLE)
        with patch.object(worker.ctypes, 'WINFUNCTYPE', ctypes.CFUNCTYPE, create=True):
            call = worker._method(handle, worker._SET_OPTIONS, worker._HRESULT, worker._UINT)
            self.assertEqual(call(handle, worker._PICK_OPTIONS), 0)
        self.assertEqual(received, [(handle.value, worker._PICK_OPTIONS)])

    def run_dialog(self, show_result):
        ole, shell = Mock(), Mock()
        display = ctypes.create_unicode_buffer('C:\\descargas\\vídeo')

        def put(pointer, kind, value):
            ctypes.cast(pointer, ctypes.POINTER(kind))[0] = value

        def instance(_class, outer, scope, interface, output):
            put(output, worker._HANDLE, 100)
            return 0

        def parse(initial, context, interface, output):
            self.assertEqual(initial, 'C:\\descargas')
            put(output, worker._HANDLE, 200)
            return 0

        def get_options(dialog, output):
            put(output, worker._UINT, 0x280 | 0x1000)
            return 0

        def get_result(dialog, output):
            put(output, worker._HANDLE, 300)
            return 0

        def get_path(item, name_format, output):
            self.assertEqual(name_format, worker._SIGDN_FILESYSPATH)
            put(output, worker._HANDLE, ctypes.addressof(display))
            return 0

        ole.CoInitializeEx.return_value = 0
        ole.CoCreateInstance.side_effect = instance
        shell.SHCreateItemFromParsingName.side_effect = parse
        set_options, set_folder, release = Mock(return_value=0), Mock(return_value=0), Mock()
        methods = {worker._GET_OPTIONS: get_options, worker._SET_OPTIONS: set_options,
                   worker._SET_FOLDER: set_folder, worker._SHOW: lambda *_: show_result,
                   worker._GET_RESULT: get_result, worker._GET_DISPLAY_NAME: get_path,
                   worker._RELEASE: release}
        with (patch.object(worker.ctypes, 'WinDLL', side_effect={'ole32': ole, 'shell32': shell}.__getitem__,
                           create=True),
              patch.object(worker, '_method', side_effect=lambda _, slot, *args: methods[slot])):
            result = worker.pick('C:\\descargas')
        self.assertEqual(set_options.call_args.args[1], worker._PICK_OPTIONS | 0x1000)
        self.assertEqual(set_folder.call_args.args[1].value, 200)
        self.assertEqual([call.args[0].value for call in release.call_args_list],
                         [200, 100] if result is None else [300, 200, 100])
        ole.CoUninitialize.assert_called_once_with()
        self.assertEqual(ole.CoTaskMemFree.call_count, int(result is not None))
        return result

    def test_returns_unicode_filesystem_path_and_frees_native_objects(self):
        self.assertEqual(self.run_dialog(0), 'C:\\descargas\\vídeo')

    def test_treats_shell_cancellation_as_a_normal_result(self):
        self.assertIsNone(self.run_dialog(worker._CANCELLED))


class WindowsFolderPickerTests(unittest.TestCase):
    def setUp(self):
        self.picker = windows_picker.WindowsFolderPicker()
        self.addCleanup(self.picker.close)
        self.process = Mock(returncode=0)
        self.process.poll.return_value = 0
        flags = patch.object(subprocess, 'CREATE_NO_WINDOW', 16, create=True)
        self.addCleanup(flags.stop)
        flags.start()
        spawn = patch.object(subprocess, 'Popen', return_value=self.process)
        self.addCleanup(spawn.stop)
        self.spawn = spawn.start()

    def test_sends_input_via_pipe_and_revalidates_the_returned_path(self):
        initial, final = 'C:/descargas', 'C:/descargas/vídeo'
        self.process.communicate.return_value = (json.dumps(final).encode('ascii'), None)
        with patch.object(windows_picker, 'WindowsDestination', return_value=nullcontext()) as validate:
            result = self.picker.pick(initial)
        self.assertEqual(result, {'path': str(Path(final)), 'cancelled': False})
        self.assertEqual([call.args[0] for call in validate.call_args_list], [Path(initial), Path(final)])
        command = self.spawn.call_args.args[0]
        self.assertNotIn(initial, command)
        self.assertEqual(json.loads(self.process.communicate.call_args.args[0]), str(Path(initial)))
        self.assertLess(self.process.communicate.call_args.kwargs['timeout'], 300)

    def test_cancel_does_not_try_to_open_a_destination(self):
        self.process.communicate.return_value = (b'null', None)
        with patch.object(windows_picker, 'WindowsDestination') as validate:
            self.assertEqual(self.picker.pick(), {'path': None, 'cancelled': True})
        validate.assert_not_called()

    def test_refuses_a_destination_rejected_by_the_writer(self):
        self.process.communicate.return_value = (b'"//server/share/data"', None)
        with patch.object(windows_picker, 'WindowsDestination', side_effect=ValueError):
            with self.assertRaises(AppError) as caught:
                self.picker.pick()
        self.assertEqual(caught.exception.code, 'directory_picker_invalid')

    def test_timeout_kills_and_reaps_worker(self):
        self.process.communicate.side_effect = [subprocess.TimeoutExpired('worker', 290), (b'', None)]
        with self.assertRaises(AppError) as caught:
            self.picker.pick()
        self.assertEqual(caught.exception.code, 'windows_directory_picker_unavailable')
        self.process.kill.assert_called_once_with()
        self.assertEqual(self.process.communicate.call_count, 2)

    def test_server_close_ends_active_picker_and_rejects_new_requests(self):
        local = object.__new__(server.LocalServer)
        local._folder_picker = self.picker

        def during_dialog(*args, **kwargs):
            with self.assertRaises(AppError):
                local.select_directory('')
            self.process.poll.return_value = None
            with patch.object(server.ThreadingHTTPServer, 'server_close') as close:
                local.server_close()
            close.assert_called_once_with()
            self.process.poll.return_value = 0
            return b'null', None

        self.process.communicate.side_effect = during_dialog
        self.assertEqual(local.select_directory(''), {'path': None, 'cancelled': True})
        self.process.kill.assert_called_once_with()
        self.process.wait.assert_called_once_with(timeout=5)
        with self.assertRaises(AppError):
            local.select_directory('')
        self.spawn.assert_called_once()

    def test_authenticated_picker_route_preserves_cancel_contract(self):
        local = object.__new__(server.LocalServer)
        local.expected_host = '127.0.0.1:53005'
        local.expected_origin = 'http://' + local.expected_host
        local.token = 'test-session-token'
        local._folder_picker = self.picker
        handler = object.__new__(server.Handler)
        handler.server = local
        handler.path = '/api/pick-directory'
        handler.headers = Message()
        handler.headers['Host'] = local.expected_host
        handler.headers['Content-Type'] = 'application/json'
        handler.headers['Content-Length'] = '2'
        handler.rfile = BytesIO(b'{}')
        handler.fail = Mock()
        handler.send = Mock()
        handler.do_POST()
        handler.fail.assert_called_once_with(401, 'auth_required')
        self.spawn.assert_not_called()
        handler.headers['X-App-Token'] = local.token
        handler.close_connection = False
        self.process.communicate.return_value = (b'null', None)
        handler.do_POST()
        handler.send.assert_called_once_with(200, {'path': None, 'cancelled': True})
