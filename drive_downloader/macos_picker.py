"""macOS folder dialog with a fixed script and a validated filesystem result."""
from pathlib import Path
import subprocess

from .errors import AppError
from .folder_dialog import FolderDialogProcess
from .storage import SafeRoot


_SCRIPT = b'''
on run argv
    try
        if (count of argv) is 0 then
            set selectedFolder to choose folder
        else
            set initialFolder to (POSIX file (item 1 of argv)) as alias
            set selectedFolder to choose folder default location initialFolder
        end if
        return POSIX path of selectedFolder
    on error number -128
        return ""
    end try
end run
'''


def _local_directory(value, diagnostic):
    try:
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError()
        with SafeRoot(path) as root:
            return root.path
    except (OSError, RuntimeError, ValueError):
        raise AppError(diagnostic) from None


class MacOSFolderPicker(FolderDialogProcess):
    def pick(self, initial=''):
        command = ['/usr/bin/osascript', '-s', 'h', '-']
        if initial:
            command.append(_local_directory(initial, 'initial_directory_missing'))
        try:
            output = self.run(command, _SCRIPT)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            raise AppError('macos_directory_picker_unavailable') from None
        try:
            if not output.endswith(b'\n') or len(output) > 131072:
                raise ValueError()
            selected = output[:-1].decode('utf-8')
        except ValueError:
            raise AppError('directory_picker_invalid') from None
        if not selected:
            return {'path': None, 'cancelled': True}
        return {'path': _local_directory(selected, 'directory_picker_invalid'), 'cancelled': False}
