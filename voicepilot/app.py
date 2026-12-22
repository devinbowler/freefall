"""The tray app: ties the microphone, speech-to-text, Claude and the caption together.

Two ways of listening (Settings, General): **always**, where the microphone stays open
and a request starts when the assistant's name is heard (wake.py) and the key only
mutes and unmutes it; or **hold**, where it listens while the talk key is held. Either
way, once it is listening, everything below is the same.

Threads:

* the Qt main thread owns every window and all of the state below;
* the keyboard hook and the audio callback run on their own threads and only emit signals;
* one worker thread does the slow things in order: speech-to-text, then the Claude loop.

A request is a :class:`Job` with its own stop flag. Stopping (Esc, moving the mouse,
or speaking a new request over an old one) sets the flag and bumps ``job_id`` so that
anything the old job still reports is ignored.
"""
from __future__ import annotations

import atexit
import collections
import ctypes
import dataclasses
import faulthandler
import logging
import logging.handlers
import os
import queue
import sys
import threading
import time
import wave
import winsound

import numpy as np
from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from . import APP_NAME, __version__, account, memory, stt, theme, uia, wake, winapps
from .agent import AgentError
from .audio import Recorder, is_silent
from .computer import Computer, Stopped
from .config import (ASSETS_DIR, DATA_DIR, LOG_PATH, Settings, has_api_credentials,
                     isolate_environment, load_settings, save_settings)
from .hotkeys import HotkeyListener, combo_text
from .judge import ATTENTIVE_SECONDS, MAX_REJECTIONS, Judge
from . import fastpath, live
from .live import (READ_EVERY, SETTLE_AGE, SLOW_READ, SLOW_READ_AFTER, WINDOW_MAX, Ears,
                   actionable, adds_to, agreed_command, agreed_prefix, followup_text,
                   settled_command, update_text)
from .overlay import AgentCursor, CommandBar, ConfirmDialog, Overlay, state_icon, write_ico
from .plan_agent import make_agent
from .settings_ui import SettingsDialog

log = logging.getLogger("voicepilot.app")

IDLE, LISTENING, TRANSCRIBING, WORKING = "idle", "listening", "transcribing", "working"
TAP_SECONDS = 0.35            # a press shorter than this switches to hands-free listening
SPEECH_LEVEL, QUIET_LEVEL = 0.02, 0.008
QUIET_SECONDS = 1.6           # hands-free: this much quiet after speech ends the request
# ... unless the words heard up to the quiet say more about whether they have finished:
DONE_SECONDS = 0.8            # a finished sentence: they are done
PAUSE_SECONDS = 1.3           # words, but no full stop: probably done
HANGING_SECONDS = 3.5         # "...and could you draw like": they are thinking, wait
NO_SPEECH_SECONDS = 12.0      # hands-free: give up if nothing is said
# After the name: a request is over when its words have stopped changing for this long
# (for rooms that never go quiet enough for the pause above to be noticed).
WORDS_SETTLED_SECONDS = 2.6
HOOK_REFRESH_MS = 5 * 60 * 1000
MEMORY_CHECK_MS = 20 * 1000   # how often to see whether the speech model should be put away
# A talk key made only of Ctrl/Shift/Alt/Win is also the start of other shortcuts
# (Ctrl+Shift+arrow selects text). Listening starts at once, but is only shown and
# sounded this long after the press, or at a tap's release: by then another key would
# have followed, and the bar does not flash at every shortcut.
ANNOUNCE_MS = 150
FULL_FINAL_SECONDS = 8.0      # requests up to this long are read whole at the end


def connected(settings: Settings) -> bool:
    """Is there a way to reach Claude? (For a plan this is the last known sign-in state;
    when it has not been checked yet we assume yes and let the request itself say no.)"""
    if settings.connection == "api":
        return has_api_credentials()
    status = account.cached()
    return status is None or status.signed_in


def connect_hint(settings: Settings) -> str:
    return ("Add your Anthropic API key in Settings first." if settings.connection == "api"
            else "Sign in to Claude in Settings first.")


@dataclasses.dataclass
class Job:
    kind: str = "run"                     # "run", "reset" or "reconnect"
    id: int = 0
    stop: threading.Event = dataclasses.field(default_factory=threading.Event)
    text: str = ""
    samples: np.ndarray | None = None
    rate: int = 16000
    typed: bool = False
    # Started while the user was still speaking (see live.py):
    early: bool = False
    final: threading.Event = dataclasses.field(default_factory=threading.Event)
    final_text: str = ""          # everything said, once the user stopped
    latest: str = ""              # the newest words heard so far
    latest_finished: bool = False
    told: str = ""                # the newest words handed to the model
    started: bool = False
    done: list = dataclasses.field(default_factory=list)   # what was done instantly, said
    hands: object = None          # fastpath.Hands doing the instant actions
    heard: str = ""               # by the always-on microphone: "name" or "followup"
    redirect: str | None = None   # the user corrected themselves: the whole request now
    halt: bool = False            # ...but what they want instead is not surely said yet
    attempt: threading.Event | None = None   # stops the current try (not the whole job)


class Bridge(QObject):
    """Signals carry everything from other threads onto the Qt thread."""
    key_down = Signal()
    key_up = Signal()
    key_cancel = Signal()
    escape = Signal()
    typing_ok = Signal(int)         # the keyboard is not in a password box (utterance)
    key_typed = Signal(str)         # a key typed after a tap, kept from the app in front
    mic_ready = Signal()
    mic_level = Signal(float)
    mic_error = Signal(str)
    startup = Signal(str)                  # progress caption while the speech model loads
    ready = Signal(str)                    # "" on success, otherwise what went wrong
    heard = Signal(int, str)               # job id, the request as understood
    status = Signal(int, str)              # job id, what is happening now
    finished = Signal(int, str, str, bool)   # job id, kind, text, open settings?
    confirm = Signal(int, int, str, str)   # job id, prompt token, action, details
    plan = Signal(object)                  # the Claude plan sign-in, checked at start-up
    pointer = Signal(str)                  # the assistant pressed the mouse ("click")
    partial = Signal(int, str, object)     # utterance, what has been said so far, live.Heard
    final = Signal(int, str, object)       # utterance, everything said (user has stopped)
    fast_done = Signal(int, str)           # utterance, an instant action just done
    mic_ambient = Signal(float)            # always listening: how loud the room is now
    wake_read = Signal(int, str, object)   # read number, recent speech as text, live.Heard
    judged = Signal(int, object)           # ask number, was it meant for the assistant?


# ---------------------------------------------------------------------- worker

class Worker(threading.Thread):
    def __init__(self, bridge: Bridge, settings: Settings, computer: Computer) -> None:
        super().__init__(name="worker", daemon=True)
        self.bridge = bridge
        self.settings = settings
        self.computer = computer
        self.jobs: queue.Queue[Job | None] = queue.Queue()
        self.transcriber: stt.Transcriber | None = None
        self.agent = make_agent(settings, computer, self._confirm, self._status)
        self._job: Job | None = None
        self._answered = threading.Event()
        self._token = 0
        self._approved = False
        self._lock = threading.Lock()       # guards a job's words against the Qt thread

    def run(self) -> None:
        self._load_speech()
        while True:
            job = self.jobs.get()
            if job is None:
                return
            self._job = job
            try:
                self._do(job)
            except Exception:
                log.exception("job %d crashed", job.id)
                self.bridge.finished.emit(job.id, "error",
                                          "Something went wrong. The details are in the log.",
                                          False)
            finally:
                with self._lock:
                    self._job = None
                    executor = self._executor()
                    if executor is not None:
                        executor.clear_update()

    def _load_speech(self) -> None:
        winapps.APPS.refresh_async()
        threading.Thread(target=uia.warm_up, name="uia-warm", daemon=True).start()
        try:
            if not stt.model_ready():
                stt.download_model(lambda message, _fraction: self.bridge.startup.emit(message))
            self.bridge.startup.emit("Loading the speech model")
            self.transcriber = stt.Transcriber(min(self.settings.stt_threads, stt.BEST_THREADS))
        except Exception as err:
            log.exception("speech model unavailable")
            self.bridge.ready.emit(f"Speech recognition could not start: {err}")
        else:
            self.bridge.ready.emit("")

    def _do(self, job: Job) -> None:
        if job.kind == "reset":
            self.agent.reset()
            return
        if job.kind == "reconnect":           # the connection was changed in Settings
            old = self.agent
            self.agent = make_agent(self.settings, self.computer, self._confirm, self._status)
            old.close()
            if connected(self.settings):
                self.agent.prewarm()
            return
        if job.stop.is_set():
            return
        if job.early:
            self._do_early(job)
            return
        text = job.text
        if job.samples is not None:
            if self.transcriber is None:
                self.bridge.finished.emit(job.id, "error",
                                          "Speech recognition is not available. Use "
                                          "“Type a command” from the tray menu.", False)
                return
            text = self.transcriber.transcribe(job.samples, job.rate)
            if job.stop.is_set():
                return
            if not any(ch.isalnum() for ch in text):
                self.bridge.finished.emit(job.id, "empty", "I didn't catch that.", False)
                return
        text = text.strip()
        log.info("request %d%s: %s", job.id,
                 " (a follow-up, without its name)" if job.heard == "followup" else "", text)
        self.bridge.heard.emit(job.id, text)
        self.agent.heard_as = job.heard
        try:
            reply = self.agent.run(text, job.stop, typed=job.typed)
        except Stopped as stop:
            why = str(stop)
            self.bridge.finished.emit(job.id, "stopped",
                                      f"Stopped because {why}." if why else "Stopped.", False)
        except AgentError as err:
            self.bridge.finished.emit(job.id, "error", str(err), err.needs_settings)
        else:
            log.info("reply %d: %s", job.id, reply)
            self.bridge.finished.emit(job.id, "ignored" if wake.not_for_me(reply) else "done",
                                      reply, False)

    # A request started while the user is still speaking.

    def _executor(self):
        return getattr(self.agent, "executor", None)

    def _post(self, job: Job) -> None:
        """Hand the model the newest words, if they say more than it was told. (Locked.)"""
        executor = self._executor()
        if executor is not None and job.latest and adds_to(job.latest, job.told):
            executor.post_update(update_text(job.latest, job.latest_finished)
                                 + self._done_note(job))
            job.told = job.latest
            log.info("request %d update%s: %s", job.id,
                     " (final)" if job.latest_finished else "", job.latest)

    def update(self, job: Job, text: str, finished: bool, post: bool = True) -> None:
        """Newer words for ``job``. Called from the Qt thread. ``post=False`` records
        them without handing them over (a correction has already done that)."""
        with self._lock:
            if text:
                job.latest = text
            job.latest_finished = finished or job.latest_finished
            if finished:
                job.final_text = job.latest
            if not post:
                job.told = job.latest
            elif self._job is job and job.started:
                self._post(job)
        if finished:
            job.final.set()

    def redirect(self, job: Job, text: str, halt: bool = False) -> None:
        """The user corrected themselves: drop what is under way and start again on
        ``text`` (the whole request as it now stands), or with ``halt``, just stop and
        wait for what they say next. Called from the Qt thread."""
        with self._lock:
            job.redirect = text
            job.halt = halt
            job.latest = text
            job.told = text
            attempt = job.attempt
        if attempt is not None:
            attempt.set()
            self.agent.interrupt()

    def _wait_for_hands(self, job: Job) -> None:
        """Let the instant actions finish first, so Claude starts from where they left
        the screen and is told what they did."""
        if job.hands is not None and not job.hands.wait_idle(6.0):
            log.warning("request %d: instant actions still running; going ahead", job.id)

    @staticmethod
    def _done_note(job: Job) -> str:
        done = list(job.done)
        if not done:
            return ""
        return ("\n\n(Already done for you as the user spoke; do not do it again: "
                + "; ".join(done) + ".)")

    def _do_early(self, job: Job) -> None:
        self._wait_for_hands(job)
        with self._lock:
            executor = self._executor()
            if executor is not None:
                executor.clear_update()
            text, partial = job.text, True
            if job.final.is_set() and job.final_text:
                text, partial = job.final_text, False     # they finished before we began
            job.told = text
            job.started = True
            self._post(job)
        log.info("request %d (%s%s): %s", job.id,
                 "started while speaking" if partial else "spoken",
                 ", a follow-up without its name" if job.heard == "followup" else "", text)
        self.bridge.heard.emit(job.id, text)
        self.agent.heard_as = job.heard
        request, continuing = text + self._done_note(job), False
        reply = ""
        try:
            while True:
                attempt = threading.Event()
                with self._lock:
                    job.attempt = attempt
                    if job.redirect is not None:      # corrected before this try began
                        attempt.set()
                if job.stop.is_set():
                    return
                stopped: Stopped | None = None
                if not attempt.is_set():
                    try:
                        reply = self.agent.run(request, attempt, partial=partial,
                                               continuing=continuing)
                    except Stopped as stop:
                        stopped = stop
                if job.stop.is_set():
                    return
                with self._lock:
                    redirect, job.redirect = job.redirect, None
                    halt, job.halt = job.halt, False
                if redirect is None and stopped is not None:
                    raise stopped                     # the mouse was moved, ...
                if redirect is None:
                    # Done with what was said so far. Hear them out before finishing:
                    # what they said after it was started may still need doing.
                    waited = 0.0
                    while not job.final.wait(0.1) and job.redirect is None:
                        if job.stop.is_set():
                            return
                        waited += 0.1
                        if waited > 60:
                            log.warning("request %d: the final words never arrived", job.id)
                            break
                    if job.redirect is not None:
                        continue                      # corrected while waiting
                    executor = self._executor()
                    leftover = executor.take_update() if executor is not None else None
                    if leftover and not job.stop.is_set():
                        full = job.final_text or job.latest
                        log.info("request %d follow-up: %s", job.id, full)
                        request = followup_text(full) + self._done_note(job)
                        partial, continuing = False, True
                        attempt = threading.Event()
                        with self._lock:
                            job.attempt = attempt
                        if job.redirect is None:
                            reply = self.agent.run(request, attempt, continuing=True)
                            break
                        continue
                    break
                # A correction: start again on the corrected request.
                self._wait_for_hands(job)
                with self._lock:
                    job.told = redirect
                    executor = self._executor()
                    if executor is not None:
                        executor.clear_update()
                tail = fastpath.after_correction(redirect)
                if halt or not fastpath.meaningful(tail):
                    # "Stop" and nothing more (yet): wait for what they say next.
                    log.info("request %d: halted by the user", job.id)
                    while (not job.final.is_set() and job.redirect is None
                           and not job.stop.is_set()):
                        time.sleep(0.05)
                    if job.redirect is not None:
                        continue
                    final = job.final_text or redirect
                    if job.stop.is_set() or not fastpath.meaningful(
                            fastpath.after_correction(final)):
                        if not job.stop.is_set():
                            self.bridge.finished.emit(job.id, "stopped", "Stopped.", False)
                        return
                    redirect = final
                log.info("request %d corrected: %s", job.id, redirect)
                request = (f"{redirect}\n\n(The user corrected themselves while speaking. "
                           "Follow what they said after the correction and drop what it "
                           "replaces; stop anything you were doing for the old request.)"
                           + self._done_note(job))
                partial, continuing = not job.final.is_set(), True
        except Stopped as stop:
            why = str(stop)
            self.bridge.finished.emit(job.id, "stopped",
                                      f"Stopped because {why}." if why else "Stopped.", False)
        except AgentError as err:
            self.bridge.finished.emit(job.id, "error", str(err), err.needs_settings)
        else:
            log.info("reply %d: %s", job.id, reply)
            self.bridge.finished.emit(job.id, "ignored" if wake.not_for_me(reply) else "done",
                                      reply or "Done.", False)

    # Called by the agent, on this thread.

    def _status(self, text: str) -> None:
        job = self._job
        if job is not None:
            self.bridge.status.emit(job.id, text)

    def _confirm(self, action: str, details: str) -> bool:
        job = self._job
        if job is None or job.stop.is_set():
            return False
        self._token += 1
        token = self._token
        self._answered.clear()
        self._approved = False
        self.bridge.confirm.emit(job.id, token, action, details)
        while not self._answered.wait(0.1):
            if job.stop.is_set():
                return False
        return self._approved and self._token == token

    # Called from the Qt thread.

    def answer(self, token: int, approved: bool) -> None:
        if token == self._token:
            self._approved = approved
            self._answered.set()


# ---------------------------------------------------------------------- sounds

_TONES = {
    "start": [(880, 0.06)],
    "stop": [(660, 0.06)],
    "done": [(660, 0.07), (990, 0.09)],
    "error": [(440, 0.09), (330, 0.12)],
    "ask": [(784, 0.07), (0, 0.04), (784, 0.07)],
}


def _write_sounds(folder) -> dict[str, str]:
    folder.mkdir(parents=True, exist_ok=True)
    rate = 44100
    paths: dict[str, str] = {}
    for name, notes in _TONES.items():
        path = folder / f"{name}.wav"
        paths[name] = str(path)
        if path.is_file():
            continue
        parts = []
        for freq, seconds in notes:
            t = np.arange(int(rate * seconds)) / rate
            tone = np.sin(2 * np.pi * freq * t) * 0.16 if freq else np.zeros_like(t)
            fade = min(len(t) // 2, int(rate * 0.008))
            if fade:
                ramp = np.linspace(0.0, 1.0, fade)
                tone[:fade] *= ramp
                tone[-fade:] *= ramp[::-1]
            parts.append(tone)
        data = (np.concatenate(parts) * 32767).astype("<i2")
        with wave.open(str(path), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(rate)
            out.writeframes(data.tobytes())
    return paths


# ------------------------------------------------------------------ controller

class Controller(QObject):
    def __init__(self, app: QApplication) -> None:
        super().__init__()
        self.app = app
        self.settings = load_settings()
        theme.apply(app, self.settings.theme)
        app.styleHints().colorSchemeChanged.connect(
            lambda _scheme: theme.apply(self.app, self.settings.theme))
        self.state = IDLE
        self.ready = False
        self.speech_problem = ""
        self.startup_text = "Starting up"
        self.job: Job | None = None
        self.job_id = 0
        self.latched = False
        self.pressed_at = 0.0
        self.listen_started = 0.0
        self.heard_speech = False
        self.quiet_since: float | None = None
        self.heard_text = ""
        self.heard_at = 0.0
        self.utterance = 0                 # bumps with each listening session
        self.partial_text = ""             # what has been said so far, at the last pause
        self.partial_from = 0.0            # when the reading that gave those words began
        self.unannounced = False           # listening, but not yet shown or sounded
        self.typing = False                # the request is being typed, not spoken
        self._type_focus_tries = 0
        self.mic_ready_for = 0             # the utterance whose first audio has arrived
        self.last_loud = 0.0
        self.new_speech = 0.0              # seconds of speech since the last partial read
        self.level_at = 0.0
        self.last_read = 0.0               # when what had been said was last read
        # Instant actions (fastpath.py) for the current utterance:
        self.fast_actions: list = []       # queued from the phrases since the last correction
        self.fast_done: list[str] = []     # what has been done, in words (shared with Claude)
        self.cues_seen = 0                 # corrections already acted on
        self.correction_consumed = False   # did the last correction's first phrase open something?
        self.correction_bare = False       # the last correction had nothing after it (yet)
        self.correction_opened = False     # the last correction's app or site was opened
        self.anything_instant = False      # was anything opened instantly this utterance?
        self.final_for: int | None = None  # the utterance whose final reading is awaited
        # Words already acted on are not read again: readings start at commit_at seconds,
        # after the settled text commit_text (see live.Heard.cut_after).
        self.commit_text = ""
        self.commit_at = 0.0
        self.committed = 0                 # phrases settled that way
        self.readings: list[str] = []      # each different reading of this utterance
        # Always listening (wake.py):
        self.vad = wake.Vad()              # is anyone speaking, while nothing is recorded
        self.woken = False                 # did this utterance begin with the name?
        self.wake_seq = 0                  # numbers the reads made looking for the name
        self.wake_pending: tuple | None = None    # (number, when taken, seconds read)
        self.wake_read_at = 0.0
        self.wake_end_owed: tuple | None = None    # (burst, when it began): its last look is due
        self.heard_until = 0.0             # no look at the room reaches back before this
        self.words_changed_at = 0.0        # when the words heard so far last changed
        self._toggle_armed = False         # the mute key is down and still only that
        # A conversation (judge.py): for a while after an exchange, what is said without
        # the name may be a follow-up. Kept in memory only, and only for that while.
        self.attentive_until = 0.0
        self.rejections = 0                # things in a row judged not meant for it
        self.exchanges: collections.deque = collections.deque(maxlen=4)   # (when, asked, reply)
        self.overheard: collections.deque = collections.deque(maxlen=6)   # (when, said, taken)
        self.burst = 0                     # numbers the bursts of speech heard while idle
        self.judged_early = -1             # the burst whose first words were already judged
        self.judge_asks = 0
        self.judge_pending: dict[int, tuple] = {}
        self.last_judged = ""
        self.last_request = ""
        self.follow_up = False             # was this utterance taken without the name?
        self._settings_dialog: SettingsDialog | None = None
        self._confirm_dialog: ConfirmDialog | None = None
        self._command_bar: CommandBar | None = None
        self._confirm_token = 0
        try:
            self._sounds = _write_sounds(DATA_DIR / "sounds")
        except OSError as err:
            log.warning("could not prepare sounds: %s", err)
            self._sounds = {}

        self.bridge = Bridge()
        self.overlay = Overlay()
        if not self.overlay.capture_excluded:
            log.warning("could not hide the caption from screenshots on this Windows version")
        self.agent_cursor = AgentCursor()
        if not self.agent_cursor.capture_excluded:
            log.warning("could not hide the pointer badge from screenshots on this Windows "
                        "version")
        self.computer = Computer(max_edge=self.settings.screenshot_max_edge)
        self.computer.pace = self.settings.cursor_speed
        self.computer.on_pointer = self.bridge.pointer.emit
        self.recorder = Recorder(self.settings.mic_device, self.settings.mic_warm_seconds,
                                 on_ready=self.bridge.mic_ready.emit,
                                 on_level=self.bridge.mic_level.emit,
                                 on_error=self.bridge.mic_error.emit)
        self.hotkeys = HotkeyListener(self.settings.hotkey,
                                      on_down=self.bridge.key_down.emit,
                                      on_up=self.bridge.key_up.emit,
                                      on_cancel=self.bridge.key_cancel.emit,
                                      on_escape=self.bridge.escape.emit,
                                      escape_armed=self._escape_armed)
        self.worker = Worker(self.bridge, self.settings, self.computer)
        self.ears = Ears(lambda: self.worker.transcriber, self.bridge.partial.emit,
                         self.bridge.final.emit)
        # A second reader, for the looks at recent speech while waiting for the name.
        # What it reads is never logged or shown unless the name is in it.
        self.wake_ears = Ears(lambda: self.worker.transcriber, self.bridge.wake_read.emit,
                              lambda *_: None, quiet=True)
        self.recorder.on_ambient = self.bridge.mic_ambient.emit
        self.judge = Judge(self.bridge.judged.emit)
        self._attention_timer = QTimer(self)
        self._attention_timer.setSingleShot(True)
        self._attention_timer.timeout.connect(self._attention_lapsed)
        self.hands = fastpath.Hands(self.computer.action_lock, before=self._release_talk_keys,
                                    on_done=self.bridge.fast_done.emit)

        b = self.bridge
        b.key_down.connect(self._on_key_down)
        b.key_up.connect(self._on_key_up)
        b.key_cancel.connect(self._on_key_cancel)
        b.escape.connect(self._on_escape)
        b.typing_ok.connect(self._on_typing_ok)
        b.key_typed.connect(self._on_key_typed)
        b.mic_ready.connect(self._on_mic_ready)
        b.mic_level.connect(self._on_mic_level)
        b.mic_error.connect(self._on_mic_error)
        b.startup.connect(self._on_startup)
        b.ready.connect(self._on_ready)
        b.heard.connect(self._on_heard)
        b.status.connect(self._on_status)
        b.finished.connect(self._on_finished)
        b.confirm.connect(self._on_confirm)
        b.plan.connect(self._on_plan)
        b.pointer.connect(self._on_pointer)
        b.partial.connect(self._on_partial)
        b.final.connect(self._on_final)
        b.fast_done.connect(self._on_fast_done)
        b.mic_ambient.connect(self._on_ambient)
        b.wake_read.connect(self._on_wake_read)
        b.judged.connect(self._on_judged)

        self._build_tray()
        self._hook_timer = QTimer(self)
        self._hook_timer.setInterval(HOOK_REFRESH_MS)
        self._hook_timer.timeout.connect(self._refresh_hook)
        self._memory_timer = QTimer(self)
        self._memory_timer.setInterval(MEMORY_CHECK_MS)
        self._memory_timer.timeout.connect(self._mind_memory)
        self.last_active = time.monotonic()        # when it last listened or worked

    def start(self) -> None:
        self.hotkeys.start()
        self._hook_timer.start()
        self._memory_timer.start()
        self.worker.start()
        self.ears.start()
        self.wake_ears.start()
        self.judge.start()
        self.hands.start()
        self.overlay.show_message("busy", f"{APP_NAME} is starting")
        if self.settings.mic_warm_seconds < 0:
            self.recorder.reconfigure(self.settings.mic_device, self.settings.mic_warm_seconds)
        if self.settings.connection == "plan":
            account.check_async(self.bridge.plan.emit)      # takes a couple of seconds
        elif not connected(self.settings):
            QTimer.singleShot(600, lambda: self.open_settings(first_run=True))

    def _on_plan(self, status: account.Status) -> None:
        """The start-up check of the Claude plan sign-in has come back."""
        if self.settings.connection != "plan":
            return
        if status.signed_in:
            self._warm()
        else:
            self.open_settings(first_run=True)

    def _warm(self) -> None:
        """Have Claude Code running before the first request, if we are signed in."""
        status = account.cached()
        if self.settings.connection == "plan" and status is not None and status.signed_in:
            self.worker.agent.prewarm()

    # -- tray ----------------------------------------------------------------------

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(state_icon("idle"), self.app)
        menu = QMenu()
        theme.make_popup_rounded(menu)
        self._hint_action = QAction("", menu)
        self._hint_action.setEnabled(False)
        menu.addAction(self._hint_action)
        menu.addSeparator()
        self._mute_action = menu.addAction("Mute", self._toggle_mute)
        menu.addAction("Type a command…", self.type_command)
        self._stop_action = menu.addAction("Stop", lambda: self._on_escape())
        menu.addAction("New conversation", self.new_conversation)
        menu.addSeparator()
        menu.addAction("Settings…", self.open_settings)
        menu.addAction("Open the log", lambda: os.startfile(str(LOG_PATH)))
        self._spend_action = QAction("", menu)
        self._spend_action.setEnabled(False)
        menu.addAction(self._spend_action)
        menu.addSeparator()
        menu.addAction("Quit", self.quit)
        menu.aboutToShow.connect(self._refresh_menu)
        self._menu = menu
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_click)
        self._refresh_menu()
        self.tray.show()

    def _always(self) -> bool:
        """Listening all the time for the name (rather than while the key is held)?"""
        return self.settings.listen_mode == "always"

    def _hearing(self) -> bool:
        """Always listening, and able to right now."""
        return (self._always() and not self.settings.muted and self.ready
                and not self.speech_problem)

    def _hint(self) -> str:
        key = combo_text(self.settings.hotkey)
        if not self._always():
            return f"Tap {key} and speak, or hold it while you speak"
        if self.settings.muted:
            return f"Muted. Press {key} to listen again"
        if self._attentive():
            return "In conversation: just say what you want next"
        return f"Say “Hey {wake.NAME}” and what you want"

    def _refresh_menu(self) -> None:
        self._mute_action.setVisible(self._always())
        self._mute_action.setText("Unmute" if self.settings.muted else "Mute")
        self._hint_action.setText(self._hint() if self.ready else self.startup_text)
        self._stop_action.setEnabled(self.state != IDLE)
        self._spend_action.setText(self.worker.agent.usage_note())
        self.tray.setToolTip(f"{APP_NAME}: {self._hint().lower()}")

    def _on_tray_click(self, reason) -> None:
        if reason == QSystemTrayIcon.Trigger:
            self.open_settings()

    def _set_state(self, state: str) -> None:
        if state != LISTENING and not self.typing:
            self.hotkeys.stop_typing()      # only a tap that is still listening can be typed to
        if (state == LISTENING) != (self.state == LISTENING):
            # A recording is starting or has just ended. What was said up to now has
            # been dealt with: no look at the room may reach back into it (it would
            # hear the request, or the name, a second time).
            self.heard_until = time.monotonic()
            self.wake_end_owed = None
            self.wake_pending = None
            self.vad.speaking = False
        self.state = state
        icon = {IDLE: "idle", LISTENING: "listening"}.get(state, "busy")
        if state == IDLE and self._always() and self.settings.muted:
            icon = "muted"
        elif state == IDLE and self._attentive():
            icon = "attentive"
        self.tray.setIcon(state_icon(icon))
        self._sync_bar()
        # While the user is still talking, an assistant already at work waits for the
        # talk keys to be let go before clicking or typing (they would change what a
        # click or key press does). Otherwise a held modifier is only waited out briefly.
        self.computer.modifier_wait = 120.0 if state == LISTENING else 3.0
        self._sync_cursor()

    def _sync_bar(self) -> None:
        """The bar at the bottom of the screen: there once the app is ready, and showing
        at a glance whether it is muted or in conversation."""
        look = "idle"
        if self._always() and self.settings.muted:
            look = "muted"
        elif self._attentive():
            look = "attentive"
        self.overlay.set_resting(bool(self.ready and self.settings.show_bar), look)

    def _early_job(self) -> Job | None:
        job = self.job
        return job if job is not None and job.early else None

    def _sync_cursor(self) -> None:
        """Voice Pilot's pointer shows while it works, except while it waits for a yes/no
        (then the mouse is the user's)."""
        working = self.state == WORKING or (self.state == LISTENING
                                            and self._early_job() is not None)
        if working and self.settings.show_cursor and self._confirm_dialog is None:
            self.agent_cursor.start()
        else:
            self.agent_cursor.stop()

    def _on_pointer(self, kind: str) -> None:
        if kind == "click" and self.state in (WORKING, LISTENING):
            self.agent_cursor.pulse()

    def _play(self, name: str) -> None:
        path = self._sounds.get(name)
        if path and self.settings.sounds:
            try:
                winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC
                                   | winsound.SND_NODEFAULT)
            except RuntimeError:
                pass

    # -- start-up ------------------------------------------------------------------

    def _on_startup(self, message: str) -> None:
        self.startup_text = message
        if self.state == IDLE:
            self.overlay.show_message("busy", message)

    def _on_ready(self, problem: str) -> None:
        self.ready = True
        self.speech_problem = problem
        self._sync_bar()
        if problem:
            self.overlay.show_message("error", problem, 9000)
        elif self.state == IDLE:
            self.overlay.show_message("ok", f"Ready. {self._hint()}.", 4000)
        self._sync_listening()
        self._refresh_menu()

    # -- always listening ------------------------------------------------------------

    def _sync_listening(self) -> None:
        """Open or close the microphone to match the mode and the mute switch."""
        on = self._hearing()
        if on != self.recorder.always:
            self.recorder.set_always(on)
            self.vad.reset()
            self.wake_pending = None
        if not on and self._always() and self.state != LISTENING:
            self.recorder.close()          # muted means the microphone is really off
        self._set_state(self.state)        # the tray icon shows muted or not

    # -- a conversation: follow-ups without the name -----------------------------------

    def _attentive(self) -> bool:
        """In conversation: may what is said now, without the name, be meant for it?"""
        return self._hearing() and time.monotonic() < self.attentive_until

    def _attend(self) -> None:
        """It was just spoken to: stay attentive for a while."""
        if not (self._always() and self.settings.follow_ups
                and self.settings.connection == "api" and self.judge.available()):
            return
        self.attentive_until = time.monotonic() + ATTENTIVE_SECONDS
        self.rejections = 0
        self._attention_timer.start(int(ATTENTIVE_SECONDS * 1000) + 100)
        self._set_state(self.state)

    def _end_attention(self, why: str = "") -> None:
        if self.attentive_until:
            log.info("back to waiting for its name%s", f" ({why})" if why else "")
        self.attentive_until = 0.0
        self.rejections = 0
        self.overheard.clear()             # what was said to other people is forgotten
        self.judge_pending.clear()
        self._attention_timer.stop()
        self._set_state(self.state)

    def _attention_lapsed(self) -> None:
        if not self._attentive():
            self._end_attention("quiet for a while")

    @staticmethod
    def _this_burst(text: str, heard, length: float, spoken: float) -> str:
        """The part of a look that belongs to the burst of speech now under way (a look
        may reach back past a short pause, into what was said before it)."""
        begins = length - spoken - 0.5
        if begins <= 0.05 or heard is None or not heard.times:
            return text
        pieces = [piece for piece, at in zip(heard.tokens, heard.times) if at >= begins]
        return "".join(pieces).strip() or text

    def _consider_follow_up(self, text: str, final: bool, burst: int, onset: float) -> None:
        """Something was said without the name while in conversation. Ask the judge
        whether it was meant for the assistant: once early, on the first few words when
        they sound like a request, and once when the person has stopped."""
        words = wake._words(text)
        if final and wake.is_goodbye(text):
            self._end_attention("thanked")
            return
        if not wake.worth_judging(text):
            return                          # a noise the speech model heard a word in
        if final:
            if text == self.last_judged:
                return
        elif burst == self.judged_early or len(words) < 4 or not actionable(text):
            return
        else:
            self.judged_early = burst
        self.last_judged = text
        self.judge_asks += 1
        self.judge_pending[self.judge_asks] = (burst, final, text, onset)
        now = time.monotonic()
        self.judge.ask(self.judge_asks, text, not final,
                       [(now - when, asked, reply) for when, asked, reply in self.exchanges],
                       [(now - when, said, taken) for when, said, taken in self.overheard])

    def _on_judged(self, number: int, verdict) -> None:
        asked = self.judge_pending.pop(number, None)
        if asked is None or verdict is None:
            return
        burst, final, text, onset = asked
        if not self._attentive() or self.state != IDLE:
            return
        if not verdict:
            if final:
                self.overheard.append((time.monotonic(), text, False))
                self.rejections += 1
                if self.rejections >= MAX_REJECTIONS:
                    self._end_attention("the talk is with someone else")
            return
        self.overheard.append((time.monotonic(), text, True))
        if final or burst != self.burst:
            # They have finished: what was heard is the request.
            log.info("a follow-up, taken without its name")
            self._submit_spoken(text)
        else:
            # Still speaking: listen on from where they began, as after the name.
            log.info("a follow-up, taken without its name (still being said)")
            self.vad.speaking = False
            self.wake_pending = None
            self._start_listening(keep=time.monotonic() - onset + 0.4, said_already=True,
                                  follow_up=True)

    def _submit_spoken(self, text: str) -> None:
        """A request already heard in full (a follow-up judged after they stopped)."""
        self.utterance += 1                # anything still being read is stale now
        self.woken = self.follow_up = True
        self.vad.speaking = False
        self.wake_pending = None
        self._play("start")
        self._set_state(TRANSCRIBING)
        self._submit(Job(text=text, heard="followup"))

    def _toggle_mute(self) -> None:
        self._set_muted(not self.settings.muted)

    def _set_muted(self, muted: bool) -> None:
        self.settings.muted = muted
        try:
            save_settings(self.settings)
        except OSError as err:
            log.warning("could not save the mute setting: %s", err)
        log.info("muted" if muted else "listening for its name again")
        if muted:
            self._end_attention("muted")
        if muted and self.state == LISTENING:
            self._cancel_listening()
        self._sync_listening()
        self._refresh_menu()
        self._play("stop" if muted else "start")
        if self.state == IDLE:
            key = combo_text(self.settings.hotkey)
            if muted:
                self.overlay.show_message("info", f"Muted. Press {key} to listen again.", 3000)
            elif not self.ready:
                self.overlay.show_message("busy", f"{self.startup_text}. One moment.", 2500)
            else:
                self.overlay.show_message("ok", f"Listening. {self._hint()}.", 3000)

    def _on_ambient(self, level: float) -> None:
        """The room's loudness, several times a second, while nothing is being recorded.
        When someone is speaking, have the last few seconds read for the name."""
        if not self._always():
            # With the talk key nothing is read: the room's level is only learned, so
            # that "quiet" and "speaking" are judged against this room and microphone.
            if self.state != LISTENING:
                self.vad.feed(level, time.monotonic())
            return
        if not self._hearing() or self.state == LISTENING:
            return
        now = time.monotonic()
        event = self.vad.feed(level, now)
        if event == "start":
            self.wake_read_at = 0.0
            self.burst += 1
        elif event == "end":
            # One last look is owed, at everything just said. It keeps its own account
            # of the burst, in case the next one begins before the reader is free.
            self.wake_end_owed = (self.burst, self.vad.onset)
        if not self.wake_end_owed and not self.vad.read_due(now, self.wake_read_at):
            return
        if self.worker.transcriber is None or not self.wake_ears.idle():
            return                          # (an owed last look waits for the reader)
        owed, self.wake_end_owed = self.wake_end_owed, None
        final = owed is not None
        burst, onset = owed if final else (self.burst, self.vad.onset)
        longest = wake.END_WINDOW_SECONDS if final else wake.WINDOW_SECONDS
        seconds = min(now - onset + 0.4, longest)
        if self._attentive() and self.state == IDLE:
            # In conversation, all of this burst of speech: without the name, the whole
            # of it is what may be a request.
            longest = wake.FOLLOW_UP_SECONDS if final else wake.FOLLOW_UP_EARLY_SECONDS
            seconds = max(seconds, min(now - onset + 0.4, longest))
        seconds = min(seconds, now - self.heard_until)
        samples, rate = self.recorder.ambient(seconds)
        if samples.size < 0.4 * rate:
            return
        self.wake_seq += 1
        self.wake_read_at = now
        self.wake_pending = (self.wake_seq, now, samples.size / rate, final, burst, onset,
                             None)
        self.wake_ears.hear(self.wake_seq, samples, rate, final=False)

    def _on_wake_read(self, number: int, text: str, heard=None) -> None:
        pending = self.wake_pending
        if (pending is None or number != pending[0] or not self._hearing()
                or self.state == LISTENING or not text):
            return
        found = wake.find(text)
        _, taken_at, length, final, burst, onset, alone = pending
        if alone is not None:
            # This was the look back across a pause, made because the name was said on
            # its own. If the request turns out to have come before the pause, that is
            # the request; otherwise the name alone stands.
            if found is None or found.kind != "end":
                found, keep, since = alone
                self._wake(found, keep + (time.monotonic() - since))
                return
        if found is None:
            # Its name was not said. While at work it still obeys "stop"; in
            # conversation, this may be a follow-up (the judge decides).
            if self.state in (TRANSCRIBING, WORKING):
                if wake.is_stop(text):
                    log.info("told to stop")
                    self._stop_job(announce=True)
                    self._attend()          # "no, do this instead" may well follow
            elif self._attentive():
                said = self._this_burst(text, heard, length, taken_at - onset)
                self._consider_follow_up(said, final, burst, onset)
            return
        if (found.kind == "start" and not found.follows and self._attentive()
                and wake.is_goodbye(self._this_burst(text, heard, length, taken_at - onset))):
            self._end_attention("thanked")      # "Thanks, Freefall."
            return
        # When, in the audio that was read, the request begins.
        begins = 0.0
        if found.request_at > 0 and heard is not None and heard.times:
            cut = heard.cut_after(found.request_at)
            if cut is not None:
                begins = max(cut[1] - 0.05, 0.0)      # the first word after the name
            else:
                # The name is the last thing said so far: begin where it ends (its last
                # piece began at times[-1]; the rest of the word is still in the air).
                begins = min(max(heard.times[-1] + 0.5, length - 0.2), length)
        keep = max(length - begins, 0.0) + (time.monotonic() - taken_at)
        if (found.kind == "start" and not found.follows and alone is None
                and self.vad.after_a_breath() and self.state == IDLE):
            # Its name, alone, a breath after something else was said: that may have
            # been the request ("open the calculator ... Freefall"). Look back first.
            now = time.monotonic()
            samples, rate = self.recorder.ambient(min(self.vad.joined_window(now),
                                                      now - self.heard_until))
            if samples.size >= 0.4 * rate:
                self.wake_seq += 1
                self.wake_pending = (self.wake_seq, now, samples.size / rate, final, burst,
                                     onset, (found, keep, now))
                self.wake_ears.hear(self.wake_seq, samples, rate, final=False)
                return
        self._wake(found, keep)

    def _wake(self, found, keep: float) -> None:
        """The name was heard: listen from the request on (``keep`` seconds ago), as if
        the talk key had been pressed just then and will be let go when they stop."""
        log.info("heard its name (%s, %.1fs ago)",
                 "then the request" if found.kind == "start" else "after the request", keep)
        if not connected(self.settings):
            self.overlay.show_message("error", connect_hint(self.settings), 5000)
            return
        if self.state in (TRANSCRIBING, WORKING):
            self._stop_job(announce=False)          # talking over it: the new request wins
        self.vad.speaking = False
        self.wake_pending = None
        self._start_listening(keep=keep, said_already=found.follows or found.kind == "end")
        self.judge.warm()                  # follow-ups may come: have the judge ready

    # -- talk key ------------------------------------------------------------------

    def _escape_armed(self) -> bool:
        """Runs on the keyboard hook thread: should Esc be ours right now?"""
        return self.state != IDLE or self.hotkeys.taking_typing

    def _on_key_down(self) -> None:
        if self._always():
            # The key mutes and unmutes. A combination with an ordinary key in it acts
            # at once; one made only of Ctrl/Shift/Alt/Win acts when let go, unless
            # another key was pressed meanwhile (then it was some other shortcut).
            self._toggle_armed = self.hotkeys.modifier_only
            if not self.hotkeys.modifier_only:
                self._toggle_mute()
            return
        if self.state == LISTENING:
            if self.latched:
                self._finish_listening()
            return
        if not self.ready:
            self.overlay.show_message("busy", f"{self.startup_text}. One moment.", 2500)
            return
        if self.speech_problem:
            self.overlay.show_message("error", self.speech_problem, 6000)
            return
        if not connected(self.settings):
            self.overlay.show_message("error", connect_hint(self.settings), 5000)
            self.open_settings(first_run=True)
            return
        if self.state in (TRANSCRIBING, WORKING):
            self._stop_job(announce=False)          # talking over it: the new request wins
        transcriber = self.worker.transcriber
        if transcriber is not None and hasattr(transcriber, "warm"):
            transcriber.warm()          # put away to save memory? load it while they speak
        self._start_listening(quiet=self.hotkeys.modifier_only)

    def _start_listening(self, keep: float | None = None, said_already: bool = False,
                         follow_up: bool = False, quiet: bool = False) -> None:
        """Begin an utterance. ``keep``: woken by the name (or, in conversation, taken
        as a ``follow_up`` without it), with the last ``keep`` seconds already said
        (``said_already``: and words in them); it ends when they stop. ``quiet``: do
        not show or sound it yet (see ANNOUNCE_MS)."""
        self.woken = keep is not None
        self.follow_up = follow_up
        self.latched = self.woken
        self.heard_speech = self.woken and said_already
        self.quiet_since = None
        self.words_changed_at = time.monotonic()
        self.utterance += 1
        self.partial_text = ""
        self.partial_from = 0.0
        self.last_loud = 0.0
        self.new_speech = 0.0
        self.level_at = 0.0
        self.last_read = 0.0
        self.fast_actions = []
        self.fast_done = self.hands.done_for(self.utterance)
        self.cues_seen = 0
        self.correction_consumed = False
        self.correction_bare = False
        self.correction_opened = False
        self.anything_instant = False
        self.final_for = None
        self.commit_text = ""
        self.commit_at = 0.0
        self.committed = 0
        self.readings: list[str] = []
        self.hands.new_utterance()
        self.listen_started = time.monotonic()
        self.pressed_at = self.listen_started - (keep or 0.0)
        self._set_state(LISTENING)
        self.recorder.start(keep) if self.woken else self.recorder.start()
        if self.woken and not self.heard_speech:
            # Recognising the name took a moment: the request may already have been
            # said, and be sitting in the audio kept from just after the name.
            samples, rate = self.recorder.snapshot()
            after = samples[int(0.3 * rate):]
            window = max(int(0.05 * rate), 1)
            usable = after[: after.size - after.size % window]
            if usable.size and float(np.sqrt(np.mean(usable.reshape(-1, window) ** 2,
                                                     axis=1)).max()) >= self._speech_level():
                self.heard_speech = True
        self.unannounced = quiet
        if quiet:
            QTimer.singleShot(ANNOUNCE_MS, lambda number=self.utterance: self._announce(number))
        else:
            self.overlay.show_message("listening", "Listening")

    def _announce(self, utterance: int | None = None) -> None:
        """Show and sound a start of listening that was held back for a moment."""
        if (self.state != LISTENING or not self.unannounced
                or (utterance is not None and utterance != self.utterance)):
            return
        self.unannounced = False
        self.overlay.show_message("listening", "Listening")
        if self.mic_ready_for == self.utterance:
            self._play("start")

    def _on_mic_ready(self) -> None:
        if self.state == LISTENING:
            self.mic_ready_for = self.utterance
            if not self.unannounced:
                self._play("start")

    def _on_key_up(self) -> None:
        if self._always():
            if self._toggle_armed:
                self._toggle_armed = False
                self._toggle_mute()
            return
        if self.state != LISTENING or self.latched:
            return
        if time.monotonic() - self.pressed_at < TAP_SECONDS:
            # A tap: keep listening, and stop when they do (or at a second tap).
            self._announce()
            self.latched = True
            self.listen_started = time.monotonic()
            self.overlay.show_message("listening", "Listening, or just type")
            self._watch_typing()
        else:
            self._finish_listening()

    # -- typing instead of talking ---------------------------------------------------

    def _watch_typing(self) -> None:
        """After a tap: if what comes next is typing rather than speech, it is the
        request. (Not when the keyboard is in a password box: those keys are nobody's
        business, and would show in plain sight.)"""
        number = self.utterance

        def check() -> None:
            try:
                secret = uia.focused_is_password(0.4)
            except Exception:
                secret = False
            if not secret:
                self.bridge.typing_ok.emit(number)

        threading.Thread(target=check, name="typing-check", daemon=True).start()

    def _on_typing_ok(self, number: int) -> None:
        if (number == self.utterance and self.state == LISTENING and self.latched
                and not self.woken and not self.typing and self._early_job() is None
                and not fastpath.meaningful(self.partial_text)):
            self.hotkeys.watch_typing(self.bridge.key_typed.emit)

    def _on_key_typed(self, text: str) -> None:
        """A key typed after a tap (it was kept from the app that had the keyboard)."""
        if not self.typing:
            if self.state != LISTENING:
                self.hotkeys.stop_typing()
                return
            # The first character: from listening to a text box, where the bar is.
            self.typing = True
            self._cancel_listening()
            self.overlay.hide_now()
            if self._command_bar is None:
                self._command_bar = CommandBar()
                self._command_bar.submitted.connect(self._on_typed)
                self._command_bar.dismissed.connect(self._end_typing)
            self._command_bar.present(low=True)
            self._type_focus_tries = 0
            QTimer.singleShot(0, self._give_box_the_keyboard)
        if self._command_bar is not None:
            self._command_bar.feed(text)

    def _give_box_the_keyboard(self) -> None:
        """Bring the text box to the front. Until it is, the hook goes on handing us
        what is typed; once it is, the keys reach it by themselves."""
        bar = self._command_bar
        if not self.typing or bar is None or not bar.isVisible():
            return
        hwnd = int(bar.winId())
        if self._type_focus_tries == 0:
            try:
                winapps.focus(hwnd)
            except Exception as err:
                log.debug("could not focus the text box: %s", err)
        if ctypes.windll.user32.GetForegroundWindow() == hwnd:
            bar.activateWindow()
            bar.input.setFocus()
            self.hotkeys.stop_typing()
            return
        self._type_focus_tries += 1
        if self._type_focus_tries < 40:
            QTimer.singleShot(25, self._give_box_the_keyboard)

    def _end_typing(self) -> None:
        self.typing = False
        self.hotkeys.stop_typing()

    def _on_key_cancel(self) -> None:
        # The talk keys turned out to be the start of some other shortcut.
        self._toggle_armed = False
        if self._always():
            return
        if self.state == LISTENING and not self.latched:
            self._cancel_listening()
            self.overlay.hide_now()

    def _cancel_listening(self) -> None:
        """Drop the utterance, and anything already started from it."""
        self.recorder.cancel()
        self.hands.cancel()
        self.final_for = None
        if self.job is not None:
            self._stop_job(announce=False)
        self._set_state(IDLE)

    def _on_mic_level(self, rms: float) -> None:
        if self.state != LISTENING:
            return
        self.overlay.set_level(rms)
        self._track_pauses(rms)
        if not self.latched:
            return
        now = time.monotonic()
        if rms >= self._speech_level():
            self.heard_speech = True
            self.quiet_since = None
        elif rms <= self._quiet_level():
            if self.quiet_since is None:
                self.quiet_since = now
            elif self.heard_speech and now - self.quiet_since >= self._quiet_needed():
                self._finish_listening()
                return
        # (Words that mean something: the speech model can hear an "okay" in silence.)
        words = fastpath.meaningful(self.partial_text)
        settled = WORDS_SETTLED_SECONDS if not live.left_hanging(self.partial_text) \
            else max(WORDS_SETTLED_SECONDS, HANGING_SECONDS + 0.5)
        if self.woken:
            if not words and now - self.listen_started >= wake.WAIT_AFTER_NAME:
                self._cancel_listening()        # the name, and then nothing: never mind
                self.overlay.hide_now()
            elif (words and now - self.listen_started >= settled
                  and now - self.words_changed_at >= settled):
                self._finish_listening()        # a noisy room: the words have stopped
            return
        if (words and now - self.listen_started >= settled
                and now - self.words_changed_at >= settled):
            self._finish_listening()            # a noisy room: the words have stopped
            return
        if not self.heard_speech and now - self.listen_started >= NO_SPEECH_SECONDS:
            self._cancel_listening()
            self.overlay.show_message("info", "I didn't hear anything.", 2500)

    def _quiet_needed(self) -> float:
        """How long a silence ends a hands-free request. It depends on what was said up
        to it: a finished sentence needs little, one left hanging ("...and could you
        draw like") gets time to think. Until the words up to the silence have been
        read, the plain rule holds."""
        if self.quiet_since is None or self.partial_from < self.quiet_since:
            return QUIET_SECONDS
        text = self.partial_text.strip()
        if live.left_hanging(text):
            return HANGING_SECONDS
        if text[-1:] in ".?!" and fastpath.meaningful(text):
            return DONE_SECONDS
        return PAUSE_SECONDS if text else QUIET_SECONDS

    def _speech_level(self) -> float:
        """How loud counts as speech, measured against the room: well above its
        background when woken by name (they may be across it); with the talk key the
        user is at the microphone, so the bar is higher, but never above what a normal
        voice reaches and never so low that a quiet room's hiss counts."""
        if self.woken:
            return self.vad.speech_level
        # (In a room louder than a normal voice's usual bar, the room sets it.)
        return max(min(self.vad.speech_level * 4.0, SPEECH_LEVEL), self.vad.speech_level, 0.004)

    def _quiet_level(self) -> float:
        if self.woken or self.vad.speech_level >= SPEECH_LEVEL:
            return self.vad.quiet_level
        return self._speech_level() * (QUIET_LEVEL / SPEECH_LEVEL)

    def _track_pauses(self, rms: float) -> None:
        """Read what has been said so far: often, until a command has been started on;
        then at pauses, or every UPDATE_EVERY seconds, to pass newer words on."""
        now = time.monotonic()
        step = min(now - self.level_at, 0.2) if self.level_at else 0.0
        self.level_at = now
        if rms >= self._speech_level():
            self.last_loud = now
            self.new_speech += step
        if self.worker.transcriber is None or not self.ears.idle():
            return
        # Read often all the time: a correction ("no, sorry, ...") must be caught as
        # quickly as a command. Only a long stretch with nothing to act on slows it.
        talked = now - self.pressed_at
        slow = talked >= SLOW_READ_AFTER and self._early_job() is None \
            and not self.anything_instant
        due = talked >= READ_EVERY and now - self.last_read >= (SLOW_READ if slow
                                                                 else READ_EVERY)
        if not due:
            return
        samples, rate = self.recorder.snapshot()
        if samples.size < (self.commit_at + 0.3) * rate:
            return
        self.last_read = now
        self.new_speech = 0.0
        self.ears.hear(self.utterance, samples, rate, final=False, start=self.commit_at,
                       prefix=self.commit_text)

    def _on_partial(self, utterance: int, text: str, heard=None) -> None:
        if utterance != self.utterance or self.state != LISTENING or not text:
            return
        if self.woken and not self.heard_speech:
            return      # nothing said since the name: the speech model is hearing things
        previous, self.partial_text = self.partial_text, text
        self.partial_from = self.last_read
        if text != previous:
            self.words_changed_at = time.monotonic()
        log.info("heard so far, %.1fs in: %s", time.monotonic() - self.pressed_at, text)
        self._announce()
        if fastpath.meaningful(text):
            self.hotkeys.stop_typing()      # they are speaking: keys are for their own app
        shown = text if len(text) <= 80 else "…" + text[-79:]
        self.overlay.show_message("listening", f"“{shown}”")
        if not self.readings or self.readings[-1] != text:
            self.readings.append(text)
        self._consider(text, previous, final=False)
        self._settle_read_words(text, previous, heard)

    def _settle_read_words(self, text: str, previous: str, heard) -> None:
        """Words already acted on, or read the same twice and at least SETTLE_AGE old,
        need not be read again: later readings start after them, so each reading stays
        short (and quick) however long the user talks."""
        if heard is None or not heard.times:
            return
        cut = None
        acted = len(self.fast_actions)
        if not self.cues_seen and self._early_job() is None and acted > self.committed:
            end = fastpath.clause_end(text, acted)
            cut = heard.cut_after(end) if end is not None else None
            if cut is not None:
                self.committed = acted
        if cut is None and self.cues_seen:
            # After a correction only what follows it matters for acting: read from the
            # correction on ("No, sorry, ..."), whatever came before it.
            start = fastpath.first_cue_start(text, len(self.commit_text))
            found = heard.cut_after(start) if start < len(text) else None
            if found is not None and found[0] and fastpath.corrections(found[0]) \
                    < fastpath.corrections(text):
                cut = found
        if cut is None and previous:
            end = agreed_prefix(previous, text)
            found = heard.cut_after(end) if end else None
            if found is not None and found[1] <= heard.times[-1] - SETTLE_AGE:
                cut = found
        if cut is None and heard.times[-1] - self.commit_at > WINDOW_MAX:
            # The speech model keeps rewording older words (so readings never agree):
            # take them as read, so each reading stays short. Keep the last few seconds.
            keep_from = heard.times[-1] - WINDOW_MAX / 2
            for start in heard.times:
                if start >= keep_from:
                    index = heard.times.index(start)
                    position = len(heard.prefix) + (1 if heard.prefix else 0) + len(
                        "".join(heard.tokens[:index]).lstrip())
                    found = heard.cut_after(position)
                    if found is not None:
                        cut = found
                    break
        if cut is not None and cut[1] > self.commit_at + 0.2:
            self.commit_text, self.commit_at = cut
            log.info("settled up to %.2fs: %s", self.commit_at, self.commit_text)

    def _on_final(self, utterance: int, text: str, heard=None) -> None:
        if utterance != self.utterance or self.final_for != utterance:
            return
        self.final_for = None
        previous = self.partial_text
        full = (text or previous).strip()
        log.info("heard in full: %s", full)
        if not any(ch.isalnum() for ch in full) and self._early_job() is None:
            if self.anything_instant:
                self._finish_instant()
            else:
                self._set_state(IDLE)
                if self.woken:
                    self.overlay.hide_now()         # its name and nothing else: let it go
                else:
                    self.overlay.show_message("info", "I didn't catch that.", 2500)
            return
        self.partial_text = full
        self.heard_text = full if len(full) <= 70 else full[:69] + "…"
        self._consider(full, previous, final=True)

    # -- acting on what has been said so far ----------------------------------------

    def _consider(self, text: str, previous: str, final: bool) -> None:
        """Act on a reading of the speech: open what has been named, apply corrections,
        and start Claude on whatever needs more than opening something."""
        job = self._early_job()
        cues = fastpath.corrections(text)
        if cues > self.cues_seen and (final or self._correction_settled(previous, text, cues)):
            self.cues_seen = cues
            self._correct(text, final, final or self._tail_settled(previous, text))
            return
        if self.cues_seen and not self.correction_opened and self._correction_grew(previous,
                                                                                text, final):
            self._correct(text, final, True)  # what they want instead has now been said
            return
        segment = self._segment(text)
        if job is not None:
            # Claude is at work (maybe on a first part that was misheard): an app or
            # site named at the start still opens at once, and Claude is told.
            self._queue_instant(self._instant_actions(segment, previous, final))
            self.worker.update(job, text, finished=final)
            return
        prior_segment = self._segment(previous) if previous else ""
        browser = self._browser_named()
        reading = fastpath.read(segment, browser)
        prior = fastpath.read(prior_segment, browser) if prior_segment else None
        self._queue_instant(self._instant_actions(segment, previous, final))
        rest = reading.rest
        if rest:
            if final:
                if fastpath.meaningful(rest) or not self.anything_instant:
                    self._start_claude(text, final=True)
                else:
                    self._finish_instant()
            elif agreed_command(prior.rest if prior else "", rest):
                self._start_claude(text, final=False)
        elif final:
            self._finish_instant()

    def _instant_actions(self, segment: str, previous: str, final: bool) -> list:
        """The apps and sites named in the leading "open X" phrases, surely said."""
        browser = self._browser_named()
        reading = fastpath.read(segment, browser)
        prior_segment = self._segment(previous) if previous else ""
        prior = fastpath.read(prior_segment, browser) if prior_segment else None
        actions = list(reading.actions)
        if reading.last is not None and (final or self._same_next(prior, len(actions),
                                                                   reading.last)):
            actions.append(reading.last)      # read twice the same, or the user has stopped
        return actions

    def _browser_named(self) -> bool:
        """Has a browser been opened in this utterance? ("Open Edge and go to Outlook"
        then means Outlook in Edge.)"""
        return any(fastpath.is_browser(a) for a in self.fast_actions)

    def _segment(self, text: str) -> str:
        """The words since the last correction (all of them when there is none), less
        the phrase the correction already acted on."""
        if not self.cues_seen:
            return text
        tail = fastpath.after_correction(text)
        return fastpath.drop_first_clause(tail) if self.correction_consumed else tail

    @staticmethod
    def _same_next(prior, index: int, action) -> bool:
        if prior is None:
            return False
        seen = prior.actions + ([prior.last] if prior.last is not None else [])
        return (len(seen) > index and seen[index].kind == action.kind
                and seen[index].target == action.target)

    def _correction_grew(self, previous: str, text: str, final: bool) -> bool:
        """After "no, sorry" the rest may come a reading or two later ("...go to the
        desktop app"). Act on it once it is surely said and either names something to
        open or follows a bare "no" (so far nothing to act on)."""
        tail = fastpath.after_correction(text)
        if not fastpath.meaningful(tail):
            return False
        if not (final or self._tail_settled(previous, text)):
            return False
        if self.correction_bare:
            return True
        return self._correction_target(text, tail) is not None

    @staticmethod
    def _tail_settled(previous: str, text: str) -> bool:
        """Are the words after the correction surely said (not a word half-heard)?"""
        tail = fastpath.after_correction(text)
        if not fastpath.meaningful(tail):
            return False
        prior = fastpath.after_correction(previous) if previous else ""
        return (bool(fastpath.drop_first_clause(tail))
                or (bool(prior) and fastpath._norm(prior) == fastpath._norm(tail))
                or settled_command(prior, tail))

    def _correction_target(self, text: str, tail: str):
        # What is being corrected: this reading, then earlier ones (a name can be heard
        # right once and differently later: "Claude Code", then "claw code").
        earlier = [r[:fastpath.last_cue_start(r)] for r in self.readings[-6:]]
        before = ". ".join([*earlier, text[:fastpath.last_cue_start(text)]])
        return fastpath.correction_action(tail, before)

    @staticmethod
    def _correction_settled(previous: str, text: str, cues: int) -> bool:
        """A correction counts once words follow it, or two readings agree on it."""
        if previous and fastpath.corrections(previous) >= cues:
            return True
        return bool(fastpath.meaningful(fastpath.after_correction(text)))

    def _queue_instant(self, actions: list) -> None:
        for index, action in enumerate(actions):
            if index < len(self.fast_actions):
                continue
            self.fast_actions.append(action)
            self.anything_instant = True
            log.info("instant, %.1fs in: %s (heard %r)", time.monotonic() - self.pressed_at,
                     action.label(), action.said)
            self.hands.queue(action, self.utterance)

    def _correct(self, text: str, final: bool, sure: bool = True) -> None:
        """The user corrected themselves: drop what is under way, open what they now
        named, and start (or restart) Claude on the corrected request if there is more.
        Not ``sure`` of the words after the correction yet: only stop, and wait."""
        tail = fastpath.after_correction(text) if sure else ""
        action = self._correction_target(text, tail) if tail else None
        self.correction_bare = not fastpath.meaningful(tail)
        self.correction_opened = action is not None
        log.info("correction, %.1fs in: now %r (%s)", time.monotonic() - self.pressed_at,
                 tail, action.label() if action else "for Claude")
        self.hands.cancel()                   # instant actions not yet done are dropped
        self.fast_actions = []
        self.correction_consumed = action is not None
        if action is not None:
            self.anything_instant = True
            self.hands.queue(action, self.utterance)
        job = self._early_job()
        if job is not None:
            self.worker.redirect(job, text, halt=self.correction_bare)
            if final:
                self.worker.update(job, text, finished=True, post=False)
            return
        rest = fastpath.drop_first_clause(tail) if action is not None else tail
        if fastpath.meaningful(rest) and (final or actionable(rest)):
            self._start_claude(text, final)
        elif final:
            self._finish_instant(halted=not fastpath.meaningful(tail))

    def _start_claude(self, text: str, final: bool) -> None:
        if not connected(self.settings):
            if final:
                self._set_state(IDLE)
                self.overlay.show_message("error", connect_hint(self.settings), 5000)
            return
        job = Job(text=text, early=True, done=self.fast_done, hands=self.hands,
                  heard="followup" if self.follow_up else "name" if self.woken else "")
        if final:
            job.final_text = job.latest = text
            job.latest_finished = True
            job.final.set()
        self._submit(job)
        if not final:
            self._release_talk_keys()
            log.info("started while speaking, %.1fs in", time.monotonic() - self.pressed_at)
        self._sync_cursor()

    def _release_talk_keys(self) -> None:
        """Still holding the talk key? Tell Windows its Ctrl/Shift are up, so the
        assistant's clicks and typing are not turned into shortcuts. Any thread."""
        if self.state == LISTENING and not self.latched:
            if self.hotkeys.release_modifiers():
                log.info("talk keys released for the assistant")

    def _on_fast_done(self, utterance: int, label: str) -> None:
        if utterance != self.utterance:
            return
        if self.state == LISTENING:
            self.overlay.show_message("listening", label[0].upper() + label[1:])

    def _finish_instant(self, halted: bool = False) -> None:
        """Everything said was opened instantly: report it once it is done (no Claude)."""
        utterance = self.utterance
        started = time.monotonic()
        self._set_state(WORKING)
        self.overlay.show_message("busy", "Opening…")

        def check() -> None:
            if self.utterance != utterance or self.state != WORKING or self.job is not None:
                return
            if not self.hands.wait_idle(0) and time.monotonic() - started < 10:
                QTimer.singleShot(40, check)
                return
            self._set_state(IDLE)
            done = list(self.fast_done)
            if halted and not done:
                self.overlay.show_message("info", "Stopped.", 1500)
            elif not self.anything_instant:
                if self.woken:
                    self.overlay.hide_now()         # its name and nothing to do: let it go
                else:
                    self.overlay.show_message("info", "I didn't catch that.", 2500)
            elif done:
                text = "; ".join(done)
                self.overlay.show_message("ok", text[0].upper() + text[1:] + ".", 3500)
                self._play("done")
            else:
                self.overlay.show_message("error", "I couldn't open that.", 4000)
                self._play("error")

        check()

    def _on_mic_error(self, message: str) -> None:
        if self.state == LISTENING:
            self._cancel_listening()
        self.overlay.show_message("error", f"Microphone problem: {message}", 7000)
        self._play("error")

    def _finish_listening(self) -> None:
        # (Ended by quiet, there is no tail of a last word to wait for.)
        samples, rate = self.recorder.stop(tail=not self.latched)
        job = self._early_job()
        heard_words = any(ch.isalnum() for ch in self.partial_text)
        if job is None and not self.anything_instant and not heard_words \
                and is_silent(samples, rate):
            self._set_state(IDLE)
            if self.woken:
                self.overlay.hide_now()
            else:
                self.overlay.show_message("info", "I didn't hear anything.", 2500)
            return
        # Read the whole thing; what it means is decided in _consider, as for every reading.
        self._play("stop")
        self._set_state(WORKING if job is not None else TRANSCRIBING)
        said = self.partial_text
        self.heard_text = said if len(said) <= 70 else said[:69] + "…"
        self.heard_at = time.monotonic()
        self.overlay.show_message("busy", f"“{self.heard_text}”" if said else "Transcribing")
        self.final_for = self.utterance
        if samples.size <= FULL_FINAL_SECONDS * rate:
            # The last reading is of everything, from the start: read on its own, the
            # end of a sentence loses the words before it ("chess.com in Chrome" came
            # out as "Shift.car within primer"). Half a second, on a short request.
            self.ears.hear(self.utterance, samples, rate, final=True)
        else:
            self.ears.hear(self.utterance, samples, rate, final=True, start=self.commit_at,
                           prefix=self.commit_text)

    # -- jobs ----------------------------------------------------------------------

    def _submit(self, job: Job) -> None:
        self.job_id += 1
        job.id = self.job_id
        self.job = job
        self.worker.jobs.put(job)

    def _stop_job(self, announce: bool) -> None:
        job, self.job = self.job, None
        self.hands.cancel()
        self.final_for = None
        if job is not None:
            job.stop.set()
            if job.attempt is not None:
                job.attempt.set()
            self.worker.agent.interrupt()
        self.job_id += 1              # whatever the old job still reports is ignored
        self._close_confirm()
        self._set_state(IDLE)
        if announce:
            self.overlay.show_message("info", "Stopped.", 1500)

    def _on_escape(self) -> None:
        if self.typing:
            # The text box did not have the keyboard yet, so Esc came to us: put it away.
            bar = self._command_bar
            self._end_typing()
            if bar is not None and bar.isVisible():
                bar.hide()
            return
        if self.state == LISTENING:
            self._cancel_listening()
            self.overlay.show_message("info", "Cancelled.", 1200)
        elif self.state in (TRANSCRIBING, WORKING):
            self._stop_job(announce=True)

    def _on_heard(self, job_id: int, text: str) -> None:
        if job_id == self.job_id:
            self.last_request = text
        if job_id != self.job_id or self.state == LISTENING:
            return          # started while the user is still talking: keep listening
        self._set_state(WORKING)
        self.heard_text = text if len(text) <= 70 else text[:69] + "…"
        self.heard_at = time.monotonic()
        self.overlay.show_message("busy", f"“{self.heard_text}”")

    def _on_status(self, job_id: int, text: str) -> None:
        if job_id != self.job_id or self._confirm_dialog is not None:
            return
        if self.state == LISTENING:          # working while the user is still talking
            self.overlay.show_message("listening", f"{text}…")
            return
        if self.state != WORKING:
            return
        caption = f"{text}…"
        if time.monotonic() - self.heard_at < 2.5:      # keep what was heard visible a moment
            caption = f"“{self.heard_text}”  ·  {caption}"
        self.overlay.show_message("busy", caption)

    def _on_finished(self, job_id: int, kind: str, text: str, needs_settings: bool) -> None:
        if job_id != self.job_id:
            return
        self.job = None
        if self.state == LISTENING:            # it ended (failed) while they were still talking
            self.recorder.cancel()
        self._close_confirm()
        self._set_state(IDLE)
        if kind == "ignored":
            log.info("that was not for it; nothing done")
            self.overlay.hide_now()
            self.rejections += 1
            if self.rejections >= MAX_REJECTIONS:
                self._end_attention("the talk is with someone else")
        elif kind == "done":
            self.overlay.show_message("ok", text, min(15000, 3500 + 55 * len(text)))
            self._play("done")
            self.exchanges.append((time.monotonic(), self.last_request, text))
            self._attend()                 # the next thing may come without its name
        elif kind in ("stopped", "empty"):
            self.overlay.show_message("info", text, 2500)
        else:
            self.overlay.show_message("error", text, 8000)
            self._play("error")
            if needs_settings:
                self.open_settings(first_run=not connected(self.settings))

    # -- yes/no prompt ---------------------------------------------------------------

    def _on_confirm(self, job_id: int, token: int, action: str, details: str) -> None:
        if job_id != self.job_id or self.state not in (WORKING, LISTENING):
            self.worker.answer(token, False)
            return
        self._close_confirm()
        self._confirm_token = token
        dialog = ConfirmDialog(action, details)
        dialog.answered.connect(lambda approved, t=token: self._on_answer(t, approved))
        self._confirm_dialog = dialog
        self._sync_cursor()
        self.overlay.show_message("busy", "Waiting for your OK")
        log.info("prompt %d shown, waiting for an answer: %s", token, action)
        self._play("ask")
        dialog.present()
        try:
            winapps.focus(int(dialog.winId()))       # so that Y and N reach it
        except Exception as err:
            log.debug("could not focus the prompt: %s", err)

    def _on_answer(self, token: int, approved: bool) -> None:
        if token == self._confirm_token:
            self._confirm_dialog = None
            self._sync_cursor()
        log.info("prompt %d answered: %s", token, "yes" if approved else "no")
        self.worker.answer(token, approved)

    def _close_confirm(self) -> None:
        dialog = self._confirm_dialog
        if dialog is not None:
            self._confirm_dialog = None
            dialog.decline()
            self._sync_cursor()

    # -- menu actions ----------------------------------------------------------------

    def type_command(self) -> None:
        if self._command_bar is None:
            self._command_bar = CommandBar()
            self._command_bar.submitted.connect(self._on_typed)
            self._command_bar.dismissed.connect(self._end_typing)
        self._command_bar.present()
        try:
            winapps.focus(int(self._command_bar.winId()))      # so typing reaches it
        except Exception as err:
            log.debug("could not focus the command bar: %s", err)

    def _on_typed(self, text: str) -> None:
        self._end_typing()
        if not connected(self.settings):
            self.overlay.show_message("error", connect_hint(self.settings), 5000)
            self.open_settings(first_run=True)
            return
        # Give the box a moment to close so the previous window is active again.
        QTimer.singleShot(350, lambda: self._submit_text(text))

    def _submit_text(self, text: str) -> None:
        if self.state == LISTENING:
            self._cancel_listening()
        elif self.state != IDLE:
            self._stop_job(announce=False)
        self._set_state(TRANSCRIBING)
        self._submit(Job(text=text, typed=True))

    def new_conversation(self) -> None:
        if self.state == LISTENING:
            self.recorder.cancel()
            self._set_state(IDLE)
        elif self.state != IDLE:
            self._stop_job(announce=False)
        self.worker.jobs.put(Job(kind="reset"))
        self.overlay.show_message("info", "Starting a new conversation.", 2000)

    def open_settings(self, first_run: bool = False) -> None:
        if self._settings_dialog is not None:
            self._settings_dialog.raise_()
            self._settings_dialog.activateWindow()
            return
        dialog = SettingsDialog(self.settings, self.hotkeys, first_run=first_run)
        dialog.saved.connect(self._apply_settings)
        dialog.finished.connect(self._settings_closed)
        self._settings_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _settings_closed(self, _result: int) -> None:
        self._settings_dialog = None
        self._warm()                                     # they may just have signed in

    def _apply_settings(self, new: Settings) -> None:
        connection_changed = new.connection != self.settings.connection
        theme_changed = new.theme != self.settings.theme
        for field in dataclasses.fields(Settings):       # in place: the worker shares the object
            setattr(self.settings, field.name, getattr(new, field.name))
        self.hotkeys.set_combo(self.settings.hotkey)
        self.computer.pace = self.settings.cursor_speed
        self._sync_cursor()
        self.recorder.reconfigure(self.settings.mic_device, self.settings.mic_warm_seconds)
        if self.state == LISTENING and self.woken and not self._hearing():
            self._cancel_listening()
        if not (self._hearing() and self.settings.follow_ups
                and self.settings.connection == "api"):
            self._end_attention()
        self._sync_listening()
        if theme_changed:
            theme.apply(self.app, self.settings.theme)
        if connection_changed:
            if self.state in (TRANSCRIBING, WORKING):
                self._stop_job(announce=False)
            self.worker.jobs.put(Job(kind="reconnect"))
        self._refresh_menu()
        if self.ready and self.state == IDLE:
            self.overlay.show_message("ok", f"Saved. {self._hint()}.", 3500)

    def _mind_memory(self) -> None:
        """Put the speech model away when it has not been needed for a while and this
        PC is short of memory (see memory.py). It comes back at the next key press."""
        transcriber = self.worker.transcriber
        if self.state != IDLE:
            self.last_active = time.monotonic()
            return
        if transcriber is None or not getattr(transcriber, "loaded", False) or self._hearing():
            return                      # (always listening needs it all the time)
        total, available = memory.status()
        limit = memory.idle_limit(self.settings.memory, total, available, memory.low())
        if limit is None:
            return
        quiet = time.monotonic() - max(self.last_active, transcriber.last_used)
        if quiet >= limit and transcriber.release():
            log.info("speech model put away after %.0f quiet minutes (%.0f of %.0f MB free); "
                     "it loads again at the next request", quiet / 60, available, total)

    def _refresh_hook(self) -> None:
        # Windows can silently drop a low-level keyboard hook (after sleep, or if it was
        # ever slow to answer). Re-installing it while nothing is going on costs nothing.
        dialog = self._settings_dialog
        if self.state == IDLE and (dialog is None or not dialog._capturing):
            self.hotkeys.start()

    def quit(self) -> None:
        self._hook_timer.stop()
        self._memory_timer.stop()
        if self.job is not None:
            self.job.stop.set()
            self.worker.agent.interrupt()
        self.hotkeys.stop()
        self.recorder.close()
        self.ears.close()
        self.wake_ears.close()
        self.judge.close()
        self.hands.close()
        self.worker.jobs.put(None)
        self.overlay.hide_now()
        self.agent_cursor.stop()
        self.agent_cursor.hide()
        self.tray.hide()
        try:
            self.worker.agent.close()                    # ends the Claude Code process
        except Exception as err:
            log.info("closing the connection: %s", err)
        self.app.quit()


# ------------------------------------------------------------------------ main

_instance_mutex = None


def _single_instance() -> bool:
    global _instance_mutex
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
    _instance_mutex = kernel32.CreateMutexW(None, False, "Local\\VoicePilot.SingleInstance")
    return ctypes.get_last_error() != 183        # ERROR_ALREADY_EXISTS


def _setup_logging() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=2,
                                                   encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    for noisy in ("httpx", "httpx2", "httpcore", "anthropic", "comtypes"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    def on_crash(kind, value, trace) -> None:
        logging.getLogger("voicepilot").critical("uncaught error", exc_info=(kind, value, trace))

    sys.excepthook = on_crash
    threading.excepthook = lambda args: on_crash(args.exc_type, args.exc_value,
                                                 args.exc_traceback)


def _selftest() -> int:
    """Check, without a window, that what the app needs works in this install (used to
    test the packaged app). Writes the results to the log; returns 0 when all pass."""
    results: list[tuple[str, bool, str]] = []

    def step(name: str, check) -> None:
        try:
            detail = check() or ""
            results.append((name, True, str(detail)))
        except Exception as err:
            results.append((name, False, f"{type(err).__name__}: {err}"))

    from .computer import ensure_dpi_aware, image_block
    from .tools import Executor
    ensure_dpi_aware()
    computer = Computer(max_edge=1280)
    executor = Executor(computer, lambda action, details: False)
    step("screenshot and controls", lambda: [b["type"] for b in executor.screen_blocks("x")])
    step("JPEG encoding", lambda: len(image_block(computer.capture()[0])["source"]["data"]))
    step("UI Automation", lambda: (uia.warm_up(), uia.focused_is_password())[1] is not None)
    step("app list", lambda: (winapps.APPS.wait(30), len(winapps.APPS.search("notepad")))[1])
    step("microphones", lambda: len(__import__("voicepilot.audio", fromlist=["x"])
                                    .input_device_names()))
    step("speech model", lambda: stt.Transcriber(2).transcribe(np.zeros(16000, np.float32),
                                                                16000) or "loaded")
    step("keyboard hook", lambda: __import__("pynput.keyboard", fromlist=["x"]).Listener)

    def api() -> str:
        import anthropic
        from .config import env_credentials, get_api_key
        from .router import best
        key = get_api_key() or env_credentials().get("ANTHROPIC_API_KEY")
        if not key:
            return "no API key saved yet (fine before first use)"
        anthropic.Anthropic(api_key=key, max_retries=1, timeout=20).models.retrieve(
            best("api").model)
        return "key accepted"
    step("Anthropic API", api)
    ok = all(passed for _name, passed, _detail in results)
    for name, passed, detail in results:
        log.info("selftest %s: %s %s", "ok  " if passed else "FAIL", name, detail)
    log.info("selftest %s", "passed" if ok else "FAILED")
    return 0 if ok else 1


_crash_file = None


def _black_box() -> None:
    """Leave a trace of how the app ends. A log that simply stops says nothing: was it
    quit, did it crash, was it killed from outside? So: a crash inside a library
    writes where every thread was to data\\crash.log; an orderly end of the process
    writes a line to the log; and a log that stops with neither means the process was
    ended from outside (as when the program that launched it was closed)."""
    global _crash_file
    try:
        _crash_file = open(DATA_DIR / "crash.log", "a", encoding="utf-8", buffering=1)
        _crash_file.write(f"--- {APP_NAME} {__version__} started "
                          f"{time.strftime('%Y-%m-%d %H:%M:%S')}, process {os.getpid()}\n")
        faulthandler.enable(file=_crash_file, all_threads=True)
    except OSError as err:
        log.warning("could not open the crash record: %s", err)
    atexit.register(lambda: log.info("%s process ending", APP_NAME))


def main() -> int:
    # Under pythonw there is no console; give libraries that print somewhere to write.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    _setup_logging()
    log.info("%s %s starting", APP_NAME, __version__)
    _black_box()
    isolate_environment()
    account.hide_console()
    if "--selftest" in sys.argv:
        return _selftest()

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(state_icon("idle"))
    theme.apply(app)
    if not _single_instance():
        QMessageBox.information(None, APP_NAME, f"{APP_NAME} is already running. Look for the "
                                                "microphone icon near the clock.")
        return 0
    icon_path = ASSETS_DIR / "icon.ico"
    if not icon_path.is_file():                  # the shortcut's icon
        try:
            write_ico(icon_path)
        except Exception as err:
            log.warning("could not write the icon: %s", err)

    controller = Controller(app)
    controller.start()
    code = app.exec()
    log.info("%s exiting", APP_NAME)
    return code
