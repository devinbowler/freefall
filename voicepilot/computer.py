"""Eyes and hands: screen capture and synthetic mouse/keyboard input on Windows.

Everything here works in two coordinate spaces:

* **screen pixels** - physical pixels on the Windows virtual desktop (what
  ``SetCursorPos`` and ``mss`` use once the process is DPI aware), and
* **shot pixels** - pixels of the screenshot most recently handed to the model,
  which covers one monitor and may be downscaled.

The model only ever speaks shot pixels; :class:`Computer` converts.
"""
from __future__ import annotations

import base64
import ctypes
import io
import math
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Callable

import mss
import numpy as np
from PIL import Image

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

ULONG_PTR = ctypes.c_size_t

# Marks input this process injects, so our own keyboard hook can tell it apart.
INJECT_TAG = 0x56504C54  # "VPLT"

# ---------------------------------------------------------------- Win32 types

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
WHEEL_DELTA = 120

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION = 20


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wintypes.UINT
user32.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
user32.GetCursorPos.restype = wintypes.BOOL
user32.SetCursorPos.argtypes = (ctypes.c_int, ctypes.c_int)
user32.SetCursorPos.restype = wintypes.BOOL
user32.GetSystemMetrics.argtypes = (ctypes.c_int,)
user32.GetSystemMetrics.restype = ctypes.c_int
user32.VkKeyScanW.argtypes = (wintypes.WCHAR,)
user32.VkKeyScanW.restype = ctypes.c_short
user32.MapVirtualKeyW.argtypes = (wintypes.UINT, wintypes.UINT)
user32.MapVirtualKeyW.restype = wintypes.UINT
user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
kernel32.GetCurrentProcess.restype = wintypes.HANDLE
advapi32.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
advapi32.OpenProcessToken.restype = wintypes.BOOL
advapi32.GetTokenInformation.argtypes = (
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
advapi32.GetTokenInformation.restype = wintypes.BOOL


NOTIFICATION_WIDTH = 396        # with its margin, on a display at 100%


def ensure_dpi_aware() -> None:
    """Make this process per-monitor DPI aware so screenshot pixels == click pixels.

    Qt 6 already does this for the GUI process; for scripts and tests this sets
    it. Calling it when awareness is already set fails harmlessly.
    """
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    except (AttributeError, OSError):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except (AttributeError, OSError):
            pass


# ------------------------------------------------------------------ key names

_VK: dict[str, int] = {
    "return": 0x0D, "enter": 0x0D, "kp_enter": 0x0D,
    "tab": 0x09, "escape": 0x1B, "esc": 0x1B, "space": 0x20,
    "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "ins": 0x2D,
    "home": 0x24, "end": 0x23,
    "page_up": 0x21, "pageup": 0x21, "prior": 0x21, "pgup": 0x21,
    "page_down": 0x22, "pagedown": 0x22, "next": 0x22, "pgdn": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "print": 0x2C, "printscreen": 0x2C, "print_screen": 0x2C, "prtsc": 0x2C,
    "pause": 0x13, "caps_lock": 0x14, "capslock": 0x14,
    "num_lock": 0x90, "numlock": 0x90, "scroll_lock": 0x91, "scrolllock": 0x91,
    "menu": 0x5D, "apps": 0x5D,
    "shift": 0x10, "shift_l": 0xA0, "shift_r": 0xA1, "lshift": 0xA0, "rshift": 0xA1,
    "ctrl": 0x11, "control": 0x11, "control_l": 0xA2, "control_r": 0xA3,
    "lctrl": 0xA2, "rctrl": 0xA3,
    "alt": 0x12, "alt_l": 0xA4, "alt_r": 0xA5, "lalt": 0xA4, "ralt": 0xA5, "option": 0x12,
    "super": 0x5B, "super_l": 0x5B, "super_r": 0x5C, "win": 0x5B, "windows": 0x5B,
    "cmd": 0x5B, "command": 0x5B, "meta": 0x5B, "lwin": 0x5B, "rwin": 0x5C,
    "kp_add": 0x6B, "kp_subtract": 0x6D, "kp_multiply": 0x6A, "kp_divide": 0x6F,
    "kp_decimal": 0x6E,
    "volume_mute": 0xAD, "volume_down": 0xAE, "volume_up": 0xAF,
    "xf86audiomute": 0xAD, "xf86audiolowervolume": 0xAE, "xf86audioraisevolume": 0xAF,
    "media_next": 0xB0, "media_prev": 0xB1, "media_stop": 0xB2, "media_play_pause": 0xB3,
    "xf86audionext": 0xB0, "xf86audioprev": 0xB1, "xf86audiostop": 0xB2, "xf86audioplay": 0xB3,
    "browser_back": 0xA6, "browser_forward": 0xA7, "browser_refresh": 0xA8,
}
_VK.update({f"f{i}": 0x6F + i for i in range(1, 25)})
_VK.update({f"kp_{i}": 0x60 + i for i in range(10)})

# xdotool-style names for punctuation -> the character, resolved per keyboard layout.
_CHAR_NAMES: dict[str, str] = {
    "minus": "-", "plus": "+", "equal": "=", "equals": "=", "period": ".", "comma": ",",
    "slash": "/", "backslash": "\\", "semicolon": ";", "colon": ":", "apostrophe": "'",
    "quotedbl": '"', "grave": "`", "asciitilde": "~", "bracketleft": "[", "bracketright": "]",
    "braceleft": "{", "braceright": "}", "parenleft": "(", "parenright": ")", "less": "<",
    "greater": ">", "question": "?", "exclam": "!", "at": "@", "numbersign": "#",
    "dollar": "$", "percent": "%", "asciicircum": "^", "ampersand": "&", "asterisk": "*",
    "underscore": "_", "bar": "|",
}

_MODIFIER_VKS = {0x10, 0xA0, 0xA1, 0x11, 0xA2, 0xA3, 0x12, 0xA4, 0xA5, 0x5B, 0x5C}
_EXTENDED_VKS = {
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2E,
    0x5B, 0x5C, 0x5D, 0x6F, 0x90, 0xA3, 0xA5,
    0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB2, 0xB3, 0xA6, 0xA7, 0xA8,
}
_VK_SHIFT, _VK_CONTROL, _VK_MENU = 0x10, 0x11, 0x12


class InputError(Exception):
    """An action could not be carried out; the message is shown to the model."""


class Stopped(Exception):
    """The user asked the agent to stop."""


def resolve_key(name: str) -> tuple[int, bool]:
    """Turn one key name into ``(virtual_key, needs_shift)``."""
    raw = name.strip()
    if not raw:
        raise InputError("empty key name")
    low = raw.lower()
    if low in _VK:
        return _VK[low], False
    char = _CHAR_NAMES.get(low, raw if len(raw) == 1 else None)
    if char is None:
        raise InputError(
            f"unknown key name {name!r}; use names like Return, Tab, Escape, BackSpace, "
            "Delete, Home, End, Page_Up, Page_Down, Up, Down, Left, Right, F1-F24, space, "
            "ctrl, alt, shift, super, or a single character")
    res = user32.VkKeyScanW(char)
    if res == -1:
        raise InputError(f"the character {char!r} is not on the current keyboard layout")
    vk = res & 0xFF
    shift_state = (res >> 8) & 0xFF
    if shift_state & ~1:  # needs Ctrl/Alt (AltGr) - not expressible as a plain key
        raise InputError(f"the character {char!r} needs AltGr; type it with the type action")
    return vk, bool(shift_state & 1)


def parse_combo(combo: str) -> tuple[list[int], list[int]]:
    """``"ctrl+shift+s"`` -> (modifier vks, key vks). Either list may be empty."""
    text = combo.strip()
    if not text:
        raise InputError("empty key combination")
    if text == "+":
        parts = ["plus"]
    else:
        if text.endswith("++"):
            text = text[:-1] + "plus"
        parts = [p for p in text.split("+")]
        if any(not p.strip() for p in parts):
            raise InputError(f"malformed key combination {combo!r}")
    mods: list[int] = []
    keys: list[int] = []
    for part in parts:
        vk, shift = resolve_key(part)
        if vk in _MODIFIER_VKS:
            if vk not in mods:
                mods.append(vk)
        else:
            if shift and _VK_SHIFT not in mods and 0xA0 not in mods and 0xA1 not in mods:
                mods.append(_VK_SHIFT)
            keys.append(vk)
    return mods, keys


def _key_input(vk: int, up: bool) -> INPUT:
    flags = KEYEVENTF_KEYUP if up else 0
    if vk in _EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    scan = user32.MapVirtualKeyW(vk, 0)
    inp = INPUT(type=INPUT_KEYBOARD)
    inp.ki = KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=INJECT_TAG)
    return inp


def _unicode_input(unit: int, up: bool) -> INPUT:
    flags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0)
    inp = INPUT(type=INPUT_KEYBOARD)
    inp.ki = KEYBDINPUT(wVk=0, wScan=unit, dwFlags=flags, time=0, dwExtraInfo=INJECT_TAG)
    return inp


def _mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
    inp = INPUT(type=INPUT_MOUSE)
    inp.mi = MOUSEINPUT(dx=dx, dy=dy, mouseData=data & 0xFFFFFFFF, dwFlags=flags, time=0,
                        dwExtraInfo=INJECT_TAG)
    return inp


def _send(inputs: list[INPUT]) -> None:
    if not inputs:
        return
    arr = (INPUT * len(inputs))(*inputs)
    sent = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    if sent != len(inputs):
        raise InputError(
            "Windows rejected the synthetic input (another program may be blocking it, or the "
            "screen is locked or showing a UAC prompt)")


def cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def modifiers_held() -> bool:
    """True while the user is physically holding Ctrl, Alt, Shift or Win."""
    return any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in (0x10, 0x11, 0x12, 0x5B, 0x5C))


# --------------------------------------------------------------- image sizing

MAX_IMAGE_EDGE = 2576      # high-resolution tier (Claude 4.7 and later)
MAX_IMAGE_TOKENS = 4784


def fit_size(width: int, height: int, max_edge: int = MAX_IMAGE_EDGE,
             max_tokens: int = MAX_IMAGE_TOKENS) -> tuple[int, int]:
    """Largest aspect-preserving size within the model's image limits.

    The computer toolset rejects oversized screenshots instead of resizing them,
    so this must be applied before sending. Mirrors the API's own resize rule.
    """
    def fits(w: int, h: int) -> bool:
        return (math.ceil(w / 28) * 28 <= max_edge and math.ceil(h / 28) * 28 <= max_edge
                and math.ceil(w / 28) * math.ceil(h / 28) <= max_tokens)

    if fits(width, height):
        return width, height
    if height > width:
        h, w = fit_size(height, width, max_edge, max_tokens)
        return w, h
    aspect = width / height
    lo, hi = 1, width
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if fits(mid, max(round(mid / aspect), 1)):
            lo = mid
        else:
            hi = mid
    return lo, max(round(lo / aspect), 1)


def shot_size(width: int, height: int, cap: int) -> tuple[int, int]:
    """Size to send a ``width`` x ``height`` display at: long edge at most ``cap``
    pixels (our own speed/cost choice), then within the model's hard limits."""
    long_edge = max(width, height)
    if long_edge > cap:
        scale = cap / long_edge
        width, height = max(round(width * scale), 1), max(round(height * scale), 1)
    return fit_size(width, height)


JPEG_QUALITY = 82          # text stays crisp; a fraction of a PNG's size and encode time


def encode_jpeg(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=JPEG_QUALITY, subsampling=0)
    return base64.standard_b64encode(buf.getvalue()).decode("ascii")


def image_block(img: Image.Image) -> dict:
    return {"type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg", "data": encode_jpeg(img)}}


# -------------------------------------------------------------------- windows

def window_title(hwnd) -> str:
    if not hwnd:
        return ""
    length = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def window_pid(hwnd) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _token_elevated(process_handle) -> bool | None:
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(process_handle, TOKEN_QUERY, ctypes.byref(token)):
        return None
    try:
        elevated = wintypes.DWORD()
        size = wintypes.DWORD()
        ok = advapi32.GetTokenInformation(token, TOKEN_ELEVATION, ctypes.byref(elevated),
                                          ctypes.sizeof(elevated), ctypes.byref(size))
        return bool(elevated.value) if ok else None
    finally:
        kernel32.CloseHandle(token)


def foreground_blocks_input() -> bool:
    """True when the active window runs as administrator and we do not.

    Windows silently drops synthetic input sent to a higher-privilege window.
    """
    if _token_elevated(kernel32.GetCurrentProcess()):
        return False
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return False
    pid = window_pid(hwnd)
    if not pid:
        return False
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ctypes.get_last_error() == 5  # access denied => higher integrity
    try:
        return bool(_token_elevated(handle))
    finally:
        kernel32.CloseHandle(handle)


# ------------------------------------------------------------------- monitors

@dataclass(frozen=True)
class Monitor:
    index: int      # 1-based, as shown to the model
    left: int
    top: int
    width: int
    height: int

    @property
    def primary(self) -> bool:
        return self.left == 0 and self.top == 0

    def contains(self, x: int, y: int) -> bool:
        return self.left <= x < self.left + self.width and self.top <= y < self.top + self.height


_monitors: tuple[float, list[Monitor]] = (0.0, [])


def list_monitors() -> list[Monitor]:
    """The displays, left to right as Windows numbers them. Asked for many times per
    action, so the answer is kept for a second."""
    global _monitors
    read_at, monitors = _monitors
    if monitors and time.monotonic() - read_at < 1.0:
        return list(monitors)
    with mss.mss() as sct:
        monitors = [Monitor(i, m["left"], m["top"], m["width"], m["height"])
                    for i, m in enumerate(sct.monitors[1:], start=1)]
    _monitors = (time.monotonic(), monitors)
    return list(monitors)


_capture = threading.local()       # one screen-capture handle per thread, kept open


def _raw_grab(left: int, top: int, width: int, height: int):
    region = {"left": left, "top": top, "width": width, "height": height}
    sct = getattr(_capture, "sct", None)
    if sct is not None:
        try:
            return sct.grab(region)
        except Exception:               # e.g. the displays were rearranged: start afresh
            _capture.sct = None
    _capture.sct = sct = mss.mss()
    return sct.grab(region)


def _grab(left: int, top: int, width: int, height: int) -> Image.Image:
    shot = _raw_grab(left, top, width, height)
    return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


# ---------------------------------------------------------------------- pacing
# The pointer glides to each target and text appears at a readable pace, so the
# user can follow what the assistant does. Per speed:
#   glide seconds = base + distance / pixels_per_second, capped at max_glide;
#   dwell = pause on the target before pressing, so the eye catches up;
#   cps = characters typed per second (0 = as fast as Windows takes them).
PACES: dict[str, dict[str, float]] = {
    "relaxed": {"base": 0.14, "pps": 2400.0, "max_glide": 0.6, "dwell": 0.09, "cps": 90.0},
    "normal": {"base": 0.05, "pps": 7000.0, "max_glide": 0.22, "dwell": 0.02, "cps": 400.0},
    "fast": {"base": 0.0, "pps": 1e9, "max_glide": 0.0, "dwell": 0.0, "cps": 0.0},  # instant
}
GLIDE_HZ = 120
# The pen's speed while drawing, in screen pixels a second, for each pointer pace.
# Fast enough that a picture of sixty strokes takes seconds, slow enough that a
# canvas which samples the mouse once a frame still gets a point every inch or less.
DRAW_PPS = {"relaxed": 900.0, "normal": 1800.0, "fast": 3200.0}
DRAW_STEP = 5.0               # pixels between two positions of the pen
MAX_TYPING_SECONDS = 8.0      # long text speeds up so one type action never takes longer


def _ease(t: float) -> float:
    """Ease in and out (cubic): starts and lands gently, like a hand on a mouse."""
    return 4 * t * t * t if t < 0.5 else 1 - (-2 * t + 2) ** 3 / 2


def glide_path(x0: int, y0: int, x1: int, y1: int, bounds: "Monitor | None" = None):
    """Function of t in [0, 1] -> screen point on a gently curved path from start to end.

    The curve bows slightly to one side (a straight line looks robotic) and is kept
    inside ``bounds`` so it never wanders off the display, where Windows would clamp it.
    """
    dx, dy = x1 - x0, y1 - y0
    dist = math.hypot(dx, dy)
    bow = min(dist * 0.08, 40.0)
    # Control point: the midpoint pushed sideways, always to the same side of travel.
    cx = (x0 + x1) / 2 - dy / dist * bow if dist else x0
    cy = (y0 + y1) / 2 + dx / dist * bow if dist else y0

    def at(t: float) -> tuple[int, int]:
        e = _ease(min(max(t, 0.0), 1.0))
        u = 1 - e
        px = u * u * x0 + 2 * u * e * cx + e * e * x1
        py = u * u * y0 + 2 * u * e * cy + e * e * y1
        if bounds is not None:
            px = min(max(px, bounds.left), bounds.left + bounds.width - 1)
            py = min(max(py, bounds.top), bounds.top + bounds.height - 1)
        return int(round(px)), int(round(py))

    return at


# ------------------------------------------------------------------- Computer

class Computer:
    """Carries out the computer toolset's member tools on this PC."""

    def __init__(self, max_edge: int = 1920, stop_event: threading.Event | None = None,
                 detect_takeover: bool = True) -> None:
        self.max_edge = min(max_edge, MAX_IMAGE_EDGE)
        self.stop_event = stop_event or threading.Event()
        self.detect_takeover = detect_takeover
        self._monitor: Monitor | None = None       # monitor of the last screenshot
        self._pinned: int | None = None            # display index chosen by switch_display
        self._scale = 1.0                          # shot pixels per screen pixel
        self._shot_size = (0, 0)
        self._left_down = False
        self._agent_cursor: tuple[int, int] | None = None
        self.pace = "normal"                       # one of PACES; set from Settings per request
        # How long a click or key press waits for the user to let go of Ctrl/Shift/Alt/Win
        # (held keys would turn a click into Ctrl+click). The app raises it while the
        # user is still holding the talk key and the assistant has already started.
        self.modifier_wait = 3.0
        # Held while one action runs, so the instant actions (fastpath.Hands) and
        # Claude's never interleave. Shared: the app hands the same lock to both.
        self.action_lock = threading.RLock()
        # Told about each press ("click"), from the worker thread, so the on-screen
        # pointer can show it. Must be thread-safe (the app passes a Qt signal's emit).
        self.on_pointer: Callable[[str], None] | None = None

    # -- stop / takeover -----------------------------------------------------

    def check_stop(self) -> None:
        if self.stop_event.is_set():
            raise Stopped()

    def sleep(self, seconds: float) -> None:
        end = time.monotonic() + max(0.0, seconds)
        while True:
            self.check_stop()
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.05, left))

    def begin_batch(self) -> None:
        """Call before running one model turn's actions: forget the cursor baseline."""
        self._agent_cursor = None

    def _check_takeover(self) -> None:
        if not self.detect_takeover or self._agent_cursor is None:
            return
        x, y = cursor_pos()
        ax, ay = self._agent_cursor
        if abs(x - ax) > 40 or abs(y - ay) > 40:
            self.stop_event.set()
            raise Stopped("you moved the mouse")

    def _note_cursor(self) -> None:
        self._agent_cursor = cursor_pos()

    def release_all(self) -> None:
        """Let go of anything the agent may still be holding down."""
        if self._left_down:
            try:
                _send([_mouse_input(MOUSEEVENTF_LEFTUP)])
            except InputError:
                pass
            self._left_down = False

    # -- monitors and coordinates ---------------------------------------------

    def _pick_monitor(self) -> Monitor:
        monitors = list_monitors()
        if not monitors:
            raise InputError("no display found")
        if self._pinned is not None:
            for m in monitors:
                if m.index == self._pinned:
                    return m
            self._pinned = None
        hwnd = user32.GetForegroundWindow()
        if hwnd:
            rect = wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                cx, cy = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
                for m in monitors:
                    if m.contains(cx, cy):
                        return m
        x, y = cursor_pos()
        for m in monitors:
            if m.contains(x, y):
                return m
        return next((m for m in monitors if m.primary), monitors[0])

    def active_area(self) -> tuple[int, int, int, int]:
        """The active window, as far as it is on the working display (left, top, right,
        bottom); the whole display when there is no window worth the name."""
        m = self._pick_monitor()
        whole = (m.left, m.top, m.left + m.width, m.top + m.height)
        hwnd = user32.GetForegroundWindow()
        rect = wintypes.RECT()
        if not hwnd or not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return whole
        area = (max(rect.left, whole[0]), max(rect.top, whole[1]),
                min(rect.right, whole[2]), min(rect.bottom, whole[3]))
        return area if area[2] - area[0] >= 160 and area[3] - area[1] >= 120 else whole

    def beside_notifications(self, area: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        """The same area without the strip at the right of the display where Windows
        shows its notifications, which lie on top of whatever window is there. (At least
        half the area is kept.)"""
        m = self._pick_monitor()
        scale = (user32.GetDpiForWindow(user32.GetForegroundWindow()) or 96) / 96
        left, top, right, bottom = area
        clear = m.left + m.width - round(NOTIFICATION_WIDTH * scale)
        return left, top, min(right, max(clear, (left + right) // 2)), bottom

    def switch_display(self, index: int) -> str:
        monitors = list_monitors()
        if not any(m.index == index for m in monitors):
            raise InputError(f"there is no display {index}; displays are 1 to {len(monitors)}")
        self._pinned = index
        return f"Now looking at display {index} of {len(monitors)}. Take a screenshot to see it."

    @property
    def pinned(self) -> bool:
        """Is the working display one chosen by switch_display, rather than the active
        window's?"""
        return self._pinned is not None

    def follow_active_window(self) -> None:
        self._pinned = None

    def to_screen(self, coordinate) -> tuple[int, int]:
        if self._monitor is None:
            raise InputError("take a screenshot first so coordinates have a reference")
        try:
            x, y = float(coordinate[0]), float(coordinate[1])
        except (TypeError, ValueError, IndexError):
            raise InputError(f"coordinate must be [x, y], got {coordinate!r}") from None
        w, h = self._shot_size
        if not (-1 <= x <= w + 1 and -1 <= y <= h + 1):
            raise InputError(f"coordinate {[x, y]} is outside the {w}x{h} screenshot")
        m = self._monitor
        sx = m.left + min(max(int(round(x / self._scale)), 0), m.width - 1)
        sy = m.top + min(max(int(round(y / self._scale)), 0), m.height - 1)
        return sx, sy

    def to_shot(self, sx: int, sy: int) -> tuple[int, int] | None:
        """Screen pixels -> shot pixels, or None if off the current display."""
        m = self._monitor
        if m is None or not m.contains(sx, sy):
            return None
        return int(round((sx - m.left) * self._scale)), int(round((sy - m.top) * self._scale))

    @property
    def monitor(self) -> Monitor | None:
        return self._monitor

    # -- seeing ----------------------------------------------------------------

    def capture(self) -> tuple[Image.Image, str]:
        """Screenshot the working display. Returns (image, one-line description)."""
        m = self._pick_monitor()
        img = _grab(m.left, m.top, m.width, m.height)
        tw, th = shot_size(m.width, m.height, self.max_edge)
        if (tw, th) != (m.width, m.height):
            img = img.resize((tw, th), Image.LANCZOS)
        self._monitor = m
        self._scale = tw / m.width
        self._shot_size = (tw, th)
        count = len(list_monitors())
        title = window_title(user32.GetForegroundWindow()) or "(none)"
        note = f"Screenshot {tw}x{th} of display {m.index} of {count}. Active window: {title!r}."
        pos = self.to_shot(*cursor_pos())
        if pos:
            note += f" Mouse at {list(pos)}."
        if foreground_blocks_input():
            note += (" WARNING: the active window runs as administrator, so Windows will ignore "
                     "clicks and typing sent to it. Tell the user instead of retrying.")
        return img, note

    def screenshot(self) -> list[dict]:
        img, note = self.capture()
        return [image_block(img), {"type": "text", "text": note}]

    def peek(self, size: tuple[int, int] = (96, 54),
             area: tuple[int, int, int, int] | None = None) -> Image.Image:
        """Tiny greyscale view of the working display, for noticing when it stops changing.
        ``area``: only this part of the screen (left, top, right, bottom).

        Does not move the coordinate reference; only :meth:`capture` does that."""
        if area is None:
            m = self._pick_monitor()
            area = (m.left, m.top, m.left + m.width, m.top + m.height)
        shot = _raw_grab(area[0], area[1], area[2] - area[0], area[3] - area[1])
        # A sparse grid of sample points is enough to notice change, and costs almost
        # nothing next to shrinking the whole picture (this runs many times a second).
        pixels = np.frombuffer(shot.bgra, dtype=np.uint8).reshape(shot.height, shot.width, 4)
        rows = np.linspace(0, shot.height - 1, size[1]).astype(int)
        cols = np.linspace(0, shot.width - 1, size[0]).astype(int)
        return Image.fromarray(np.ascontiguousarray(pixels[rows][:, cols, 1]))

    def zoom(self, region) -> list[dict]:
        try:
            x0, y0, x1, y1 = (float(v) for v in region)
        except (TypeError, ValueError):
            raise InputError(f"region must be [x0, y0, x1, y1], got {region!r}") from None
        if x1 <= x0 or y1 <= y0:
            raise InputError("region must have x1 > x0 and y1 > y0")
        sx0, sy0 = self.to_screen([x0, y0])
        sx1, sy1 = self.to_screen([x1, y1])
        w, h = max(sx1 - sx0, 1), max(sy1 - sy0, 1)
        img = _grab(sx0, sy0, w, h)
        factor = min(4.0, 1568 / max(w, h))
        if factor > 1.05:
            img = img.resize((max(int(w * factor), 1), max(int(h * factor), 1)), Image.LANCZOS)
        tw, th = fit_size(*img.size, max_edge=1568)
        if (tw, th) != img.size:
            img = img.resize((tw, th), Image.LANCZOS)
        return [image_block(img),
                {"type": "text", "text": "Zoomed view. Coordinates for actions still refer to "
                                         "the full screenshot, not this image."}]

    # -- mouse -------------------------------------------------------------------

    def _move_to(self, sx: int, sy: int) -> None:
        vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        vw = max(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN), 2)
        vh = max(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN), 2)
        nx = int(round((sx - vx) * 65535 / (vw - 1)))
        ny = int(round((sy - vy) * 65535 / (vh - 1)))
        _send([_mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                            nx, ny)])
        if cursor_pos() != (sx, sy):
            user32.SetCursorPos(sx, sy)
        self._note_cursor()

    def _pace(self) -> dict[str, float]:
        return PACES.get(self.pace, PACES["normal"])

    def _glide_to(self, sx: int, sy: int) -> None:
        """Move the pointer to (sx, sy) along a smooth, visible path.

        Moving the mouse meanwhile counts as taking over, exactly as between actions.
        """
        x0, y0 = cursor_pos()
        dist = math.hypot(sx - x0, sy - y0)
        pace = self._pace()
        duration = min(pace["base"] + dist / pace["pps"], pace["max_glide"])
        if dist < 4 or duration <= 0:
            self._move_to(sx, sy)
            return
        bounds = None
        for m in list_monitors():
            if m.contains(x0, y0) and m.contains(sx, sy):
                bounds = m
                break
        if bounds is None:
            # Crossing displays: go straight, since a curve could leave the desktop.
            def path(t: float) -> tuple[int, int]:
                e = _ease(min(max(t, 0.0), 1.0))
                return int(round(x0 + (sx - x0) * e)), int(round(y0 + (sy - y0) * e))
        else:
            path = glide_path(x0, y0, sx, sy, bounds)
        self._note_cursor()
        start = time.monotonic()
        while True:
            self.check_stop()
            self._check_takeover()
            t = (time.monotonic() - start) / duration
            if t >= 1.0:
                break
            self._move_to(*path(t))
            time.sleep(1.0 / GLIDE_HZ)
        self._move_to(sx, sy)

    def _dwell(self) -> None:
        """A beat on the target before pressing, so the user sees where it will click."""
        self.sleep(self._pace()["dwell"])

    def _pointer_event(self, kind: str) -> None:
        callback = self.on_pointer
        if callback is not None:
            try:
                callback(kind)
            except Exception:
                pass

    def _with_modifiers(self, text, action) -> None:
        mods: list[int] = []
        if text:
            mods, keys = parse_combo(str(text))
            if keys:
                raise InputError(f"{text!r} is not a modifier; use shift, ctrl, alt or super")
        _send([_key_input(vk, False) for vk in mods])
        try:
            if mods:
                time.sleep(0.03)
            action()
        finally:
            _send([_key_input(vk, True) for vk in reversed(mods)])

    def _click(self, down: int, up: int, count: int, coordinate, text,
               screen: tuple[int, int] | None = None) -> str:
        self._check_takeover()
        if screen is None and coordinate is not None:
            screen = self.to_screen(coordinate)
        if screen is not None:
            self._glide_to(*screen)
            self._dwell()
            self._check_takeover()
        self._wait_for_user_modifiers()
        self._check_takeover()

        def press() -> None:
            for i in range(count):
                if i:
                    time.sleep(0.07)
                _send([_mouse_input(down)])
                time.sleep(0.02)
                _send([_mouse_input(up)])

        self._with_modifiers(text, press)
        self._note_cursor()
        self._pointer_event("click")
        return "OK"

    def left_click(self, coordinate=None, text=None) -> str:
        return self._click(MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, 1, coordinate, text)

    def click_point(self, sx: int, sy: int) -> str:
        """Left-click a point given in screen pixels (not screenshot coordinates): the
        pointer glides there in view, exactly as for a click the model aims itself."""
        return self._click(MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, 1, None, None,
                           screen=(int(sx), int(sy)))

    def point_at(self, sx: int, sy: int) -> None:
        """Glide the pointer to a screen point and pause there, as before a click, for
        something that is then pressed without the mouse: the user sees what is worked."""
        self._check_takeover()
        self._glide_to(int(sx), int(sy))
        self._dwell()
        self._check_takeover()
        self._pointer_event("click")

    def right_click(self, coordinate=None, text=None) -> str:
        return self._click(MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP, 1, coordinate, text)

    def middle_click(self, coordinate=None, text=None) -> str:
        return self._click(MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP, 1, coordinate, text)

    def double_click(self, coordinate=None, text=None) -> str:
        return self._click(MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, 2, coordinate, text)

    def triple_click(self, coordinate=None, text=None) -> str:
        return self._click(MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, 3, coordinate, text)

    def mouse_move(self, coordinate) -> str:
        self._check_takeover()
        self._glide_to(*self.to_screen(coordinate))
        return "OK"

    def left_mouse_down(self) -> str:
        self._check_takeover()
        self._wait_for_user_modifiers()
        _send([_mouse_input(MOUSEEVENTF_LEFTDOWN)])
        self._left_down = True
        return "OK"

    def left_mouse_up(self) -> str:
        _send([_mouse_input(MOUSEEVENTF_LEFTUP)])
        self._left_down = False
        return "OK"

    def left_click_drag(self, start_coordinate, coordinate, text=None) -> str:
        self._check_takeover()
        sx, sy = self.to_screen(start_coordinate)
        ex, ey = self.to_screen(coordinate)

        # Glide to the start before any modifier is held, so the user sees where it begins.
        self._glide_to(sx, sy)
        self._dwell()
        self._check_takeover()
        self._wait_for_user_modifiers()
        self._check_takeover()

        def drag() -> None:
            self._move_to(sx, sy)
            time.sleep(0.05)
            _send([_mouse_input(MOUSEEVENTF_LEFTDOWN)])
            self._left_down = True
            self._pointer_event("click")
            try:
                time.sleep(0.08)
                # The drag itself goes in small even steps: apps need them to register it.
                steps = 12
                for i in range(1, steps + 1):
                    self._move_to(sx + (ex - sx) * i // steps, sy + (ey - sy) * i // steps)
                    time.sleep(0.015)
                time.sleep(0.08)
            finally:
                _send([_mouse_input(MOUSEEVENTF_LEFTUP)])
                self._left_down = False

        self._with_modifiers(text, drag)
        self._note_cursor()
        return "OK"

    def draw_paths(self, paths: list[list[tuple[int, int]]]) -> str:
        """Draw freehand: for each path, press the left button at its first point, move
        through the rest and release. Points are screen pixels. The pen keeps a steady
        speed and rests a moment in sharp corners, so the app sees every turn."""
        self._check_takeover()
        self._wait_for_user_modifiers()
        speed = DRAW_PPS.get(self.pace, DRAW_PPS["normal"])
        first = True
        for path in paths:
            if not path:
                continue
            self.check_stop()
            self._check_takeover()
            if first:
                self._glide_to(*path[0])        # in view: the user sees where it begins
                first = False
            else:
                self._move_to(*path[0])
            time.sleep(0.012)
            _send([_mouse_input(MOUSEEVENTF_LEFTDOWN)])
            self._left_down = True
            try:
                time.sleep(0.02)
                self._trace(path, speed)
                time.sleep(0.02)
            finally:
                _send([_mouse_input(MOUSEEVENTF_LEFTUP)])
                self._left_down = False
            time.sleep(0.012)
        self._note_cursor()
        self._pointer_event("click")
        return "OK"

    def _trace(self, path: list[tuple[int, int]], speed: float) -> None:
        """Move the pen along ``path`` (button already down) at ``speed``."""
        began = time.perf_counter()
        travelled = 0.0
        moves = 0
        heading: float | None = None
        # The pen is put somewhere new every few milliseconds, which would hide a
        # hand on the mouse from the usual check. So add up how far the pointer
        # strays from where it was put: a resting mouse strays nowhere.
        strayed, strayed_since = 0.0, began
        x, y = path[0]
        for tx, ty in path[1:]:
            distance = math.hypot(tx - x, ty - y)
            if distance < 0.5:
                continue
            turn = math.atan2(ty - y, tx - x)
            if heading is not None:
                bend = abs((turn - heading + math.pi) % (2 * math.pi) - math.pi)
                if bend > 0.6:                  # a corner: let the app catch up with it
                    time.sleep(0.016)
                    began += 0.016
            heading = turn
            steps = max(1, int(math.ceil(distance / DRAW_STEP)))
            for step in range(1, steps + 1):
                if self.detect_takeover and self._agent_cursor is not None:
                    cx, cy = cursor_pos()
                    strayed += math.hypot(cx - self._agent_cursor[0], cy - self._agent_cursor[1])
                    now = time.perf_counter()
                    if strayed > 30:
                        self.stop_event.set()
                        raise Stopped("you moved the mouse")
                    if now - strayed_since > 0.3:
                        strayed, strayed_since = 0.0, now
                self._move_to(int(round(x + (tx - x) * step / steps)),
                              int(round(y + (ty - y) * step / steps)))
                moves += 1
                due = began + (travelled + distance * step / steps) / speed
                wait = due - time.perf_counter()
                if wait > 0.001:
                    time.sleep(wait)
                if moves % 24 == 0:
                    self.check_stop()
            travelled += distance
            x, y = tx, ty

    def paste_text(self, text: str) -> str:
        """Put ``text`` where the keyboard focus is in one go, through the clipboard
        (Ctrl+V), then give the clipboard back what the user had on it."""
        from . import clipboard
        if not isinstance(text, str) or not text:
            raise InputError("text must be a non-empty string")
        self._check_takeover()
        self._wait_for_user_modifiers()
        saved = clipboard.snapshot()
        try:
            clipboard.set_text(text)
        except clipboard.ClipboardBusy as err:
            raise InputError(f"could not paste: {err}. Type it instead.") from None
        try:
            time.sleep(0.03)
            _send([_key_input(_VK_CONTROL, False)])
            try:
                time.sleep(0.02)
                _send([_key_input(0x56, False)])
                time.sleep(0.015)
                _send([_key_input(0x56, True)])
            finally:
                _send([_key_input(_VK_CONTROL, True)])
            # The app reads the clipboard when it gets round to the key press: give it
            # time before the user's own clipboard goes back.
            self.sleep(0.45 + min(len(text) / 400_000, 1.0))
        finally:
            if saved is not None:
                clipboard.restore(saved)
        return "OK"

    def cursor_position(self) -> str:
        pos = self.to_shot(*cursor_pos())
        if pos is None:
            return "The mouse is on a different display from the last screenshot."
        return f"X={pos[0]}, Y={pos[1]}"

    def scroll(self, scroll_direction, scroll_amount, coordinate=None, text=None) -> str:
        self._check_takeover()
        direction = str(scroll_direction).lower()
        if direction not in ("up", "down", "left", "right"):
            raise InputError(f"scroll_direction must be up, down, left or right, got {direction!r}")
        try:
            amount = max(1, min(int(round(float(scroll_amount))), 100))
        except (TypeError, ValueError):
            raise InputError(f"scroll_amount must be a number, got {scroll_amount!r}") from None
        if coordinate is not None:
            self._glide_to(*self.to_screen(coordinate))
            time.sleep(0.03)
        self._wait_for_user_modifiers()     # Ctrl+wheel would zoom instead of scroll
        self._check_takeover()
        flag = MOUSEEVENTF_WHEEL if direction in ("up", "down") else MOUSEEVENTF_HWHEEL
        delta = WHEEL_DELTA if direction in ("up", "right") else -WHEEL_DELTA

        def wheel() -> None:
            for _ in range(amount):
                _send([_mouse_input(flag, data=delta)])
                time.sleep(0.012)

        self._with_modifiers(text, wheel)
        self._note_cursor()
        return "OK"

    # -- keyboard ----------------------------------------------------------------

    def wait_for_hands(self) -> None:
        """Wait until the user lets go of Ctrl/Shift/Alt/Win (see modifier_wait)."""
        self._wait_for_user_modifiers()

    def _wait_for_user_modifiers(self) -> None:
        """Typing or clicking while the user still holds Ctrl/Alt/Win would fire shortcuts."""
        deadline = time.monotonic() + max(self.modifier_wait, 0.0)
        while modifiers_held():
            self.check_stop()
            if time.monotonic() > deadline:
                raise InputError("the user is holding a modifier key (Ctrl/Alt/Shift/Win); "
                                 "keyboard input would misfire")
            time.sleep(0.03)

    def type(self, text) -> str:
        if not isinstance(text, str):
            raise InputError("text must be a string")
        self._check_takeover()
        self._wait_for_user_modifiers()
        batch: list[INPUT] = []
        chars = 0
        # Visible typing: send a few characters per frame at the chosen pace, speeding
        # up for long text so one action stays within MAX_TYPING_SECONDS.
        cps = self._pace()["cps"]
        if cps > 0:
            cps = max(cps, len(text) / MAX_TYPING_SECONDS)
            frame = 1.0 / 30
            per_flush = max(1, int(round(cps * frame)))
            gap = per_flush / cps
        else:
            per_flush, gap = 20, 0.012

        def flush() -> None:
            nonlocal batch, chars
            if batch:
                _send(batch)
                batch, chars = [], 0
                time.sleep(gap)

        for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
            if ch == "\n":
                flush()
                self.check_stop()
                _send([_key_input(0x0D, False), _key_input(0x0D, True)])
                time.sleep(0.03)
                continue
            if ch == "\t":
                flush()
                _send([_key_input(0x09, False), _key_input(0x09, True)])
                time.sleep(0.02)
                continue
            data = ch.encode("utf-16-le")
            if len(data) > 2:
                # Emoji and other characters outside the basic plane arrive in some apps
                # by a separate (input-method) route that can overtake ordinary key
                # presses sent in the same burst. Send them on their own, with a gap.
                flush()
                time.sleep(0.03)
            for i in range(0, len(data), 2):
                unit = int.from_bytes(data[i:i + 2], "little")
                batch.append(_unicode_input(unit, False))
                batch.append(_unicode_input(unit, True))
            chars += 1
            if len(data) > 2:
                flush()
                time.sleep(0.03)
            elif chars >= per_flush:
                flush()
                self.check_stop()
                self._check_takeover()
        flush()
        return "OK"

    def key(self, text, repeat=1) -> str:
        if not isinstance(text, str) or not text.strip():
            raise InputError("text must name a key or combination, such as ctrl+s or Return")
        try:
            times = max(1, min(int(repeat or 1), 100))
        except (TypeError, ValueError):
            raise InputError(f"repeat must be an integer, got {repeat!r}") from None
        combos = [parse_combo(part) for part in text.split()]
        self._check_takeover()
        self._wait_for_user_modifiers()
        for _ in range(times):
            for mods, keys in combos:
                self.check_stop()
                _send([_key_input(vk, False) for vk in mods])
                try:
                    if mods:
                        time.sleep(0.02)
                    for vk in keys:
                        _send([_key_input(vk, False)])
                        time.sleep(0.015)
                        _send([_key_input(vk, True)])
                finally:
                    _send([_key_input(vk, True) for vk in reversed(mods)])
                time.sleep(0.03)
        return "OK"

    def hold_key(self, text, duration) -> str:
        mods, keys = parse_combo(str(text))
        try:
            seconds = max(0.0, min(float(duration), 300.0))
        except (TypeError, ValueError):
            raise InputError(f"duration must be a number of seconds, got {duration!r}") from None
        self._check_takeover()
        self._wait_for_user_modifiers()
        held = mods + keys
        _send([_key_input(vk, False) for vk in held])
        try:
            self.sleep(seconds)
        finally:
            _send([_key_input(vk, True) for vk in reversed(held)])
        return "OK"

    def wait(self, duration) -> str:
        try:
            seconds = max(0.0, min(float(duration), 300.0))
        except (TypeError, ValueError):
            raise InputError(f"duration must be a number of seconds, got {duration!r}") from None
        self.sleep(seconds)
        return "OK"

    # -- dispatch ----------------------------------------------------------------

    MEMBERS = (
        "screenshot", "zoom", "left_click", "right_click", "middle_click", "double_click",
        "triple_click", "left_click_drag", "mouse_move", "left_mouse_down", "left_mouse_up",
        "cursor_position", "scroll", "type", "key", "hold_key", "wait",
    )
    _ARGS = {
        "screenshot": ((), ()), "zoom": (("region",), ()),
        "left_click": ((), ("coordinate", "text")), "right_click": ((), ("coordinate", "text")),
        "middle_click": ((), ("coordinate", "text")), "double_click": ((), ("coordinate", "text")),
        "triple_click": ((), ("coordinate", "text")),
        "left_click_drag": (("start_coordinate", "coordinate"), ("text",)),
        "mouse_move": (("coordinate",), ()), "left_mouse_down": ((), ()),
        "left_mouse_up": ((), ()), "cursor_position": ((), ()),
        "scroll": (("scroll_direction", "scroll_amount"), ("coordinate", "text")),
        "type": (("text",), ()), "key": (("text",), ("repeat",)),
        "hold_key": (("text", "duration"), ()), "wait": (("duration",), ()),
    }

    def run(self, name: str, args: dict):
        """Execute one member tool. Returns a string or a list of content blocks."""
        if name not in self._ARGS:
            raise InputError(f"unknown computer action {name!r}")
        if not isinstance(args, dict):
            raise InputError("action input must be an object")
        required, optional = self._ARGS[name]
        missing = [k for k in required if args.get(k) is None]
        if missing:
            raise InputError(f"{name} is missing required field(s): {', '.join(missing)}")
        self.check_stop()
        kwargs = {k: args[k] for k in required + optional if args.get(k) is not None}
        return getattr(self, name)(**kwargs)
