"""Read and work the active window through Windows UI Automation (the accessibility tree).

This gives the model exact control names, text values and click coordinates
without guessing from pixels - for the whole window or web page, including what is
scrolled out of view - and lets a control be found by name and brought into view
without a look-scroll-look round trip. UI Automation calls cross into other
processes and can stall on a busy or badly behaved app, so everything runs on a
worker thread with a deadline; when the deadline passes the caller simply falls
back to the screenshot.

Controls handed out by :func:`snapshot` carry a short ``ref`` ("e12"). The same
control keeps its ref from one snapshot to the next, and :func:`reveal`,
:func:`state` and :func:`activate` take it.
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
P_RUNTIME_ID, P_ARIA_ROLE, P_IS_MODAL = 30000, 30101, 30077
P_CAN_INVOKE, P_CAN_TOGGLE, P_CAN_SELECT, P_CAN_EXPAND = 30031, 30041, 30036, 30028
P_TOGGLE_STATE, P_SELECTED, P_EXPAND_STATE = 30086, 30079, 30070
PAT_INVOKE, PAT_EXPAND, PAT_SELECT, PAT_TOGGLE, PAT_SCROLL_ITEM, PAT_LEGACY = (
    10000, 10005, 10010, 10015, 10017, 10018)
T_WINDOW = 50032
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


# ------------------------------------------------------------------ snapshots
# Controls the snapshot has handed out, by ref. Only touched on a UIA thread.
_refs: dict[str, object] = {}
_ref_by_id: dict[tuple, str] = {}
_ref_lock = threading.Lock()
_ref_count = 0
_MAX_REFS = 6000


def _ref_for(element) -> str:
    """The ref of a control, the same one each time the control is seen again."""
    global _ref_count
    try:
        rid = tuple(element.GetCachedPropertyValue(P_RUNTIME_ID) or ())
    except Exception:
        rid = ()
    with _ref_lock:
        ref = _ref_by_id.get(rid) if rid else None
        if ref is None:
            if len(_refs) >= _MAX_REFS:          # long session: start numbering afresh
                _refs.clear()
                _ref_by_id.clear()
            _ref_count += 1
            ref = f"e{_ref_count}"
            if rid:
                _ref_by_id[rid] = ref
        _refs[ref] = element
    return ref


def _element(ref: str):
    with _ref_lock:
        return _refs.get(ref)


def _type_condition(uia, types):
    condition = None
    for ctype in sorted(types):
        one = uia.CreatePropertyCondition(P_TYPE, ctype)
        condition = one if condition is None else uia.CreateOrCondition(condition, one)
    return uia.CreateAndCondition(uia.ControlViewCondition, condition)


def _cache_request(uia):
    request = uia.CreateCacheRequest()
    for prop in (P_RUNTIME_ID, P_BOUNDS, P_TYPE, P_NAME, P_ENABLED, P_PASSWORD, P_VALUE, P_FOCUS,
                 P_OFFSCREEN, P_ARIA_ROLE, P_IS_MODAL, P_CAN_INVOKE, P_CAN_TOGGLE, P_CAN_SELECT,
                 P_CAN_EXPAND, P_TOGGLE_STATE, P_SELECTED, P_EXPAND_STATE):
        request.AddProperty(prop)
    return request


def _cached(element, prop):
    try:
        return element.GetCachedPropertyValue(prop)
    except Exception:
        return None


def _state_of(ctype: int, can_toggle, toggle_state, can_select, selected, can_expand,
              expand_state) -> str:
    """A control's current setting in a word, or "" when it has none."""
    if can_toggle and toggle_state in (0, 1, 2):
        if ctype == 50002:
            return ("not checked", "checked", "partly checked")[toggle_state]
        return ("off", "on", "partly on")[toggle_state]
    if can_select and selected:
        return "selected"
    if can_expand and expand_state == 1:
        return "expanded"
    return ""


def _item(element, wanted: set[int]) -> dict | None:
    """One control from its cached properties, or None if it is not worth listing."""
    ctype = element.CachedControlType
    if ctype not in wanted:
        return None
    rect = element.CachedBoundingRectangle
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 1 or height <= 1:
        return None
    name = (element.CachedName or "").strip()
    password = bool(element.CachedIsPassword)
    value = ""
    if not password and ctype in (50004, 50003, 50015, 50016):
        raw = _cached(element, P_VALUE)
        value = raw.strip() if isinstance(raw, str) else ""
    if not name and not value and ctype not in _UNNAMED_OK:
        return None
    return {
        "ref": _ref_for(element),
        "type": _TYPES.get(ctype, "Control"),
        "name": name,
        "value": "(hidden)" if password else value,
        "center": ((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2),
        "rect": (rect.left, rect.top, rect.right, rect.bottom),
        "offscreen": bool(_cached(element, P_OFFSCREEN)),
        "enabled": bool(element.CachedIsEnabled),
        "focused": bool(element.CachedHasKeyboardFocus),
        "state": _state_of(ctype, _cached(element, P_CAN_TOGGLE), _cached(element, P_TOGGLE_STATE),
                           _cached(element, P_CAN_SELECT), _cached(element, P_SELECTED),
                           _cached(element, P_CAN_EXPAND), _cached(element, P_EXPAND_STATE)),
        "area": width * height,
    }


def snapshot(hwnd, include_text: bool = False, timeout: float = 2.0,
             whole_window: bool = False) -> dict:
    """Every control of a window, in view or not.

    Returns ``{"items": [...], "dialog": name}``. Each item is a dict with ref, type,
    name, value, center and rect (screen px), offscreen, enabled, focused and state
    ("checked", "selected", ...). Items are in reading order: top to bottom, left to
    right, for the page as a whole.

    When a modal dialog is open inside the window (an item's options, a confirmation),
    only its controls are returned and ``dialog`` is its name: what lies behind it
    cannot be used until it closes. ``whole_window`` turns that off.

    Raises UiaUnavailable if the window stalls."""
    def read(uia, mod) -> dict:
        root = uia.ElementFromHandle(hwnd)
        if root is None:
            return {"items": [], "dialog": ""}
        wanted = _INTERACTIVE | (_TEXTUAL if include_text else set())
        condition = _type_condition(uia, wanted | {T_WINDOW})
        request = _cache_request(uia)
        found = root.FindAllBuildCache(TREE_SCOPE_DESCENDANTS, condition, request)
        dialog_name = ""
        if not whole_window:
            dialog = None
            for i in range(found.Length):
                element = found.GetElement(i)
                try:
                    if (element.CachedControlType == T_WINDOW and _cached(element, P_IS_MODAL)
                            and not _cached(element, P_OFFSCREEN)
                            and str(_cached(element, P_ARIA_ROLE) or "").lower()
                            in ("dialog", "alertdialog")):
                        rect = element.CachedBoundingRectangle
                        if rect.right - rect.left > 40 and rect.bottom - rect.top > 40:
                            dialog = element          # the last one is the one on top
                except Exception:
                    continue
            if dialog is not None:
                inside = dialog.FindAllBuildCache(TREE_SCOPE_DESCENDANTS, condition, request)
                if inside.Length:
                    found = inside
                    dialog_name = (dialog.CachedName or "").strip() or "dialog"
        items: list[dict] = []
        seen: set[tuple] = set()
        for i in range(found.Length):
            try:
                item = _item(found.GetElement(i), wanted)
            except Exception:
                continue
            if item is None:
                continue
            key = (item["type"], item["name"], item["rect"][0] // 4, item["rect"][1] // 4)
            if key in seen:
                continue
            seen.add(key)
            items.append(item)
        items.sort(key=lambda it: (it["center"][1] // 12, it["center"][0]))
        return {"items": items, "dialog": dialog_name}

    return _call(read, timeout)


# -- is the page still loading? -------------------------------------------------
# Measured on Chrome and Edge (Chromium 14x) with a deliberately slow local page:
#  * the toolbar's reload button keeps its name ("Reload", "Refresh") but its full
#    description reads "Stop loading this page" / "Stop (Esc)" while anything is
#    still arriving, and "Reload this page" / "Refresh (Ctrl+R)" once it is done;
#  * the page's Document says busy=true in its ARIA properties while it loads, and
#    there is no Document at all until the first bytes of a new page have arrived;
#  * Chromium's own "this site can't be reached" page has a button whose id is
#    reload-button.
# One search for the window's buttons and documents answers all of it in 30-90 ms.
P_AUTOMATION_ID, P_ARIA_PROPERTIES, P_FULL_DESCRIPTION = 30011, 30102, 30159
_RELOAD_ID = "view_1003"
_RELOAD_NAMES = {"reload", "refresh"}


def page_state(hwnd, timeout: float = 0.8) -> dict:
    """How far along the page in a Chromium browser window is.

    Returns ``{"known", "loading", "committed", "error"}``: ``known`` is False when the
    window has no reload button to go by (not a browser, or one this cannot read);
    ``committed``: the new page has begun to arrive (something of it is on screen);
    ``error``: the browser's own could-not-load page is showing.

    Raises UiaUnavailable if the window stalls."""
    def read(uia, mod) -> dict:
        root = uia.ElementFromHandle(hwnd)
        if root is None:
            raise UiaUnavailable("no such window")
        request = uia.CreateCacheRequest()
        for prop in (P_TYPE, P_NAME, P_AUTOMATION_ID, P_ARIA_PROPERTIES, P_FULL_DESCRIPTION):
            request.AddProperty(prop)
        wanted = uia.CreateOrCondition(uia.CreatePropertyCondition(P_TYPE, 50000),
                                       uia.CreatePropertyCondition(P_TYPE, 50030))
        found = root.FindAllBuildCache(TREE_SCOPE_DESCENDANTS, wanted, request)
        reload_text: str | None = None      # the toolbar's reload button, by its id
        by_name: str | None = None          # ... or, failing that, by its name
        documents = 0
        busy = error = False
        for index in range(found.Length):
            element = found.GetElement(index)
            if element.CachedControlType == 50030:
                documents += 1
                if documents == 1:
                    busy = "busy=true" in str(_cached(element, P_ARIA_PROPERTIES) or "")
                continue
            ident = str(_cached(element, P_AUTOMATION_ID) or "")
            if ident == "reload-button":
                error = True
            elif ident == _RELOAD_ID:
                if reload_text is None:
                    reload_text = str(_cached(element, P_FULL_DESCRIPTION) or "")
            elif (by_name is None and not documents
                  and (element.CachedName or "").strip().lower() in _RELOAD_NAMES):
                by_name = str(_cached(element, P_FULL_DESCRIPTION) or "")
        if reload_text is None:
            reload_text = by_name
        if reload_text is None:
            return {"known": False, "loading": False, "committed": True, "error": False}
        stopping = reload_text.strip().lower().startswith("stop")
        return {"known": True, "loading": bool(stopping or busy or not documents),
                "committed": documents > 0, "error": error and not stopping}
    return _call(read, timeout)


def read_window(hwnd, include_text: bool = False, timeout: float = 5.0) -> list[dict]:
    """Controls of a window that are in view: dicts with type, name, value, center
    (screen px), focused. Sorted top to bottom, left to right.

    Raises UiaUnavailable if the window stalls."""
    return [item for item in snapshot(hwnd, include_text, timeout)["items"]
            if not item["offscreen"]]


def _same_control(uia, walker, hit, element) -> bool:
    """Is ``hit`` (what a point lands on) the control itself or something inside it?"""
    probe = hit
    for _ in range(6):
        if probe is None:
            return False
        try:
            if uia.CompareElements(probe, element):
                return True
            probe = walker.GetParentElement(probe)
        except Exception:
            return False
    return False


def reveal(ref: str, timeout: float = 2.5) -> dict:
    """Bring a control into view and say where to click it.

    Scrolls its page or list if it is out of view, waits for the scrolling to stop,
    and checks that a click on it would really land on it (not on a bar that floats
    over the page). Returns ``{"point": (x, y) | None, "rect", "offscreen", "name",
    "type", "covered": bool}`` in screen pixels; ``point`` is None when the control
    could not be brought into view. Raises UiaUnavailable if it no longer exists."""
    def work(uia, mod) -> dict:
        element = _element(ref)
        if element is None:
            raise UiaUnavailable("that control is no longer known")

        def box():
            r = element.CurrentBoundingRectangle
            return (r.left, r.top, r.right, r.bottom), bool(element.CurrentIsOffscreen)

        rect, off = box()                        # raises if the control is gone
        if off:
            try:
                pattern = element.GetCurrentPattern(PAT_SCROLL_ITEM)
                pattern.QueryInterface(mod.IUIAutomationScrollItemPattern).ScrollIntoView()
            except Exception as err:
                log.debug("scroll into view not available: %s", err)
            # Wait until it is in view and has stopped moving (smooth scrolling takes a
            # beat). One already in view is taken where it is; the check below still
            # makes sure a click there lands on it.
            deadline = time.monotonic() + 0.9
            previous = None
            while time.monotonic() < deadline:
                rect, off = box()
                if not off and rect == previous:
                    break
                previous = rect
                time.sleep(0.03)
        result = {"rect": rect, "offscreen": off, "point": None, "covered": False,
                  "name": (element.CurrentName or "").strip(),
                  "type": _TYPES.get(element.CurrentControlType, "Control")}
        left, top, right, bottom = rect
        if off or right - left <= 1 or bottom - top <= 1:
            return result
        walker = uia.ControlViewWalker
        cx, cy = (left + right) // 2, (top + bottom) // 2
        inset_x, inset_y = min(12, (right - left) // 3), min(8, (bottom - top) // 3)
        candidates = [(cx, cy), (left + inset_x, cy), (right - inset_x, cy),
                      (cx, top + inset_y), (cx, bottom - inset_y)]
        for x, y in candidates:
            try:
                hit = uia.ElementFromPoint(mod.tagPOINT(int(x), int(y)))
            except Exception:
                continue
            if hit is None:
                continue
            if _is_pass_through(hit, walker) or _same_control(uia, walker, hit, element):
                result["point"] = (int(x), int(y))
                return result
        result["covered"] = True
        return result

    return _call(work, timeout)


def state(ref: str, timeout: float = 0.6) -> str:
    """A control's setting right now ("checked", "selected", ...), or ""."""
    def work(uia, mod) -> str:
        element = _element(ref)
        if element is None:
            return ""
        get = element.GetCurrentPropertyValue
        return _state_of(element.CurrentControlType, get(P_CAN_TOGGLE), get(P_TOGGLE_STATE),
                         get(P_CAN_SELECT), get(P_SELECTED), get(P_CAN_EXPAND),
                         get(P_EXPAND_STATE))

    try:
        return _call(work, timeout)
    except UiaUnavailable:
        return ""


def activate(ref: str, timeout: float = 2.0) -> str:
    """Press a control through accessibility itself, without the mouse: for one that
    cannot be clicked because something floats over it. Returns how ("invoke",
    "toggle", ...) or "" if the control offers no way."""
    def work(uia, mod) -> str:
        element = _element(ref)
        if element is None:
            raise UiaUnavailable("that control is no longer known")
        get = element.GetCurrentPropertyValue

        def use(pattern_id: int, interface: str, method: str) -> None:
            pattern = element.GetCurrentPattern(pattern_id)
            getattr(pattern.QueryInterface(getattr(mod, interface)), method)()

        try:
            if get(P_CAN_INVOKE):
                use(PAT_INVOKE, "IUIAutomationInvokePattern", "Invoke")
                return "invoke"
        except Exception as err:
            log.debug("invoke failed: %s", err)
        try:
            if get(P_CAN_TOGGLE):
                before = get(P_TOGGLE_STATE)
                use(PAT_TOGGLE, "IUIAutomationTogglePattern", "Toggle")
                # Some web toggles accept this and do nothing: believe it only if it shows.
                deadline = time.monotonic() + 0.3
                while time.monotonic() < deadline:
                    if get(P_TOGGLE_STATE) != before:
                        return "toggle"
                    time.sleep(0.03)
        except Exception as err:
            log.debug("toggle failed: %s", err)
        try:
            if get(P_CAN_SELECT):
                use(PAT_SELECT, "IUIAutomationSelectionItemPattern", "Select")
                return "select"
        except Exception as err:
            log.debug("select failed: %s", err)
        try:
            pattern = element.GetCurrentPattern(PAT_LEGACY)
            legacy = pattern.QueryInterface(mod.IUIAutomationLegacyIAccessiblePattern)
            if legacy.CurrentDefaultAction:
                legacy.DoDefaultAction()
                return "default action"
        except Exception as err:
            log.debug("default action failed: %s", err)
        return ""

    return _call(work, timeout)
