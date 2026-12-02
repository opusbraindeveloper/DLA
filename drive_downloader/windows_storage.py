"""Native Windows destination operations for local drive-letter volumes."""
from contextlib import ExitStack, contextmanager
import ctypes
import errno
import os
from pathlib import PureWindowsPath
import re
import stat
from types import SimpleNamespace

from .errors import DestinationUnavailable


_DEVICE = re.compile(r'(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³])')
_FORBIDDEN = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')


def is_windows_device(name):
    return _DEVICE.fullmatch(name.split('.', 1)[0].rstrip(' ').casefold()) is not None


def _name_bytes(name):
    if not isinstance(name, str) or not name or name.endswith((' ', '.')) or (
            _FORBIDDEN.search(name) or is_windows_device(name)):
        raise ValueError('Unsafe Windows path component')
    encoded = name.encode('utf-16-le')
    if len(encoded) > 510:
        raise ValueError('Windows path component is too long')
    return encoded


def _local_path(path):
    parsed = PureWindowsPath(path)
    if not re.fullmatch(r'[A-Za-z]:\\', parsed.anchor):
        raise ValueError('An absolute local Windows drive path is required')
    for part in parsed.parts[1:]:
        _name_bytes(part)
    return parsed.anchor, parsed.parts[1:]


# Fixed-width Windows types also let the structure layouts be checked on Linux.
_DWORD = ctypes.c_uint32
_HANDLE = ctypes.c_void_p
_NTSTATUS = ctypes.c_int32
_INVALID_HANDLE = _HANDLE(-1).value
_READ_DATA = 0x0001
_WRITE_DATA = 0x0002
_TRAVERSE = 0x0020
_READ_ATTRIBUTES = 0x0080
_READ_CONTROL = 0x20000
_WRITE_ATTRIBUTES = 0x0100
_DELETE = 0x10000
_SYNCHRONIZE = 0x100000
_SHARE_READ = 1
_SHARE_WRITE = 2
_SHARE_DELETE = 4
_OPEN = 1
_CREATE = 2
_OPEN_IF = 3
_OPEN_EXISTING = 3  # CreateFileW uses a different disposition enumeration.
_DIRECTORY_FILE = 0x01
_NON_DIRECTORY_FILE = 0x40
_SYNCHRONOUS_IO_NONALERT = 0x20
_OPEN_REPARSE_POINT = 0x00200000
_BACKUP_SEMANTICS = 0x02000000
_REPARSE_POINT = 0x400
_DIRECTORY = 0x10
_OBJ_CASE_INSENSITIVE = 0x40
_FILE_RENAME_INFORMATION = 10
_FILE_ATTRIBUTE_TAG_INFO = 9
_FILE_STANDARD_INFO = 1
_FILE_ID_INFO = 18
_FILE_BASIC_INFO = 0
_FILE_FS_FULL_SIZE_INFORMATION = 7
_FILETIME_EPOCH = 116444736000000000
_WINDOWS_MISSING_VOLUME = frozenset({2, 3, 15, 21, 55, 1005, 1112, 1167})


class _UnicodeString(ctypes.Structure):
    _fields_ = [('length', ctypes.c_uint16), ('capacity', ctypes.c_uint16), ('buffer', ctypes.c_void_p)]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [('length', _DWORD), ('root', _HANDLE), ('name', ctypes.POINTER(_UnicodeString)),
                ('attributes', _DWORD), ('security', ctypes.c_void_p), ('quality', ctypes.c_void_p)]


class _IOStatus(ctypes.Structure):
    # The first field is a union of a status and a pointer.
    _fields_ = [('status_or_pointer', ctypes.c_void_p), ('information', ctypes.c_size_t)]


class _FileRename(ctypes.Structure):
    _fields_ = [('replace', _DWORD), ('root', _HANDLE), ('length', _DWORD),
                ('name', ctypes.c_uint16)]


class _AttributeTag(ctypes.Structure):
    _fields_ = [('attributes', _DWORD), ('tag', _DWORD)]


class _StandardInfo(ctypes.Structure):
    _fields_ = [('allocation', ctypes.c_int64), ('size', ctypes.c_int64), ('links', _DWORD),
                ('delete_pending', ctypes.c_ubyte), ('directory', ctypes.c_ubyte)]


class _FileId(ctypes.Structure):
    _fields_ = [('volume', ctypes.c_uint64), ('identifier', ctypes.c_ubyte * 16)]


class _BasicInfo(ctypes.Structure):
    _fields_ = [('created', ctypes.c_int64), ('accessed', ctypes.c_int64),
                ('written', ctypes.c_int64), ('changed', ctypes.c_int64), ('attributes', _DWORD)]


class _VolumeSpace(ctypes.Structure):
    _fields_ = [('total', ctypes.c_int64), ('available', ctypes.c_int64),
                ('actual_available', ctypes.c_int64), ('sectors_per_unit', _DWORD),
                ('bytes_per_sector', _DWORD)]


def _rename_buffer(name):
    encoded = _name_bytes(name)
    buffer = ctypes.create_string_buffer(ctypes.sizeof(_FileRename) + len(encoded))
    header = _FileRename.from_buffer(buffer)
    header.length = len(encoded)
    ctypes.memmove(ctypes.addressof(buffer) + _FileRename.name.offset, encoded, len(encoded))
    return buffer


class _Native:
    def __init__(self):
        import msvcrt

        self.crt = msvcrt
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        ntdll = ctypes.WinDLL('ntdll')
        self.create_file = self._bind(kernel.CreateFileW, _HANDLE, ctypes.c_wchar_p,
                                      _DWORD, _DWORD, ctypes.c_void_p, _DWORD, _DWORD, _HANDLE)
        self.close_handle = self._bind(kernel.CloseHandle, ctypes.c_int, _HANDLE)
        self.drive_type = self._bind(kernel.GetDriveTypeW, _DWORD, ctypes.c_wchar_p)
        self.get_info = self._bind(kernel.GetFileInformationByHandleEx, ctypes.c_int,
                                   _HANDLE, ctypes.c_int, ctypes.c_void_p, _DWORD)
        self.create_relative = self._bind(
            ntdll.NtCreateFile, _NTSTATUS, ctypes.POINTER(_HANDLE), _DWORD,
            ctypes.POINTER(_ObjectAttributes), ctypes.POINTER(_IOStatus), ctypes.c_void_p,
            _DWORD, _DWORD, _DWORD, _DWORD, ctypes.c_void_p, _DWORD)
        self.set_info = self._bind(ntdll.NtSetInformationFile, _NTSTATUS,
                                   _HANDLE, ctypes.POINTER(_IOStatus), ctypes.c_void_p, _DWORD, ctypes.c_int)
        self.dos_error = self._bind(ntdll.RtlNtStatusToDosError, _DWORD, _NTSTATUS)
        self.flush = self._bind(ntdll.NtFlushBuffersFileEx, _NTSTATUS, _HANDLE, _DWORD,
                                ctypes.c_void_p, _DWORD, ctypes.POINTER(_IOStatus))
        self.query_volume = self._bind(ntdll.NtQueryVolumeInformationFile, _NTSTATUS,
                                       _HANDLE, ctypes.POINTER(_IOStatus), ctypes.c_void_p,
                                       _DWORD, ctypes.c_int)

    @staticmethod
    def _bind(function, result, *arguments):
        function.argtypes = arguments
        function.restype = result
        return function

    def _check(self, status):
        if status < 0:
            raise ctypes.WinError(self.dos_error(status))

    def _info(self, handle, kind, structure):
        result = structure()
        if not self.get_info(handle, kind, ctypes.byref(result), ctypes.sizeof(result)):
            raise ctypes.WinError(ctypes.get_last_error())
        return result

    def identity(self, handle):
        info = self._info(handle, _FILE_ID_INFO, _FileId)
        identifier = bytes(info.identifier)
        if not any(identifier):
            raise OSError(errno.EIO, 'The volume did not provide a usable file identity')
        # Prefix the strings so SQLite INTEGER affinity stores their full values.
        return f'win-volume:{info.volume:016x}', 'win-file:' + identifier.hex()

    def file_stat(self, handle):
        basic = self._info(handle, _FILE_BASIC_INFO, _BasicInfo)
        if basic.attributes & _REPARSE_POINT:
            raise OSError(errno.ELOOP, 'Reparse points are not allowed in the destination')
        info = self._info(handle, _FILE_STANDARD_INFO, _StandardInfo)
        volume, identifier = self.identity(handle)
        return SimpleNamespace(st_dev=volume, st_ino=identifier, st_size=info.size,
                               st_mode=stat.S_IFDIR if info.directory else stat.S_IFREG,
                               st_mtime_ns=(basic.written - _FILETIME_EPOCH) * 100,
                               st_ctime_ns=(basic.changed - _FILETIME_EPOCH) * 100,
                               st_nlink=info.links)

    def named_stat(self, parent, name):
        handle = self._relative(parent, name, _READ_ATTRIBUTES, 0, _OPEN,
                                _SHARE_READ | _SHARE_WRITE | _SHARE_DELETE)
        try:
            return self.file_stat(handle)
        finally:
            self.close_handle(handle)

    def free_bytes(self, fd, reclaim_partial):
        handle = self.crt.get_osfhandle(fd)
        space = _VolumeSpace()
        self._check(self.query_volume(handle, ctypes.byref(_IOStatus()), ctypes.byref(space),
                                      ctypes.sizeof(space), _FILE_FS_FULL_SIZE_INFORMATION))
        free = space.available * space.sectors_per_unit * space.bytes_per_sector
        if reclaim_partial:
            free += self._info(handle, _FILE_STANDARD_INFO, _StandardInfo).allocation
        return free

    def sync_directory(self, handle):
        self._check(self.flush(handle, 0, None, 0, ctypes.byref(_IOStatus())))

    def _verified(self, handle, directory, *, writable=False):
        try:
            attrs = self._info(handle, _FILE_ATTRIBUTE_TAG_INFO, _AttributeTag).attributes
            if attrs & _REPARSE_POINT:
                raise OSError(errno.ELOOP, 'Reparse points are not allowed in the destination')
            if bool(attrs & _DIRECTORY) != directory:
                raise OSError(errno.ENOTDIR if directory else errno.EISDIR, 'Unexpected file type')
            if writable and self._info(handle, _FILE_STANDARD_INFO, _StandardInfo).links != 1:
                raise OSError(errno.EMLINK, 'A writable partial must have exactly one link')
        except BaseException:
            self.close_handle(handle)
            raise
        return handle

    def drive_root(self, anchor, *, writable=False):
        if self.drive_type(anchor) not in (2, 3):  # removable or fixed
            raise OSError(errno.ENODEV, 'A local fixed or removable volume is required')
        access = _TRAVERSE | _READ_ATTRIBUTES | (_WRITE_DATA if writable else 0)
        handle = self.create_file('\\\\?\\' + anchor, access,
                                  _SHARE_READ | _SHARE_WRITE, None, _OPEN_EXISTING,
                                  _BACKUP_SEMANTICS | _OPEN_REPARSE_POINT, None)
        if handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        return self._verified(handle, True)

    def _relative(self, parent, name, access, options, disposition, share, *, security=None):
        encoded = _name_bytes(name)
        buffer = ctypes.create_string_buffer(encoded, len(encoded) + 2)
        unicode_name = _UnicodeString(len(encoded), ctypes.sizeof(buffer), ctypes.addressof(buffer))
        attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent, ctypes.pointer(unicode_name),
                                       _OBJ_CASE_INSENSITIVE, security, None)
        handle = _HANDLE()
        self._check(self.create_relative(
            ctypes.byref(handle), access | _SYNCHRONIZE, ctypes.byref(attributes),
            ctypes.byref(_IOStatus()), None, 0, share, disposition,
            options | _OPEN_REPARSE_POINT | _SYNCHRONOUS_IO_NONALERT, None, 0))
        return handle.value

    def directory(self, parent, name, disposition, *, writable=False, read_control=False, security=None):
        access = (_TRAVERSE | _READ_ATTRIBUTES | (_WRITE_DATA if writable else 0)
                  | (_READ_CONTROL if read_control else 0))
        handle = self._relative(parent, name, access,
                                _DIRECTORY_FILE, disposition, _SHARE_READ | _SHARE_WRITE,
                                security=security)
        return self._verified(handle, True)

    def file(self, parent, name, writable, *, read_control=False):
        access = _READ_DATA | _READ_ATTRIBUTES | (_READ_CONTROL if read_control else 0)
        if writable:
            access |= _WRITE_DATA | _WRITE_ATTRIBUTES | _DELETE
        handle = self._relative(parent, name, access, _NON_DIRECTORY_FILE,
                                _OPEN_IF if writable else _OPEN, _SHARE_READ)
        self._verified(handle, False, writable=writable)
        try:
            return self.crt.open_osfhandle(handle, os.O_BINARY | (os.O_RDWR if writable else os.O_RDONLY))
        except BaseException:
            self.close_handle(handle)
            raise

    def rename_noreplace(self, fd, name):
        # RootDirectory is null and the name is a leaf for an in-directory rename.
        buffer = _rename_buffer(name)
        handle = self.crt.get_osfhandle(fd)
        info = self._info(handle, _FILE_STANDARD_INFO, _StandardInfo)
        if info.directory or info.links != 1:
            raise OSError(errno.EMLINK, 'A partial must have exactly one link before publication')
        self._check(self.set_info(handle, ctypes.byref(_IOStatus()),
                                  buffer, ctypes.sizeof(buffer), _FILE_RENAME_INFORMATION))


class WindowsDestination:
    """Hold each directory in a destination path without sharing delete access."""

    allows_link_recovery = False

    def __init__(self, path, identity=None):
        self._anchor, self._parts = _local_path(path)
        self._native = _Native()
        self._handles = ExitStack()
        try:
            self._root, self.identity = self._open_root(self._handles, identity)
        except BaseException:
            self.close()
            raise

    def _open_root(self, handles, expected, *, writable=False):
        try:
            handle = self._native.drive_root(self._anchor, writable=writable and not self._parts)
            handles.callback(self._native.close_handle, handle)
            for depth, part in enumerate(self._parts, 1):
                handle = self._native.directory(handle, part, _OPEN,
                                                writable=writable and depth == len(self._parts))
                handles.callback(self._native.close_handle, handle)
            identity = self._native.identity(handle)
            if expected is not None and identity != tuple(expected):
                raise DestinationUnavailable()
            return handle, identity
        except OSError as error:
            if expected is not None and (
                    getattr(error, 'winerror', None) in _WINDOWS_MISSING_VOLUME
                    or error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ENODEV, errno.ELOOP)):
                raise DestinationUnavailable() from error
            raise

    @contextmanager
    def parent(self, relative, *, create=True, writable=False):
        parts = relative.split('/')
        for part in parts:
            _name_bytes(part)
        with ExitStack() as held:
            handle, _ = self._open_root(held, self.identity, writable=writable and len(parts) == 1)
            for depth, part in enumerate(parts[:-1], 1):
                handle = self._native.directory(handle, part, _OPEN_IF if create else _OPEN,
                                                writable=writable and depth == len(parts) - 1)
                held.callback(self._native.close_handle, handle)
            yield handle, parts[-1]

    def create_directory(self, name):
        handle = self._native.directory(self._root, name, _CREATE)
        self._native.close_handle(handle)

    def mkdir(self, relative):
        with self.parent(relative + '/.directory'):
            pass

    def open_file(self, parent, name, *, writable=False):
        return self._native.file(parent, name, writable)

    def check(self):
        with ExitStack() as handles:
            self._open_root(handles, self.identity)

    def check_parent(self, relative, opened):
        with self.parent(relative, create=False) as (current, _):
            if self._native.identity(current) != self._native.identity(opened):
                raise OSError('La carpeta de destino ha cambiado')

    def fstat_file(self, fd):
        return self._native.file_stat(self._native.crt.get_osfhandle(fd))

    def stat_file(self, parent, name):
        return self._native.named_stat(parent, name)

    def free_bytes(self, fd, *, reclaim_partial=False):
        return self._native.free_bytes(fd, reclaim_partial)

    def sync_parent(self, parent):
        self._native.sync_directory(parent)

    def publish_file(self, parent, part, final, fd, *, anonymous=False):
        if anonymous:
            raise OSError(errno.ENOTSUP, 'Anonymous publication requires a POSIX destination')
        self._native.rename_noreplace(fd, final)
        return True

    def close(self):
        self._handles.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
