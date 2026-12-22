"""How much memory this PC has to spare, and what to do about it.

The speech model is two thirds of this app's memory (about 680 MB of 1 GB, measured).
On a PC with room it stays loaded, so a request is read the instant it is spoken.
On one that is short of memory it is put away after a quiet spell and loaded again
at the next key press, while the user is still speaking: that request is read a few
seconds later than usual, and every other program gets the memory in between.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes

MODES = ("auto", "ready", "light")      # the Memory setting


class _Status(ctypes.Structure):
    _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateMemoryResourceNotification.argtypes = (ctypes.c_int,)
_kernel32.CreateMemoryResourceNotification.restype = wintypes.HANDLE
_kernel32.QueryMemoryResourceNotification.argtypes = (wintypes.HANDLE,
                                                      ctypes.POINTER(wintypes.BOOL))
_low_handle = None


def status() -> tuple[float, float]:
    """(installed, available) physical memory, in megabytes. (0, 0) if unknown."""
    info = _Status()
    info.dwLength = ctypes.sizeof(info)
    if not _kernel32.GlobalMemoryStatusEx(ctypes.byref(info)):
        return 0.0, 0.0
    return info.ullTotalPhys / 1048576, info.ullAvailPhys / 1048576


def low() -> bool:
    """Is Windows itself saying memory is running low?"""
    global _low_handle
    try:
        if _low_handle is None:
            _low_handle = _kernel32.CreateMemoryResourceNotification(0)    # low memory
        state = wintypes.BOOL(False)
        if not _low_handle or not _kernel32.QueryMemoryResourceNotification(
                _low_handle, ctypes.byref(state)):
            return False
        return bool(state.value)
    except OSError:
        return False


def idle_limit(mode: str, total_mb: float, available_mb: float, is_low: bool) -> float | None:
    """Seconds of quiet after which the speech model is put away; None to keep it.

    "ready": never. "light": after a minute. "auto": by how much memory the PC has,
    and on a well-equipped one only when Windows is actually short of it."""
    if mode == "ready":
        return None
    if mode == "light":
        return 60.0
    if not total_mb:
        return None
    if total_mb <= 6500:          # a 4 or 6 GB PC
        return 120.0
    if total_mb <= 12500:         # 8 GB
        return 600.0
    if is_low or available_mb < 700:
        return 300.0              # plenty installed, little free right now
    return None
