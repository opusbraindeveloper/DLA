from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch
from drive_downloader.engine import Engine


class NotificationTests(unittest.TestCase):
    @patch('drive_downloader.engine.shutil.which', return_value='/usr/bin/notify-send')
    @patch('drive_downloader.engine.subprocess.run')
    def test_source_name_is_an_argument_after_option_terminator(self, run, which):
        Engine._notify('--malicious-name', 'completed')
        argv = run.call_args.args[0]
        self.assertIn('--', argv)
        icon = next(argument.removeprefix('--icon=') for argument in argv if argument.startswith('--icon='))
        self.assertTrue(Path(icon).is_file())
        self.assertEqual(Path(icon).name, 'brand.svg')
        self.assertEqual(argv[-1], '--malicious-name')
        self.assertNotIn('shell', run.call_args.kwargs)

    @patch('drive_downloader.engine.shutil.which', return_value='/usr/bin/notify-send')
    @patch('drive_downloader.engine.subprocess.run', side_effect=subprocess.TimeoutExpired('notify-send', 3))
    def test_notification_timeout_does_not_escape(self, run, which):
        Engine._notify('test', 'failed')
