import os
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


LAUNCHER = Path(__file__).resolve().parents[1] / 'packaging/native-linux/launcher.py'


class FrozenResourceTests(unittest.TestCase):
    def test_external_native_runtime_uses_system_data_but_keeps_bundled_typelibs(self):
        bundle = '/tmp/dla-fixture/_internal'
        forced = ('GTK_DATA_PREFIX', 'GTK_EXE_PREFIX', 'GTK_PATH', 'PANGO_LIBDIR',
                  'PANGO_SYSCONFDIR', 'GIO_MODULE_DIR', 'GDK_PIXBUF_MODULE_FILE')
        environment = {key: bundle + '/share' for key in forced}
        environment.update(GI_TYPELIB_PATH=bundle + '/gi_typelibs',
                           XDG_DATA_DIRS=bundle + '/share:/usr/share')
        with patch.dict(os.environ, environment, clear=True), \
                patch.object(sys, 'frozen', True, create=True), \
                patch.object(sys, '_MEIPASS', bundle, create=True):
            runpy.run_path(str(LAUNCHER), run_name='fixture_launcher')
            self.assertTrue(all(key not in os.environ for key in forced))
            self.assertEqual(os.environ['GI_TYPELIB_PATH'], environment['GI_TYPELIB_PATH'])
            self.assertEqual(os.environ['XDG_DATA_DIRS'], environment['XDG_DATA_DIRS'])

    def test_source_launcher_preserves_environment(self):
        with patch.dict(os.environ, {'GTK_PATH': '/tmp/source-fixture'}, clear=True), \
                patch.object(sys, 'frozen', False, create=True):
            runpy.run_path(str(LAUNCHER), run_name='fixture_launcher')
            self.assertEqual(os.environ['GTK_PATH'], '/tmp/source-fixture')

    def test_unrelated_or_prefix_lookalike_paths_are_not_removed(self):
        environment = {'GTK_PATH': '/tmp/bundle-other/share', 'GIO_MODULE_DIR': '/opt/custom/modules'}
        with patch.dict(os.environ, environment, clear=True), \
                patch.object(sys, 'frozen', True, create=True), \
                patch.object(sys, '_MEIPASS', '/tmp/bundle', create=True):
            runpy.run_path(str(LAUNCHER), run_name='fixture_launcher')
            self.assertEqual(dict(os.environ), environment)
