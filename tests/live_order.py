"""Times a whole order done by the real Claude, with your API key, on a made-up menu page.

Opens tests\\pages\\menu.html in a new browser window and gives Claude one typed request:
add a bowl with seven named options to the cart. Reports how long it took, how many
times Claude had to be asked, what it cost, and whether the page ended up with the
right order. The pointer moves by itself while it runs; it closes only its own window.
Costs a few cents of API use. Run:

    .venv\\Scripts\\python.exe tests\\live_order.py [chrome|msedge] [--code FOLDER]

--code runs another copy of the voicepilot package (for comparing two versions).
"""
from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
args = sys.argv[1:]
code = ROOT
if "--code" in args:
    at = args.index("--code")
    code = os.path.abspath(args[at + 1])
    del args[at:at + 2]
sys.path.insert(0, code)

from voicepilot import config, winapps  # noqa: E402

config.isolate_environment()

from voicepilot.agent import Agent, AgentError  # noqa: E402
from voicepilot.computer import Computer, Stopped, ensure_dpi_aware, user32, window_title  # noqa: E402
from voicepilot.config import Settings  # noqa: E402

PAGE = "file:///" + os.path.join(ROOT, "tests", "pages", "menu.html").replace("\\", "/")
BROWSERS = {
    "chrome": [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
               r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"],
    "msedge": [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
               r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"],
}
WANTED = ["Romaine", "Brown Rice", "Grilled Chicken", "Tzatziki", "Corn", "Cucumber", "Broccoli"]
REQUEST = ("Add a Greens + Grains Bowl to my cart with romaine, brown rice, grilled chicken, "
           "tzatziki, corn, cucumber and broccoli.")


class Steps(logging.Handler):
    """Counts the times Claude was asked, from the app's own log lines."""

    def __init__(self) -> None:
        super().__init__()
        self.asked = 0
        self.model_seconds = 0.0

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if message.startswith("step:"):
            self.asked += 1
        if message.startswith("turn ") and "; model " in message:
            try:
                self.model_seconds += float(message.split("; model ")[1].split("s")[0])
            except ValueError:
                pass


def find_window() -> int | None:
    for window in winapps.list_windows():
        if window.title.startswith("VP test menu"):
            return window.hwnd
    return None


def main() -> int:
    ensure_dpi_aware()
    user32.PostMessageW.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t,
                                    ctypes.c_ssize_t)
    logging.basicConfig(level=logging.INFO, format="      %(message)s")
    for name in ("httpx", "httpx2", "voicepilot.uia", "anthropic"):
        logging.getLogger(name).setLevel(logging.WARNING)
    steps = Steps()
    logging.getLogger("voicepilot").addHandler(steps)

    which = args[0] if args else "chrome"
    exe = next(p for p in BROWSERS[which] if os.path.isfile(p))
    subprocess.Popen([exe, "--new-window", PAGE])
    hwnd = None
    for _ in range(100):
        hwnd = find_window()
        if hwnd:
            break
        time.sleep(0.1)
    if not hwnd:
        print("the test page did not open")
        return 1
    time.sleep(1.2)
    winapps.focus(hwnd)
    time.sleep(0.4)

    settings = Settings(connection="api", sounds=False)
    comp = Computer(max_edge=settings.screenshot_max_edge, detect_takeover=False)
    agent = Agent(settings, comp, lambda action, details: False)
    print(f"--- code: {code}\n--- request: {REQUEST}")
    started = time.perf_counter()
    try:
        reply = agent.run(REQUEST, threading.Event(), typed=True)
    except (AgentError, Stopped) as err:
        reply = f"(failed: {err})"
    took = time.perf_counter() - started
    time.sleep(0.3)
    title = window_title(hwnd)
    cart = title.split(" | cart=")[1].split(" | ")[0] if " | cart=" in title else ""
    missing = [name for name in WANTED if name not in cart]
    right = "Greens + Grains Bowl" in cart and not missing
    user32.PostMessageW(hwnd, 0x0010, 0, 0)            # WM_CLOSE: only the test window
    print(f"--- reply: {reply}")
    print(f"--- the page's cart: {cart or '(empty)'}")
    print(f"--- {'RIGHT' if right else 'WRONG'} order in {took:.1f}s: Claude was asked "
          f"{steps.asked} time(s) ({steps.model_seconds:.1f}s of that was Claude deciding), "
          f"about ${agent.spent:.2f}" + (f"; missing {missing}" if missing else ""))
    return 0 if right else 1


if __name__ == "__main__":
    sys.exit(main())
