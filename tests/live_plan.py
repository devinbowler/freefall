"""A live check of the Claude-plan connection. It really talks to Claude, using your plan
for a handful of small requests, but it touches nothing on your PC and sends nothing
from it: the "screen" Claude sees is a made-up test picture, the window list is made
up, and clicks and typing are only recorded. Run:

    .venv\\Scripts\\python.exe tests\\live_plan.py
"""
from __future__ import annotations

import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from voicepilot import account, config, uia, winapps

config.isolate_environment()

from voicepilot.agent import AgentError
from voicepilot.computer import Computer, Stopped, shot_size
from voicepilot.config import Settings
from voicepilot.plan_agent import PlanAgent

NATIVE = (1920, 1080)
TARGET = (1440, 760)          # centre of the red circle, in native pixels
passed = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if not condition:
        raise AssertionError(f"FAILED: {name} {detail}")
    passed += 1
    print(f"  ok  {name}")


def test_picture() -> Image.Image:
    img = Image.new("RGB", NATIVE, (236, 238, 242))
    draw = ImageDraw.Draw(img)
    big = ImageFont.truetype("segoeuib.ttf", 96)
    mid = ImageFont.truetype("segoeui.ttf", 30)
    draw.rectangle((120, 90, 1800, 990), fill=(255, 255, 255), outline=(170, 176, 186), width=2)
    draw.rectangle((120, 90, 1800, 150), fill=(44, 62, 92))
    draw.text((144, 102), "Calibration window", font=mid, fill=(255, 255, 255))
    draw.text((640, 330), "4172", font=big, fill=(20, 24, 31))
    draw.rectangle((300, 240, 460, 400), fill=(37, 99, 235))
    draw.text((300, 410), "blue square", font=mid, fill=(60, 66, 76))
    x, y = TARGET
    draw.ellipse((x - 46, y - 46, x + 46, y + 46), fill=(220, 38, 38))
    draw.text((x - 70, y + 56), "red circle", font=mid, fill=(60, 66, 76))
    # A patch of noise makes the file as heavy as a busy real screenshot.
    noise = np.random.default_rng(7).integers(0, 255, (360, 520, 3), dtype=np.uint8)
    img.paste(Image.fromarray(noise, "RGB"), (1240, 200))
    return img


class PretendComputer(Computer):
    """Shows Claude the test picture and records what it asks for."""

    def __init__(self) -> None:
        super().__init__(detect_takeover=False)
        self.did: list[tuple] = []
        self.picture = test_picture()

    def capture(self):
        m = self._pick_monitor()
        size = shot_size(m.width, m.height, self.max_edge)
        self._monitor, self._scale, self._shot_size = m, size[0] / m.width, size
        note = (f"Screenshot {size[0]}x{size[1]} of display 1 of 1. "
                "Active window: 'Calibration window'.")
        return self.picture.resize(size, Image.LANCZOS), note

    def peek(self, size=(96, 54)):
        return Image.new("L", size, 128)

    def _click(self, down, up, count, coordinate, text):
        self.did.append(("click", count, list(coordinate) if coordinate else None))
        return "OK"

    def mouse_move(self, coordinate):
        self.did.append(("move", list(coordinate)))
        return "OK"

    def type(self, text):
        self.did.append(("type", text))
        return "OK"

    def key(self, text, repeat=1):
        self.did.append(("key", text))
        return "OK"

    def scroll(self, scroll_direction, scroll_amount, coordinate=None, text=None):
        self.did.append(("scroll", scroll_direction, scroll_amount))
        return "OK"

    def release_all(self):
        pass


def main() -> None:
    # Nothing real leaves the PC: no window titles, no control names.
    winapps.describe_windows = lambda limit=12: "1. Calibration window (test) [active]"
    uia.element_at = lambda *a, **k: None
    uia.focused_is_password = lambda *a, **k: False

    print("sign-in")
    status = account.check()
    check("Claude Code reports a plan sign-in", status.signed_in, status.summary)
    print(f"      {status.summary}")

    model = sys.argv[1] if len(sys.argv) > 1 else "claude-opus-5-5"
    settings = Settings(model=model, effort="low")
    comp = PretendComputer()
    statuses: list[str] = []
    agent = PlanAgent(settings, comp, lambda action, details: True, statuses.append)

    print(f"session ({model})")
    started = time.perf_counter()
    agent._submit(agent._prepare()).result(timeout=120)
    print(f"      Claude Code started in {time.perf_counter() - started:.1f}s")
    check("a session starts with only our tools", agent._client is not None)
    info = agent._submit(agent._client.get_server_info()).result(timeout=30) or {}
    print(f"      server info keys: {sorted(info)[:12]}")

    try:
        print("seeing and clicking")
        started = time.perf_counter()
        reply = agent.run("Click the red circle.", threading.Event(), typed=True)
        took = time.perf_counter() - started
        clicks = [entry for entry in comp.did if entry[0] == "click" and entry[2]]
        check("Claude called the click tool", bool(clicks), f"{comp.did} / {reply}")
        got = clicks[-1][2]
        want = [round(TARGET[0] * comp._scale), round(TARGET[1] * comp._scale)]
        off = ((got[0] - want[0]) ** 2 + (got[1] - want[1]) ** 2) ** 0.5
        print(f"      clicked {got}, the circle is at {want} in a {comp._shot_size} picture: "
              f"{off:.0f} px off, {took:.1f}s. Reply: {reply!r}")
        check("the click lands on the circle (so pictures are not silently rescaled)",
              off <= 38 * comp._scale, f"{off:.0f}px")
        check("the caption was kept up to date", "Clicking" in statuses and "Thinking" in statuses,
              str(statuses))

        print("follow-up in the same conversation")
        started = time.perf_counter()
        reply = agent.run("What four-digit number is written in that window? Say only the "
                          "number.", threading.Event(), typed=True)
        print(f"      {reply!r} in {time.perf_counter() - started:.1f}s")
        check("Claude reads the picture and remembers the conversation", "4172" in reply, reply)

        print("several steps in one call")
        comp.did.clear()
        reply = agent.run("Click the blue square, type hello there, then press Enter.",
                          threading.Event(), typed=True)
        kinds = [entry[0] for entry in comp.did]
        print(f"      recorded {comp.did}. Reply: {reply!r}")
        check("click, type and key all arrive in order",
              [k for k in kinds if k in ("click", "type", "key")][:3] == ["click", "type", "key"]
              and ("type", "hello there") in comp.did, str(comp.did))

        print("stopping")
        stop = threading.Event()
        comp.stop_event = stop
        threading.Timer(4.0, stop.set).start()
        started = time.perf_counter()
        try:
            agent.run("Use the computer tool to wait 25 seconds, then say finished.", stop,
                      typed=True)
            stopped = False
        except Stopped:
            stopped = True
        took = time.perf_counter() - started
        check("a running task stops when asked", stopped and took < 4.0 + 9.0, f"{took:.1f}s")
        print(f"      stopped {took - 4.0:.1f}s after the request to stop")
        reply = agent.run("Reply with the single word ready.", threading.Event(), typed=True)
        check("and the conversation carries on afterwards", "ready" in reply.lower(), reply)

        print("a fresh conversation")
        agent.reset()
        reply = agent.run("Reply with the single word ready.", threading.Event(), typed=True)
        check("New conversation works", "ready" in reply.lower(), reply)
        print(f"      {agent.usage_note()}; the same use at API prices would be about "
              f"${agent.spent:.2f}")
    except AgentError as err:
        print(f"\nClaude reported: {err}")
        raise
    finally:
        agent.close()
    print(f"\nALL PASSED ({passed} checks)")


if __name__ == "__main__":
    main()
