"""Read Windows Unicode clipboard text for an explicit editor paste."""

import ctypes
from ctypes import wintypes


def sequence_number() -> int:
    number = ctypes.windll.user32.GetClipboardSequenceNumber
    number.restype = wintypes.DWORD
    return number()


def read_text() -> str | None:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalSize.argtypes = [wintypes.HANDLE]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]

    if not user32.OpenClipboard(None):
        return None
    try:
        handle = user32.GetClipboardData(13)  # CF_UNICODETEXT
        if not handle:
            return None
        size = kernel32.GlobalSize(handle)
        address = kernel32.GlobalLock(handle)
        if not address:
            return None
        try:
            # Read within the allocation even for a malformed clipboard owner.
            data = ctypes.string_at(address, size)
            return data.decode("utf-16-le", errors="replace").partition("\0")[0]
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()
