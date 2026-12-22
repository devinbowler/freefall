"""Check always listening: hearing the name, ignoring everything else, and the mute key.

The spoken phrases are made with Windows' own text-to-speech and fed straight into the
app in place of the microphone: nothing is played aloud and the room is not recorded.
Claude is a stand-in; the speech model is the real one. Shows the caption briefly. Run:

    .venv\\Scripts\\python.exe tests\\test_wake.py
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import wave

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
from PySide6.QtWidgets import QApplication

import voicepilot.app as vp_app
from voicepilot import account, audio, config, theme, tools, wake
from voicepilot.app import IDLE, LISTENING, WORKING, Controller
from voicepilot.computer import Computer, Stopped
from voicepilot.config import Settings
from voicepilot.live import Heard

config.isolate_environment()
app = QApplication(sys.argv)
app.setQuitOnLastWindowClosed(False)
theme.apply(app)
account.check_async = lambda done=None: None
passed = 0
RATE = 16000


explain = None      # set once the app is running: what it was doing, for a failed check


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if not condition:
        if explain is not None:
            detail = f"{detail} || {explain()}"
        raise AssertionError(f"FAILED: {name} {detail}")
    passed += 1
    print(f"  ok  {name}")


def pump(seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def wait_until(condition, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return False


# ------------------------------------------------------------- the name in text

def test_name() -> None:
    print("the name, as the speech model writes it")
    addressed = {
        "Hey free fall, open Chrome and go to Gmail.": "open Chrome and go to Gmail.",
        "Oh hey freefall, can you open up my email?": "can you open up my email?",
        "Free fall, what is on my calendar today?": "what is on my calendar today?",
        "Okay free fall, draft a message to Sam about Friday.":
            "draft a message to Sam about Friday.",
        "Free fall stop.": "stop.",
        "Yo Free Fall, play some music on Spotify.": "play some music on Spotify.",
        "You'll free fall. Play some music on Spatifi.": "Play some music on Spatifi.",
        "Hayfree Fall": "",
        "Hey free fall.": "",
        "We were talking about lunch. Hey Freefall, open Chrome": "open Chrome",
        # heard from across a room
        "Hey pre-fall, open Chrome and go to Gmail.": "open Chrome and go to Gmail.",
        "Hey free ball, open Chrome and go to Gmail.": "open Chrome and go to Gmail.",
        "Freeball stop.": "stop.",
    }
    for text, request in addressed.items():
        found = wake.find(text)
        check(f"addressed: {text[:44]!r}", found is not None and found.kind == "start"
              and text[found.request_at:] == request and found.follows == bool(request),
              str(found))
    after = {
        "Open the calculator, free fall.": "Open the calculator, free fall.",
        "Open the calculator. Refall.": "Open the calculator. Refall.",
        "Lunch was fine. Read me the latest email, Freefall": "Read me the latest email, Freefall",
        "Can you open Chrome, Freefall, and go to Gmail": "Can you open Chrome, Freefall, and go to Gmail",
        "Read me the latest email, Tree Fall.": "Read me the latest email, Tree Fall.",
    }
    for text, request in after.items():
        found = wake.find(text)
        check(f"name after the request: {text[:40]!r}", found is not None
              and found.kind == "end" and text[found.request_at:] == request, str(found))
    for text in ("The stock market was in free fall again this morning.",
                 "I was telling Sam about free fall yesterday and he liked it.",
                 "I was telling Sam about free fall",
                 "Put it in free fall mode",
                 "Can you pass me the salt? I think dinner is nearly ready.",
                 "A tree fell in the forest.", "Three falls later he gave up.",
                 "Pay pre-fall.", ""):
        check(f"not addressed: {text[:44]!r}", wake.find(text) is None)
    check("\"stop\" alone is a stop", wake.is_stop("Stop.") and wake.is_stop("stop it")
          and wake.is_stop("Never mind.") and not wake.is_stop("I can't stop")
          and not wake.is_stop("stop the video and go back")
          and wake.is_stop("I think dinner is nearly ready. Stop.")
          and not wake.is_stop("Stop. I think dinner is nearly ready."))
    check("a noise heard as a word is not worth judging, a one-word request is",
          not wake.worth_judging("Yeah.") and not wake.worth_judging("Uh") and not
          wake.worth_judging("Okay, so, um") and not wake.worth_judging("Paul.")
          and wake.worth_judging("Undo.") and wake.worth_judging("Next")
          and wake.worth_judging("Now make it bigger") and not wake.worth_judging(""))
    check("a thank-you is a goodbye, with or without the name",
          wake.is_goodbye("Thanks, Freefall.") and wake.is_goodbye("Thank you.")
          and wake.is_goodbye("Thanks. Free fall.") and not wake.is_goodbye("Thanks for the file, Sam"))
    check("Claude's \"not for me\" is recognised", wake.not_for_me("[not for me]")
          and wake.not_for_me("Not for me.") and not wake.not_for_me("Done.")
          and not wake.not_for_me("That is not for me to decide."))
    heard = Heard("Hey free fall, open Chrome", "", [" He", "y", " f", "ree", " f", "all", ",",
                                                     " open", " Ch", "rome"],
                  [0.0, 0.16, 0.32, 0.4, 0.64, 0.8, 0.96, 1.12, 1.36, 1.52])
    found = wake.find(heard.text)
    check("the request's first word is timed, so listening can begin there",
          heard.cut_after(found.request_at) == ("Hey free fall,", 1.12))


def test_vad() -> None:
    print("is anyone speaking?")
    vad = wake.Vad()
    now = [100.0]

    def feed(level: float, seconds: float) -> list[str]:
        events = []
        for _ in range(int(seconds / 0.0625)):
            now[0] += 0.0625
            event = vad.feed(level, now[0])
            if event:
                events.append(event)
        return events

    check("a quiet room is not speech", feed(0.0001, 3.0) == [] and not vad.speaking)
    check("the noise floor follows the room", abs(vad.floor - 0.0001) < 1e-6
          and vad.speech_level == wake.Vad.MIN_SPEECH)
    check("a quiet voice from across the room counts", feed(0.004, 1.0) == ["start"]
          and vad.speaking)
    check("it is read for the name soon, then often", not vad.read_due(vad.onset + 0.5, 0.0)
          and vad.read_due(vad.onset + 0.8, 0.0)
          and not vad.read_due(vad.onset + 1.2, vad.onset + 0.8)
          and vad.read_due(vad.onset + 1.5, vad.onset + 0.8))
    feed(0.004, 4.0)
    check("and less often when the talking goes on",
          not vad.read_due(now[0], now[0] - 1.5) and vad.read_due(now[0], now[0] - 2.3))
    check("a short pause between words is not the end", feed(0.0001, 0.3) == [])
    feed(0.004, 0.5)
    check("a longer one is", feed(0.0001, 1.0) == ["end"] and not vad.speaking)
    check("a look reads only the burst of speech it is in", abs(
        vad.window(vad.onset + 1.0, 3.0) - 1.4) < 1e-6 and vad.window(vad.onset + 9, 3.0) == 3.0)
    feed(0.004, 0.5)
    check("it can read back across a pause, when the one before ended only a breath ago",
          vad.gap < 1.5 and vad.after_a_breath()
          and abs(vad.joined_window(vad.onset + 0.5) - (0.9 + vad.gap + 3.0)) < 1e-6
          and vad.joined_window(vad.onset + 60) == wake.JOIN_LONGEST
          and abs(vad.window(vad.onset + 0.5, 3.0) - 0.9) < 1e-6)
    feed(0.0001, 1.0)
    loud = wake.Vad()
    for step in range(120):
        loud.feed(0.006, 200 + step * 0.0625)             # a fan: steady, and not speech
    check("steady noise raises the bar instead of counting as speech",
          loud.speech_level > 0.015 and loud.feed(0.008, 300.0) is None)
    busy = wake.Vad()
    for step in range(400):                 # half a minute of talk, with gaps between words
        busy.feed(0.0001 if step % 7 == 0 else 0.05, 400 + step * 0.0625)
    check("minutes of talk do not raise the bar: the gaps still show the room",
          busy.floor < 0.001 and busy.speech_level < 0.005, f"{busy.floor}")
    vad.reset()
    check("reset forgets the room", vad.floor == wake.Vad.DEFAULT_FLOOR)


# --------------------------------------------------------------- the microphone

class DummyStream:
    def stop(self) -> None:
        pass

    def close(self) -> None:
        pass


def fake_open(self) -> None:
    with self._lock:
        self._stream = DummyStream()
        self._rate = RATE


def push(recorder, samples: np.ndarray) -> None:
    for at in range(0, len(samples), 160):
        block = samples[at:at + 160]
        recorder._callback(block.reshape(-1, 1), len(block), None, None)


def test_recorder() -> None:
    print("the always-open microphone")
    real_open = audio.Recorder._open
    audio.Recorder._open = fake_open
    try:
        levels: list[float] = []
        recorder = audio.Recorder()
        recorder.on_ambient = levels.append
        check("off until asked", not recorder.always and recorder._stream is None)
        recorder.set_always(True)
        check("always listening opens the microphone", wait_until(
            lambda: recorder._stream is not None, 2) and recorder.always)
        ramp = np.arange(RATE * 30, dtype=np.float32) / (RATE * 30)       # 30 s, rising
        push(recorder, ramp[: RATE])
        time.sleep(0.08)                    # levels are reported about 16 times a second
        push(recorder, ramp[RATE: RATE * 25])
        samples, rate = recorder.ambient(3.0)
        check("the last seconds can be read", rate == RATE and len(samples) == RATE * 3
              and abs(samples[-1] - ramp[RATE * 25 - 1]) < 1e-6)
        samples, _ = recorder.ambient(60.0)
        kept = audio.AMBIENT_SECONDS
        check("only the last twenty seconds or so are kept",
              RATE * (kept - 0.1) <= len(samples) <= RATE * (kept + 0.1), f"{len(samples)}")
        check("the room's level is reported as it goes", len(levels) >= 2
              and any(0.02 < level < 0.05 for level in levels), str(levels))
        recorder.start(keep=2.0)
        push(recorder, ramp[RATE * 25: RATE * 26])
        got, _ = recorder.snapshot()
        check("a recording can begin with what was just said",
              len(got) == RATE * 3 and abs(got[0] - ramp[RATE * 23]) < 1e-4
              and abs(got[-1] - ramp[RATE * 26 - 1]) < 1e-6, f"{len(got)}")
        check("nothing is read for the name while recording", len(recorder.ambient(5.0)[0]) == 0)
        recorder.cancel()
        push(recorder, ramp[: RATE])
        check("afterwards it listens on, starting clean", recorder._stream is not None
              and len(recorder.ambient(60.0)[0]) == RATE)
        recorder.set_always(False)
        recorder.close()
        check("muting closes the microphone", recorder._stream is None and not recorder.always)
    finally:
        audio.Recorder._open = real_open


# ---------------------------------------------------------------------- speech

PHRASES = {
    "calendar": "Hey Freefall, what is on my calendar today?",
    "salt": "Can you pass me the salt? I think dinner is nearly ready.",
    "market": "The stock market was in free fall again this morning.",
    "email": "Read me the latest email, Freefall.",
    "name": "Hey Freefall.",
    "stop": "Stop.",
    "weather": "Freefall, search for the weather in Atlanta.",
    "read": "Read me the latest email.",
    "justname": "Freefall.",
    "bigger": "Now make the title a bit bigger.",
    "thanks": "Thanks, Freefall.",
}


def make_speech() -> dict[str, np.ndarray]:
    """Each phrase as 16 kHz audio, spoken by Windows' built-in voice."""
    folder = tempfile.mkdtemp(prefix="vp-speech-")
    lines = ["Add-Type -AssemblyName System.Speech",
             "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer"]
    for key, text in PHRASES.items():
        path = os.path.join(folder, key + ".wav")
        lines += [f"$s.SetOutputToWaveFile('{path}')", f"$s.Speak('{text}')"]
    lines.append("$s.Dispose()")
    subprocess.run(["powershell", "-NoProfile", "-Command", "; ".join(lines)], check=True,
                   capture_output=True, timeout=120,
                   creationflags=subprocess.CREATE_NO_WINDOW)
    speech = {}
    for key in PHRASES:
        with wave.open(os.path.join(folder, key + ".wav"), "rb") as clip:
            rate = clip.getframerate()
            data = np.frombuffer(clip.readframes(clip.getnframes()), dtype="<i2")
        data = data.astype(np.float32) / 32768.0
        positions = np.arange(0, len(data), rate / RATE)
        speech[key] = np.interp(positions, np.arange(len(data)), data).astype(np.float32)
    return speech


class Room(threading.Thread):
    """Stands in for the microphone: feeds the app silence, or whatever is "said"."""

    def __init__(self, recorder) -> None:
        super().__init__(name="room", daemon=True)
        self.recorder = recorder
        self.rng = np.random.default_rng(1)
        self.pending = np.zeros(0, dtype=np.float32)
        self.lock = threading.Lock()
        self.running = True

    def say(self, samples: np.ndarray, level: float = 1.0) -> float:
        with self.lock:
            self.pending = np.concatenate([self.pending, samples * level])
        return len(samples) / RATE

    def quiet(self) -> bool:
        with self.lock:
            return len(self.pending) == 0

    def run(self) -> None:
        next_at = time.perf_counter()
        while self.running:
            block = self.rng.normal(0, 0.0001, 160).astype(np.float32)
            with self.lock:
                if len(self.pending):
                    part, self.pending = self.pending[:160], self.pending[160:]
                    block[:len(part)] += part
            if self.recorder._stream is not None:          # a closed microphone hears nothing
                self.recorder._callback(block.reshape(-1, 1), 160, None, None)
            next_at += 0.01
            time.sleep(max(0.0, next_at - time.perf_counter()))


class FakeClaude:
    kind = "plan"

    def __init__(self) -> None:
        self.spent = 0.0
        self.requests: list[str] = []       # one per thing asked (the first words of it)
        self.followups: list[str] = []      # the rest, when it was started mid-sentence
        self.heard: list[str] = []          # how the app said each one was come by
        self.heard_as = ""
        self.mode = "reply"
        self.status = None
        self.executor = tools.Executor(Computer(), lambda action, details: True)

    def said(self, index: int = -1) -> str:
        """Everything Claude was given for request ``index``, in lower case."""
        update = self.executor.take_update() or ""
        return " ".join([self.requests[index], *self.followups, update]).lower()

    def run(self, text: str, stop_event: threading.Event, typed: bool = False,
            partial: bool = False, continuing: bool = False) -> str:
        if continuing:
            self.followups.append(text)
        else:
            self.requests.append(text)
            self.heard.append(self.heard_as)
            self.followups = []
        self.status("Looking")
        if self.mode == "long":
            while not stop_event.wait(0.02):
                pass
            raise Stopped()
        return wake.NOT_FOR_ME if self.mode == "not for me" else "Here you go."

    def reset(self) -> None:
        pass

    def interrupt(self) -> None:
        pass

    def prewarm(self) -> None:
        pass

    def close(self) -> None:
        pass

    def usage_note(self) -> str:
        return ""


class Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def test_app(speech: dict[str, np.ndarray]) -> None:
    print("the app, always listening (stand-in for Claude, real speech model)")
    saved: list[bool] = []
    vp_app.connected = lambda settings: True
    vp_app.load_settings = lambda: Settings(sounds=False, listen_mode="always",
                                            hotkey=[0x11, 0x10], connection="api")
    vp_app.save_settings = lambda settings: saved.append(settings.muted)
    audio.Recorder._open = fake_open
    wake.WAIT_AFTER_NAME = 2.0
    lines = Lines()
    logging.getLogger("voicepilot").addHandler(lines)
    logging.getLogger("voicepilot").setLevel(logging.INFO)

    controller = Controller(app)
    # The judge of follow-ups, standing in for the small model: yes to talk about the
    # title, no to everything else. What it is asked is kept, to check what leaves the PC.
    judged: list[str] = []

    def decide(prompt: str) -> bool:
        latest = prompt.split("Latest, heard just now")[1]
        judged.append(latest)
        return "title" in latest.lower()

    controller.judge.available = lambda: True
    controller.judge.decide = decide
    controller.judge._get_client = lambda: None
    reads: list[str] = []           # every look for the name, as text (kept by the test only)
    controller.bridge.wake_read.connect(lambda number, text, heard: reads.append(text))
    claude = FakeClaude()
    claude.status = controller.worker._status
    controller.worker.agent = claude
    room = Room(controller.recorder)
    controller.start()
    room.start()
    check("the speech model loads", wait_until(lambda: controller.ready, 60)
          and not controller.speech_problem, controller.speech_problem)
    pump(0.3)
    check("it says how to use it", controller.overlay._text
          == "Ready. Say “Hey Freefall” and what you want.")
    check("the microphone is open from the start", controller.recorder.always
          and controller.recorder._stream is not None)

    def said(key: str, level: float = 1.0, after: float = 2.2) -> None:
        seconds = room.say(speech[key], level)
        pump(seconds + after)

    def heard_words(*words: str) -> bool:
        text = " ".join(lines.lines).lower()
        return any(word in text for word in words)

    def doing() -> str:
        return (f"state {controller.state}, attentive {controller._attentive()}, rejections "
                f"{controller.rejections}, speaking {controller.vad.speaking}, floor "
                f"{controller.vad.floor:.5f}, looks {reads[-6:]}, log {lines.lines[-10:]}")

    global explain
    explain = doing

    # Talk that is not for it.
    caption = controller.overlay._text
    said("salt")
    check("talk in the room starts nothing", claude.requests == [] and controller.state == IDLE
          and controller.overlay._text in (caption, ""))
    said("bigger")
    check("nor does a request without its name, before it has been spoken to",
          claude.requests == [] and judged == [] and not controller._attentive())
    said("market")
    check("nor does \"free fall\" in the middle of a sentence", claude.requests == []
          and controller.state == IDLE)
    check("and none of it is written to the log", not heard_words("salt", "dinner", "stock",
                                                                  "market"))

    # Its name, then a request.
    began = time.perf_counter()
    seconds = room.say(speech["calendar"])
    check("its name starts it listening", wait_until(lambda: controller.state == LISTENING, 6))
    noticed = time.perf_counter() - began
    check("the request reaches Claude", wait_until(lambda: len(claude.requests) == 1, 20),
          str(lines.lines[-6:]))
    request = claude.requests[0]
    print(f"      noticed {noticed:.1f}s into a {seconds:.1f}s sentence; Claude was given: "
          f"{request!r}")
    check("with what was asked, and nothing from before it", "calendar" in request.lower()
          and "salt" not in request.lower() and "market" not in request.lower(), request)
    check("without the name in front", not request.lower().lstrip().startswith(("hey", "free")),
          request)
    check("and the reply is shown", wait_until(
        lambda: controller.state == IDLE and controller.overlay._text == "Here you go.", 8),
        controller.overlay._text)

    # The same from across the room: a tenth as loud.
    room.say(speech["weather"], level=0.08)
    check("a quiet voice from across the room starts it too",
          wait_until(lambda: len(claude.requests) == 2, 14))
    wait_until(lambda: controller.state == IDLE and room.quiet(), 10)
    pump(0.5)
    check("and the whole request gets through", "weather" in claude.said()
          and "atlanta" in claude.said(), claude.said())

    # The name at the end.
    room.say(speech["email"])
    check("the name can come after the request",
          wait_until(lambda: len(claude.requests) == 3, 14),
          f"looks: {reads[-6:]} log: {lines.lines[-5:]}")
    wait_until(lambda: controller.state == IDLE and room.quiet(), 10)
    pump(0.5)
    check("and then the request is the sentence it ended", "latest email" in claude.said(),
          claude.said())

    # ... even after a pause: "read me the latest email", a breath, "Freefall".
    room.say(np.concatenate([speech["read"], np.zeros(int(RATE * 0.9), dtype=np.float32),
                             speech["justname"]]))
    check("the name can come after a pause, too",
          wait_until(lambda: len(claude.requests) == 4, 16),
          f"looks: {reads[-6:]} log: {lines.lines[-5:]}")
    wait_until(lambda: controller.state == IDLE and room.quiet(), 10)
    pump(0.5)
    check("and the request before the pause is what it acts on",
          "latest email" in claude.said(), claude.said())

    # The name and nothing else.
    room.say(speech["name"])
    check("the name alone makes it listen", wait_until(lambda: controller.state == LISTENING, 6))
    check("and it gives up quietly when nothing follows",
          wait_until(lambda: controller.state == IDLE, 8) and len(claude.requests) == 4
          and not controller.overlay.showing, controller.overlay._text)

    # Claude decides it was not a request.
    claude.mode = "not for me"
    room.say(speech["calendar"])
    check("when Claude says it was not for it, nothing is shown",
          wait_until(lambda: len(claude.requests) == 5, 12)
          and wait_until(lambda: controller.state == IDLE, 8)
          and wait_until(lambda: not controller.overlay.showing, 3),
          controller.overlay._text)

    # "Stop", while it works.
    claude.mode = "long"
    room.say(speech["calendar"])
    check("a long task is under way", wait_until(
        lambda: len(claude.requests) == 6 and controller.state == WORKING, 14))
    pump(1.0)
    room.say(speech["salt"])
    pump(len(speech["salt"]) / RATE + 1.5)
    check("room talk does not interrupt it", controller.state == WORKING)
    room.say(speech["stop"])
    check("\"stop\" does, without the name", wait_until(lambda: controller.state == IDLE, 8)
          and controller.overlay._text == "Stopped.", controller.overlay._text)
    claude.mode = "reply"

    # The key mutes and unmutes.
    pump(1.0)
    controller._on_key_down()
    check("pressing the keys alone does nothing yet", not controller.settings.muted)
    controller._on_key_up()
    check("letting go mutes", controller.settings.muted and saved == [True]
          and "Muted" in controller.overlay._text)
    check("muted, the microphone is closed", wait_until(
        lambda: controller.recorder._stream is None, 2) and not controller.recorder.always)
    before = len(claude.requests)
    said("calendar")
    check("muted, even its name does nothing", len(claude.requests) == before
          and controller.state == IDLE)
    controller._on_key_down()
    controller._on_key_cancel()                   # Ctrl+Shift+T: some other shortcut
    controller._on_key_up()
    check("the keys as part of another shortcut do not unmute", controller.settings.muted)
    controller._on_key_down()
    controller._on_key_up()
    check("the key again unmutes", not controller.settings.muted and saved == [True, False]
          and wait_until(lambda: controller.recorder._stream is not None, 2))
    pump(0.6)
    room.say(speech["calendar"])
    check("and it hears its name again", wait_until(lambda: len(claude.requests) == before + 1,
                                                    14))
    wait_until(lambda: controller.state == IDLE, 8)
    controller._refresh_menu()
    check("and the menu offers the same switch", controller._mute_action.text() == "Mute"
          and controller._mute_action.isVisible() is not None
          and ("Freefall" in controller._hint_action.text()
               or "In conversation" in controller._hint_action.text()))

    # What it costs to listen.
    def cost(seconds: float) -> float:
        cpu, wall = time.process_time(), time.perf_counter()
        pump(seconds)
        return (time.process_time() - cpu) / (time.perf_counter() - wall)

    pump(1.5)
    silent = cost(4.0)
    room.say(np.concatenate([speech["salt"], speech["market"], speech["salt"]]))
    talking = cost(len(speech["salt"]) * 2 / RATE + len(speech["market"]) / RATE)
    print(f"      processor use: {silent * 100:.0f}% of one core in a quiet room, "
          f"{talking * 100:.0f}% while people are talking")
    check("a quiet room costs next to nothing", silent < 0.25, f"{silent:.2f}")
    pump(2.0)
    check("and all that talk started nothing", len(claude.requests) == before + 1)

    # A conversation: after an exchange, follow-ups need no name.
    wait_until(lambda: controller.state == IDLE and room.quiet(), 10)
    judged.clear()
    room.say(speech["calendar"])
    count = len(claude.requests)
    check("spoken to by name once more", wait_until(lambda: len(claude.requests) == count + 1, 14),
          f"state {controller.state} attentive {controller._attentive()} speaking "
          f"{controller.vad.speaking} floor {controller.vad.floor:.5f} looks {reads[-5:]} "
          f"log {lines.lines[-6:]}")
    wait_until(lambda: controller.state == IDLE and room.quiet(), 10)
    pump(0.6)
    check("after an exchange it stays attentive", controller._attentive()
          and judged == [])
    controller._refresh_menu()
    check("and says so", "In conversation" in controller._hint_action.text())
    room.say(speech["bigger"])
    check("a follow-up needs no name",
          wait_until(lambda: len(claude.requests) == count + 2, 14), f"judged: {judged}")
    wait_until(lambda: controller.state == IDLE and room.quiet(), 10)
    pump(0.5)
    check("Claude is given what was said", "title" in claude.said() and "bigger" in claude.said(),
          claude.said())
    check("and told it came without the name", claude.heard[-2:] == ["name", "followup"],
          str(claude.heard[-3:]))
    asked = len(judged)
    said("salt", after=2.8)
    check("talk to someone else is judged, and starts nothing",
          len(judged) > asked and len(claude.requests) == count + 2
          and controller.state == IDLE and 1 <= controller.rejections <= 2
          and controller._attentive(),
          f"{judged[asked:]} rejections {controller.rejections} attentive "
          f"{controller._attentive()} state {controller.state} looks {reads[-5:]} "
          f"log {lines.lines[-8:]}")
    check("what it was judged on is the thing just said",
          any(word in " ".join(judged[asked:]).lower() for word in ("salt", "dinner", "ready")),
          str(judged[asked:]))
    said("market", after=2.8)
    said("salt", after=2.8)
    check("after a few things in a row not meant for it, it waits for its name again",
          controller.rejections == 0 and not controller._attentive()
          and len(claude.requests) == count + 2, f"rejections {controller.rejections}")
    asked = len(judged)
    said("bigger", after=2.8)
    check("then even a request is not taken, or sent anywhere, without the name",
          len(judged) == asked and len(claude.requests) == count + 2)
    check("none of the talk to someone else was written to the log",
          not heard_words("salt", "dinner", "stock"))
    room.say(speech["calendar"])
    check("its name starts a conversation again",
          wait_until(lambda: len(claude.requests) == count + 3, 14))
    wait_until(lambda: controller.state == IDLE and room.quiet(), 10)
    pump(0.6)
    check("attentive once more", controller._attentive())
    said("thanks", after=2.8)
    check("a thank-you ends the conversation", not controller._attentive()
          and len(claude.requests) == count + 3)
    controller.settings.follow_ups = False
    room.say(speech["calendar"])
    wait_until(lambda: len(claude.requests) == count + 4, 14)
    wait_until(lambda: controller.state == IDLE and room.quiet(), 10)
    pump(0.6)
    check("follow-ups can be switched off: then the name is always needed",
          not controller._attentive())
    controller.settings.follow_ups = True
    before = len(claude.requests)

    # Back to holding a key.
    hold = Settings(sounds=False, listen_mode="hold", hotkey=[0x11, 0x10], connection="api")
    controller._apply_settings(hold)
    check("switching to the key stops the listening", not controller.recorder.always
          and controller.overlay._text
          == "Saved. Tap Ctrl+Shift and speak, or hold it while you speak.",
          controller.overlay._text)
    looks = len(reads)
    said("calendar")
    check("then its name does nothing, and nothing said in the room is read",
          len(claude.requests) == before and len(reads) == looks)
    check("the room is only measured, so that quiet and speech can be told apart in it",
          controller.vad.floor != wake.Vad.DEFAULT_FLOOR or controller.vad.speaking is not None)
    controller._on_key_down()
    check("and the key is a talk key again", controller.state == LISTENING)
    controller._on_escape()
    room.running = False
    room.join(1.0)
    controller.quit()
    pump(0.3)
    logging.getLogger("voicepilot").removeHandler(lines)


if __name__ == "__main__":
    test_name()
    test_vad()
    test_recorder()
    print("making the spoken phrases (Windows text-to-speech)")
    test_app(make_speech())
    print(f"\nALL PASSED ({passed} checks)")
