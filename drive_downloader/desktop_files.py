"""Descriptor-based native file handoff; these files never enter the queue.

ValueError means an invalid path, non-regular input, or invalid link-file content.
OSError (including FileExistsError) means a filesystem operation failed. Existing
report names are never replaced. Callers own the private runtime staging directory
and remove it when the native window closes. No paths or content are logged here.
"""
import contextlib
import errno
import os
from pathlib import Path
import secrets
import stat

from .storage import SafeRoot, publish_noreplace


LINK_FILE_LIMIT = 65536
_COPY_CHUNK = 1024 * 1024


def _path(value, *, absolute=False):
    raw = os.fspath(value)
    if not isinstance(raw, str) or not raw or '\x00' in raw:
        raise ValueError('Invalid local path')
    if '..' in raw.split('/') or (absolute and not os.path.isabs(raw)):
        raise ValueError('An absolute local path without traversal is required')
    result = Path(os.path.abspath(raw))
    if not result.name:
        raise ValueError('A filename is required')
    return result


@contextlib.contextmanager
def _regular_input(path):
    with SafeRoot(path.parent) as root, root.parent(path.name, create=False) as (parent, name):
        # O_NONBLOCK prevents a selected FIFO from blocking before fstat rejects it.
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError('A regular file is required')
            yield fd
        finally:
            os.close(fd)


def _identity(fd):
    value = os.fstat(fd)
    return value.st_dev, value.st_ino


def _same_entry(parent, name, identity):
    try:
        value = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return (value.st_dev, value.st_ino) == identity


def _unlink_owned(parent, name, identity):
    if _same_entry(parent, name, identity):
        os.unlink(name, dir_fd=parent)


def _write_all(fd, data):
    remaining = memoryview(data)
    while remaining:
        written = os.write(fd, remaining)
        if not written:
            raise OSError('Could not write file')
        remaining = remaining[written:]


def import_link_file(path, staging_dir):
    """Validate at most 64 KiB of UTF-8 text and stage the exact bytes.

    The selected file and all ancestors must be free of symlinks. The existing
    staging directory must be owned by this user and private (mode 0700 or less).
    Its generated .txt name contains none of the selected name or text. The
    native chooser must receive the returned path, never the original path.
    """
    source = _path(path)
    staging = _path(staging_dir)
    with _regular_input(source) as source_fd:
        if os.fstat(source_fd).st_size > LINK_FILE_LIMIT:
            raise ValueError('Link file exceeds 65536 bytes')
        data = bytearray()
        while len(data) <= LINK_FILE_LIMIT:
            chunk = os.read(source_fd, LINK_FILE_LIMIT + 1 - len(data))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) > LINK_FILE_LIMIT:
            raise ValueError('Link file exceeds 65536 bytes')
        if b'\x00' in data:
            raise ValueError('Link file contains NUL')
        try:
            data.decode('utf-8')
        except UnicodeDecodeError:
            raise ValueError('Link file must contain UTF-8 text') from None

    with SafeRoot(staging) as root:
        mode = os.fstat(root.fd)
        if mode.st_uid != os.geteuid() or mode.st_mode & 0o077:
            raise ValueError('Staging directory must be private and owned by this user')
        name = '.dla-import-' + secrets.token_hex(16) + '.txt'
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=root.fd)
        identity = _identity(fd)
        try:
            _write_all(fd, data)
            os.fsync(fd)
            root.check()
            if not _same_entry(root.fd, name, identity):
                raise OSError('Staged file identity changed')
        except BaseException:
            _unlink_owned(root.fd, name, identity)
            raise
        finally:
            os.close(fd)
    return staging / name


def publish_report(staged_path, chosen_path):
    """Stream a regular staged report to a new, absolute chosen filename.

    All parents must already exist and contain no symlinks. Copy into a private
    directory on the destination filesystem, fsync, then atomically publish
    without replacement. Report size is unrestricted. Cleanup checks the inode
    of every temporary entry; it never deliberately removes a replacement.
    """
    source = _path(staged_path)
    chosen = _path(chosen_path, absolute=True)
    with _regular_input(source) as source_fd, SafeRoot(chosen.parent) as root:
        # Keep the payload inaccessible to other users, even in a shared parent.
        directory = '.dla-report-' + secrets.token_hex(16)
        os.mkdir(directory, mode=0o700, dir_fd=root.fd)
        temp_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                          dir_fd=root.fd)
        directory_identity = _identity(temp_fd)
        payload = 'payload'
        fd = None
        identity = None
        try:
            fd = os.open(payload, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=temp_fd)
            identity = _identity(fd)
            while True:
                chunk = os.read(source_fd, _COPY_CHUNK)
                if not chunk:
                    break
                _write_all(fd, chunk)
            os.fsync(fd)
            root.check()
            if (not _same_entry(root.fd, directory, directory_identity)
                    or not _same_entry(temp_fd, payload, identity)):
                raise OSError('Temporary report identity changed')
            publish_noreplace(root.fd, payload, chosen.name, source_parent=temp_fd)
            os.fsync(root.fd)
        finally:
            if fd is not None:
                os.close(fd)
            try:
                if identity is not None:
                    _unlink_owned(temp_fd, payload, identity)
            finally:
                os.close(temp_fd)
                if _same_entry(root.fd, directory, directory_identity):
                    # A replacement payload is preserved, leaving its directory.
                    try:
                        os.rmdir(directory, dir_fd=root.fd)
                    except OSError as error:
                        if error.errno != errno.ENOTEMPTY:
                            raise
    return chosen
