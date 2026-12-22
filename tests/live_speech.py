"""End-to-end check of starting while the user is still talking, with real speech.

A recorded sentence is played into the app in real time, in place of the microphone,
while the talk key is "held". The real speech model, the real reading schedule and
the real decision to start all run; Claude is replaced by a stand-in that only notes
when it was asked and with what, so nothing on screen is touched. Reports how far
into the sentence the request was sent. Run:

    .venv\\Scripts\\python.exe tests\\live_speech.py path\\to\\clip.wav [word] [--real]

The clip must be 16 kHz mono 16-bit WAV. ``word`` (default "chrome") is the word whose
end the start is timed against; several can be given, comma-separated ("edge,youtube"),
to time each instant action (opening an app or site) against its word. With ``--real`` the real Claude does the request, on
this PC, with the saved settings (uses a little usage): it then also reports when
the first app was opened, relative to the sentence.
"""
from __future__ import annotations

import os
import sys
import threading
import time
import wave

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

import voicepilot.app as vp_app
from voicepilot import stt, tools, winapps
from voicepilot.app import IDLE, LISTENING, Controller
from voicepilot.computer import Computer
from voicepilot.config import Settings

app = QApplication(sys.argv)
if os.environ.get("VP_DEBUG"):
    import logging
    logging.basicConfig(level=logging.INFO, format="%(relativeCreated)7.0f %(name)s: %(message)s")
CHUNK = 0.06                          # seconds of audio per microphone callback


def read_clip(path: str) -> np.ndarray:
    with wave.open(path, "rb") as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1 and w.getsampwidth() == 2
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return data.astype(np.float32) / 32768.0


def word_ends(clip: np.ndarray, words: list[str]) -> dict[str, float]:
    return {word: word_end(clip, word) for word in words}


def word_end(clip: np.ndarray, word: str) -> float:
    """When ``word`` has been fully said: the shortest prefix whose transcript has it."""
    model = stt.Transcriber(4)
    lo, hi = 0.3, len(clip) / 16000
    if word not in model.transcribe(clip, 16000).lower():
        raise SystemExit(f"{word!r} is not in the clip at all")
    while hi - lo > 0.05:
        mid = (lo + hi) / 2
        if word in model.transcribe(clip[: int(mid * 16000)], 16000).lower():
            hi = mid
        else:
            lo = mid
    return hi


class ClipMic:
    """Stands in for the microphone: serves the clip as if it were being spoken now."""

    def __init__(self, clip: np.ndarray, controller: Controller) -> None:
        self.clip = clip
        self.controller = controller
        self.started = 0.0
        self.recording = False
        self.timer = QTimer()
        self.timer.setInterval(int(CHUNK * 1000))
        self.timer.timeout.connect(self._tick)

    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def _so_far(self) -> np.ndarray:
        return self.clip[: min(int(self.elapsed() * 16000), len(self.clip))]

    def _tick(self) -> None:
        if not self.recording:
            return
        heard = self._so_far()
        tail = heard[-int(CHUNK * 16000):]
        rms = float(np.sqrt(np.mean(tail * tail))) if tail.size else 0.0
        self.controller._on_mic_level(rms)

    # The parts of audio.Recorder the app uses.
    def start(self) -> None:
        self.started = time.monotonic()
        self.recording = True
        self.timer.start()

    def snapshot(self):
        return (self._so_far().copy() if self.recording else np.zeros(0, np.float32)), 16000

    def stop(self):
        self.recording = False
        self.timer.stop()
        return self.clip.copy(), 16000

    def cancel(self) -> None:
        self.recording = False
        self.timer.stop()

    def reconfigure(self, *_args) -> None:
        pass

    def close(self) -> None:
        self.cancel()


class Stand_in:
    kind = "api"

    def __init__(self, mic: ClipMic) -> None:
        self.mic = mic
        self.executor = tools.Executor(Computer(), lambda action, details: True)
        self.calls: list[tuple[float, str, bool]] = []
        self.updates: list[tuple[float, str]] = []
        self.spent = 0.0

    def run(self, text, stop_event, typed=False, partial=False, continuing=False) -> str:
        self.calls.append((self.mic.elapsed(), text, partial))
        # "Work" until the user has finished, collecting what they add meanwhile.
        while self.mic.recording and not stop_event.is_set():
            update = self.executor.take_update()
            if update:
                self.updates.append((self.mic.elapsed(), update))
            time.sleep(0.02)
        return "Done."

    def reset(self) -> None: pass
    def interrupt(self) -> None: pass
    def prewarm(self) -> None: pass
    def close(self) -> None: pass
    def usage_note(self) -> str: return ""


def pump_until(condition, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.005)
    return condition()


def main() -> int:
    real = "--real" in sys.argv
    args = [a for a in sys.argv[1:] if a != "--real"]
    path = args[0]
    words = [w.strip().lower() for w in (args[1] if len(args) > 1 else "chrome").split(",")]
    word = words[0]
    clip = read_clip(path)
    length = len(clip) / 16000
    ends = word_ends(clip, words)
    said_at = ends[word]
    print(f"clip: {length:.2f}s long; " + ", ".join(f"{w!r} said by {t:.2f}s"
                                                    for w, t in ends.items()))

    if not real:
        vp_app.connected = lambda settings: True
        vp_app.load_settings = lambda: Settings(sounds=False, listen_mode="hold")
    controller = Controller(app)
    mic = ClipMic(clip, controller)
    controller.recorder = mic
    opened: list[tuple[float, str]] = []
    instant: list[tuple[float, str]] = []
    controller.bridge.fast_done.connect(lambda _u, label: instant.append((mic.elapsed(), label)))
    if not real:
        # Nothing on screen: the instant actions are only noted (as if done at once).
        winapps.open_app = lambda name, new_instance=False: f"Started {name}."
        winapps.foreground_window = lambda: winapps.Window(1, "Edge", "msedge", False, True)
        controller.hands.computer.key = lambda text, repeat=1: "OK"
        controller.hands.computer.type = lambda text: "OK"
        controller.hands.computer.wait_for_hands = lambda: None
    if real:
        agent = controller.worker.agent
        calls: list[tuple[float, str, bool]] = []
        real_run, real_open = agent.run, winapps.open_app

        def run(text, stop_event, typed=False, partial=False, continuing=False):
            calls.append((mic.elapsed(), text, partial))
            return real_run(text, stop_event, typed, partial=partial, continuing=continuing)

        def open_app(name, new_instance=False):
            opened.append((mic.elapsed(), name))
            return real_open(name, new_instance)

        agent.run = run
        winapps.open_app = open_app
        agent.calls, agent.updates = calls, []
        replies: list[str] = []
        controller.bridge.finished.connect(
            lambda _id, kind, text, _s: replies.append(f"{text}  [finished {mic.elapsed():.1f}s "
                                                       f"into the clip, {mic.elapsed() - length:+.1f}s "
                                                       f"after it ended]"))
    else:
        agent = Stand_in(mic)
        controller.worker.agent = agent
    controller.start()
    if not pump_until(lambda: controller.ready, 60):
        raise SystemExit("the speech model did not load")
    released: list[bool] = []
    controller.hotkeys.release_modifiers = lambda: released.append(True) or True

    controller._on_key_down()                       # the talk key goes down ...
    assert controller.state == LISTENING
    pump_until(lambda: not mic.recording or mic.elapsed() >= length + 0.2, length + 2)
    controller._on_key_up()                         # ... and comes up after the sentence
    pump_until(lambda: controller.state == IDLE, 90 if real else 20)

    ok = True
    for at, label in instant:
        print(f"instantly {label} at {at:.2f}s into the clip")
    if instant:
        # Each instant action against the word that named it, in order.
        for (at, label), w in zip(instant, words):
            late = at - ends[w]
            print(f"  {label!r}: {late:+.2f}s after {w!r} was said")
            if late > 1.0:
                print(f"FAILED: {label!r} came {late:.2f}s after {w!r}; expected within 1s")
                ok = False
        if len(instant) < len(words):
            print(f"FAILED: expected {len(words)} instant actions, got {len(instant)}")
            ok = False
    if not agent.calls and instant:
        print("(nothing needed Claude)")
    elif not agent.calls:
        print("FAILED: Claude was never asked while the user was talking")
        ok = False
    else:
        at, text, partial = agent.calls[0]
        late = at - said_at
        print(f"sent to Claude at {at:.2f}s into the clip ({late:+.2f}s after {word!r} was "
              f"said, {length - at:.2f}s before the end): {text!r}")
        if not partial:
            print("FAILED: it was not started while the user was still talking")
            ok = False
        if at >= length + 1.0:
            print("FAILED: it only started well after the user finished")
            ok = False
        if late > 1.2 and not instant:
            print(f"FAILED: it started {late:.2f}s after {word!r}; expected within 1.2s")
            ok = False
        print(f"talk keys released for clicking: {bool(released)}")
        ok = ok and bool(released)
    for at, name in opened:
        print(f"opened {name!r} at {at:.2f}s into the clip ({length - at:+.2f}s before the end)")
    if real:
        print(f"reply: {replies[-1] if replies else '(none)'}")
        if not opened or opened[0][0] >= length:
            print("FAILED: the app was not opened while the user was still talking")
            ok = False
    for at, update in agent.updates:
        said = update.split("\n")[2] if update.count("\n") >= 2 else update
        print(f"  update at {at:.2f}s: {said[:110]}")
    controller.quit()
    print("PASSED" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
