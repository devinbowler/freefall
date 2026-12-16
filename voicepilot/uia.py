"""Read the active window through Windows UI Automation (the accessibility tree).

This gives the model exact control names, text values and click coordinates
without guessing from pixels. UI Automation calls cross into other processes and
can stall on a busy or badly behaved app, so everything runs on a worker thread
with a deadline; when the deadline passes the caller simply falls back to the
screenshot.
"""
from __future__ import annotations

import ctypes
import logging
import os
import queue
import threading
import time

log = logging.getLogger("voicepilot.uia")

# Property ids
P_BOUNDS, P_TYPE, P_NAME, P_ENABLED, P_PASSWORD = 30001, 30003, 30005, 30010, 30019
P_OFFSCREEN, P_VALUE, P_FOCUS = 30022, 30045, 30008
TREE_SCOPE_DESCENDANTS = 4

_TYPES = {
    50000: "Button", 50002: "CheckBox", 50003: "ComboBox", 50004: "Edit", 50005: "Link",
    50007: "ListItem", 50011: "MenuItem", 50013: "RadioButton", 50015: "Slider",
    50016: "Spinner", 50019: "Tab", 50020: "Text", 50024: "TreeItem", 50029: "DataItem",
    50030: "Document", 50031: "SplitButton", 50035: "HeaderItem",
}
_INTERACTIVE = {50000, 50002, 50003, 50004, 50005, 50007, 50011, 50013, 50015, 50016,
                50019, 50024, 50029, 50031, 50035}
_TEXTUAL = {50020, 50030}
_UNNAMED_OK = {50004, 50003}     # edit boxes and combo boxes are worth listing unnamed


_OWN = object()                 # marker: the point is covered by one of Voice Pilot's overlays

# Voice Pilot's click-through overlays (the caption, the pointer badge). Clicks pass
# through them, so "what is under this point" must look past them too.
_pass_through: set[int] = set()
_GA_ROOT = 2
_user32 = ctypes.WinDLL("user32")
_user32.GetAncestor.argtypes = (ctypes.c_void_p, ctypes.c_uint)
_user32.GetAncestor.restype = ctypes.c_void_p


def register_pass_through(hwnd: int) -> None:
    """Mark one of our own click-through windows (see element_at)."""
    _pass_through.add(int(hwnd))


def _is_pass_through(element, walker) -> bool:
    if not _pass_through or element.CurrentProcessId != os.getpid():
        return False
    probe = element
    for _ in range(8):
        if probe is None:
            return False
        handle = int(probe.CurrentNativeWindowHandle or 0)
        if handle:
            root = _user32.GetAncestor(handle, _GA_ROOT) or handle
            return int(root) in _pass_through
        probe = walker.GetParentElement(probe)
    return False


class UiaUnavailable(Exception):
    pass


class _Job:
    def __init__(self, fn) -> None:
        self.fn = fn
        self.done = threading.Event()
        self.result = None
        self.error: BaseException | None = None


class _Worker(threading.Thread):
    def __init__(self) -> None:
        super().__init__(name="uia", daemon=True)
        self.jobs: queue.Queue[_Job] = queue.Queue()
        self.busy = False

    def run(self) -> None:
        import comtypes
        import comtypes.client

        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except OSError:
            pass
        uia = mod = None
        init_error: BaseException | None = None
        try:
            mod = comtypes.client.GetModule("UIAutomationCore.dll")
            try:
                uia = comtypes.CoCreateInstance(
                    mod.CUIAutomation8._reg_clsid_, interface=mod.IUIAutomation2,
                    clsctx=comtypes.CLSCTX_INPROC_SERVER)
                uia.ConnectionTimeout = 2000
                uia.TransactionTimeout = 3000
            except Exception:
                uia = comtypes.CoCreateInstance(
                    mod.CUIAutomation._reg_clsid_, interface=mod.IUIAutomation,
                    clsctx=comtypes.CLSCTX_INPROC_SERVER)
        except Exception as err:
            init_error = err
            log.error("UI Automation is unavailable: %s", err)
        while True:
            job = self.jobs.get()
            self.busy = True
            try:
                if init_error is not None:
                    raise UiaUnavailable(str(init_error))
                job.result = job.fn(uia, mod)
            except BaseException as err:
                job.error = err
            finally:
                self.busy = False
                job.done.set()


_worker: _Worker | None = None
_worker_lock = threading.Lock()


def _call(fn, timeout: float):
    """Run ``fn(uia, module)`` on the UIA thread; raise UiaUnavailable on timeout."""
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive() or _worker.busy:
            # A busy worker is stuck in a cross-process call; leave it and start afresh.
            _worker = _Worker()
            _worker.start()
        worker = _worker
    job = _Job(fn)
    worker.jobs.put(job)
    if not job.done.wait(timeout):
        raise UiaUnavailable("the window did not answer in time")
    if job.error is not None:
        if isinstance(job.error, UiaUnavailable):
            raise job.error
        raise UiaUnavailable(f"{type(job.error).__name__}: {job.error}")
    return job.result


def warm_up() -> None:
    """Build the COM wrappers ahead of the first real request (takes a moment once)."""
    try:
        _call(lambda uia, mod: None, timeout=30.0)
    except UiaUnavailable as err:
        log.warning("UI Automation warm-up failed: %s", err)


def focused_is_password(timeout: float = 0.6) -> bool:
    """True when keyboard focus is in a password box. False when unsure."""
    def check(uia, mod) -> bool:
        element = uia.GetFocusedElement()
        return bool(element is not None and element.CurrentIsPassword)

    try:
        return bool(_call(check, timeout))
    except UiaUnavailable:
        return False


_CLICKABLE = {50000, 50005, 50007, 50011, 50019, 50031}   # button, link, list/menu item, tab


def element_at(x: int, y: int, timeout: float = 0.5) -> dict | None:
    """What a click at this screen point would press, as ``{"type", "name"}``.

    Looks at the control under the point and up to two parents for the nearest
    button-like control, since the point often lands on a label or icon inside it.
    Returns None when there is no such control or the window does not answer.
    """
    def read(uia, mod):
        element = uia.ElementFromPoint(mod.tagPOINT(int(x), int(y)))
        walker = uia.ControlViewWalker
        if element is not None and _is_pass_through(element, walker):
            return _OWN       # one of our overlays is over the point; it moves, so look again
        inner_name = ""
        for depth in range(3):
            if element is None:
                return None
            ctype = element.CurrentControlType
            name = (element.CurrentName or "").strip()
            if depth == 0:
                inner_name = name
            if ctype in _CLICKABLE:
                return {"type": _TYPES.get(ctype, "Control"), "name": name or inner_name}
            element = walker.GetParentElement(element)
        return None

    # Voice Pilot's on-screen pointer follows the mouse and may still be catching up
    # with it; it never sits on the tip itself, so a short wait clears the point.
    for attempt in range(4):
        try:
            found = _call(read, timeout)
        except UiaUnavailable:
            return None
        if found is not _OWN:
            return found
        time.sleep(0.06)
    return None


def read_window(hwnd, include_text: bool = False, timeout: float = 5.0) -> list[dict]:
    """Controls of a window: dicts with type, name, value, center (screen px), focused.

    Sorted top to bottom, left to right. Raises UiaUnavailable if the window stalls."""
    def read(uia, mod) -> list[dict]:
        root = uia.ElementFromHandle(hwnd)
        if root is None:
            return []
        request = uia.CreateCacheRequest()
        for prop in (P_BOUNDS, P_TYPE, P_NAME, P_ENABLED, P_PASSWORD, P_VALUE, P_FOCUS):
            request.AddProperty(prop)
        condition = uia.CreateAndCondition(
            uia.ControlViewCondition, uia.CreatePropertyCondition(P_OFFSCREEN, False))
        found = root.FindAllBuildCache(TREE_SCOPE_DESCENDANTS, condition, request)
        wanted = _INTERACTIVE | (_TEXTUAL if include_text else set())
        items: list[dict] = []
        seen: set[tuple] = set()
        for i in range(found.Length):
            element = found.GetElement(i)
            try:
                ctype = element.CachedControlType
                if ctype not in wanted:
                    continue
                rect = element.CachedBoundingRectangle
                width, height = rect.right - rect.left, rect.bottom - rect.top
                if width <= 1 or height <= 1:
                    continue
                name = (element.CachedName or "").strip()
                password = bool(element.CachedIsPassword)
                value = ""
                if not password and ctype in (50004, 50003, 50015, 50016):
                    raw = element.GetCachedPropertyValue(P_VALUE)
                    value = str(raw).strip() if isinstance(raw, str) else ""
                if not name and not value and ctype not in _UNNAMED_OK:
                    continue
                key = (ctype, name, rect.left // 4, rect.top // 4)
                if key in seen:
                    continue
                seen.add(key)
                items.append({
                    "type": _TYPES.get(ctype, "Control"),
                    "name": name,
                    "value": "(hidden)" if password else value,
                    "center": ((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2),
                    "enabled": bool(element.CachedIsEnabled),
                    "focused": bool(element.CachedHasKeyboardFocus),
                    "area": width * height,
                })
            except Exception:
                continue
        items.sort(key=lambda it: (it["center"][1] // 12, it["center"][0]))
        return items

    return _call(read, timeout)
