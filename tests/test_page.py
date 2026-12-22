"""Check clicking by name on a real web page, in a real browser, with the real pointer.

Opens tests\\pages\\menu.html (a made-up food-ordering page) in a new Chrome or Edge
window, works it through the same tool code Claude uses, and reads what the page
registered from its window title. The pointer moves by itself for about ten seconds;
keep your hands off the mouse while it runs. Closes only the window it opened. Run:

    .venv\\Scripts\\python.exe tests\\test_page.py [chrome|msedge]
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

from voicepilot import tools, uia, winapps
from voicepilot.computer import Computer, ensure_dpi_aware, user32, window_title
from voicepilot.tools import Executor

ensure_dpi_aware()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = "file:///" + os.path.join(ROOT, "tests", "pages", "menu.html").replace("\\", "/")
BROWSERS = {
    "chrome": [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
               r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"],
    "msedge": [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
               r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"],
}
user32.PostMessageW.argtypes = (wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM)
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
        if window.title.startswith("VP test menu"):
            return window.hwnd
    return None


class Page:
    """The test page's own account of what happened, read from the window title."""

    def __init__(self, hwnd: int) -> None:
        self.hwnd = hwnd

    def state(self) -> dict[str, str]:
        title = window_title(self.hwnd)
        fields = {}
        for part in title.split(" | ")[1:]:
            key, _, value = part.partition("=")
            fields[key] = value
        fields["clicks"] = fields.get("clicks", "").split(" - ")[0]
        return fields

    def wait(self, condition, timeout: float = 2.0) -> dict[str, str]:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            state = self.state()
            if condition(state):
                return state
            time.sleep(0.05)
        return self.state()


def text_of(result: dict) -> str:
    content = result["content"]
    if isinstance(content, str):
        return content
    return "\n".join(block["text"] for block in content if block["type"] == "text")


def has_image(result: dict) -> bool:
    return isinstance(result["content"], list) and any(
        block["type"] == "image" for block in result["content"])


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
    page = Page(hwnd)
    time.sleep(1.0)
    winapps.focus(hwnd)
    time.sleep(0.3)

    asked: list[tuple[str, str]] = []
    answer = [False]
    statuses: list[str] = []

    def confirm(action: str, details: str) -> bool:
        asked.append((action, details))
        return answer[0]

    comp = Computer(max_edge=1280, detect_takeover=False)
    ex = Executor(comp, confirm, statuses.append)
    counter = [0]

    def run(*steps: tuple[str, dict]) -> list[dict]:
        calls = []
        for name, args in steps:
            counter[0] += 1
            calls.append(Call(f"c{counter[0]}", name, args,
                              tools.TOOLSET if name in Computer.MEMBERS else None))
        results, stopped = ex.run_batch(calls)
        assert stopped is None, stopped
        return results

    try:
        print("what Claude is shown")
        blocks = ex.screen_blocks("Screen now: ")
        listing = blocks[-1]["text"]
        check("a screenshot and a list of controls", blocks[1]["type"] == "image"
              and listing.startswith("Controls in 'VP test menu"))
        check("controls in view come with click points",
              'Button "Greens + Grains Bowl" at [' in listing
              and 'Edit "Search the menu" at [' in listing)
        check("controls out of view are named", "Out of view" in listing
              and '"Chocolate Mousse"' in listing.split("Out of view")[1]
              and '"Chocolate Mousse" at [' not in listing)
        print(f"      {len(listing)} characters of listing")

        print("one control, far down the page")
        began = time.perf_counter()
        results = run(("click_named", {"names": ["Chocolate Mousse"]}))
        took = time.perf_counter() - began
        state = page.wait(lambda s: s["open"] == "Chocolate Mousse")
        check("it was scrolled into view and clicked",
              state["open"] == "Chocolate Mousse" and not results[0].get("is_error")
              and 'Clicked Button "Chocolate Mousse"' in text_of(results[0]), text_of(results[0]))
        check("the new screen comes back with the result", has_image(results[0])
              and "open dialog 'Chocolate Mousse'" in text_of(results[0]))
        print(f"      {took:.2f}s including the wait for the screen and the screenshot")
        run(("click_named", {"names": ["Cancel"]}))
        check("Cancel closes the dialog", page.wait(lambda s: s["open"] == "")["open"] == "")

        print("a whole order in one call")
        run(("click_named", {"names": ["greens and grains bowl"]}))
        state = page.wait(lambda s: s["open"] == "Greens + Grains Bowl")
        check("a name said differently still finds it (and / +)",
              state["open"] == "Greens + Grains Bowl")
        listing = ex.screen_blocks()[-1]["text"]
        check("with a dialog open, only its controls are listed",
              "open dialog 'Greens + Grains Bowl'" in listing and "Honey Cake" not in listing
              and 'CheckBox "Romaine" (not checked) at [' in listing
              and '"Balsamic Date"' in listing.split("Out of view")[1], listing[:300])
        wanted = ["Romaine", "Brown Rice", "Grilled Chicken", "Tzatziki", "Corn", "Cucumber",
                  "Broccoli", "Balsamic Date"]
        began = time.perf_counter()
        results = run(("click_named", {"names": wanted + ["Add to cart"]}))
        took = time.perf_counter() - began
        state = page.wait(lambda s: "Greens + Grains Bowl" in s["cart"])
        report = text_of(results[0])
        check("every option was ticked and the item added, from one call",
              all(name in state["cart"] for name in wanted) and state["open"] == "",
              state["cart"] + " / " + report)
        check("the report says what each click did",
              'Clicked CheckBox "Romaine" (now checked).' in report
              and 'Clicked RadioButton "Grilled Chicken" (now selected).' in report
              and 'Clicked Button "Tzatziki" (now on).' in report
              and 'Clicked Button "Add to cart".' in report, report)
        print(f"      9 controls, 5 of them out of view, in {took:.2f}s")

        print("when a name is not there")
        run(("click_named", {"names": ["Harissa Avocado Bowl"]}))
        page.wait(lambda s: s["open"] == "Harissa Avocado Bowl")
        before = page.state()
        results = run(("click_named", {"names": ["Arugula", "BBQ Chips", "Add to cart"]}),
                      ("type", {"text": "should never be typed"}))
        state = page.wait(lambda s: "Arugula" in s["sel"])
        report = text_of(results[0])
        check("it stops at the missing one and says what it did and did not do",
              'Clicked CheckBox "Arugula"' in report and 'Found no control called "BBQ Chips"'
              in report and 'Not attempted: "Add to cart"' in report
              and not results[0].get("is_error"), report)
        check("nothing after it ran", state["cart"] == before["cart"]
              and state["open"] == "Harissa Avocado Bowl"
              and results[1].get("is_error") and state["search"] == "")
        check("and the screen as it now is comes back", has_image(results[0]))
        results = run(("click_named", {"names": ["Chicken"]}))
        report = text_of(results[0])
        check("a name that fits several controls asks which, with refs",
              results[0].get("is_error") and "fits 2 controls" in report
              and "Harissa Honey Chicken" in report, report)
        ref = next(part.split()[0] for part in report.split(": ", 1)[1].split("; ")
                   if "Harissa Honey Chicken" in part)
        run(("click_named", {"names": [ref]}))
        check("a ref picks one of them",
              "Harissa Honey Chicken" in page.wait(lambda s: "Harissa" in s["sel"])["sel"])
        results = run(("click_named", {"names": ["Greens + Grains Bowl"]}))
        check("what is behind an open dialog cannot be clicked through it",
              results[0].get("is_error") and page.state()["open"] == "Harissa Avocado Bowl")
        run(("click_named", {"names": ["Cancel"]}))
        page.wait(lambda s: s["open"] == "")

        print("find")
        results = run(("find", {"query": "pita chips"}))
        report = text_of(results[0])
        check("find lists matches anywhere on the page, with refs",
              '2 match(es) for "pita chips"' in report and "Classic Pita Chips" in report
              and "Garlic Ranch Pita Chips" in report and "out of view" in report
              and not has_image(results[0]), report)
        results = run(("find", {"query": "pita chips", "scroll_to": True}))
        report = text_of(results[0])
        check("find can scroll the first match into view",
              "Scrolled the first one into view" in report and " at [" in report
              and has_image(results[0]), report)
        results = run(("find", {"query": "dips spreads"}))
        check("find falls back to the page's text (nothing here: it is inside a closed "
              "dialog)", "Nothing in" in text_of(results[0]))
        results = run(("find", {"query": "desserts"}))
        check("a heading or link is found by its words", "Desserts" in text_of(results[0]))

        print("typing into a named field")
        run(("click_named", {"names": ["Search the menu"]}), ("type", {"text": "falafel"}))
        check("click the field by name, then type",
              page.wait(lambda s: s["search"] == "falafel")["search"] == "falafel")

        print("the send prompt")
        results = run(("click_named", {"names": ["Send feedback"]}))
        check("clicking a Send button by name asks first, and No stops it",
              len(asked) == 1 and "Send feedback" in asked[0][0] and results[0].get("is_error")
              and page.state()["sent"] == "0", str(asked))
        answer[0] = True
        run(("click_named", {"names": ["Send feedback"]}))
        check("Yes lets it through", page.wait(lambda s: s["sent"] == "1")["sent"] == "1"
              and len(asked) == 2)

        print("clicking by coordinates still works, and knows a checkbox from a link")
        run(("click_named", {"names": ["Lentil Avocado Bowl"]}))
        page.wait(lambda s: s["open"] == "Lentil Avocado Bowl")
        listing = ex.screen_blocks()[-1]["text"]
        line = next(l for l in listing.splitlines() if l.startswith('CheckBox "Arugula"'))
        point = [int(v) for v in line.split(" at [")[1].rstrip("]").split(", ")]
        run(("left_click", {"coordinate": point}))
        check("a listed click point lands on its control",
              "Arugula" in page.wait(lambda s: "Arugula" in s["sel"])["sel"])
        check("a checkbox click is not treated as opening a page", ex.may_navigate is False)
        run(("click_named", {"names": ["Cancel"]}))
        print(f"      captions shown: {sorted(set(statuses))}")
    finally:
        user32.PostMessageW(hwnd, 0x0010, 0, 0)        # WM_CLOSE: only the test window
        comp.release_all()
    print(f"\nALL PASSED ({passed} checks)")


if __name__ == "__main__":
    main()
