"""Check drawing and pasting on a real page, in a real browser, with the real mouse.

Opens tests\\pages\\canvas.html (a made-up sketching page with a code box) in a new
Chrome or Edge window, draws on it and pastes into it through the same tool code
Claude uses, and reads what the page received from its window title. The pointer
moves by itself for a few seconds; keep your hands off the mouse while it runs. The
clipboard is borrowed for the paste and given back. Closes only the window it opened.

    .venv\\Scripts\\python.exe tests\\test_canvas.py [chrome|msedge]
"""
from __future__ import annotations

import ctypes
import dataclasses
import os
import subprocess
import sys
import time
from ctypes import wintypes

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from voicepilot import clipboard, tools, winapps
from voicepilot.computer import Computer, ensure_dpi_aware, user32, window_title
from voicepilot.tools import Executor

ensure_dpi_aware()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = "file:///" + os.path.join(ROOT, "tests", "pages", "canvas.html").replace("\\", "/")
BROWSERS = {
    "chrome": [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
               r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"],
    "msedge": [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
               r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"],
}
WM_CLOSE = 0x0010
user32.PostMessageW.argtypes = (wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM)
user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
CODE = "def area(w, h):\n    if w < 0 or h < 0:\n        raise ValueError\n    return w * h\n"
passed = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if not condition:
        raise AssertionError(f"FAILED: {name} {detail}")
    passed += 1
    print(f"  ok  {name}")


@dataclasses.dataclass
class Call:
    id: str
    name: str
    input: dict
    toolset_name: str | None = None


def find_window() -> int | None:
    for window in winapps.list_windows():
        if window.title.startswith("VP test canvas"):
            return window.hwnd
    return None


def state(hwnd: int) -> dict[str, str]:
    fields = {}
    for part in window_title(hwnd).split(" | ")[1:]:
        key, _, value = part.partition("=")
        fields[key] = value.split(" - ")[0] if key == "scale" else value
    return fields


def wait(hwnd: int, condition, timeout: float = 3.0) -> dict[str, str]:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        now = state(hwnd)
        if condition(now):
            return now
        time.sleep(0.05)
    return state(hwnd)


def text_of(result: dict) -> str:
    content = result["content"]
    if isinstance(content, str):
        return content
    return "\n".join(block["text"] for block in content if block["type"] == "text")


def main() -> None:
    which = sys.argv[1] if len(sys.argv) > 1 else "chrome"
    exe = next((p for p in BROWSERS[which] if os.path.isfile(p)), None)
    if exe is None:
        which = "msedge"
        exe = next(p for p in BROWSERS[which] if os.path.isfile(p))
    print(f"opening the test page in {which}")
    subprocess.Popen([exe, "--new-window", PAGE])
    hwnd = None
    for _ in range(100):
        hwnd = find_window()
        if hwnd:
            break
        time.sleep(0.1)
    check("the test page opened", bool(hwnd))
    try:
        time.sleep(1.0)
        winapps.focus(hwnd)
        time.sleep(0.3)
        comp = Computer(max_edge=1280, detect_takeover=False)
        ex = Executor(comp, lambda action, details: False)
        ex.list_controls = False
        counter = [0]

        def run(name: str, args: dict) -> dict:
            counter[0] += 1
            call = Call(f"c{counter[0]}", name, args,
                        tools.TOOLSET if name in Computer.MEMBERS else None)
            results, stopped = ex.run_batch([call])
            assert stopped is None, stopped
            return results[0]

        comp.capture()
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        centre = comp.to_shot((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2 + 60)
        check("the window is on the display in the screenshot", centre is not None)
        cx, cy = centre
        scale = comp._scale * float(state(hwnd).get("scale", "1") or 1)   # shot px per page px

        # Three strokes: a flowing curve, a sharp corner, an ellipse; then a dot.
        began = time.perf_counter()
        result = run("draw_strokes", {"strokes": [
            {"points": [[cx - 200, cy - 80], [cx - 100, cy - 140], [cx, cy - 80],
                        [cx + 100, cy - 140], [cx + 200, cy - 80]]},
            {"points": [[cx - 150, cy], [cx + 150, cy], [cx + 150, cy + 120]], "smooth": False},
            {"ellipse": [cx, cy + 60, 80, 40]},
            {"points": [[cx - 220, cy + 100]]}]})
        took = time.perf_counter() - began
        now = wait(hwnd, lambda s: s.get("strokes") == "4")
        check("four strokes arrive as four strokes", now.get("strokes") == "4"
              and "Drew 4 strokes" in text_of(result), f"{now} {text_of(result)[:80]}")
        each = [[int(v) for v in one.split(",")] for one in now["each"].split(";")]
        curve, corner, oval, dot = each
        print(f"      drawn in {took:.1f}s; the page received {curve[0]}, {corner[0]}, "
              f"{oval[0]} and {dot[0]} points")
        check("every stroke was finished (the button came up)", all(one[5] == 1 for one in each))
        check("the curve is a line of many points, as wide as asked",
              curve[0] >= 20 and abs(curve[1] * scale - 400) < 12, str(curve))
        check("and smooth: it rises above its highest given point only a little",
              60 * 0.9 < curve[2] * scale < 60 * 1.6, str(curve))
        check("a sharp corner is not cut", corner[3] <= 2
              and abs(corner[1] * scale - 300) < 10 and abs(corner[2] * scale - 120) < 8,
              str(corner))
        check("the ellipse comes out the size asked",
              abs(oval[1] * scale - 160) < 8 and abs(oval[2] * scale - 80) < 8, str(oval))
        check("no gaps: the page never saw the pen jump",
              max(one[4] for one in each[:3]) * scale < 40, str([one[4] for one in each]))
        check("a single point is a dot", dot[0] <= 3 and dot[1] <= 1 and dot[2] <= 1, str(dot))

        # Pasting code into the box, with the user's clipboard given back.
        before = clipboard.snapshot()
        check("the clipboard can be read", before is not None)
        result = run("click_named", {"names": ["Code"]})
        check("the code box is found and clicked by its name", "Clicked" in text_of(result),
              text_of(result)[:120])
        result = run("paste_text", {"text": CODE})
        now = wait(hwnd, lambda s: s.get("text", "0").split(",")[0] not in ("", "0"))
        length, lines, start = now["text"].split(",", 2)
        check("pasted code arrives whole, with its line breaks and indentation",
              int(length) == len(CODE) and int(lines) == CODE.count("\n") + 1
              and start == CODE[:8] and "Pasted" in text_of(result),
              f"{now['text']!r} vs {len(CODE)} {text_of(result)[:80]}")
        after = clipboard.snapshot()
        check("and the clipboard holds what it held before",
              after is not None and [f for f, _ in after] == [f for f, _ in before]
              and [d for _, d in after] == [d for _, d in before])
        result = run("type", {"text": "\n# typed after"})
        now = wait(hwnd, lambda s: int(s["text"].split(",")[0]) > len(CODE))
        check("typing still works afterwards", int(now["text"].split(",")[0]) > len(CODE))
    finally:
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    print(f"\nALL PASSED ({passed} checks)")


if __name__ == "__main__":
    main()
