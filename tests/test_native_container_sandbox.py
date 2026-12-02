import builtins
import io
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

from drive_downloader import desktop


class NativeContainerSandboxTests(unittest.TestCase):
    def test_non_linux_does_not_probe(self):
        with patch.object(desktop.sys, "platform", "darwin"), \
                patch.object(Path, "stat") as stat, \
                patch.object(desktop.subprocess, "run") as run:
            desktop.require_native_container_sandbox()
        stat.assert_not_called()
        run.assert_not_called()

    def test_absent_container_marker_does_not_probe(self):
        with patch.object(desktop.sys, "platform", "linux"), \
                patch.object(Path, "stat", side_effect=FileNotFoundError) as stat, \
                patch.object(desktop.subprocess, "run") as run:
            desktop.require_native_container_sandbox()
        stat.assert_called_once_with()
        run.assert_not_called()

    def test_supported_container_uses_fixed_bounded_probe(self):
        paths = []

        def marker_stat(path):
            paths.append(path)

        with patch.object(desktop.sys, "platform", "linux"), \
                patch.object(Path, "stat", marker_stat), \
                patch.object(desktop.subprocess, "run") as run:
            desktop.require_native_container_sandbox()
        self.assertEqual(paths, [Path("/run/.containerenv")])
        run.assert_called_once_with(
            ["/usr/bin/bwrap", "--ro-bind", "/", "/", "--proc", "/proc",
             "--dev", "/dev", "--unshare-all", "/usr/bin/true"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, shell=False, check=True, timeout=5,
        )

    def assert_probe_rejected(self, failure):
        with patch.object(desktop.sys, "platform", "linux"), \
                patch.object(Path, "stat"), \
                patch.object(desktop.subprocess, "run", side_effect=failure), \
                self.assertRaisesRegex(RuntimeError, "bubblewrap sandbox is unavailable") as raised:
            desktop.require_native_container_sandbox()
        self.assertNotIn("private-fixture", str(raised.exception))
        self.assertTrue(raised.exception.__suppress_context__)

    def test_probe_failure_is_rejected_without_raw_error(self):
        self.assert_probe_rejected(subprocess.CalledProcessError(
            1, ["/private-fixture/bwrap"], stderr=b"/private-fixture/error"))

    def test_missing_bubblewrap_is_rejected_without_raw_error(self):
        self.assert_probe_rejected(FileNotFoundError("/private-fixture/bwrap"))

    def test_probe_timeout_is_rejected_without_raw_error(self):
        self.assert_probe_rejected(subprocess.TimeoutExpired("/private-fixture/bwrap", 5))

    def test_probe_permission_failure_is_rejected_without_raw_error(self):
        self.assert_probe_rejected(PermissionError("/private-fixture/bwrap"))

    def test_unreadable_marker_fails_closed(self):
        with patch.object(desktop.sys, "platform", "linux"), \
                patch.object(Path, "stat", side_effect=PermissionError("/private-fixture/marker")), \
                patch.object(desktop.subprocess, "run") as run, \
                self.assertRaisesRegex(RuntimeError, "bubblewrap sandbox is unavailable") as raised:
            desktop.require_native_container_sandbox()
        run.assert_not_called()
        self.assertNotIn("private-fixture", str(raised.exception))

    def test_guard_precedes_gi_import(self):
        imported = []
        real_import = builtins.__import__

        def record_import(name, *args, **kwargs):
            imported.append(name)
            return real_import(name, *args, **kwargs)

        with patch.object(desktop, "require_native_container_sandbox",
                          side_effect=RuntimeError("sandbox fixture")), \
                patch("builtins.__import__", side_effect=record_import), \
                self.assertRaisesRegex(RuntimeError, "sandbox fixture"):
            desktop.load_native_libraries()
        self.assertNotIn("gi", imported)
        self.assertNotIn("gi.repository", imported)

    def test_supported_hosts_still_load_required_native_libraries(self):
        gi = ModuleType("gi")
        gi.require_version = Mock()
        repository = ModuleType("gi.repository")
        repository.GLib, repository.Gtk, repository.WebKit2 = object(), object(), object()
        for marker_error in (FileNotFoundError(), None):
            with self.subTest(container=marker_error is None), \
                    patch.object(desktop.sys, "platform", "linux"), \
                    patch.object(Path, "stat", side_effect=marker_error), \
                    patch.object(desktop.subprocess, "run"), \
                    patch.dict("sys.modules", {"gi": gi, "gi.repository": repository}):
                self.assertEqual(desktop.load_native_libraries(),
                                 (repository.GLib, repository.Gtk, repository.WebKit2))
            self.assertEqual(gi.require_version.call_args_list,
                             [(("Gtk", "3.0"),), (("WebKit2", "4.1"),)])
            gi.require_version.reset_mock()

    def test_direct_window_guard_precedes_staging(self):
        with patch.object(desktop, "require_native_container_sandbox",
                          side_effect=RuntimeError("sandbox fixture")), \
                patch.object(desktop.tempfile, "TemporaryDirectory") as staging, \
                self.assertRaisesRegex(RuntimeError, "sandbox fixture"):
            desktop.NativeWindow("http://127.0.0.1:45123", "fixture")
        staging.assert_not_called()

    def test_desktop_command_rejects_before_engine_server_or_data_creation(self):
        from drive_downloader import __main__ as launcher

        with tempfile.TemporaryDirectory() as temporary:
            data = Path(temporary) / "private-fixture-data"
            error = io.StringIO()
            with patch.object(desktop, "require_native_container_sandbox",
                              side_effect=RuntimeError("sandbox fixture")), \
                    patch("drive_downloader.engine.Engine") as engine, \
                    patch.object(launcher, "LocalServer") as server, \
                    redirect_stderr(error):
                result = launcher.main(["desktop", "--data-dir", str(data)])
            self.assertEqual(result, 1)
            self.assertEqual(error.getvalue(), "Error: sandbox fixture\n")
            self.assertFalse(data.exists())
            engine.assert_not_called()
            server.assert_not_called()


if __name__ == "__main__":
    unittest.main()
