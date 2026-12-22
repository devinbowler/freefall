"""A live check of the follow-up judge: is the small model good at telling a request to
Freefall from talk to a coworker? Uses your API key for about thirty tiny questions
(well under a cent in all). Nothing is heard or said; the examples are written here. Run:

    .venv\\Scripts\\python.exe tests\\live_judge.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from voicepilot import config

config.isolate_environment()

from voicepilot.judge import Judge, build_prompt

DOC = [(40.0, "open the quarterly report in Word", "The quarterly report is open in Word."),
       (14.0, "make the title bold", "The title is bold now.")]
CODE = [(25.0, "open VS Code and the utils file", "utils.py is open in VS Code.")]
JUST_NAME: list = []

# (exchanges, heard since, the latest thing heard, still speaking?, is it for Freefall?)
CASES = [
    (DOC, [], "Now can you make the second paragraph a bulleted list?", False, True),
    (DOC, [], "And change the font to Calibri.", False, True),
    (DOC, [], "Scroll down a bit.", False, True),
    (DOC, [], "Undo that.", False, True),
    (DOC, [], "No, not that one, the heading above it.", False, True),
    (DOC, [], "Okay, save it and close Word.", False, True),
    (DOC, [], "What's the word count?", False, True),
    (DOC, [], "Now can you edit it so that", True, True),
    (CODE, [], "Add a function that parses the date and returns a datetime.", False, True),
    (CODE, [], "Can you fix that error on line twelve?", False, True),
    (JUST_NAME, [], "Open Chrome and go to my calendar.", False, True),
    (DOC, [], "Yes.", False, True),
    (DOC, [], "Hey Sam, how was your weekend?", False, False),
    (DOC, [(6.0, "Hey Sam, how was your weekend?", False)],
     "Oh nice, we just stayed home, the kids had soccer.", False, False),
    (DOC, [], "Yeah I'll send you that report after lunch.", False, False),
    (DOC, [], "Can you send me that file when you get a chance?", False, False),
    (DOC, [(8.0, "Hey, do you have a minute?", False)],
     "Can you come by my office at three?", False, False),
    (DOC, [], "Did you see the email from finance about the budget?", False, False),
    (DOC, [], "Sorry, one second, I'm on a call.", False, False),
    (DOC, [], "I think we should push the launch to next week, honestly.", False, False),
    (DOC, [], "It's this voice assistant thing I built, it's called Freefall.", False, False),
    (DOC, [], "Hmm, where did I put that.", False, False),
    (DOC, [], "Thanks, see you at the meeting.", False, False),
    (CODE, [], "No I told him the deadline was Friday, not Thursday.", False, False),
    (DOC, [(10.0, "How's the new hire working out?", False),
           (5.0, "Pretty well, she picked up the system fast.", False)],
     "Good. Can you make sure she gets the onboarding doc?", False, False),
    (DOC, [(9.0, "Hey Sam, how was your weekend?", False),
           (4.0, "Good, good. Okay I'll let you get back to it.", False)],
     "Alright, now make the title a bit bigger.", False, True),
    (DOC, [], "So anyway what I was saying is", True, False),
]


def main() -> int:
    verdicts: dict[int, object] = {}
    judge = Judge(lambda token, verdict: verdicts.__setitem__(token, verdict))
    if not judge.available():
        print("No API key is saved, so there is nothing to check.")
        return 1
    right = 0
    slowest = total = 0.0
    wrong: list[str] = []
    for number, (exchanges, heard, text, partial, expected) in enumerate(CASES):
        began = time.perf_counter()
        try:
            verdict = judge.decide(build_prompt(text, partial, exchanges, heard))
        except Exception as err:
            print(f"the request failed: {type(err).__name__}: {err}")
            return 1
        took = time.perf_counter() - began
        slowest, total = max(slowest, took), total + took
        mark = "ok   " if verdict == expected else "WRONG"
        right += verdict == expected
        if verdict != expected:
            wrong.append(text)
        print(f"  {mark} {'for it    ' if verdict else 'not for it'} {took:.2f}s  {text!r}")
    print(f"\n{right} of {len(CASES)} judged as expected; {total / len(CASES):.2f}s on average, "
          f"{slowest:.2f}s at worst; cost about ${judge.spent:.4f}")
    if wrong:
        print("differently than expected:", wrong)
    return 0


if __name__ == "__main__":
    sys.exit(main())
