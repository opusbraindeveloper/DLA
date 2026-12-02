"""Check private macOS state using open directory and file descriptors."""
from contextlib import contextmanager
import ctypes
import errno
import os
from pathlib import Path
import stat

from .errors import AppError
from .storage import SafeRoot


_STATE_FILES = ('tasks.db', 'tasks.db.lock', 'tasks.db-wal', 'tasks.db-shm', 'tasks.db-journal', 'app-token')
_ACL_TYPE_EXTENDED = 0x100
_ACL_FIRST_ENTRY, _ACL_NEXT_ENTRY = 0, -1
_ACL_ALLOW, _ACL_DENY = 1, 2


def check_private_acl(fd, owner):
    libc = ctypes.CDLL(None, use_errno=True)
    pointer = ctypes.c_void_p
    get_acl = libc.acl_get_fd_np
    get_acl.argtypes, get_acl.restype = (ctypes.c_int, ctypes.c_int), pointer
    get_entry = libc.acl_get_entry
    get_entry.argtypes, get_entry.restype = (pointer, ctypes.c_int, ctypes.POINTER(pointer)), ctypes.c_int
    get_tag = libc.acl_get_tag_type
    get_tag.argtypes, get_tag.restype = (pointer, ctypes.POINTER(ctypes.c_int)), ctypes.c_int
    qualifier = libc.acl_get_qualifier
    qualifier.argtypes, qualifier.restype = (pointer,), pointer
    owner_uuid = libc.mbr_uid_to_uuid
    owner_uuid.argtypes, owner_uuid.restype = (ctypes.c_uint32, pointer), ctypes.c_int
    free = libc.acl_free
    free.argtypes, free.restype = (pointer,), ctypes.c_int

    acl = get_acl(fd, _ACL_TYPE_EXTENDED)
    if not acl:
        if ctypes.get_errno() == errno.ENOENT:
            return
        raise AppError('macos_private_state_required')
    try:
        index, entry, tag = _ACL_FIRST_ENTRY, pointer(), ctypes.c_int()
        user = None
        while get_entry(acl, index, ctypes.byref(entry)) == 0:
            index = _ACL_NEXT_ENTRY
            if get_tag(entry, ctypes.byref(tag)) != 0:
                raise AppError('macos_private_state_required')
            if tag.value == _ACL_DENY:
                continue
            if tag.value != _ACL_ALLOW:
                raise AppError('macos_private_state_required')
            if user is None:
                user = ctypes.create_string_buffer(16)
                if owner_uuid(owner, user) != 0:
                    raise AppError('macos_private_state_required')
            principal = qualifier(entry)
            if not principal:
                raise AppError('macos_private_state_required')
            try:
                if ctypes.string_at(principal, 16) != user.raw:
                    raise AppError('macos_private_state_required')
            finally:
                free(principal)
        if ctypes.get_errno() != errno.EINVAL:  # Darwin reports the end of the ACL with EINVAL.
            raise AppError('macos_private_state_required')
    finally:
        free(acl)


def _check_access(fd, *, directory):
    info = os.fstat(fd)
    valid_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid_type or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise AppError('macos_private_state_required')
    check_private_acl(fd, info.st_uid)


@contextmanager
def private_state_directory(value):
    path = Path(value)
    if not path.is_absolute() or not path.name:
        raise AppError('macos_private_state_required')
    with SafeRoot(path.parent) as parent:
        try:
            parent.create_directory(path.name)
        except FileExistsError:
            pass
    with SafeRoot(path) as root:
        _check_access(root.fd, directory=True)
        for name in _STATE_FILES:
            try:
                fd = root.open_file(root.fd, name)
            except FileNotFoundError:
                continue
            try:
                _check_access(fd, directory=False)
            finally:
                os.close(fd)
        root.check()
        yield
