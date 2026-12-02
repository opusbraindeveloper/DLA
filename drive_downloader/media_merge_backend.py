"""Resolve the bundled pair or the Ubuntu executables selected by the Debian."""
import hashlib
import os
from pathlib import Path
import platform
import stat
import sys

from .errors import AppError
from .media_merge import MergeBackend

MERGE_SHA256 = {
    'ffmpeg': 'ed16af623947494a72e284b6eb8ff225f2da22b38b5d5069c2fd4b4ba3384e41',
    'ffprobe': '272f6ebc634a63d9c8b4ca68e964119d980f25154e5aa2c35e5487da48e9a58f',
}
MAX_EXECUTABLE_BYTES = 16 * 1024 * 1024


def verify_merge_executable(path, name):
    """Check fixed bytes and regular executable type without following a link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o111
                    or not 0 < info.st_size <= MAX_EXECUTABLE_BYTES):
                raise AppError('media_unavailable')
            data = stream.read(MAX_EXECUTABLE_BYTES + 1)
            if hashlib.sha256(data).hexdigest() != MERGE_SHA256[name]:
                raise AppError('media_unavailable')
    except (OSError, KeyError):
        raise AppError('media_unavailable') from None
    return path


def ubuntu_merge_backend():
    paths = [Path('/usr/bin') / name for name in MERGE_SHA256]
    try:
        for path in paths:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                    or not info.st_mode & stat.S_IXUSR or info.st_mode & 0o022):
                raise AppError('media_unavailable')
    except OSError:
        raise AppError('media_unavailable') from None
    return MergeBackend(*paths)


def bundled_merge_backend():
    root = Path(__file__).with_name('backends')
    paths = [root / 'ffmpeg-linux-x86_64' / name for name in MERGE_SHA256]
    bundled = any(os.path.lexists(path) for path in paths)
    use_ubuntu = not getattr(sys, 'frozen', False) and (root / 'use-ubuntu-ffmpeg').is_file()
    if not bundled and not use_ubuntu:
        return None
    if sys.platform != 'linux' or platform.machine() != 'x86_64':
        raise AppError('media_unavailable')
    if not bundled:
        return ubuntu_merge_backend()
    for path in paths:
        verify_merge_executable(path, path.name)
    return MergeBackend(*paths)
