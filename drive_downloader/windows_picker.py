"""One owned and time-bounded folder dialog per Windows local server."""
import json
from pathlib import Path
import subprocess
import sys

from .errors import AppError
from .folder_dialog import FolderDialogProcess
from .windows_picker_worker import _MAX_MESSAGE
from .windows_storage import WindowsDestination


def _folder(path, diagnostic):
    try:
        path = Path(path).expanduser()
        with WindowsDestination(path):
            return str(path)
    except (OSError, RuntimeError, ValueError):
        raise AppError(diagnostic) from None


class WindowsFolderPicker(FolderDialogProcess):
    def pick(self, initial=''):
        payload = json.dumps(_folder(initial, 'initial_directory_missing') if initial else '').encode('ascii')
        if len(payload) > _MAX_MESSAGE:
            raise AppError('initial_directory_missing')
        worker = Path(__file__).with_name('windows_picker_worker.py').resolve()
        command = ([sys.executable, '--windows-folder-dialog'] if getattr(sys, 'frozen', False)
                   else [sys.executable, '-I', str(worker)])
        try:
            output = self.run(command, payload, creationflags=subprocess.CREATE_NO_WINDOW)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            raise AppError('windows_directory_picker_unavailable') from None
        if len(output) > _MAX_MESSAGE:
            raise AppError('windows_directory_picker_unavailable')
        try:
            path = json.loads(output)
        except ValueError:
            raise AppError('directory_picker_invalid') from None
        if path is None:
            return {'path': None, 'cancelled': True}
        if not isinstance(path, str) or not path:
            raise AppError('directory_picker_invalid')
        return {'path': _folder(path, 'directory_picker_invalid'), 'cancelled': False}
