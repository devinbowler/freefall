"""The rules behind starting early and picking a model. No windows, no network. Run:

    .venv\\Scripts\\python.exe tests\\test_live.py
"""
from __future__ import annotations

import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np

from voicepilot import fastpath, router, winapps
from voicepilot.live import (Ears, Heard, actionable, adds_to, agreed_prefix, command_prefix,
                             followup_text, settled_command, update_text)

passed = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if not condition:
        raise AssertionError(f"FAILED: {name} {detail}")
    passed += 1
    print(f"  ok  {name}")


def test_actionable() -> None:
    print("when a request is complete enough to start")
    for text in ("Okay, open Chrome.", "open chrome", "Hey open up Chrome", "hey, open up chrome",
                 "can you open up Spotify", "go to gmail", "search for cheap flights to Denver",
                 "close this tab", "Um, find my annual report", "draft an email to Sam",
                 "please scroll down", "type hello world", "open chrome and",
                 "Can you go into Chrome for me and open up YouTube",
                 "So I want you to go to gmail and then", "yo open spotify",
                 "draft an email to"):
        check(f"starts: {text!r}", actionable(text))
    for text in ("okay", "um so", "open", "hey open up", "okay open up the", "go to", "can you",
                 "draft an", "what's the weather like", "I think the folder",
                 "search for", "type", "hey can you"):
        check(f"waits: {text!r}", not actionable(text))
    check("the command is the words up to the first one that carries meaning",
          command_prefix("Hey, open up Chrome and go to Gmail") == ["open", "up", "chrome"])
    check("two readings that agree start it",
          settled_command("hey open up chrome", "Hey, open up Chrome and go to"))
    check("a word still being spoken at the first reading does not",
          not settled_command("hey open up chro", "hey open up chrome"))
    check("a first reading alone does not", not settled_command("", "hey open up chrome"))
    check("unless another word already follows the command",
          settled_command("", "hey open up chrome and"))


def test_adds_to() -> None:
    print("whether the final words say more")
    check("same words, different punctuation", not adds_to("Open Chrome.", "open chrome"))
    check("a polite ending adds nothing", not adds_to("open chrome thanks", "open chrome"))
    check("more instructions add", adds_to("open chrome and go to gmail", "open chrome"))
    check("a correction adds", adds_to("open edge", "open chrome"))
    update = update_text("open chrome <and> go", finished=True)
    check("updates are tagged, say whether the user has finished, and neutralise brackets",
          update.startswith("<voice_request_update>") and "finished speaking" in update
          and "(and)" in update)
    check("a follow-up says not to redo", "not done yet" in followup_text("open chrome"))


def test_router() -> None:
    print("which model does the work")
    check("API key: Opus 5.5 in fast mode, effort low (measured fastest)",
          router.best("api") == router.Engine("claude-opus-5-5", "low", True))
    check("Claude plan: Haiku 5.5, effort low (no fast mode on a plan)",
          router.best("plan") == router.Engine("claude-haiku-5-5", "low", False))


def test_settling() -> None:
    print("words that need not be read again")
    tokens = [" Oh", " can", " you", " open", " up", " E", "d", "ge", " and", " go", " to",
              " You", "T", "u", "be", " and", " s", "orry"]
    times = [0.0, 0.4, 0.56, 0.64, 0.88, 1.04, 1.12, 1.28, 1.44, 1.6, 1.68, 1.84, 2.0, 2.08,
             2.24, 2.4, 2.56, 2.7]
    text = "".join(tokens).strip()
    heard = Heard(text, "", tokens, times)
    check("cut after a phrase: the words up to it, and when the next word starts",
          heard.cut_after(len("Oh can you open up Edge")) == ("Oh can you open up Edge", 1.44))
    check("never inside a word that came in pieces",
          heard.cut_after(text.index("orry")) is None
          and heard.cut_after(text.index("Edge") + 1) == ("Oh can you open up Edge", 1.44))
    check("a word's start counts as its start",
          heard.cut_after(text.index("sorry")) == (text[:text.index(" sorry")], 2.56))
    later = Heard("Oh can you open up Edge and go to YouTube", "Oh can you open up Edge",
                  [" and", " go", " to", " You", "Tube"], [1.44, 1.6, 1.68, 1.84, 2.0])
    check("after settled words, positions and times carry on",
          later.cut_after(len("Oh can you open up Edge and")) ==
          ("Oh can you open up Edge and", 1.6))
    check("words two readings agree on, up to where they differ",
          agreed_prefix("Can you go to Claude Code and", "Can you go to claw code and start")
          == len("Can you go to"))


class SlowTranscriber:
    def __init__(self) -> None:
        self.heard: list[int] = []

    def transcribe(self, samples, rate) -> str:
        time.sleep(0.15)
        self.heard.append(len(samples))
        return f"words {len(samples)}"


def test_ears() -> None:
    print("reading speech off the UI thread")
    transcriber = SlowTranscriber()
    partials: list[tuple[int, str]] = []
    finals: list[tuple[int, str]] = []
    done = threading.Event()
    ears = Ears(lambda: transcriber, lambda u, t, h: partials.append((u, t)),
                lambda u, t, h: (finals.append((u, t)), done.set()))
    ears.start()
    for n in (1, 2, 3, 4):
        ears.hear(1, np.zeros(n, dtype=np.float32), 16000, final=False)
    ears.hear(1, np.zeros(9, dtype=np.float32), 16000, final=True)
    check("the final read arrives", done.wait(3) and finals == [(1, "words 9")], str(finals))
    check("stale partial reads are skipped while newer ones wait", len(partials) < 4
          and transcriber.heard[-1] == 9, str(transcriber.heard))
    ears.close()
    nothing: list[tuple[int, str]] = []
    deaf = Ears(lambda: None, lambda u, t, h: None, lambda u, t, h: nothing.append((u, t)))
    deaf.start()
    deaf.hear(2, np.zeros(5, dtype=np.float32), 16000, final=True)
    deadline = time.monotonic() + 2
    while not nothing and time.monotonic() < deadline:
        time.sleep(0.02)
    check("with no speech model, a final read still answers (empty)", nothing == [(2, "")])
    deaf.close()


def test_fastpath() -> None:
    print("what opens instantly, and what goes to Claude")
    winapps.APPS.wait(20)

    def opens(text: str):
        reading = fastpath.read(text)
        return [a.target for a in reading.actions], (reading.last.target if reading.last
                                                     else None), reading.rest
    check("apps by their everyday names", [fastpath.resolve(n).target for n in
          ("edge", "chrome", "claude", "notepad", "spotify")] ==
          ["Microsoft Edge", "Google Chrome", "Claude", "Notepad", "Spotify"])
    check("'the Claude desktop app' is the Claude app",
          fastpath.resolve("claude desktop app").target == "Claude")
    check("well-known sites", fastpath.resolve("youtube").target == "youtube.com"
          and fastpath.resolve("gmail").target == "mail.google.com")
    for word in ("settings", "video", "calendar", "mail", "photos", "code", "files",
                 "claude code", "this video", "the first one", "my email"):
        check(f"never opened instantly: {word!r}", fastpath.resolve(word) is None)
    check("your sentence: Edge, then YouTube, then the rest for Claude",
          opens("Oh, can you open up Edge and go to YouTube and then can you go to this "
                "video?") == (["Microsoft Edge", "youtube.com"], None,
                              "can you go to this video?"))
    check("an app is surely finished being said once a word follows it",
          opens("Hey, open up Chrome and") == (["Google Chrome"], None, ""))
    check("not before: it may be 'Chrome' or still be on its way",
          opens("Hey, open up Chrome") == ([], "Google Chrome", ""))
    check("a half-said name opens nothing", opens("open up Ed") == ([], None, "open up Ed"))
    check("'go to settings' after opening Chrome is for Claude (Chrome's settings)",
          opens("open chrome and go to settings") == (["Google Chrome"], None,
                                                       "go to settings"))
    check("a request that starts with something else is all Claude's",
          opens("search for cats and open spotify")[0] == [])
    check("'go to Claude Code' is not the Claude app",
          opens("go to Claude Code and start doing whatever")[0] == [])

    print("corrections")
    cases = {
        "Can you go to Claude Code? No, sorry, go to the desktop.": "Claude",
        "go to claude code. No, the desktop app.": "Claude",
        "go to claude code, I meant claude desktop": "Claude",
        "open chrome, no wait, open edge": "Microsoft Edge",
        "open Edge instead": "Microsoft Edge",
        "open spotify, sorry, notepad": "Notepad",
    }
    for text, target in cases.items():
        tail = fastpath.after_correction(text)
        action = fastpath.correction_action(tail, text[:fastpath.last_cue_start(text)])
        check(f"{text!r} -> {target}", action is not None and action.target == target,
              str(action))
    for text in ("stop the music", "I have no idea what this is", "wait for the page to load",
                 "cancel my subscription"):
        check(f"not a correction: {text!r}", fastpath.corrections(text) == 0)
    for text in ("search for cats, stop.", "open edge, wait, stop", "no."):
        check(f"a bare stop: {text!r}",
              not fastpath.meaningful(fastpath.after_correction(text)))
    check("a correction with something after it is not bare",
          fastpath.meaningful(fastpath.after_correction("search for dogs, no, cats")))


if __name__ == "__main__":
    test_actionable()
    test_fastpath()
    test_adds_to()
    test_router()
    test_settling()
    test_ears()
    print(f"\nALL PASSED ({passed} checks)")
