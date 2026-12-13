"""Handle-based project artifact access on Windows."""

import ctypes
import msvcrt
import os
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path


_kernel = ctypes.WinDLL('kernel32', use_last_error=True)
_create = _kernel.CreateFileW
_create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
_create.restype = wintypes.HANDLE
_close = _kernel.CloseHandle
_close.argtypes = [wintypes.HANDLE]
_file_type = _kernel.GetFileType
_file_type.argtypes = [wintypes.HANDLE]
_final_path = _kernel.GetFinalPathNameByHandleW
_final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
_final_path.restype = wintypes.DWORD
_file_info = _kernel.GetFileInformationByHandleEx
_file_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
_file_info.restype = wintypes.BOOL
_INVALID = wintypes.HANDLE(-1).value
_ATTR_DIRECTORY = 0x10
_ATTR_REPARSE_POINT = 0x400
_OPEN_REPARSE_POINT = 0x00200000
_BACKUP_SEMANTICS = 0x02000000


def native_path(path: Path) -> str:
    value = str(path)
    if value.startswith('\\\\?\\'):
        return value
    if value.startswith('\\\\'):
        return '\\\\?\\UNC\\' + value[2:]
    return '\\\\?\\' + value


@contextmanager
def _verified_handle(path: Path, *, directory: bool):
    # Omit FILE_SHARE_DELETE so validated parent directories cannot move while
    # their child is opened. Never follow the last component of either open.
    handle = _create(native_path(path), 0x80 if directory else 0x80000000,
                     0x3, None, 3, _OPEN_REPARSE_POINT | _BACKUP_SEMANTICS, None)
    if handle == _INVALID:
        error = ctypes.WinError(ctypes.get_last_error())
        if error.winerror in (2, 3):
            raise FileNotFoundError(str(path)) from error
        raise ValueError('Artifact path is unreadable or contains a reparse point') from error
    try:
        attributes = (wintypes.DWORD * 2)()
        # FileAttributeTagInfo provides the attributes of this exact handle.
        if _file_type(handle) != 1 or not _file_info(handle, 9, attributes, ctypes.sizeof(attributes)):
            raise ValueError('Invalid artifact file type')
        if attributes[0] & _ATTR_REPARSE_POINT or bool(attributes[0] & _ATTR_DIRECTORY) != directory:
            raise ValueError('Invalid artifact file type or reparse point')
        length = _final_path(handle, None, 0, 0)
        if not length:
            raise ValueError('Unable to verify the artifact path')
        final = ctypes.create_unicode_buffer(length)
        actual_length = _final_path(handle, final, length, 0)
        if not 0 < actual_length < length or os.path.normcase(final.value) != os.path.normcase(native_path(path)):
            raise ValueError('Artifact path is outside the authorized location')
        yield handle
    finally:
        if handle is not None:
            _close(handle)


@contextmanager
def directory_guard(root: Path, directory: Path):
    with ExitStack() as stack:
        relative = directory.relative_to(root)
        if any(part == '..' or ':' in part for part in relative.parts):
            raise ValueError('Invalid artifact directory component')
        stack.enter_context(_verified_handle(root, directory=True))
        for part in relative.parts:
            root /= part
            stack.enter_context(_verified_handle(root, directory=True))
        yield


@contextmanager
def open_file(root: Path, path: Path):
    if ':' in path.name:
        raise ValueError('Invalid artifact stream name')
    with directory_guard(root, path.parent), _verified_handle(path, directory=False) as handle:
        # Duplicate the handle so the CRT stream owns its copy. Both handles
        # refer to the exact file whose type and final path were checked.
        duplicate = wintypes.HANDLE()
        process = _kernel.GetCurrentProcess
        process.restype = wintypes.HANDLE
        duplicate_handle = _kernel.DuplicateHandle
        duplicate_handle.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
                                     ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD,
                                     wintypes.BOOL, wintypes.DWORD]
        current = process()
        if not duplicate_handle(current, handle, current, ctypes.byref(duplicate), 0, False, 2):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(duplicate.value, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _close(duplicate)
            raise
        with os.fdopen(fd, 'rb') as stream:
            yield stream
