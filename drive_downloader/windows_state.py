"""User-private Windows state for the local browser launcher."""
from contextlib import contextmanager
import ctypes
import os
from pathlib import Path

from .errors import AppError
from .windows_storage import (WindowsDestination, _Native, _CREATE, _OPEN,
                              _NON_DIRECTORY_FILE, _READ_ATTRIBUTES, _READ_CONTROL, _READ_DATA,
                              _SHARE_READ, _SHARE_WRITE, _SHARE_DELETE)


_SYSTEM = 'S-1-5-18'
_OWNER_AND_DACL = 0x05
_SE_FILE_OBJECT = 1
_SE_DACL_PROTECTED = 0x1000
_TOKEN_QUERY = 8
_TOKEN_USER = 1
_ERROR_INSUFFICIENT_BUFFER = 122
_FILE_ALL_ACCESS = 0x1F01FF
_OBJECT_AND_CONTAINER_INHERIT = 3
_INHERITED_ACE = 0x10
_STATE_FILES = ('tasks.db', 'tasks.db.lock', 'tasks.db-wal', 'tasks.db-shm', 'tasks.db-journal')
_RUNTIME_MUTEX = r'Local\DownLoadAnything-DLA-Runtime'


class _Acl(ctypes.Structure):
    _fields_ = [('revision', ctypes.c_ubyte), ('reserved', ctypes.c_ubyte),
                ('size', ctypes.c_uint16), ('count', ctypes.c_uint16),
                ('reserved2', ctypes.c_uint16)]


class _Ace(ctypes.Structure):
    _fields_ = [('type', ctypes.c_ubyte), ('flags', ctypes.c_ubyte),
                ('size', ctypes.c_uint16), ('mask', ctypes.c_uint32),
                ('sid_start', ctypes.c_uint32)]


def _private_acl(user, owner, protected, entries, *, directory):
    if owner != user or (directory and not protected):
        return False
    allowed = {user, _SYSTEM}
    expected_flags = _OBJECT_AND_CONTAINER_INHERIT if directory else 0
    return (len(entries) == len(allowed)
            and {principal for _, _, _, principal in entries} == allowed
            and all(kind == 0 and mask == _FILE_ALL_ACCESS and
                    (flags if directory else flags & ~_INHERITED_ACE) == expected_flags
                    for kind, flags, mask, _ in entries))


def _private_read_acl(user, owner, entries):
    return (owner == user
            and any(principal == user and mask & _READ_DATA for _, _, mask, principal in entries)
            and all(kind == 0 and flags & ~_INHERITED_ACE == 0 and principal in (user, _SYSTEM)
                    for kind, flags, _, principal in entries))


class _Security:
    def __init__(self):
        handle = ctypes.c_void_p
        pointer = ctypes.POINTER(handle)
        dword = ctypes.c_uint32
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        security = ctypes.WinDLL('advapi32', use_last_error=True)
        bind = _Native._bind
        self.process = bind(kernel.GetCurrentProcess, handle)
        self.close = bind(kernel.CloseHandle, ctypes.c_int, handle)
        self.free = bind(kernel.LocalFree, handle, handle)
        self.open_token = bind(security.OpenProcessToken, ctypes.c_int, handle, dword, pointer)
        self.token_info = bind(security.GetTokenInformation, ctypes.c_int, handle, ctypes.c_int,
                               handle, dword, ctypes.POINTER(dword))
        self.sid_string = bind(security.ConvertSidToStringSidW, ctypes.c_int, handle, pointer)
        self.parse_descriptor = bind(security.ConvertStringSecurityDescriptorToSecurityDescriptorW,
                                     ctypes.c_int, ctypes.c_wchar_p, dword, pointer, ctypes.POINTER(dword))
        self.get_security = bind(security.GetSecurityInfo, dword, handle, ctypes.c_int, dword,
                                 pointer, pointer, pointer, pointer, pointer)
        self.descriptor_control = bind(security.GetSecurityDescriptorControl, ctypes.c_int,
                                       handle, ctypes.POINTER(ctypes.c_uint16), ctypes.POINTER(dword))
        self.get_ace = bind(security.GetAce, ctypes.c_int, handle, dword, pointer)
        self.user = self._current_user()

    @staticmethod
    def _check(success):
        if not success:
            raise ctypes.WinError(ctypes.get_last_error())

    def _sid(self, sid):
        string = ctypes.c_void_p()
        self._check(self.sid_string(sid, ctypes.byref(string)))
        try:
            return ctypes.wstring_at(string)
        finally:
            self.free(string)

    def _current_user(self):
        token = ctypes.c_void_p()
        self._check(self.open_token(self.process(), _TOKEN_QUERY, ctypes.byref(token)))
        try:
            size = ctypes.c_uint32()
            self.token_info(token, _TOKEN_USER, None, 0, ctypes.byref(size))
            if ctypes.get_last_error() != _ERROR_INSUFFICIENT_BUFFER or not size.value:
                raise ctypes.WinError(ctypes.get_last_error())
            info = ctypes.create_string_buffer(size.value)
            self._check(self.token_info(token, _TOKEN_USER, info, size, ctypes.byref(size)))
            return self._sid(ctypes.cast(info, ctypes.POINTER(ctypes.c_void_p))[0])
        finally:
            self.close(token)

    @contextmanager
    def descriptor(self):
        principals = sorted({self.user, _SYSTEM})
        sddl = f'O:{self.user}D:P' + ''.join(f'(A;OICI;FA;;;{sid})' for sid in principals)
        descriptor = ctypes.c_void_p()
        self._check(self.parse_descriptor(sddl, 1, ctypes.byref(descriptor), None))
        try:
            yield descriptor
        finally:
            self.free(descriptor)

    def verify(self, handle, *, directory=False, private_read=False):
        owner, acl, descriptor = (ctypes.c_void_p() for _ in range(3))
        error = self.get_security(handle, _SE_FILE_OBJECT, _OWNER_AND_DACL, ctypes.byref(owner),
                                  None, ctypes.byref(acl), None, ctypes.byref(descriptor))
        if error:
            raise ctypes.WinError(error)
        try:
            if not owner or not acl:
                raise AppError('file_access_permissions')
            control, revision = ctypes.c_uint16(), ctypes.c_uint32()
            self._check(self.descriptor_control(descriptor, ctypes.byref(control), ctypes.byref(revision)))
            count = ctypes.cast(acl, ctypes.POINTER(_Acl)).contents.count
            entries = []
            if not private_read and count > 2:
                raise AppError('file_access_permissions')
            for index in range(count):
                address = ctypes.c_void_p()
                self._check(self.get_ace(acl, index, ctypes.byref(address)))
                entry = ctypes.cast(address, ctypes.POINTER(_Ace)).contents
                if private_read and entry.type == 1:  # An access-denied ACE cannot grant access.
                    continue
                if entry.type != 0 or entry.size < ctypes.sizeof(_Ace):
                    raise AppError('file_access_permissions')
                sid = self._sid(address.value + _Ace.sid_start.offset)
                entries.append((entry.type, entry.flags, entry.mask, sid))
            owner_sid = self._sid(owner)
            valid = (_private_read_acl(self.user, owner_sid, entries) if private_read else
                     _private_acl(self.user, owner_sid, control.value & _SE_DACL_PROTECTED,
                                  entries, directory=directory))
            if not valid:
                raise AppError('file_access_permissions')
        finally:
            self.free(descriptor)


@contextmanager
def runtime_mutex():
    """Keep setup and uninstall aware of the running browser service."""
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    handle = ctypes.c_void_p
    create = _Native._bind(kernel.CreateMutexW, handle, handle, ctypes.c_int, ctypes.c_wchar_p)
    close = _Native._bind(kernel.CloseHandle, ctypes.c_int, handle)
    mutex = create(None, False, _RUNTIME_MUTEX)
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        close(mutex)


def read_private_file(value, maximum):
    """Read a bounded, owner-private file under held non-reparse directories."""
    path = Path(value).absolute()
    security = _Security()
    with WindowsDestination(path.parent) as root, root.parent(path.name, create=False) as (parent, name):
        native = root._native
        fd = native.file(parent, name, False, read_control=True)
        with os.fdopen(fd, 'rb') as stream:
            info = root.fstat_file(fd)
            if info.st_nlink != 1 or info.st_size > maximum:
                raise AppError('file_access_permissions')
            security.verify(native.crt.get_osfhandle(fd), private_read=True)
            data = stream.read(maximum + 1)
            if len(data) != info.st_size or len(data) > maximum:
                raise AppError('file_access_permissions')
            return data


@contextmanager
def private_state_directory(path):
    """Create or verify the selected app directory without changing existing ACLs."""
    path = Path(path)
    security = _Security()
    with WindowsDestination(path.parent) as destination:
        native = destination._native
        with destination.parent(path.name, create=False) as (parent, name):
            with security.descriptor() as descriptor:
                try:
                    directory = native.directory(parent, name, _CREATE, read_control=True, security=descriptor)
                except FileExistsError:
                    directory = native.directory(parent, name, _OPEN, read_control=True)
            try:
                security.verify(directory, directory=True)
                for leaf in _STATE_FILES:
                    try:
                        handle = native._relative(directory, leaf, _READ_CONTROL | _READ_ATTRIBUTES,
                                                  _NON_DIRECTORY_FILE, _OPEN,
                                                  _SHARE_READ | _SHARE_WRITE | _SHARE_DELETE)
                    except FileNotFoundError:
                        continue
                    native._verified(handle, False, writable=True)
                    try:
                        security.verify(handle)
                    finally:
                        native.close_handle(handle)
                yield
            finally:
                native.close_handle(directory)
