"""Private worker for the Windows Common Item Dialog."""
import ctypes
import json
import os
import sys
from uuid import UUID


_HANDLE = ctypes.c_void_p
_HRESULT = ctypes.c_int32
_UINT = ctypes.c_uint32
_HANDLE_OUT = ctypes.POINTER(_HANDLE)
_GUID = ctypes.c_ubyte * 16
_CLSID_FILE_OPEN = _GUID.from_buffer_copy(UUID('dc1c5a9c-e88a-4dde-a5a1-60f82a20aef7').bytes_le)
_IID_FILE_DIALOG = _GUID.from_buffer_copy(UUID('42f85136-db7e-439c-85f1-e4075d135fc8').bytes_le)
_IID_SHELL_ITEM = _GUID.from_buffer_copy(UUID('43826d1e-e718-42ee-bc55-a1e261c37bfe').bytes_le)
_SIGDN_FILESYSPATH = 0x80058000
_CANCELLED = ctypes.c_int32(0x800704C7).value
_MAX_MESSAGE = 200_000  # A 32,767-unit Windows path can take six JSON bytes per unit.
_PICK_OPTIONS = 0x08 | 0x20 | 0x40 | 0x800 | 0x02000000
_NON_STORAGE_OR_MULTISELECT = 0x80 | 0x200

# Windows SDK COM vtable slots include IUnknown and IModalWindow.
_RELEASE, _SHOW, _SET_OPTIONS, _GET_OPTIONS = 2, 3, 9, 10
_SET_FOLDER, _GET_RESULT, _GET_DISPLAY_NAME = 12, 20, 5


def _check(result):
    if result < 0:
        raise OSError('Windows Common Item Dialog failed')


def _function(function, returns, *arguments):
    function.argtypes = arguments
    function.restype = returns
    return function


def _method(interface, slot, returns, *arguments):
    table = ctypes.cast(interface, ctypes.POINTER(ctypes.POINTER(_HANDLE))).contents
    return ctypes.WINFUNCTYPE(returns, _HANDLE, *arguments)(table[slot])


def _release(interface):
    if interface:
        _method(interface, _RELEASE, _UINT)(interface)


def pick(initial):
    ole = ctypes.WinDLL('ole32')
    shell = ctypes.WinDLL('shell32')
    initialize = _function(ole.CoInitializeEx, _HRESULT, _HANDLE, _UINT)
    uninitialize = _function(ole.CoUninitialize, None)
    create = _function(ole.CoCreateInstance, _HRESULT, ctypes.POINTER(_GUID), _HANDLE,
                       _UINT, ctypes.POINTER(_GUID), _HANDLE_OUT)
    parse = _function(shell.SHCreateItemFromParsingName, _HRESULT, ctypes.c_wchar_p,
                      _HANDLE, ctypes.POINTER(_GUID), _HANDLE_OUT)
    free = _function(ole.CoTaskMemFree, None, _HANDLE)
    _check(initialize(None, 2 | 4))  # STA, disable OLE1 DDE.
    dialog, initial_item, selected, display_name = (_HANDLE() for _ in range(4))
    try:
        _check(create(ctypes.byref(_CLSID_FILE_OPEN), None, 1,
                      ctypes.byref(_IID_FILE_DIALOG), ctypes.byref(dialog)))
        options = _UINT()
        _check(_method(dialog, _GET_OPTIONS, _HRESULT, ctypes.POINTER(_UINT))(dialog, ctypes.byref(options)))
        _check(_method(dialog, _SET_OPTIONS, _HRESULT, _UINT)(
            dialog, (options.value & ~_NON_STORAGE_OR_MULTISELECT) | _PICK_OPTIONS))
        if initial:
            _check(parse(initial, None, ctypes.byref(_IID_SHELL_ITEM), ctypes.byref(initial_item)))
            _check(_method(dialog, _SET_FOLDER, _HRESULT, _HANDLE)(dialog, initial_item))
        result = _method(dialog, _SHOW, _HRESULT, _HANDLE)(dialog, None)
        if result == _CANCELLED:
            return None
        _check(result)
        _check(_method(dialog, _GET_RESULT, _HRESULT, _HANDLE_OUT)(dialog, ctypes.byref(selected)))
        _check(_method(selected, _GET_DISPLAY_NAME, _HRESULT, _UINT, _HANDLE_OUT)(
            selected, _SIGDN_FILESYSPATH, ctypes.byref(display_name)))
        if not display_name:
            raise OSError('Windows Common Item Dialog returned no filesystem path')
        return ctypes.wstring_at(display_name)
    finally:
        if display_name:
            free(display_name)
        for interface in (selected, initial_item, dialog):
            _release(interface)
        uninitialize()


def main():
    if os.name != 'nt':
        return 1
    try:
        data = sys.stdin.buffer.read(_MAX_MESSAGE + 1)
        if len(data) > _MAX_MESSAGE:
            return 1
        initial = json.loads(data)
        if not isinstance(initial, str) or '\0' in initial or len(initial.encode('utf-16-le')) > 65534:
            return 1
        answer = json.dumps(pick(initial)).encode('ascii')
        if len(answer) > _MAX_MESSAGE:
            return 1
        sys.stdout.buffer.write(answer)
        return 0
    except (OSError, ValueError):
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
