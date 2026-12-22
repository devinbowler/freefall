"""Finding and opening files, and the send-only guards. Creates one small file in your
user folder for a few seconds, then deletes it. Run:

    .venv\\Scripts\\python.exe tests\\test_files.py
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from voicepilot import files
from voicepilot.computer import InputError
from voicepilot.tools import risky_combo, risky_label, sends_in_chat

passed = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if not condition:
        raise AssertionError(f"FAILED: {name} {detail}")
    passed += 1
    print(f"  ok  {name}")


def raises(action, words: str) -> bool:
    try:
        action()
    except InputError as err:
        return words in str(err)
    return False


def test_find() -> None:
    print("finding files")
    probe = Path.home() / f"vp-findtest {os.getpid()} quarterly zebra.txt"
    probe.write_text("test", encoding="utf-8")
    try:
        started = time.monotonic()
        found = files.find_files(f"quarterly zebra {os.getpid()}")
        took = time.monotonic() - started
        check("a file is found by words from its name, in any order", str(probe) in found, found)
        check("within a few seconds", took < 9.0, f"{took:.1f}s")
        print(f"      found in {took:.2f}s")
        found = files.find_files(f"zebra {os.getpid()}", folders_only=True)
        check("folders only leaves files out", str(probe) not in found, found)
        check("nothing found says so",
              "Nothing named like" in files.find_files("qqzx no such file 93817"))
        check("an empty search is refused", raises(lambda: files.find_files("  "), "look for"))
    finally:
        probe.unlink(missing_ok=True)


def test_open_refusals() -> None:
    print("opening paths")
    check("a relative path is refused", raises(lambda: files.open_path("notes.txt"), "full path"))
    check("a missing path is refused",
          raises(lambda: files.open_path(str(Path.home() / "no-such-file-93817.pdf")),
                 "does not exist"))
    exe = Path(sys.executable)
    check("a program is never run", raises(lambda: files.open_path(str(exe)), "open_app"))


def test_guards() -> None:
    print("asking only before sending")
    for name in ("Send", "Send message", "Post", "Publish", "Submit"):
        check(f"clicking {name!r} asks", risky_label({"name": name}) is not None)
    for name in ("Delete", "Buy now", "Reply", "Postpone", "Uninstall", "Sign out", "Discard"):
        check(f"clicking {name!r} does not ask", risky_label({"name": name}) is None)
    for kind in ("Button", "Link", "MenuItem", "Control"):
        check(f"a {kind} called Send asks", risky_label({"name": "Send", "type": kind}) is not None)
    check("a box to tick does not, whatever it is called",
          risky_label({"name": "Send me the newsletter", "type": "CheckBox"}) is None)
    check("Ctrl+Enter asks", risky_combo("ctrl+Return") is not None)
    check("Shift+Delete no longer asks", risky_combo("shift+Delete") is None)
    check("Enter in a chatbot asks", sends_in_chat("Return", "Claude")
          and sends_in_chat("Return", "ChatGPT - Google Chrome"))
    check("Enter in a chat app asks", sends_in_chat("Return", "Slack | general"))
    check("Shift+Enter (a new line) does not", not sends_in_chat("shift+Return", "Claude"))
    check("Enter elsewhere does not", not sends_in_chat("Return", "Inbox - Gmail")
          and not sends_in_chat("Return", "CLAUDE.md - Visual Studio Code"))


if __name__ == "__main__":
    test_find()
    test_open_refusals()
    test_guards()
    print(f"\nALL PASSED ({passed} checks)")
