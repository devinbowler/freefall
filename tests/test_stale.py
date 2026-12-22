"""Check what becomes of an action whose screenshot is out of date, on real windows.

Opens tests\\pages\\moving.html in a new browser window and changes the page, or the
windows, between the screenshot and the action, behind the back of the code under test.
Judged by what the page recorded. The pointer moves by itself for about half a minute;
closes only what it opened. Nothing goes to Claude.

    .venv\\Scripts\\python.exe tests\\test_stale.py [chrome|msedge]
"""
from __future__ import annotations

import ctypes
import dataclasses
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from voicepilot import tools, uia, winapps
from voicepilot.computer import Computer, ensure_dpi_aware, user32, window_title
from voicepilot.tools import Executor

ensure_dpi_aware()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = "file:///" + os.path.join(ROOT, "tests", "pages", "moving.html").replace("\\", "/")
BROWSERS = {
    "chrome": [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
               r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"],
    "msedge": [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
               r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"],
}
user32.PostMessageW.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)
user32.SetWindowPos.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_uint)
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


def main() -> None:
    which = sys.argv[1] if len(sys.argv) > 1 else "chrome"
    exe = next(p for p in BROWSERS[which] if os.path.isfile(p))
    comp = Computer(max_edge=1280, detect_takeover=False)
    ex = Executor(comp, lambda action, details: False)
    ex.watch_pages = False
    opened: list[int] = []
    count = [0]

    def run(*steps) -> list[tuple[str, bool]]:
        """One turn. Each step: (tool, {input})."""
        calls = []
        for name, args in steps:
            count[0] += 1
            calls.append(Call(f"c{count[0]}", name, args,
                              tools.TOOLSET if name in Computer.MEMBERS else None))
        results, stopped = ex.run_batch(calls)
        assert stopped is None, stopped
        return [(r["content"] if isinstance(r["content"], str) else r["content"][0]["text"],
                 bool(r.get("is_error"))) for r in results]

    def new_window(start: str) -> int:
        before = {w.hwnd for w in winapps.list_windows()}
        subprocess.Popen([exe, "--new-window", start])
        end = time.monotonic() + 10
        while time.monotonic() < end:
            for w in winapps.list_windows():
                if w.hwnd not in before and w.exe == which:
                    opened.append(w.hwnd)
                    return w.hwnd
            time.sleep(0.1)
        raise AssertionError("the browser opened no window")

    def close(hwnd: int) -> None:
        user32.PostMessageW(hwnd, 0x0010, 0, 0)
        end = time.monotonic() + 3
        while user32.IsWindow(hwnd) and time.monotonic() < end:
            time.sleep(0.05)

    print(f"screens that are out of date, in {which}")
    page = new_window(PAGE)
    try:
        time.sleep(0.8)
        user32.ShowWindow(page, 3)
        winapps.focus(page)
        time.sleep(0.8)

        def state(key: str) -> str:
            time.sleep(0.35)
            return dict(p.split("=", 1) for p in window_title(page).split(" | ")
                        if "=" in p).get(key, "?")

        def delete_buttons() -> list[dict]:
            found = [i for i in ex.seen_controls if i["type"] == "Button"
                     and i["name"] in ("Delete", "Buy now")]
            return sorted(found, key=lambda i: i["rect"][1])

        def point(item: dict) -> list[int]:
            left, top, right, bottom = item["rect"]
            return [round(v) for v in comp.to_shot((left + right) // 2, (top + bottom) // 2)]

        def behind_our_back(name: str) -> None:
            """Press one of the page's own buttons without the code under test knowing."""
            item = next(i for i in uia.snapshot(page, False, timeout=4)["items"]
                        if i["name"] == name)
            uia.press(item["ref"])
            time.sleep(0.4)

        ex.screen_blocks()
        rows = delete_buttons()
        check("the page's four Delete buttons are listed", len(rows) == 4, str(len(rows)))
        said, = run(("left_click", {"coordinate": point(rows[1])}))
        check("a page that has not changed: the click lands (Pear)",
              state("pressed") == "Delete Pear", f"{said} {state('pressed')}")

        ex.screen_blocks()
        rows = delete_buttons()
        behind_our_back("Add a row on top")
        said, = run(("left_click", {"coordinate": point(rows[2])}))
        check("a row came in on top, so Pear's Delete is where Plum's was: Plum's is clicked",
              state("pressed") == "Delete Pear,Delete Plum" and "had moved" in said[0],
              f"{said} {state('pressed')}")

        ex.screen_blocks()
        rows = delete_buttons()
        behind_our_back("Make the rows again")
        said, = run(("left_click", {"coordinate": point(rows[4])}))
        check("the page made its rows anew in the same places: the click lands (Cherry)",
              state("pressed").endswith("Delete Cherry") and "Not done" not in said[0], f"{said} {state('pressed')}")

        ex.screen_blocks()
        rows = delete_buttons()
        was = state("pressed")
        behind_our_back("Put something else there")
        said, = run(("left_click", {"coordinate": point(rows[1])}))
        check("something else is there now: it is not clicked", state("pressed") == was
              and "not at that point any more" in said[0], f"{said} {state('pressed')}")

        ex.screen_blocks()
        field = next(i for i in ex.seen_controls if i["name"] == "Note")
        said = run(("left_click", {"coordinate": point(field)}), ("type", {"text": "one"}))
        check("clicking a field and typing into it, in one turn", state("note") == "one", str(said))

        # Another window comes to the front between the screenshot and the action.
        ex.screen_blocks()
        rows, was = delete_buttons(), state("pressed")
        other = new_window("about:blank")
        time.sleep(1.0)
        winapps.focus(other)
        time.sleep(0.3)
        said, = run(("type", {"text": "secret"}))
        check("another window came to the front: nothing is typed into it",
              "Not done" in said[0] and "another window is in front" in said[0]
              and "secret" not in window_title(other), str(said))
        winapps.focus(page)
        time.sleep(0.3)
        ex.screen_blocks()
        rows = delete_buttons()
        winapps.focus(other)
        time.sleep(0.3)
        said, after = run(("left_click", {"coordinate": point(rows[0])}), ("type", {"text": "x"}))
        check("nor is a point clicked in it, nor anything after that done",
              "Not done" in said[0] and after[1] and state("pressed") == was, f"{said} {after}")
        said, _ = run(("focus_window", {"title": "VP moving"}), ("type", {"text": " two"}))
        check("switching to a window and typing, in one turn, is allowed",
              state("note") == "one two", f"{said} {state('note')}")
        close(other)
        winapps.focus(page)
        time.sleep(0.4)

        # The window itself moves.
        user32.ShowWindow(page, 9)
        user32.SetWindowPos(page, None, 60, 60, 1100, 760, 0x0004)
        time.sleep(0.6)
        ex.screen_blocks()
        rows, was = delete_buttons(), state("pressed")
        user32.SetWindowPos(page, None, 160, 140, 1100, 760, 0x0004)
        time.sleep(0.4)
        said, = run(("left_click", {"coordinate": point(rows[0])}))
        check("the window has been moved: the click is not made", "Not done" in said[0]
              and "moved or changed size" in said[0] and state("pressed") == was, str(said))
        ex.screen_blocks()
        rows = delete_buttons()
        said, = run(("left_click", {"coordinate": point(rows[0])}))
        check("and after a new look it is", state("pressed") != was, str(said))

        # What the checks cost.
        ex.screen_blocks()
        spent = []
        for _ in range(20):
            started = time.perf_counter()
            ex.front()
            uia.where(delete_buttons()[1]["ref"])
            spent.append(time.perf_counter() - started)
        spent.sort()
        print(f"      (the checks before a click take {spent[10] * 1000:.1f} ms, at worst "
              f"{spent[-1] * 1000:.1f} ms)")
    finally:
        for hwnd in opened:
            if user32.IsWindow(hwnd):
                close(hwnd)

    if any(w.title == "Calculator" for w in winapps.list_windows()):
        print("  --  Calculator is open already: its part is left out")
    else:
        print("opening a program and typing into it, in one turn")
        ex.screen_blocks()
        said = run(("open_app", {"name": "Calculator"}), ("type", {"text": "12+30="}))
        calc = next((w.hwnd for w in winapps.list_windows() if w.title == "Calculator"), 0)
        try:
            time.sleep(0.5)
            shown = next((i["name"] for i in uia.snapshot(calc, True, timeout=4)["items"]
                          if "display is" in i["name"].lower()), "?")
            check("the sum is worked out", shown.endswith("42"), f"{said} {shown}")
        finally:
            user32.PostMessageW(calc, 0x0010, 0, 0)
    print(f"\nALL PASSED ({passed} checks)")


if __name__ == "__main__":
    main()
