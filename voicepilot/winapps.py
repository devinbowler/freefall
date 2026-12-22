"""Fast paths that skip the screenshot loop: launch apps, switch windows, open URLs."""
from __future__ import annotations

import ctypes
import difflib
import logging
import os
import re
import subprocess
import threading
import time
import winreg
from ctypes import wintypes
from dataclasses import dataclass
from urllib.parse import urlparse

from .computer import (InputError, _key_input, _send, kernel32, user32, window_pid,
                       window_title)

log = logging.getLogger("voicepilot.winapps")

dwmapi = ctypes.WinDLL("dwmapi")

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = (WNDENUMPROC, wintypes.LPARAM)
user32.EnumWindows.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = (wintypes.HWND,)
user32.IsWindow.argtypes = (wintypes.HWND,)
user32.IsIconic.argtypes = (wintypes.HWND,)
user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
user32.BringWindowToTop.argtypes = (wintypes.HWND,)
user32.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
user32.GetWindowLongW.restype = wintypes.LONG
user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.AttachThreadInput.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
user32.WaitForInputIdle.argtypes = (wintypes.HANDLE, wintypes.DWORD)
user32.WaitForInputIdle.restype = wintypes.DWORD
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.QueryFullProcessImageNameW.argtypes = (
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
dwmapi.DwmGetWindowAttribute.argtypes = (
    wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
DWMWA_CLOAKED = 14
SW_RESTORE = 9
VK_MENU = 0x12
_SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}

_OWN_PID = os.getpid()


# -------------------------------------------------------------------- windows

@dataclass(frozen=True)
class Window:
    hwnd: int
    title: str
    exe: str          # lower-case file name without ".exe"
    minimized: bool
    foreground: bool

    def describe(self) -> str:
        bits = [repr(self.title), f"({self.exe})" if self.exe else ""]
        if self.foreground:
            bits.append("[active]")
        elif self.minimized:
            bits.append("[minimized]")
        return " ".join(b for b in bits if b)


def exe_of(hwnd) -> str:
    """The program a window belongs to: its file name in lower case, without ".exe"."""
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return _exe_name(pid.value) if pid.value else ""


def _exe_name(pid: int) -> str:
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(520)
        size = wintypes.DWORD(len(buf))
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ""
        name = os.path.basename(buf.value).lower()
        return name[:-4] if name.endswith(".exe") else name
    finally:
        kernel32.CloseHandle(handle)


def _class_name(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def places() -> dict[int, tuple[int, int, int, int]]:
    """Where every window on the screen is, by its handle. (Quick: no names, no programs.)"""
    found: dict[int, tuple[int, int, int, int]] = {}

    def visit(hwnd, _lparam) -> bool:
        if user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
            rect = wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                found[int(hwnd)] = (rect.left, rect.top, rect.right, rect.bottom)
        return True

    user32.EnumWindows(WNDENUMPROC(visit), 0)
    return found


def list_windows(include_own: bool = False) -> list[Window]:
    """Visible top-level application windows, front-most first."""
    foreground = user32.GetForegroundWindow()
    found: list[Window] = []

    def visit(hwnd, _lparam) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        title = window_title(hwnd)
        if not title:
            return True
        if user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
            return True
        cloaked = wintypes.DWORD()
        dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), 4)
        if cloaked.value:
            return True
        if _class_name(hwnd) in _SHELL_CLASSES:
            return True
        pid = window_pid(hwnd)
        if pid == _OWN_PID and not include_own:
            return True
        found.append(Window(hwnd, title, _exe_name(pid), bool(user32.IsIconic(hwnd)),
                            hwnd == foreground))
        return True

    user32.EnumWindows(WNDENUMPROC(visit), 0)
    return found


def foreground_window() -> Window | None:
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    return Window(hwnd, window_title(hwnd), _exe_name(window_pid(hwnd)), False, True)


def _is_foreground(hwnd, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while True:
        if user32.GetForegroundWindow() == hwnd:
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.03)


def focus(hwnd) -> bool:
    """Bring a window to the front, working around Windows' focus-stealing guard."""
    if not user32.IsWindow(hwnd):
        return False
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    if user32.GetForegroundWindow() == hwnd:
        return True
    user32.SetForegroundWindow(hwnd)
    if _is_foreground(hwnd, 0.15):
        return True
    # Share input state with the current foreground thread, then ask again.
    current = user32.GetForegroundWindow()
    ours = kernel32.GetCurrentThreadId()
    theirs = user32.GetWindowThreadProcessId(current, None) if current else 0
    attached = bool(theirs and theirs != ours and user32.AttachThreadInput(ours, theirs, True))
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(ours, theirs, False)
    if _is_foreground(hwnd, 0.25):
        return True
    # Last resort: a tap of Alt makes Windows accept the next foreground request.
    try:
        _send([_key_input(VK_MENU, False), _key_input(VK_MENU, True)])
    except InputError:
        pass
    user32.SetForegroundWindow(hwnd)
    return _is_foreground(hwnd, 0.5)


# ------------------------------------------------------------------ app index

def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


# What people say -> the name Windows lists the app under.
_ALIASES = {
    "chrome": "google chrome", "edge": "microsoft edge", "explorer": "file explorer",
    "files": "file explorer", "file manager": "file explorer", "vs code": "visual studio code",
    "vscode": "visual studio code", "code": "visual studio code", "calc": "calculator",
    "cmd": "command prompt", "teams": "microsoft teams", "snip": "snipping tool",
    "windows terminal": "terminal", "ms word": "word", "microsoft word": "word",
    "microsoft excel": "excel", "microsoft powerpoint": "powerpoint",
    "microsoft outlook": "outlook",
}

# Executable names that do not resemble the app's display name.
_EXE_HINTS = {
    "word": {"winword"}, "excel": {"excel"}, "powerpoint": {"powerpnt"},
    "outlook": {"outlook", "olk"}, "microsoft edge": {"msedge"},
    "file explorer": {"explorer"}, "visual studio code": {"code"},
    "terminal": {"windowsterminal"}, "command prompt": {"cmd"},
    "microsoft teams": {"ms-teams", "teams"}, "google chrome": {"chrome"},
    "task manager": {"taskmgr"}, "paint": {"mspaint"}, "onenote": {"onenote"},
    "windows powershell": {"powershell"}, "powershell": {"powershell", "pwsh"},
}

# Used when the Start Menu index has no match.
_FALLBACK_COMMANDS = {
    "file explorer": "explorer.exe", "notepad": "notepad.exe", "calculator": "calc.exe",
    "paint": "mspaint.exe", "command prompt": "cmd.exe", "task manager": "taskmgr.exe",
    "control panel": "control.exe", "settings": "ms-settings:", "terminal": "wt.exe",
    "snipping tool": "snippingtool.exe", "powershell": "powershell.exe",
}


class AppIndex:
    """Everything in the Start Menu's "All apps" list: (display name, launch id)."""

    def __init__(self) -> None:
        self._apps: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        self._loaded = threading.Event()
        self._loading = False

    def refresh_async(self) -> None:
        with self._lock:
            if self._loading:
                return
            self._loading = True
        threading.Thread(target=self._refresh, name="app-index", daemon=True).start()

    def _refresh(self) -> None:
        apps: list[tuple[str, str]] = []
        try:
            apps = _enumerate_apps_folder()
        except Exception as err:
            log.warning("could not read the app list via the shell (%s); trying PowerShell", err)
            try:
                apps = _enumerate_start_apps()
            except Exception as err2:
                log.error("could not read the app list: %s", err2)
        with self._lock:
            if apps:
                self._apps = apps
            self._loading = False
        self._loaded.set()
        log.info("indexed %d apps", len(apps))

    def wait(self, timeout: float = 6.0) -> None:
        if not self._loaded.is_set():
            self.refresh_async()
            self._loaded.wait(timeout)

    def exact(self, query: str) -> str | None:
        """The app named exactly ``query`` (or by a common short name for it, "Edge" for
        Microsoft Edge), as listed; None when there is no such app or the list is not
        read yet. Never waits and never guesses."""
        if not self._loaded.is_set():
            return None
        q = _norm(query)
        q = _ALIASES.get(q, q)
        with self._lock:
            if getattr(self, "_exact_for", None) is not self._apps:
                names: dict[str, str] = {}
                for name, _app_id in self._apps:
                    names.setdefault(_norm(name), name)
                self._exact_names, self._exact_for = names, self._apps
            return self._exact_names.get(q)

    def search(self, query: str) -> list[tuple[float, str, str]]:
        """Best matches for a spoken app name, as (score, display name, launch id)."""
        self.wait()
        q = _norm(query)
        q = _ALIASES.get(q, q)
        if not q:
            return []
        with self._lock:
            apps = list(self._apps)
        scored = []
        for name, app_id in apps:
            s = _score(q, _norm(name))
            if s >= 0.62:
                scored.append((s, name, app_id))
        scored.sort(key=lambda t: (-t[0], len(t[1])))
        return scored


def _score(q: str, n: str) -> float:
    if not n:
        return 0.0
    if n.startswith("uninstall") or n.endswith(("documentation", "help", "readme", "website")):
        return 0.0
    if q == n:
        return 1.0
    qt, nt = q.split(), n.split()
    if all(t in nt for t in qt):
        return max(0.9 - 0.03 * (len(nt) - len(qt)), 0.7)
    if n.startswith(q) or q.startswith(n):
        return 0.78
    return difflib.SequenceMatcher(None, q, n).ratio() * 0.8


def _enumerate_apps_folder() -> list[tuple[str, str]]:
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        shell = win32com.client.Dispatch("Shell.Application")
        folder = shell.NameSpace("shell:AppsFolder")
        if folder is None:
            raise OSError("shell:AppsFolder is unavailable")
        apps = []
        for item in folder.Items():
            name, path = str(item.Name or "").strip(), str(item.Path or "").strip()
            if name and path and not path.lower().startswith(("http://", "https://")):
                apps.append((name, path))
        return apps
    finally:
        pythoncom.CoUninitialize()


def _enumerate_start_apps() -> list[tuple[str, str]]:
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "Get-StartApps | ForEach-Object { $_.Name + \"`t\" + $_.AppID }"],
        capture_output=True, text=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
    apps = []
    for line in out.stdout.splitlines():
        name, _, app_id = line.partition("\t")
        if name.strip() and app_id.strip():
            apps.append((name.strip(), app_id.strip()))
    return apps


APPS = AppIndex()


def _matches_app(win: Window, names: set[str]) -> bool:
    title, exe = _norm(win.title), win.exe
    for name in names:
        if not name:
            continue
        if title == name or title.endswith(" " + name):
            return True
        if exe and (exe == name.replace(" ", "") or exe in name.split()
                    or exe in _EXE_HINTS.get(name, ())):
            return True
    return False


def find_windows(query: str) -> list[Window]:
    """Open windows belonging to the named app, or whose title contains the text."""
    q = _norm(query)
    if not q:
        return []
    names = {q, _ALIASES.get(q, q)}
    windows = list_windows()
    by_app = [w for w in windows if _matches_app(w, names)]
    if by_app:
        return by_app
    return [w for w in windows if q in _norm(w.title) or q == w.exe]


def _wait_for_new_window(before: set[int], previous_fg, timeout: float) -> Window | None:
    """The window a just-launched app presents: a new one, or an existing one it
    brought forward.

    Only windows that :func:`list_windows` reports count. A Store app's frame
    becomes the foreground window about half a second before it is actually shown
    (it stays "cloaked" while the app loads), and must not be mistaken for ready.
    """
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        time.sleep(0.1)
        windows = list_windows()
        fresh = [w for w in windows if w.hwnd not in before]
        if fresh:
            return next((w for w in fresh if w.foreground), fresh[0])
        fg = user32.GetForegroundWindow()
        if fg and fg != previous_fg:
            for w in windows:
                if w.hwnd == fg:
                    return w
    return None


def _wait_until_ready(win: Window) -> None:
    """Give a window that has just appeared a moment to start accepting input."""
    pid = window_pid(win.hwnd)
    if pid and win.exe != "applicationframehost":
        handle = kernel32.OpenProcess(0x0400 | 0x00100000, False, pid)   # query | synchronize
        if handle:
            try:
                user32.WaitForInputIdle(handle, 2000)
            finally:
                kernel32.CloseHandle(handle)
    time.sleep(0.3)


def open_app(name: str, new_instance: bool = False) -> str:
    """Start an app by its everyday name, or switch to it when it is already open."""
    if not isinstance(name, str) or not name.strip():
        raise InputError("name must be the app's name, such as Chrome or Excel")
    query = _norm(name)
    query = _ALIASES.get(query, query)

    if not new_instance:
        existing = find_windows(name)
        if existing:
            win = existing[0]
            ok = focus(win.hwnd)
            more = f" ({len(existing) - 1} other window(s) of it are open.)" if len(existing) > 1 else ""
            if ok:
                return f"{name} was already open; switched to {win.title!r}.{more}"
            return (f"{name} is already open as {win.title!r} but Windows would not bring it "
                    "to the front. Click it on the taskbar.")

    matches = APPS.search(name)
    before = {w.hwnd for w in list_windows()}
    previous_fg = user32.GetForegroundWindow()
    if matches:
        _, display, app_id = matches[0]
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{app_id}"])
    elif query in _FALLBACK_COMMANDS:
        display = name
        os.startfile(_FALLBACK_COMMANDS[query])
    else:
        raise InputError(
            f"no installed app matches {name!r}. Check the name, or press the Windows key and "
            "type it to search the Start menu.")
    others = [m[1] for m in matches[1:4] if m[0] >= 0.75]
    hint = f" Other matches: {', '.join(others)}." if others else ""

    win = _wait_for_new_window(before, previous_fg, timeout=8.0)
    if win is None:
        return (f"Started {display}, but no new window appeared within 8 seconds. It may still "
                f"be loading or may have opened in the background.{hint}")
    in_front = win.foreground or focus(win.hwnd)
    _wait_until_ready(win)
    if not in_front:
        return (f"Started {display}; its window {win.title!r} is open but Windows would not "
                f"bring it to the front.{hint}")
    return f"Started {display}; its window {win.title!r} is in front.{hint}"


def focus_window(title: str) -> str:
    if not isinstance(title, str) or not title.strip():
        raise InputError("title must be part of a window title or an app name")
    matches = find_windows(title)
    if not matches:
        open_now = "; ".join(w.describe() for w in list_windows()[:12]) or "none"
        raise InputError(f"no open window matches {title!r}. Open windows: {open_now}")
    win = matches[0]
    if focus(win.hwnd):
        return f"Switched to {win.title!r}."
    raise InputError(f"Windows would not bring {win.title!r} to the front")


def describe_windows(limit: int = 15) -> str:
    windows = list_windows()
    if not windows:
        return "No application windows are open."
    lines = [w.describe() for w in windows[:limit]]
    if len(windows) > limit:
        lines.append(f"... and {len(windows) - limit} more")
    return "\n".join(lines)


# ----------------------------------------------------------------------- URLs

_ALLOWED_SCHEMES = {"http", "https", "mailto", "ms-settings"}
_BROWSERS = {
    "chrome": "chrome.exe", "google chrome": "chrome.exe", "edge": "msedge.exe",
    "microsoft edge": "msedge.exe", "firefox": "firefox.exe", "brave": "brave.exe",
}
_PROGID_EXES = {"chromehtml": "chrome", "msedgehtm": "msedge", "firefoxurl": "firefox",
                "bravehtml": "brave", "operastable": "opera", "vivaldihtm": "vivaldi"}


def _app_path(exe: str) -> str | None:
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(
                    hive, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}") as key:
                value, _ = winreg.QueryValueEx(key, None)
                if value and os.path.isfile(value.strip('"')):
                    return value.strip('"')
        except OSError:
            continue
    return None


def default_browser_exe() -> str | None:
    """Process name of the default browser, e.g. ``chrome``."""
    try:
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
        ) as key:
            prog_id, _ = winreg.QueryValueEx(key, "ProgId")
    except OSError:
        return None
    prog = str(prog_id).lower()
    for prefix, exe in _PROGID_EXES.items():
        if prog.startswith(prefix):
            return exe
    return None


def normalize_url(url: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise InputError("url must be a web address")
    url = url.strip()
    if "://" not in url:
        prefix = re.match(r"^([A-Za-z][A-Za-z0-9+.\-]*):(.*)$", url)
        if prefix is None:
            url = "https://" + url                      # "gmail.com/..."
        elif prefix.group(1).lower() in ("mailto", "ms-settings"):
            pass
        elif re.match(r"^\d+(/|$)", prefix.group(2)):   # "localhost:8000" is host:port
            local = prefix.group(1).lower() in ("localhost", "127.0.0.1")
            url = ("http://" if local else "https://") + url
        else:
            raise InputError(f"only http, https, mailto and ms-settings links can be opened, "
                             f"not {prefix.group(1).lower()!r}")
    scheme = urlparse(url).scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise InputError(f"only http, https, mailto and ms-settings links can be opened, "
                         f"not {scheme!r}")
    if any(ch in url for ch in ("\n", "\r", "\x00")):
        raise InputError("url contains control characters")
    return url


def open_url(url: str, browser: str | None = None) -> str:
    """Open a link in the user's own browser (their profile, their sign-ins)."""
    url = normalize_url(url)
    scheme = urlparse(url).scheme.lower()
    before_fg = user32.GetForegroundWindow()
    before_title = window_title(before_fg)
    exe_name: str | None = None

    if browser and scheme in ("http", "https"):
        exe_file = _BROWSERS.get(_norm(browser))
        if not exe_file:
            raise InputError(f"unknown browser {browser!r}; use chrome, edge, firefox or brave, "
                             "or omit it for the default browser")
        path = _app_path(exe_file)
        if not path:
            raise InputError(f"{browser} is not installed; omit browser to use the default one")
        subprocess.Popen([path, url])
        exe_name = exe_file[:-4]
    else:
        os.startfile(url)
        if scheme in ("http", "https"):
            exe_name = default_browser_exe()

    # Wait for the browser (or Settings / mail app) to come forward or change its title.
    end = time.monotonic() + 4.0
    while time.monotonic() < end:
        time.sleep(0.1)
        fg = user32.GetForegroundWindow()
        if fg and (fg != before_fg or window_title(fg) != before_title):
            if window_pid(fg) != _OWN_PID:
                break
    if exe_name:
        fg_win = foreground_window()
        if fg_win is None or fg_win.exe != exe_name:
            for win in list_windows():
                if win.exe == exe_name:
                    focus(win.hwnd)
                    break
    now = foreground_window()
    title = now.title if now else "(none)"
    return f"Opened {url}. Active window: {title!r}. The page may still be loading."
