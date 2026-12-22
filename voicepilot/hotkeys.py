"""Global push-to-talk hotkey (key down *and* key up) plus Esc-to-stop.

Built on pynput's low-level keyboard hook. All decisions are made inside the
hook's event filter, which must return quickly: callbacks handed to
:class:`HotkeyListener` should only post a signal and return.

Input the agent itself injects carries ``INJECT_TAG`` and is ignored here, so
the agent can never trigger the hotkey or cancel itself by pressing Esc.
"""
from __future__ import annotations

import ctypes
import logging
import threading
import time
from ctypes import wintypes
from typing import Callable

from pynput import keyboard

from .computer import INJECT_TAG, _key_input, _send, user32

log = logging.getLogger("voicepilot.hotkeys")

WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x100, 0x101, 0x104, 0x105
VK_SHIFT, VK_CONTROL, VK_MENU, VK_LWIN, VK_ESCAPE, VK_PACKET = 0x10, 0x11, 0x12, 0x5B, 0x1B, 0xE7
VK_MASK = 0xE8   # unassigned key: pressing it stops a lone Win/Alt release opening a menu
# A held key repeats every fraction of a second; a press after a longer silence is new.
NEW_PRESS_GAP = 1.2

_GENERIC = {0xA0: VK_SHIFT, 0xA1: VK_SHIFT, 0xA2: VK_CONTROL, 0xA3: VK_CONTROL,
            0xA4: VK_MENU, 0xA5: VK_MENU, 0x5C: VK_LWIN}
MODIFIERS = {VK_SHIFT, VK_CONTROL, VK_MENU, VK_LWIN}
_ORDER = {VK_CONTROL: 0, VK_SHIFT: 1, VK_MENU: 2, VK_LWIN: 3}

# Keys that are safe to use on their own, because nobody types with them.
_LONE_OK = set(range(0x70, 0x88)) | {0x13, 0x91, 0x2D, 0x5D}   # F1-F24, Pause, ScrLk, Ins, Menu

_NAMES = {
    VK_CONTROL: "Ctrl", VK_SHIFT: "Shift", VK_MENU: "Alt", VK_LWIN: "Win", 0x20: "Space",
    0x0D: "Enter", 0x09: "Tab", 0x1B: "Esc", 0x08: "Backspace", 0x2E: "Delete", 0x2D: "Insert",
    0x24: "Home", 0x23: "End", 0x21: "PageUp", 0x22: "PageDown", 0x26: "Up", 0x28: "Down",
    0x25: "Left", 0x27: "Right", 0x14: "CapsLock", 0x13: "Pause", 0x91: "ScrollLock",
    0x5D: "Menu", 0xC0: "`", 0xBD: "-", 0xBB: "=", 0xDB: "[", 0xDD: "]", 0xDC: "\\",
    0xBA: ";", 0xDE: "'", 0xBC: ",", 0xBE: ".", 0xBF: "/",
}


def normalize(vk: int) -> int:
    return _GENERIC.get(vk, vk)


def sort_combo(combo) -> list[int]:
    return sorted({normalize(v) for v in combo}, key=lambda v: (_ORDER.get(v, 9), v))


def key_name(vk: int) -> str:
    if vk in _NAMES:
        return _NAMES[vk]
    if 0x70 <= vk <= 0x87:
        return f"F{vk - 0x6F}"
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk)
    if 0x60 <= vk <= 0x69:
        return f"Num{vk - 0x60}"
    return f"Key{vk}"


def combo_text(combo) -> str:
    return "+".join(key_name(v) for v in sort_combo(combo))


def validate_combo(combo) -> str | None:
    """Return a reason the combination is unusable, or None if it is fine."""
    keys = sort_combo(combo)
    if not keys:
        return "Press at least one key."
    if VK_ESCAPE in keys:
        return "Esc is reserved for stopping the assistant."
    mods = [k for k in keys if k in MODIFIERS]
    others = [k for k in keys if k not in MODIFIERS]
    if len(others) > 1:
        return "Use modifier keys plus at most one other key."
    if not others and len(mods) < 2:
        return "A single modifier would fire all the time; add another key."
    if others and not mods and others[0] not in _LONE_OK:
        return "Add Ctrl, Shift, Alt or Win so the key can still be typed normally."
    return None


class HotkeyListener:
    def __init__(self, combo, on_down: Callable[[], None], on_up: Callable[[], None],
                 on_cancel: Callable[[], None], on_escape: Callable[[], None],
                 escape_armed: Callable[[], bool]) -> None:
        self._on_down, self._on_up = on_down, on_up
        self._on_cancel, self._on_escape = on_cancel, on_escape
        self._escape_armed = escape_armed
        self._combo: frozenset[int] = frozenset()
        self._main: frozenset[int] = frozenset()
        self.set_combo(combo)
        self._down: set[int] = set()        # raw vks physically held
        self._swallow: set[int] = set()     # raw vks whose key-up must be suppressed
        # Talk keys still physically held that Windows has been told are up (see
        # release_modifiers): their auto-repeat and their real release are swallowed.
        self._released: set[int] = set()
        self._seen: dict[int, float] = {}   # when each released key last reported in
        self._active = False
        self._capture: dict | None = None
        self._typing: dict | None = None    # set while typed keys are taken (watch_typing)
        self._listener: keyboard.Listener | None = None

    # -- typing instead of talking -------------------------------------------------

    def watch_typing(self, callback: Callable[[str], None]) -> None:
        """After a tap of the talk key, what follows may be typed instead of spoken.
        From now until :meth:`stop_typing`, the first key that types a character, and
        every key after it, is kept from the app that has the keyboard and handed to
        ``callback`` as text ("\\b" for Backspace, "\\n" for Return), on the hook's own
        thread. Shortcuts (anything with Ctrl, Alt or Win) and keys that type nothing
        are left alone until that first character."""
        self._typing = {"cb": callback, "taking": False}

    def stop_typing(self) -> None:
        self._typing = None

    @property
    def taking_typing(self) -> bool:
        watch = self._typing
        return bool(watch and watch["taking"])

    def _typed(self, vk: int, scan: int, key: int) -> bool:
        """A key went down while typing is watched for. True if it was taken."""
        watch = self._typing
        if watch is None or key in MODIFIERS or key == VK_ESCAPE:
            return False
        if {normalize(v) for v in self._down} & {VK_CONTROL, VK_MENU, VK_LWIN}:
            return False                        # a shortcut, not typing
        if watch["taking"]:
            # The text box is on its way to the front: until it has the keyboard,
            # nothing typed may land in the app that still does.
            text = {VK_BACK: "\b", VK_RETURN: "\n"}.get(key)
            if text is None:
                text = character(vk, scan)
        else:
            text = character(vk, scan)
            if not text or not text.isprintable():
                return False                    # Return, arrows, F-keys: not for us
            watch["taking"] = True
        if text:
            try:
                watch["cb"](text)
            except Exception:
                log.exception("typing callback failed")
        return True

    # -- configuration -----------------------------------------------------------

    def set_combo(self, combo) -> None:
        keys = frozenset(normalize(v) for v in combo)
        self._combo = keys
        self._main = frozenset(k for k in keys if k not in MODIFIERS)
        self._active = False

    @property
    def modifier_only(self) -> bool:
        return not self._main

    def capture(self, callback: Callable[[list[int] | None], None]) -> None:
        """Swallow the next key combination and hand it to ``callback`` (None = cancelled)."""
        self._capture = {"held": set(), "best": set(), "cb": callback}

    def cancel_capture(self) -> None:
        self._capture = None

    # -- lifecycle ---------------------------------------------------------------

    def release_modifiers(self) -> bool:
        """While the talk key is held, tell Windows its modifier keys are up.

        The user keeps holding Ctrl/Shift/Alt/Win to talk, but the assistant has already
        started: with those keys down, its clicks would be Ctrl+clicks and its typing
        shortcuts. Windows is sent their release now; the hook then swallows the keys'
        auto-repeat and, later, their real release, so Windows never sees them held
        again. The talk key still ends when the user lets go. Safe from any thread.
        """
        if not self._active:
            return False
        held = [vk for vk in list(self._down)
                if normalize(vk) in self._combo and normalize(vk) in MODIFIERS
                and vk not in self._released]
        if not held:
            return False
        now = time.monotonic()
        for vk in held:
            self._seen[vk] = now
        self._released.update(held)
        try:
            _send([_key_input(vk, True) for vk in held])
        except Exception as err:
            log.warning("could not release the talk keys: %s", err)
            self._released.difference_update(held)
            return False
        if any(normalize(vk) in (VK_LWIN, VK_MENU) for vk in held):
            _mask_menu()            # a lone Win or Alt release would open a menu
        return True

    def start(self) -> None:
        self.stop()
        self._down.clear()
        self._swallow.clear()
        self._released.clear()
        self._active = False
        self._listener = keyboard.Listener(win32_event_filter=self._filter)
        self._listener.daemon = True
        self._listener.start()

    def stop(self) -> None:
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception:
                pass
            self._listener = None

    @property
    def running(self) -> bool:
        return bool(self._listener and self._listener.is_alive())

    # -- the hook ----------------------------------------------------------------

    def _filter(self, msg, data) -> bool:
        suppress = False
        try:
            suppress = self._handle(msg, data)
        except Exception:      # never let a bug here break the user's keyboard
            log.exception("hotkey filter failed")
        if suppress and self._listener is not None:
            self._listener.suppress_event()    # raises; the hook then eats the event
        return False

    def _handle(self, msg, data) -> bool:
        if (data.dwExtraInfo or 0) == INJECT_TAG:
            return False
        vk = data.vkCode
        if vk in (VK_PACKET, VK_MASK):
            return False
        down = msg in (WM_KEYDOWN, WM_SYSKEYDOWN)
        if not down and msg not in (WM_KEYUP, WM_SYSKEYUP):
            return False
        key = normalize(vk)

        if self._capture is not None:
            return self._handle_capture(key, down)

        released = vk in self._released
        if down and released:
            now = time.monotonic()
            if now - self._seen.get(vk, 0.0) <= NEW_PRESS_GAP:
                self._seen[vk] = now
                return True    # auto-repeat of a talk key Windows already thinks is up
            # A fresh press: its release was missed (lock screen, ...). Let it through.
            self._released.discard(vk)
            released = False
        if down:
            # Drop keys whose release we never saw (lock screen, UAC prompt, ...).
            self._down = {v for v in self._down
                          if v == vk or v in self._released
                          or user32.GetAsyncKeyState(v) & 0x8000}
            repeat = vk in self._down
            self._down.add(vk)
        else:
            repeat = False
            self._down.discard(vk)
            self._released.discard(vk)

        if down and self._typing is not None and not self._active \
                and self._typed(vk, getattr(data, "scanCode", 0), key):
            self._swallow.add(vk)               # and its release, when it comes
            return True

        if key == VK_ESCAPE:
            if down:
                if vk in self._swallow:
                    return True
                if not repeat and self._escape_armed():
                    self._swallow.add(vk)
                    self._on_escape()
                    return True
                return False
            if vk in self._swallow:
                self._swallow.discard(vk)
                return True
            return False

        held = {normalize(v) for v in self._down}
        if down:
            if self._active:
                if key in self._main:
                    return True                      # auto-repeat of the talk key
                if key not in self._combo and not self._main:
                    self._active = False             # Ctrl+Win then D: a real shortcut
                    self._on_cancel()
                return False
            if key in self._combo and held == self._combo:
                self._active = True
                self._on_down()
                if key in self._main:
                    self._swallow.add(vk)
                    return True
                if VK_LWIN in self._combo or VK_MENU in self._combo:
                    threading.Thread(target=_mask_menu, daemon=True).start()
            return False

        swallow = vk in self._swallow or released
        self._swallow.discard(vk)
        if self._active and key in self._combo and key not in held:
            self._active = False
            self._on_up()
        return swallow

    def _handle_capture(self, key: int, down: bool) -> bool:
        cap = self._capture
        if cap is None:
            return False
        if down:
            if key == VK_ESCAPE and not cap["held"]:
                self._capture = None
                cap["cb"](None)
                return True
            cap["held"].add(key)
            if len(cap["held"]) >= len(cap["best"]):
                cap["best"] = set(cap["held"])
            return True
        if key in cap["held"]:
            cap["held"].discard(key)
            if not cap["held"] and cap["best"]:
                self._capture = None
                cap["cb"](sort_combo(cap["best"]))
            return True
        return False      # release of a key pressed before capture began


VK_BACK, VK_RETURN, VK_CAPITAL = 0x08, 0x0D, 0x14
user32.ToUnicodeEx.argtypes = (wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_ubyte),
                               wintypes.LPWSTR, ctypes.c_int, wintypes.UINT, wintypes.HANDLE)
user32.ToUnicodeEx.restype = ctypes.c_int
user32.GetKeyboardLayout.argtypes = (wintypes.DWORD,)
user32.GetKeyboardLayout.restype = wintypes.HANDLE
user32.GetKeyState.argtypes = (ctypes.c_int,)
user32.GetKeyState.restype = ctypes.c_short


def character(vk: int, scan: int) -> str:
    """What pressing this key types right now, in the keyboard layout of the window
    that has the keyboard, with Shift and Caps Lock as they are. "" for keys that
    type nothing. (Asked for without disturbing a half-typed accent.)"""
    state = (ctypes.c_ubyte * 256)()
    if user32.GetAsyncKeyState(VK_SHIFT) & 0x8000:
        state[VK_SHIFT] = 0x80
    if user32.GetKeyState(VK_CAPITAL) & 1:
        state[VK_CAPITAL] = 1
    front = user32.GetForegroundWindow()
    thread = user32.GetWindowThreadProcessId(front, None) if front else 0
    layout = user32.GetKeyboardLayout(thread)
    buffer = ctypes.create_unicode_buffer(8)
    count = user32.ToUnicodeEx(vk, scan, state, buffer, 8, 0x4, layout)
    return buffer.value[:count] if count > 0 else ""


def _mask_menu() -> None:
    try:
        _send([_key_input(VK_MASK, False), _key_input(VK_MASK, True)])
    except Exception:
        pass
