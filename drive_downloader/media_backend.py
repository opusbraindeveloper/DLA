"""Resolve an optional application-owned pinned backend, never user/page input."""
import hashlib
from pathlib import Path
import sys

from .errors import AppError
from .media_service import MediaBackend
from .media_worker import BACKEND_BUILD, BACKEND_SHA256, BACKEND_VERSION

BACKEND_FILENAME = f'yt_dlp-{BACKEND_VERSION}-{BACKEND_BUILD}-py3-none-any.whl'


def bundled_backend():
    wheel = Path(__file__).with_name('backends') / BACKEND_FILENAME
    if not wheel.exists():
        return None
    if sys.version_info < (3, 11):
        raise AppError('media_unavailable')
    with wheel.open('rb') as stream:
        archive = stream.read(4 * 1024 * 1024 + 1)
    if len(archive) > 4 * 1024 * 1024 or hashlib.sha256(archive).hexdigest() != BACKEND_SHA256:
        raise AppError('media_unavailable')
    return MediaBackend(wheel)
