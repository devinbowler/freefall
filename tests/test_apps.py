"""Really launches things: Calculator, and example.com in the default browser and in Chrome.

Each is checked to have come to the front, then closed again - only the Calculator
window and the example.com tabs this script opened, and only after confirming that
is what is in front. Whatever was active before is brought back at the end. Run:

    .venv\\Scripts\\python.exe tests\\test_apps.py
"""
from __future__ import annotations

import ctypes
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from voicepilot import winapps
from voicepilot.computer import Computer, InputError, ensure_dpi_aware, user32

ensure_dpi_aware()
WM_CLOSE = 0x0010
user32.PostMessageW.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)
passed = 0
skipped: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if not condition:
        raise AssertionError(f"FAILED: {name} {detail}")
    passed += 1
    print(f"  ok  {name}")


def wait_for(condition, timeout: float):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = condition()
        if value:
            return value
        time.sleep(0.1)
    return condition()


def rejected(url: str) -> bool:
    try:
        winapps.normalize_url(url)
    except InputError:
        return True
    return False


def test_urls() -> None:
    print("link checking")
    check("bare domain gets https", winapps.normalize_url("gmail.com") == "https://gmail.com")
    check("full link kept", winapps.normalize_url(" https://mail.google.com/mail/?view=cm&fs=1 ")
          == "https://mail.google.com/mail/?view=cm&fs=1")
    check("local dev server gets http", winapps.normalize_url("localhost:8000/app")
          == "http://localhost:8000/app")
    check("host with port gets https", winapps.normalize_url("example.com:8443")
          == "https://example.com:8443")
    check("mailto and settings links allowed",
          winapps.normalize_url("mailto:a@example.com?subject=Hi") == "mailto:a@example.com?subject=Hi"
          and winapps.normalize_url("ms-settings:bluetooth") == "ms-settings:bluetooth")
    check("script, file and program links refused",
          all(rejected(u) for u in ("javascript:alert(1)", "file:///C:/Windows/win.ini",
                                    "C:\\Windows\\System32\\cmd.exe", "shell:startup",
                                    "ms-msdt:/id x", "search-ms:query=x", "data:text/html,x",
                                    "vbscript:x", "", "   ")))


def test_calculator() -> None:
    print("starting and switching apps")
    winapps.APPS.wait(15)
    for spoken, listed in (("chrome", "Google Chrome"), ("edge", "Microsoft Edge"),
                           ("file explorer", "File Explorer"), ("notepad", "Notepad"),
                           ("calculator", "Calculator"), ("calc", "Calculator")):
        found = winapps.APPS.search(spoken)
        check(f"'{spoken}' is understood as {listed}", bool(found) and found[0][1] == listed,
              str(found[:2]))
    check("a made-up app matches nothing", winapps.APPS.search("zzqx frobnicator") == [])
    try:
        winapps.open_app("zzqx frobnicator")
        check("unknown app reported", False)
    except InputError as err:
        check("unknown app reported, nothing launched", "no installed app" in str(err))

    if winapps.find_windows("calculator"):
        skipped.append("Calculator was already open, so it was left alone and the launch "
                       "check was skipped")
        return
    earlier = user32.GetForegroundWindow()
    started = time.perf_counter()
    message = winapps.open_app("calculator")
    took = time.perf_counter() - started
    front = winapps.foreground_window()
    check("Calculator starts and comes to the front", "Started Calculator" in message
          and front is not None and "calculator" in front.title.lower(), f"{message} / {front}")
    print(f"      {message}  ({took:.1f}s)")
    calc = front.hwnd

    if earlier and earlier != calc:
        winapps.focus(earlier)
        time.sleep(0.3)
        check("focus can be handed back", user32.GetForegroundWindow() == earlier)
    message = winapps.open_app("calc")
    check("asking again switches to it instead of starting another",
          "already open" in message and user32.GetForegroundWindow() == calc, message)
    if earlier and earlier != calc:
        winapps.focus(earlier)
        time.sleep(0.3)
    message = winapps.focus_window("calculator")
    check("focus_window brings it forward by name", user32.GetForegroundWindow() == calc, message)
    listing = winapps.describe_windows()
    check("it shows in the window list as active", "Calculator" in listing.splitlines()[0]
          and "[active]" in listing.splitlines()[0], listing)

    user32.PostMessageW(calc, WM_CLOSE, 0, 0)
    gone = wait_for(lambda: not user32.IsWindow(calc) or not winapps.find_windows("calculator"), 5)
    check("the Calculator this test opened is closed again", bool(gone))


def open_and_close(browser: str | None, expected_exe: str | None) -> None:
    label = browser or "the default browser"
    message = winapps.open_url("example.com", browser)
    check(f"link opens in {label}", message.startswith("Opened https://example.com."), message)

    def front_is_page():
        win = winapps.foreground_window()
        return win if win and "example domain" in win.title.lower() else None

    win = wait_for(front_is_page, 12)
    check(f"the page is in front in {label}", win is not None,
          str(winapps.foreground_window()))
    if expected_exe:
        check(f"and it is {expected_exe}", win.exe == expected_exe, win.exe)
    print(f"      active window: {win.title!r} ({win.exe})")

    # Close only our tab, and only while it is provably the one in front.
    win = front_is_page()
    if win is None:
        skipped.append(f"left the example.com tab open in {label}: it was no longer in front")
        return
    Computer(detect_takeover=False).key("ctrl+w")
    closed = wait_for(lambda: not any("example domain" in w.title.lower()
                                      for w in winapps.list_windows()), 5)
    check(f"the tab this test opened in {label} is closed again", bool(closed))


def test_links() -> None:
    print("opening links in the browser")
    default = winapps.default_browser_exe()
    print(f"      default browser: {default}")
    open_and_close(None, default)
    if winapps._app_path("chrome.exe"):
        open_and_close("chrome", "chrome")
    else:
        skipped.append("Chrome is not installed, so opening a link in Chrome was not checked")
    try:
        winapps.open_url("example.com", "netscape")
        check("unknown browser reported", False)
    except InputError as err:
        check("unknown browser reported, nothing opened", "unknown browser" in str(err))


if __name__ == "__main__":
    before = user32.GetForegroundWindow()
    try:
        test_urls()
        test_calculator()
        test_links()
    finally:
        if before and user32.IsWindow(before):
            winapps.focus(before)
    for note in skipped:
        print(f"  --  {note}")
    print(f"\nALL PASSED ({passed} checks{', ' + str(len(skipped)) + ' skipped' if skipped else ''})")
