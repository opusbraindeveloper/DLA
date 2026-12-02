"""Verify optional backend bytes before analysis; retain dependency coverage.

The wheel itself is shipped intact for worker-side hash checking and import.
Analysis visits its modules to collect dependencies, then excludes yt_dlp bytecode
from PYZ so the frozen importer cannot bypass the verified temporary wheel.
"""
import hashlib
import io
from pathlib import Path
import zipfile

from drive_downloader.media_backend import BACKEND_FILENAME, BACKEND_SHA256


def media_inputs(path, analysis_directory=None):
    if not path:
        return [], [], []
    wheel = Path(path).resolve(strict=True)
    if wheel.name != BACKEND_FILENAME:
        raise ValueError('Unexpected media backend filename')
    with wheel.open('rb') as stream:
        data = stream.read(4 * 1024 * 1024 + 1)
    if len(data) > 4 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != BACKEND_SHA256:
        raise ValueError('Media backend integrity check failed')
    # PyInstaller discovers hook directories via package metadata. A zip-import
    # path is not a directory: materialize the verified wheel for analysis only.
    # The original wheel is still shipped and validated by the runtime worker.
    if analysis_directory is None:
        raise ValueError('An owned analysis directory is required')
    root = Path(analysis_directory)
    root.mkdir(mode=0o700, parents=False, exist_ok=False)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > 5000 or sum(entry.file_size for entry in entries) > 64 * 1024 * 1024:
            raise ValueError('Media analysis archive limit exceeded')
        for entry in entries:
            parts = Path(entry.filename).parts
            if not parts or Path(entry.filename).is_absolute() or '..' in parts or (entry.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError('Invalid media analysis archive path')
        archive.extractall(root)
        modules = []
        for name in archive.namelist():
            if not name.startswith('yt_dlp/') or not name.endswith('.py'):
                continue
            parts = name[:-3].split('/')
            if parts[-1] == '__init__':
                parts.pop()
            if all(part.isidentifier() for part in parts):
                modules.append('.'.join(parts))
    return [str(root.resolve())], [(str(wheel), 'drive_downloader/backends')], sorted(set(modules))


def without_backend_bytecode(pure):
    return [entry for entry in pure if entry[0] != 'yt_dlp' and not entry[0].startswith('yt_dlp.')]


def merge_inputs(ffmpeg, ffprobe):
    """Verify explicitly supplied pair; never search PATH or infer host binaries."""
    from drive_downloader.media_merge_backend import verify_merge_executable
    if not ffmpeg and not ffprobe:
        return []
    if not ffmpeg or not ffprobe:
        raise ValueError('Both FFmpeg and FFprobe are required')
    entries = []
    for name, value in (('ffmpeg', ffmpeg), ('ffprobe', ffprobe)):
        path = Path(value).absolute()
        verify_merge_executable(path, name)
        entries.append(('drive_downloader/backends/ffmpeg-linux-x86_64/' + name,
                        str(path), 'BINARY'))
    return entries
