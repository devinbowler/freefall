"""The Windows clipboard, for pasting text the assistant has written.

Pasting borrows the clipboard: what the user had on it is read first and put back
afterwards. The text pasted is marked so that Windows keeps it out of the clipboard
history (Win+V) and does not sync it to the user's other devices.
"""
from __future__ import annotations

import ctypes
import logging
import time
from ctypes import wintypes

log = logging.getLogger("voicepilot.clipboard")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.restype = wintypes.BOOL
user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
user32.EnumClipboardFormats.restype = wintypes.UINT
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
user32.RegisterClipboardFormatW.restype = wintypes.UINT
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                   wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                                   wintypes.HINSTANCE, wintypes.LPVOID]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = wintypes.LPVOID
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalSize.restype = ctypes.c_size_t
kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalFree.restype = wintypes.HGLOBAL

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
# Formats whose handle is not a plain block of memory (bitmaps, metafiles, palettes,
# an app's private objects). They are not copied; Windows rebuilds the common ones
# from their memory-backed twins (a bitmap from CF_DIB, say).
_NOT_MEMORY = {2, 3, 9, 14, 0x0080, 0x0082, 0x0083, 0x008E}
KEEP_LIMIT = 32 * 1024 * 1024      # bytes of the user's clipboard held while pasting
KEEP_SECONDS = 0.5                 # ... and how long reading them may take

Saved = list[tuple[int, bytes]]


class ClipboardBusy(Exception):
    """Another program is holding the clipboard."""


class _Open:
    """The clipboard, opened by a short-lived hidden window of ours (setting data
    needs an owner window; it is gone again as soon as the clipboard is closed)."""

    def __enter__(self) -> "_Open":
        self.hwnd = user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0,
                                           None, None, None, None)
        deadline = time.monotonic() + 0.6
        while not user32.OpenClipboard(self.hwnd):
            if time.monotonic() > deadline:
                if self.hwnd:
                    user32.DestroyWindow(self.hwnd)
                raise ClipboardBusy("another program is holding the clipboard")
            time.sleep(0.02)
        return self

    def __exit__(self, *exc) -> None:
        user32.CloseClipboard()
        if self.hwnd:
            user32.DestroyWindow(self.hwnd)


def _memory_backed(fmt: int) -> bool:
    return fmt not in _NOT_MEMORY and not 0x0200 <= fmt <= 0x03FF


def _read(fmt: int) -> bytes | None:
    handle = user32.GetClipboardData(fmt)
    if not handle:
        return None
    size = kernel32.GlobalSize(handle)
    pointer = kernel32.GlobalLock(handle)
    if not pointer:
        return None
    try:
        return ctypes.string_at(pointer, size)
    finally:
        kernel32.GlobalUnlock(handle)


def _write(fmt: int, data: bytes) -> bool:
    handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, max(len(data), 1))
    if not handle:
        return False
    pointer = kernel32.GlobalLock(handle)
    if not pointer:
        kernel32.GlobalFree(handle)
        return False
    ctypes.memmove(pointer, data, len(data))
    kernel32.GlobalUnlock(handle)
    if not user32.SetClipboardData(fmt, handle):
        kernel32.GlobalFree(handle)         # it is ours again only when that failed
        return False
    return True


def snapshot() -> Saved | None:
    """What is on the clipboard now, to put back later. None if it could not be read
    (then it is left alone afterwards); an empty list if there was nothing on it."""
    saved: Saved = []
    total = 0
    began = time.monotonic()
    try:
        with _Open():
            fmt = 0
            while True:
                fmt = user32.EnumClipboardFormats(fmt)
                if not fmt:
                    break
                if not _memory_backed(fmt):
                    continue
                data = _read(fmt)
                if data is None:
                    continue
                total += len(data)
                if total > KEEP_LIMIT:
                    log.info("the clipboard holds too much to keep (over %d MB)",
                             KEEP_LIMIT >> 20)
                    return None
                saved.append((fmt, data))
                if time.monotonic() - began > KEEP_SECONDS:
                    break                   # the main formats come first: keep those
    except ClipboardBusy:
        return None
    return saved


def restore(saved: Saved | None) -> bool:
    """Put back what :func:`snapshot` read."""
    if saved is None:
        return False
    try:
        with _Open():
            user32.EmptyClipboard()
            for fmt, data in saved:
                _write(fmt, data)
    except ClipboardBusy:
        log.info("could not put the clipboard back: it is busy")
        return False
    return True


def set_text(text: str) -> None:
    """Put text on the clipboard, kept out of the clipboard history and cloud sync."""
    data = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    with _Open():
        user32.EmptyClipboard()
        if not _write(CF_UNICODETEXT, data.encode("utf-16-le") + b"\x00\x00"):
            raise ClipboardBusy("the text could not be put on the clipboard")
        for name in ("ExcludeClipboardContentFromMonitorProcessing",
                     "CanIncludeInClipboardHistory", "CanUploadToCloudClipboard"):
            fmt = user32.RegisterClipboardFormatW(name)
            if fmt:
                _write(fmt, b"\x00\x00\x00\x00")


def get_text() -> str | None:
    """The clipboard's text, if it holds any."""
    try:
        with _Open():
            data = _read(CF_UNICODETEXT)
    except ClipboardBusy:
        return None
    if data is None:
        return None
    return data.decode("utf-16-le", "replace").split("\x00", 1)[0]
