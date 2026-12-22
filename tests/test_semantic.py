"""Check press and set_text on every kind of control, in a real browser and in a Windows app.

Opens tests\\pages\\controls.html (one of each control, built the ways real sites build
them) in a new browser window, works it through the same tool code Claude uses, and
judges by what the page itself recorded, not by what the tool says. Then the same in
Calculator. The pointer moves by itself for about half a minute; closes only what it
opened.

    .venv\\Scripts\\python.exe tests\\test_semantic.py [chrome|msedge]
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
PAGE = "file:///" + os.path.join(ROOT, "tests", "pages", "controls.html").replace("\\", "/")
BROWSERS = {
    "chrome": [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
               r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"],
    "msedge": [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
               r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"],
}
user32.PostMessageW.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)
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
    asked: list[str] = []
    comp = Computer(max_edge=1280, detect_takeover=False)
    ex = Executor(comp, lambda action, details: asked.append(action) or False)
    ex.watch_pages = False
    count = [0]

    def run(name: str, **args) -> tuple[str, bool]:
        count[0] += 1
        results, stopped = ex.run_batch([Call(f"c{count[0]}", name, args,
                                              tools.TOOLSET if name in Computer.MEMBERS else None)])
        assert stopped is None, stopped
        content = results[0]["content"]
        text = content if isinstance(content, str) else content[0]["text"]
        return text, bool(results[0].get("is_error"))

    def refs(hwnd: int) -> dict[str, str]:
        found: dict[str, str] = {}
        for item in uia.snapshot(hwnd, False, timeout=4.0)["items"]:
            found.setdefault(item["name"], item["ref"])
        return found

    print(f"controls in {which}")
    before = {w.hwnd for w in winapps.list_windows()}
    subprocess.Popen([exe, "--new-window", PAGE])
    hwnd = 0
    end = time.monotonic() + 10
    while not hwnd and time.monotonic() < end:
        hwnd = next((w.hwnd for w in winapps.list_windows()
                     if w.hwnd not in before and w.title.startswith("VP controls")), 0)
        time.sleep(0.1)
    check("the test page opened", bool(hwnd))
    try:
        user32.ShowWindow(hwnd, 3)
        winapps.focus(hwnd)
        time.sleep(0.8)

        def page() -> tuple[dict, dict]:
            time.sleep(0.45)            # (the page brings its title up to date four times a second)
            parts = window_title(hwnd).split(" | ")
            return (dict(p.split("=") for p in parts[1].split(";") if "=" in p),
                    dict(p.split(":", 1) for p in parts[2].split(";") if ":" in p))

        ref = refs(hwnd)
        blocks = ex.screen_blocks()
        listing = blocks[2]["text"]
        check("the list that goes with a screenshot gives every control its ref",
              f'{ref["Plain button"]} Button "Plain button" at [' in listing
              and f'{ref["Far below"]} "Far below"' in listing, listing[:300])

        full = {"pointerdown", "mousedown", "mouseup", "click"}
        for name, key in (("Plain button", "plain"), ("Aria button", "aria"),
                          ("Pointer menu", "pointer"), ("Mouse menu", "mouse")):
            text, error = run("press", ref=ref[name])
            events = set(page()[0].get(key, "").split(","))
            check(f"press: {name.lower()} gets everything a real click sends",
                  not error and events == full and "Pressed" in text, f"{text} {events}")
        text, error = run("press", ref="#" + ref["Tick me"][1:])
        check("a ref may be written #12 too; a checkbox is ticked, and says so",
              page()[1]["check"] == "true" and "now checked" in text, text)
        text, _ = run("press", ref=ref["Second choice"])
        check("a radio button is chosen", page()[1]["radio"] == "2", text)
        text, _ = run("press", ref=ref["Airplane mode"])
        check("a switch is flipped", page()[1]["switch"] == "true" and "now on" in text, text)
        text, _ = run("press", ref=ref["Bold"])
        check("a toggle button is flipped", page()[1]["bold"] == "true", text)
        text, _ = run("press", ref=ref["Stuck toggle"])
        clicks = int(page()[1]["liar"])
        check("one that does not respond is reported, and never pressed twice",
              "still reads" in text and "not pressed twice" in text and clicks == 1, text)
        run("press", ref=ref["More options"])
        opened = page()[1]["expand"]
        run("press", ref=ref["More options"])
        check("an expander opens, and closes when pressed again",
              opened == "true" and page()[1]["expand"] == "false")
        text, error = run("press", ref=ref["Disabled button"])
        check("a disabled one is refused, in words", error and "disabled" in text, text)

        for name, key, value in (("Your name", "text", "Dana Lee"),
                                 ("Tracked field", "tracked", "kept by the page"),
                                 ("City", "city", "New York"),
                                 ("Notes", "area", "First line. Second line."),
                                 ("Rich editor", "rich", "Some rich words")):
            text, error = run("set_text", ref=ref[name], text=value)
            check(f"set_text: {name.lower()}", not error and page()[1][key] == value
                  and "now reads" in text, f"{text} {page()[1].get(key)!r}")
        check("a page that keeps its own copy of a field (as React does) has it too",
              page()[1]["state"] == "kept by the page")
        check("a box with suggestions was really typed into", "keydown" in page()[0]["city"])
        check("a rich text editor too, so that the page hears of it",
              "input" in page()[0].get("rich", ""))
        run("set_text", ref=ref["Your name"], text="Sam Hill")
        check("what was in a field is replaced", page()[1]["text"] == "Sam Hill")
        run("key", text="Tab")
        text, _ = run("set_text", ref=ref["Your name"], text="")
        check("an empty text clears it", page()[1]["text"] == "", text)
        run("set_text", ref=ref["Your name"], text="Ann")
        run("type", text="a Bee")
        check("the keyboard is left in the field", page()[1]["text"] == "Anna Bee")
        text, _ = run("set_text", ref=ref["Rich editor"], text="Line one\nLine two")
        check("several lines go into an editor as lines, not as presses of Return",
              page()[1]["rich"].split() == ["Line", "one", "Line", "two"], text)
        text, _ = run("set_text", ref=ref["Digits only"], text="12ab34")
        check("a field that changes what it is given: what it now reads is reported",
              page()[1]["picky"] == "1234" and "1234" in text and "not exactly" in text, text)
        text, _ = run("set_text", ref=ref["Size"], text="Large")
        check("a drop-down is chosen from by name", page()[1]["pick"] == "Large"
              and "now reads: Large" in text, text)
        text, error = run("set_text", ref=ref["Fixed field"], text="new")
        check("a read-only field is refused", error and "read-only" in text, text)
        text, error = run("set_text", ref=ref["Password"], text="hunter2")
        check("a password box is refused, and nothing is put in it",
              error and "password" in text.lower() and page()[1]["secret"] == "0", text)
        check("nothing about it was read either", "hunter2" not in text)

        text, _ = run("press", ref=ref["Far below"])
        check("a control out of view is scrolled to and pressed", page()[1]["below"] == "true", text)
        text, error = run("press", ref="e999999")
        check("a ref that is not known is refused, and says to look again",
              error and "not there any more" in text, text)
        text, error = run("press", ref="Send")
        check("so is something that is not a ref", error and "click_named" in text, text)
        bar = next(i["ref"] for i in uia.snapshot(hwnd, False, timeout=4, whole_window=True)["items"]
                   if i["type"] == "Edit" and i["name"].lower().startswith("address"))
        run("set_text", ref=bar, text="about:blank#there")
        run("key", text="Return")
        time.sleep(0.8)
        check("the address bar takes an address, and Return goes there",
              "VP controls" not in window_title(hwnd), window_title(hwnd))
        text, error = run("press", ref=ref["Plain button"])
        check("a control of a page that has been left is refused",
              error and ("not there any more" in text or "went away" in text), text)
    finally:
        user32.PostMessageW(hwnd, 0x0010, 0, 0)

    if any(w.title == "Calculator" for w in winapps.list_windows()):
        print("  --  Calculator is open already: its part is left out")
    else:
        print("controls in a Windows app")
        winapps.open_app("Calculator")
        time.sleep(0.6)
        calc = next(w.hwnd for w in winapps.list_windows() if w.title == "Calculator")
        try:
            ref = refs(calc)
            for name in ("Clear", "Seven", "Multiply by", "Six", "Equals"):
                if name in ref:
                    run("press", ref=ref[name])
            time.sleep(0.3)
            shown = next(i["name"] for i in uia.snapshot(calc, True, timeout=4)["items"]
                         if "display is" in i["name"].lower())
            check("buttons of a Windows app are pressed: 7 x 6", shown.endswith("42"), shown)
        finally:
            user32.PostMessageW(calc, 0x0010, 0, 0)
    check("nothing asked for the user's OK (nothing here sends)", asked == [])
    print(f"\nALL PASSED ({passed} checks)")


if __name__ == "__main__":
    main()
