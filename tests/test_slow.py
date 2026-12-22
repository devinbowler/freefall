"""Check waiting for slow pages, in a real browser.

Starts a web server on this PC whose pages take as long as it is told to
(tests\\pages\\slow_server.py), opens them in new Chrome or Edge windows, and runs the
same waiting code the assistant uses: a page is used as soon as there is something of
it (however long the rest takes), one that stays blank is reloaded, the browser's
could-not-load page is tried again. Takes about a minute;
nothing leaves this PC, the mouse is not moved, and only the windows it opened are
closed. Keep the test window in front while it runs (F5 is pressed in it).

    .venv\\Scripts\\python.exe tests\\test_slow.py [chrome|msedge]
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from ctypes import wintypes

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests", "pages"))

import slow_server  # noqa: E402

from voicepilot import tools, uia, winapps  # noqa: E402
from voicepilot.computer import Computer, ensure_dpi_aware, user32, window_title  # noqa: E402
from voicepilot.tools import Executor  # noqa: E402

ensure_dpi_aware()
BROWSERS = {
    "chrome": [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
               r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"],
    "msedge": [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
               r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"],
}
WM_CLOSE = 0x0010
user32.PostMessageW.argtypes = (wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM)
passed = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if not condition:
        raise AssertionError(f"FAILED: {name} {detail}")
    passed += 1
    print(f"  ok  {name}")


def open_window(exe: str, url: str) -> int:
    before = {window.hwnd for window in winapps.list_windows()}
    subprocess.Popen([exe, "--new-window", url])
    end = time.monotonic() + 8
    while time.monotonic() < end:
        for window in winapps.list_windows():
            if window.hwnd not in before and window.exe in ("chrome", "msedge"):
                winapps.focus(window.hwnd)
                return window.hwnd
        time.sleep(0.05)
    raise AssertionError("the browser window did not open")


def in_front(hwnd: int) -> None:
    """The test window must be the active one for what follows (F5 goes to whatever
    is). If something else has taken the front, say so plainly and stop."""
    if user32.GetForegroundWindow() != hwnd:
        winapps.focus(hwnd)
        time.sleep(0.3)
    if user32.GetForegroundWindow() != hwnd:
        raise SystemExit("NOT RUN TO THE END: another window took the front (was the PC "
                         f"in use?). {passed} checks had passed.")


def close(hwnd: int) -> None:
    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    time.sleep(0.4)


def main() -> None:
    which = sys.argv[1] if len(sys.argv) > 1 else "chrome"
    exe = next((p for p in BROWSERS[which] if os.path.isfile(p)), None)
    if exe is None:
        which = "msedge"
        exe = next(p for p in BROWSERS[which] if os.path.isfile(p))
    print(f"slow pages in {which}")
    statuses: list[str] = []
    comp = Computer(max_edge=1280, detect_takeover=False)
    ex = Executor(comp, lambda action, details: False, statuses.append)
    ex.list_controls = False

    # 1. Nothing for three seconds, then a page whose picture takes three more.
    server = slow_server.start()
    port = server.server_address[1]
    hwnd = open_window(exe, f"http://127.0.0.1:{port}/page?head=3&img=3&title=VPslow1")
    try:
        time.sleep(0.4)
        state = uia.page_state(hwnd)
        check("a page of which nothing has arrived reads as loading, not yet begun",
              state["known"] and state["loading"] and not state["committed"], str(state))
        check("the tools see the browser", ex.page_state() is not None)
        began = time.perf_counter()
        note = ex.wait_for_page(may_reload=True)
        took = time.perf_counter() - began
        state = uia.page_state(hwnd)
        print(f"      waited {took:.1f}s for a page that began to arrive after three and "
              "finished after six")
        check("it is waited for until there is something of it to use, and no longer",
              1.5 < took < 5.5 and state["committed"], f"{took:.1f} {state}")
        check("without reloading it, and without a word to the model",
              note == "" and server.pages == 1, f"{note!r} {server.pages}")
        check("the page it ends on is the page", "VPslow1" in window_title(hwnd))
        check("the user was told what it was waiting for", "Waiting for the page" in statuses)
    finally:
        close(hwnd)

    # 2. A page that shows at once but never finishes loading (a picture that never
    #    comes): what a site full of adverts and live connections looks like.
    server = slow_server.start()
    port = server.server_address[1]
    hwnd = open_window(exe, f"http://127.0.0.1:{port}/page?head=0.1&img=120&change=2.5&title=VPslow2")
    try:
        time.sleep(1.2)
        state = uia.page_state(hwnd)
        check("a page that is up but still fetching reads as loading to the browser",
              state["loading"] and state["committed"], str(state))
        check("and as not blank to us", not ex._blank())
        began = time.perf_counter()
        note = ex.wait_for_page(may_reload=True)
        took = time.perf_counter() - began
        print(f"      waited {took * 1000:.0f} ms on a page that never finishes loading")
        check("it is used at once: no waiting, no reload, not a word",
              took < 0.5 and note == "" and server.pages == 1, f"{took:.2f} {note!r} {server.pages}")
        # (The page changes itself 2.5 s after it appeared: "the other side has moved".)
        began = time.perf_counter()
        waited = ex._smart_wait(6)
        took = time.perf_counter() - began
        print(f"      a wait of up to six seconds came back after {took:.1f}s: {waited}")
        check("a wait comes back as soon as the screen has changed, not at once and not "
              "after its full length", 0.4 < took < 4.0 and "the screen changed" in waited,
              f"{took:.1f} {waited}")
        began = time.perf_counter()
        waited = ex._smart_wait(1.5)
        check("and runs its length when nothing happens",
              1.4 < time.perf_counter() - began < 2.2 and "nothing on the screen changed" in waited,
              f"{time.perf_counter() - began:.1f} {waited}")
    finally:
        close(hwnd)

    # 3. A page that begins to arrive but stays empty the first time it is asked for.
    server = slow_server.start()
    port = server.server_address[1]
    hwnd = open_window(exe, f"http://127.0.0.1:{port}/blank?d=120&once=1&title=VPslow3")
    try:
        time.sleep(1.0)
        in_front(hwnd)
        check("a page with nothing on it reads as blank", ex._blank())
        began = time.perf_counter()
        note = ex.wait_for_page(may_reload=True)
        took = time.perf_counter() - began
        print(f"      waited {took:.1f}s; the page was asked for {server.pages} times")
        check("a page that stays blank is reloaded after about five seconds",
              server.pages == 2 and tools.PAGE_BLANK - 1.5 <= took < tools.PAGE_BLANK + 5,
              f"{server.pages} {took:.1f}")
        check("and then it is there", not ex._blank() and note == ""
              and "Reloading the page" in statuses, repr(note))
    finally:
        close(hwnd)

    # 3b. The same blank page, reached by submitting something: never reloaded.
    server = slow_server.start()
    port = server.server_address[1]
    hwnd = open_window(exe, f"http://127.0.0.1:{port}/blank?d=120&title=VPslow3b")
    try:
        time.sleep(1.0)
        in_front(hwnd)
        began = time.perf_counter()
        note = ex.wait_for_page(may_reload=False)
        took = time.perf_counter() - began
        check("that one is waited for a few seconds and never reloaded; the model is told",
              server.pages == 1 and "Nothing of the page has appeared" in note
              and tools.PAGE_PATIENCE - 2 <= took < tools.PAGE_PATIENCE + 3,
              f"{server.pages} {took:.1f} {note!r}")
    finally:
        close(hwnd)

    # 4. An address nothing answers at: the browser's own could-not-load page.
    dead = slow_server.start()
    dead_port = dead.server_address[1]
    dead.shutdown()
    dead.server_close()
    hwnd = open_window(exe, f"http://127.0.0.1:{dead_port}/page?title=VPslow4")
    try:
        time.sleep(1.5)
        in_front(hwnd)
        state = uia.page_state(hwnd)
        check("the browser's could-not-load page is recognised",
              state["known"] and state["error"] and not state["loading"], str(state))
        began = time.perf_counter()
        note = ex.wait_for_page(may_reload=True)
        took = time.perf_counter() - began
        print(f"      tried again for {took:.1f}s")
        check("it is tried again a couple of times, a little later each time",
              sum(tools.PAGE_ERROR_WAITS) <= took < sum(tools.PAGE_ERROR_WAITS) + 8
              and "Trying the page again" in statuses, f"{took:.1f}")
        check("and when it still fails, the model is told to keep at it before giving up",
              "could-not-load page" in note and "before telling the user" in note, note)
    finally:
        close(hwnd)
    print(f"\nALL PASSED ({passed} checks)")


if __name__ == "__main__":
    main()
