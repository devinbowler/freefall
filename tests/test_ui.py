"""Check the visible parts and the app's state machine, with a stand-in for Claude.

Shows the caption, the yes/no prompt, the command bar and the settings window briefly,
loads the real speech model, and records about a second from the microphone (kept in
memory only, to measure its level). Nothing outside the app's own windows is clicked or
typed into. The only network use is one check of a made-up API key. Run:

    .venv\\Scripts\\python.exe tests\\test_ui.py
"""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
import wave

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
from PIL import ImageChops, ImageStat
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

import voicepilot.app as vp_app
import voicepilot.settings_ui as vp_settings
from voicepilot import account, config, stt, theme, tools
from voicepilot.app import IDLE, LISTENING, TRANSCRIBING, WORKING, Controller, Job
from voicepilot.audio import Recorder, is_silent
from voicepilot.computer import Computer, Stopped, _grab
from voicepilot.config import ASSETS_DIR, Settings
from voicepilot.overlay import CommandBar, ConfirmDialog, Overlay, write_ico

config.isolate_environment()
app = QApplication(sys.argv)
app.setQuitOnLastWindowClosed(False)
theme.apply(app)
account.check_async = lambda done=None: None      # no Claude Code is started by this test
passed = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if not condition:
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


def grab_widget(widget):
    """The caption's visible panel, as the screen (and so a screenshot) shows it."""
    ratio = widget.devicePixelRatioF()
    g = widget.frameGeometry()
    panel = widget.panel_rect()
    return _grab(int((g.x() + panel.x()) * ratio), int((g.y() + panel.y()) * ratio),
                 int(panel.width() * ratio), int(panel.height() * ratio))


def difference(a, b) -> float:
    return float(ImageStat.Stat(ImageChops.difference(a, b)).mean[0])


# ---------------------------------------------------------------------- caption

def test_overlay() -> None:
    print("caption overlay")
    overlay = Overlay()
    check("marked as excluded from capture", overlay.capture_excluded)
    overlay.show_message("ok", "Your draft to Dana is ready in Gmail.")
    pump(0.4)
    check("visible, bottom centre", overlay.isVisible() and overlay.width() > 200
          and overlay.height() >= 42, f"{overlay.geometry()}")
    hwnd = int(overlay.winId())
    style = ctypes.windll.user32.GetWindowLongW(hwnd, -20)
    check("click-through and never takes focus",
          bool(style & 0x20) and bool(style & 0x08000000), hex(style))     # TRANSPARENT, NOACTIVATE
    check("did not steal focus", ctypes.windll.user32.GetForegroundWindow() != hwnd)

    hidden_from_capture = grab_widget(overlay)
    ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0)                  # let it be captured
    pump(0.3)
    captured = grab_widget(overlay)
    ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0x11)
    pump(0.3)
    hidden_again = grab_widget(overlay)
    dark = sum(1 for r, g, b in captured.resize((60, 12)).get_flattened_data() if r < 60 and g < 60 and b < 60)
    check("it really is drawn on screen (dark pill when capturable)", dark > 360,
          f"{dark}/720 dark samples")
    drawn_vs_hidden = difference(captured, hidden_from_capture)
    check("screenshots do not contain it", drawn_vs_hidden > 12
          and difference(hidden_from_capture, hidden_again) < drawn_vs_hidden / 4,
          f"drawn-vs-hidden {drawn_vs_hidden:.1f}, hidden-vs-hidden "
          f"{difference(hidden_from_capture, hidden_again):.1f}")

    long_text = "word " * 200
    overlay.show_message("error", long_text)
    pump(0.1)
    area = app.primaryScreen().availableGeometry()
    check("long text wraps and stays on screen", overlay.width() <= 700
          and overlay.height() < area.height() // 2 and overlay.y() > 0,
          f"{overlay.geometry()}")
    overlay.show_message("listening", "Listening")
    for level in (0.01, 0.05, 0.1, 0.0):
        overlay.set_level(level)
        pump(0.1)
    overlay.show_message("info", "Bye", 150)
    pump(0.1)
    overlay.show_message("ok", "Still here")           # a new caption cancels the old timeout
    pump(0.6)
    check("a newer caption is not hidden by an older timeout", overlay.isVisible()
          and overlay.windowOpacity() > 0.99)
    overlay.show_message("info", "Bye", 150)
    pump(0.25)
    overlay.show_message("ok", "Back again")           # arrives while the old one fades out
    pump(0.5)
    check("a caption that arrives mid-fade stays up", overlay.isVisible()
          and overlay.windowOpacity() > 0.99 and overlay._text == "Back again")
    overlay.show_message("info", "Bye", 150)
    pump(0.7)
    check("hides itself after its timeout", not overlay.isVisible())

    # The bar: a small pill that is always there, which captions open out of.
    overlay.set_resting(True)
    pump(0.2)
    area = app.screenAt(overlay.geometry().center()).availableGeometry()
    pill = overlay.panel_rect()
    check("at rest it is a small pill at the bottom centre of the screen",
          overlay.isVisible() and overlay.kind == "rest" and not overlay.showing
          and pill.width() < 60 and pill.height() < 14
          and abs(overlay.geometry().center().x() - area.center().x()) <= 2
          and area.bottom() - overlay.geometry().bottom() < 40, f"{overlay.geometry()} {pill}")
    style = ctypes.windll.user32.GetWindowLongW(hwnd, -20)
    check("still click-through, and it took no focus",
          bool(style & 0x20) and bool(style & 0x08000000)
          and ctypes.windll.user32.GetForegroundWindow() != hwnd)
    shown_at = time.perf_counter()
    overlay.show_message("listening", "Listening")
    app.processEvents()
    check("a caption opens out of it at once: the same window, already on screen",
          overlay.showing and overlay.isVisible() and overlay.kind == "listening"
          and time.perf_counter() - shown_at < 0.05, f"{time.perf_counter() - shown_at:.3f}s")
    pump(0.35)
    check("and is fully open within a fraction of a second",
          overlay.panel_rect().width() > 100 and overlay._open == 1.0, f"{overlay.panel_rect()}")
    overlay.show_message("ok", "Done.", 150)
    pump(0.6)
    check("when the caption goes, the pill stays",
          overlay.isVisible() and overlay.kind == "rest" and not overlay.showing
          and overlay.panel_rect().width() < 60)
    overlay.show_message("busy", "Working")
    pump(0.1)
    overlay.hide_now()
    check("hiding a caption at once leaves the pill too",
          overlay.isVisible() and overlay.kind == "rest")
    overlay.set_resting(True, "muted")
    check("the pill shows whether it is muted or in conversation", overlay._rest_look == "muted")
    overlay.set_resting(False)
    check("switched off, nothing is left on screen", not overlay.isVisible())
    overlay.close()


# ------------------------------------------------------------------ yes/no prompt

def test_confirm() -> None:
    print("yes/no prompt")
    answers: list[bool] = []

    def make() -> ConfirmDialog:
        dialog = ConfirmDialog("Send this email to Dana Lee", "Subject: Friday\nNo attachments")
        dialog.answered.connect(answers.append)
        dialog.present()
        pump(0.2)
        return dialog

    dialog = make()
    QTest.keyClick(dialog, Qt.Key_Return)
    QTest.keyClick(dialog, Qt.Key_Enter)
    QTest.keyClick(dialog, Qt.Key_Space)
    pump(0.1)
    check("Enter and Space approve nothing", answers == [] and dialog.isVisible())
    QTest.keyClick(dialog, Qt.Key_Y)
    pump(0.1)
    check("Y approves", answers == [True] and not dialog.isVisible())

    dialog = make()
    QTest.keyClick(dialog, Qt.Key_N)
    pump(0.1)
    check("N declines", answers == [True, False])

    dialog = make()
    dialog.close()
    pump(0.1)
    check("closing the window declines, once", answers == [True, False, False])

    dialog = make()
    dialog.decline()
    dialog.decline()
    pump(0.1)
    check("a prompt answers only once", answers == [True, False, False, False])

    dialog = ConfirmDialog("Delete 3 files", "", timeout_s=0)
    dialog.answered.connect(answers.append)
    dialog.present()
    pump(0.3)
    check("no answer in time declines", answers[-1] is False and len(answers) == 5)

    dialog = make()
    buttons = dialog.findChildren(QPushButton)
    check("no button is the default, so Enter cannot approve",
          len(buttons) == 2 and not any(b.isDefault() or b.autoDefault() for b in buttons))
    QTest.mouseClick(dialog._yes, Qt.LeftButton)
    pump(0.1)
    check("clicking Yes approves", answers[-1] is True and len(answers) == 6)
    dialog = make()
    QTest.mouseClick(dialog._no, Qt.LeftButton)
    pump(0.1)
    check("clicking No declines", answers[-1] is False and len(answers) == 7)


# -------------------------------------------------------------------- command bar

def test_command_bar() -> None:
    print("command bar")
    typed: list[str] = []
    bar = CommandBar()
    bar.submitted.connect(typed.append)
    bar.present()
    pump(0.2)
    check("appears", bar.isVisible() and bar.input.text() == "")
    QTest.keyClick(bar.input, Qt.Key_Return)
    pump(0.1)
    check("Enter with nothing typed does nothing", typed == [] and bar.isVisible())
    QTest.keyClicks(bar.input, "  open notepad ")
    QTest.keyClick(bar.input, Qt.Key_Return)
    pump(0.1)
    check("Enter sends what was typed and closes", typed == ["open notepad"]
          and not bar.isVisible())
    bar.present()
    pump(0.2)
    check("opens empty the next time", bar.isVisible() and bar.input.text() == "")
    QTest.keyClicks(bar.input, "never mind")
    QTest.keyClick(bar.input, Qt.Key_Escape)
    pump(0.1)
    check("Esc closes without sending", typed == ["open notepad"] and not bar.isVisible())


# ----------------------------------------------------------------- settings window

def test_settings() -> None:
    print("settings window")
    saved: list[Settings] = []
    written: list[Settings] = []
    real = (vp_settings.save_settings, vp_settings.set_autostart, vp_settings.set_api_key)
    vp_settings.save_settings = written.append
    vp_settings.set_autostart = lambda enabled: None
    vp_settings.set_api_key = lambda key: (_ for _ in ()).throw(AssertionError("no key typed"))
    try:
        original = Settings()
        dialog = vp_settings.SettingsDialog(original, None, first_run=True)
        dialog.saved.connect(saved.append)
        dialog.show()
        pump(0.3)
        check("shows the current talk key", dialog._combo_label.text() == "Ctrl+Shift+Space")
        check("always listening is the default, and the key is then a mute key",
              dialog._listen.currentData() == "always" and dialog._key_title.text() == "Mute key"
              and "mute" in dialog._combo_note.text().lower())
        dialog._listen.setCurrentData("hold")
        dialog._sync_listen()
        check("holding a key is the other way, and the key is then a talk key",
              dialog._key_title.text() == "Talk key" and "Tap it and speak" in dialog._combo_note.text())
        check("no model, effort or fast-mode choice is offered (chosen by measurement)",
              not hasattr(dialog, "_model") and not hasattr(dialog, "_effort")
              and not hasattr(dialog, "_fast"))
        check("opens on the Claude page the first time", dialog._pages.currentIndex() == 1
              and dialog._nav[1].isChecked())
        check("the Claude plan is the default connection",
              dialog._connection.currentData() == "plan" and not dialog._plan_pane.isHidden()
              and dialog._api_pane.isHidden())
        check("sign-in state shown as unknown until checked",
              "Checking" in dialog._plan_status.text() and dialog._sign_in.isHidden())
        dialog._on_plan_checked(account.Status())
        check("not signed in: says so and offers Sign in",
              dialog._plan_status.text() == "Not signed in" and not dialog._sign_in.isHidden())
        dialog._on_plan_checked(account.Status(problem="Your sign-in has expired"))
        check("expired sign-in: says so and offers Sign in",
              dialog._plan_status.text() == "Your sign-in has expired"
              and not dialog._sign_in.isHidden())
        dialog._on_plan_checked(account.Status(signed_in=True, plan="Team"))
        check("signed in: shows the plan, no button",
              dialog._plan_status.text() == "Signed in · Claude Team plan"
              and dialog._plan_status.tone == "ok" and dialog._sign_in.isHidden())
        dialog._connection.setCurrentData("api")
        dialog._sync_connection()
        check("choosing API key shows the key field instead",
              dialog._plan_pane.isHidden() and not dialog._api_pane.isHidden())
        dialog._connection.setCurrentData("plan")
        dialog._sync_connection()
        check("microphones listed", dialog._mic.count() >= 1
              and dialog._mic.itemText(0) == "Windows default")
        check("key field hides what is typed", dialog._key_edit.echoMode().name == "Password")

        dialog._on_captured([0x11, 0x5B])                 # Ctrl+Win
        check("a new talk key is accepted", dialog._combo_label.text() == "Ctrl+Win")
        dialog._on_captured([0x41])                       # plain A
        check("a typing key alone is refused", dialog._combo_label.text() == "Ctrl+Win"
              and "Add Ctrl" in dialog._combo_note.text())
        dialog._on_captured(None)
        check("Esc leaves the talk key alone", dialog._combo_label.text() == "Ctrl+Win")

        dialog._theme.setCurrentData("dark")
        dialog._warm.setCurrentIndex(dialog._warm.findData(-1))
        dialog._sounds.setChecked(False)
        dialog._save_and_close()
        pump(0.1)
        check("saving emits the new settings", len(saved) == 1 and len(written) == 1)
        new = saved[0]
        check("values carried over", new.hotkey == [0x11, 0x5B]
              and new.mic_warm_seconds == -1 and new.sounds is False
              and new.attach_screenshot is True and new.stop_on_mouse_takeover is True
              and new.connection == "plan" and new.theme == "dark"
              and new.listen_mode == "hold")
        check("the caller's settings are untouched until applied",
              original.hotkey == [0x11, 0x10, 0x20])
        check("window closed", not dialog.isVisible())
    finally:
        vp_settings.save_settings, vp_settings.set_autostart, vp_settings.set_api_key = real

    ok, message = vp_settings.check_key("sk-ant-not-a-real-key", "claude-opus-5-5")
    print(f"      key check with a made-up key says: {message}")
    check("a made-up key is reported as not working", ok is False)


# ---------------------------------------------------------- microphone and speech

def test_microphone() -> float:
    print("microphone")
    ready = threading.Event()
    levels: list[float] = []
    errors: list[str] = []
    recorder = Recorder(on_ready=ready.set, on_level=levels.append, on_error=errors.append)
    started = time.perf_counter()
    recorder.start()
    got = ready.wait(5.0)
    cold = time.perf_counter() - started
    check("microphone opens", got and not errors, str(errors))
    time.sleep(1.0)
    samples, rate = recorder.stop()
    check("audio captured", rate >= 16000 and samples.size > 0.8 * rate
          and samples.dtype == np.float32, f"{samples.size} samples at {rate}")
    check("level meter fed", len(levels) > 5)
    ambient = float(np.sqrt(np.mean(samples ** 2)))
    time.sleep(0.6)                                      # idle: the pre-roll buffer refills
    ready.clear()
    started = time.perf_counter()
    recorder.start()                                     # still warm: should be instant
    got = ready.wait(2.0)
    warm = time.perf_counter() - started
    time.sleep(0.2)
    again, _ = recorder.stop()
    # 0.2 s recorded + 0.15 s tail + up to 0.35 s from before the key press
    check("second recording starts warm and includes the moment before the key press",
          got and warm < 0.2 and again.size > 0.6 * rate, f"{warm:.3f}s, {again.size} samples")
    recorder.cancel()
    recorder.close()
    print(f"      cold start {cold * 1000:.0f} ms, warm start {warm * 1000:.0f} ms, "
          f"room level {ambient:.4f} (quiet threshold {vp_app.QUIET_LEVEL}, "
          f"speech threshold {vp_app.SPEECH_LEVEL})")
    return ambient


def read_test_clip() -> tuple[np.ndarray, int]:
    path = stt.model_dir() / "test_wavs" / "0.wav"
    with wave.open(str(path), "rb") as clip:
        frames = clip.readframes(clip.getnframes())
        return np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0, clip.getframerate()


# ------------------------------------------------------------------ state machine

class FakeAgent:
    """Stands in for Claude so the app's own behaviour can be checked."""

    kind = "plan"

    def __init__(self) -> None:
        self.spent = 0.0
        self.warmed = 0
        self.closed = 0
        self.requests: list[tuple[str, bool]] = []
        self.mode = "reply"
        self.resets = 0
        self.interrupted = 0
        self.confirm = None
        self.status = None
        # Words said after an early start arrive here, as with the real agents.
        self.executor = tools.Executor(Computer(), lambda action, details: True)
        self.partials: list[str] = []       # requests started while the user was talking
        self.stopped_runs = 0                # tries that were stopped part-way
        self.heard_updates: list[str] = []  # updates the stand-in took while working

    def run(self, text: str, stop_event: threading.Event, typed: bool = False,
            partial: bool = False, continuing: bool = False) -> str:
        self.requests.append((text, typed))
        self.continuing = continuing
        if partial:
            self.partials.append(text)
        self.status("Opening Chrome")
        if self.mode == "listen":
            # Works for a while, taking any newer words the way a tool result would.
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and not stop_event.is_set():
                update = self.executor.take_update()
                if update:
                    self.heard_updates.append(update)
                    break
                time.sleep(0.02)
            if stop_event.is_set():
                raise Stopped()
            return "Gmail is open."
        if self.mode == "slow":
            while not stop_event.wait(0.02):
                pass
            raise Stopped()
        if self.mode == "until_stopped":
            # Works until stopped (a correction, or "stop"); a corrected try finishes.
            if "corrected themselves" in text:
                return "Done."
            while not stop_event.wait(0.02):
                pass
            self.stopped_runs += 1
            raise Stopped()
        if self.mode == "block":
            while not stop_event.wait(0.02):
                pass
            raise Stopped()
        if self.mode == "mouse":
            raise Stopped("you moved the mouse")
        if self.mode == "error":
            raise vp_app.AgentError("Could not reach Claude. Check the internet connection.")
        if self.mode == "ask":
            return "Sent." if self.confirm("Send this email to Dana", "Subject: Friday") else "Left unsent."
        return "Chrome is open."

    def reset(self) -> None:
        self.resets += 1

    def interrupt(self) -> None:
        self.interrupted += 1

    def prewarm(self) -> None:
        self.warmed += 1

    def close(self) -> None:
        self.closed += 1

    def usage_note(self) -> str:
        return "On your Claude plan · 2 commands since launch"


def test_controller() -> None:
    print("app state machine (stand-in for Claude, real speech model)")
    is_connected = [True]
    vp_app.connected = lambda settings: is_connected[0]
    vp_app.load_settings = lambda: Settings(sounds=False, listen_mode="hold")
    controller = Controller(app)
    check("the plan connection is used by default", controller.worker.agent.kind == "plan")
    fake = FakeAgent()
    fake.confirm, fake.status = controller.worker._confirm, controller.worker._status
    controller.worker.agent = fake
    started = time.perf_counter()
    controller.start()
    check("keyboard hook running", controller.hotkeys.running)
    check("speech model loads", wait_until(lambda: controller.ready, 60) and not controller.speech_problem,
          controller.speech_problem)
    print(f"      ready {time.perf_counter() - started:.1f}s after launch")
    check("tray icon shown", controller.tray.isVisible())
    pump(0.2)
    check("announces it is ready, and how to use the key",
          "Ready. Tap Ctrl+Shift+Space and speak, or hold it while you speak."
          == controller.overlay._text, controller.overlay._text)
    check("the bar is kept on screen", controller.overlay.resting)

    # A typed request runs and its reply is shown.
    controller._submit_text("open chrome")
    check("typed request completes", wait_until(lambda: controller.state == IDLE and fake.requests, 5))
    pump(0.1)
    check("reply shown", controller.overlay._text == "Chrome is open." and controller.overlay.kind == "ok")
    check("marked as typed", fake.requests[-1] == ("open chrome", True))

    # A spoken request: real audio through the real speech model.
    samples, rate = read_test_clip()
    controller._set_state(TRANSCRIBING)
    started = time.perf_counter()
    controller._submit(Job(samples=samples, rate=rate))
    check("spoken request completes", wait_until(lambda: len(fake.requests) == 2 and controller.state == IDLE, 20))
    heard = fake.requests[-1][0]
    print(f"      heard in {time.perf_counter() - started:.2f}s: {heard[:90]!r}")
    check("speech was transcribed", len(heard.split()) > 8 and fake.requests[-1][1] is False)

    # Silence in, nothing sent to Claude.
    controller._set_state(TRANSCRIBING)
    noise = (np.random.default_rng(0).standard_normal(16000) * 0.0005).astype(np.float32)
    check("near-silence counts as silent", is_silent(noise, 16000))
    controller._submit(Job(samples=np.zeros(24000, dtype=np.float32), rate=16000))
    check("empty speech is not sent on", wait_until(lambda: controller.state == IDLE, 10)
          and len(fake.requests) == 2 and "catch" in controller.overlay._text)

    # Esc stops a running request at once.
    fake.mode = "block"
    controller._submit_text("do something long")
    check("request is running", wait_until(lambda: controller.state == WORKING, 5))
    check("Esc is ours while working", controller._escape_armed())
    controller._on_escape()
    check("Esc stops it", controller.state == IDLE and controller.overlay._text == "Stopped."
          and fake.interrupted == 1)
    check("Esc is the user's again when idle", not controller._escape_armed())
    pump(0.3)
    check("the stopped job's late report is ignored", controller.overlay._text == "Stopped.")

    # Talking over a running request replaces it.
    controller._submit_text("first thing")
    wait_until(lambda: controller.state == WORKING, 5)
    fake.mode = "reply"
    controller._submit_text("second thing")
    check("new request replaces the old", wait_until(
        lambda: controller.state == IDLE and fake.requests[-1][0] == "second thing", 5))
    pump(0.2)
    check("only the new reply is shown", controller.overlay._text == "Chrome is open.")

    # Stopped by moving the mouse, and errors.
    fake.mode = "mouse"
    controller._submit_text("click around")
    wait_until(lambda: controller.state == IDLE and "mouse" in controller.overlay._text, 5)
    check("mouse takeover explained", controller.overlay._text == "Stopped because you moved the mouse.")
    fake.mode = "error"
    controller._submit_text("anything")
    wait_until(lambda: controller.overlay.kind == "error", 5)
    check("errors shown in plain words", "Could not reach Claude" in controller.overlay._text
          and controller.state == IDLE)

    # The yes/no prompt, answered both ways, and dismissed by Esc.
    fake.mode = "ask"
    controller._submit_text("send it")
    check("prompt appears", wait_until(lambda: controller._confirm_dialog is not None, 5))
    QTest.keyClick(controller._confirm_dialog, Qt.Key_Y)
    wait_until(lambda: controller.state == IDLE, 5)
    pump(0.1)
    check("yes goes ahead", controller.overlay._text == "Sent.")
    controller._submit_text("send it")
    wait_until(lambda: controller._confirm_dialog is not None, 5)
    QTest.keyClick(controller._confirm_dialog, Qt.Key_N)
    wait_until(lambda: controller.state == IDLE, 5)
    pump(0.1)
    check("no holds back", controller.overlay._text == "Left unsent.")
    controller._submit_text("send it")
    wait_until(lambda: controller._confirm_dialog is not None, 5)
    dialog = controller._confirm_dialog
    controller._on_escape()
    pump(0.3)
    check("Esc closes the prompt and stops", controller.state == IDLE and not dialog.isVisible()
          and controller._confirm_dialog is None and controller.overlay._text == "Stopped.")

    # Listening: hold to talk, tap for hands-free, Esc to cancel. Uses the real microphone.
    fake.mode = "reply"
    before = len(fake.requests)
    controller._on_key_down()
    check("key down starts listening", controller.state == LISTENING and controller.recorder.recording)
    pump(0.6)
    controller._on_escape()
    check("Esc cancels listening", controller.state == IDLE and not controller.recorder.recording
          and controller.overlay._text == "Cancelled.")
    controller._on_key_down()
    pump(0.1)
    controller._on_key_up()
    check("a quick tap keeps it listening until they stop",
          controller.state == LISTENING and controller.latched
          and controller.overlay.kind == "listening")

    # When has someone who tapped finished speaking? It depends on what they said.
    from voicepilot import app as app_module
    now = time.monotonic()
    controller.quiet_since = now - 0.2

    def heard(text: str, read_after_quiet: bool = True) -> float:
        controller.partial_text = text
        controller.partial_from = controller.quiet_since + (0.1 if read_after_quiet else -0.5)
        return controller._quiet_needed()

    check("a finished sentence needs only a short silence",
          heard("Open Chrome and go to Gmail.") == app_module.DONE_SECONDS < 1.0)
    check("one left hanging is given time to think",
          heard("Can you open up a TL draw page and could you draw like")
          == app_module.HANGING_SECONDS >= 3.0)
    check("words with no full stop fall in between",
          heard("open chrome") == app_module.PAUSE_SECONDS)
    check("until the words up to the silence have been read, the plain rule holds",
          heard("Open Chrome.", read_after_quiet=False) == app_module.QUIET_SECONDS)
    controller.partial_text, controller.quiet_since = "", None
    quiet_room, loud_room = 0.00005, 0.004
    controller.vad.reset()
    for step in range(40):
        controller.vad.feed(quiet_room, now + step * 0.06)
    soft = controller._speech_level()
    for step in range(400):
        controller.vad.feed(loud_room, now + 3 + step * 0.06)
    check("how loud counts as speech follows the room: lower in a quiet one",
          0.003 < soft < app_module.SPEECH_LEVEL
          and controller._speech_level() == app_module.SPEECH_LEVEL
          and controller._quiet_level() < controller._speech_level(),
          f"{soft} {controller._speech_level()}")
    noisy_room = 0.018                      # (measured here once: music on, people talking)
    for step in range(400):
        controller.vad.feed(noisy_room, now + 40 + step * 0.06)
    check("and in a noisy one, quiet still means quieter than the room's own noise is not",
          controller._speech_level() > app_module.SPEECH_LEVEL
          and noisy_room < controller._quiet_level() < controller._speech_level(),
          f"{controller._quiet_level()} {controller._speech_level()}")
    controller.vad.reset()

    # Short of memory: the speech model is put away when idle, and comes back at a key press.
    controller._on_escape()
    pump(0.2)
    transcriber = controller.worker.transcriber
    controller.settings.memory = "light"
    controller._mind_memory()
    check("the speech model stays while it was used lately", transcriber.loaded)
    long_ago = time.monotonic() - 3600
    controller.last_active = transcriber.last_used = long_ago
    controller._mind_memory()
    check("after a quiet spell on a PC short of memory, it is put away", not transcriber.loaded)
    controller.settings.memory = "ready"
    controller._on_key_down()
    check("the next key press starts loading it again, while they speak",
          controller.state == LISTENING and wait_until(lambda: transcriber.loaded, 40))
    controller._on_escape()
    controller.last_active = transcriber.last_used = long_ago
    controller._mind_memory()
    check("set to always ready, it is never put away", transcriber.loaded)
    controller.settings.memory = "auto"
    pump(0.2)
    controller._on_key_down()
    pump(0.1)
    controller._on_key_up()
    pump(0.5)
    controller._on_key_cancel()
    check("another shortcut's keys do not cancel hands-free", controller.state == LISTENING)
    controller._on_escape()
    controller._on_key_down()
    pump(0.6)
    controller._on_key_cancel()
    check("talk keys that became another shortcut cancel quietly", controller.state == IDLE
          and not controller.overlay.showing)
    pump(0.3)
    check("nothing was sent by any of that", len(fake.requests) == before)

    # Typing instead of talking: tap the key, then just type.
    watched: list = []
    real_watch, real_unwatch = controller.hotkeys.watch_typing, controller.hotkeys.stop_typing
    controller.hotkeys.watch_typing = lambda cb: watched.append(cb)
    controller.hotkeys.stop_typing = lambda: watched.append(None)
    before = len(fake.requests)
    try:
        controller._on_key_down()
        pump(0.1)
        controller._on_key_up()
        check("after a tap the caption says typing works too",
              controller.latched and "or just type" in controller.overlay._text,
              controller.overlay._text)
        check("and typed keys are watched for, once it is known the keyboard is not in a "
              "password box", wait_until(lambda: any(callable(w) for w in watched), 3))
        controller._on_key_typed("o")
        pump(0.05)
        bar = controller._command_bar
        check("the first character stops the listening and opens a text box where the bar is",
              controller.state == IDLE and not controller.recorder.recording and controller.typing
              and bar is not None and bar.isVisible() and bar.input.text() == "o"
              and not controller.overlay.showing, bar.input.text() if bar else "")
        area = app.screenAt(bar.geometry().center()).availableGeometry()
        check("low on the screen, in the middle",
              abs(bar.geometry().center().x() - area.center().x()) <= 2
              and area.bottom() - bar.geometry().bottom() < 120, f"{bar.geometry()}")
        for ch in "pen chromx\be":
            controller._on_key_typed(ch)
        check("what is typed before it has the keyboard shows in it, Backspace included",
              bar.input.text() == "open chrome", bar.input.text())
        check("it is given the keyboard, and the hook then lets keys through to it",
              wait_until(lambda: watched and watched[-1] is None, 3))
        QTest.keyClicks(bar.input, " now")
        check("and typing carries on in the box itself", bar.input.text() == "open chrome now")
        QTest.keyClick(bar.input, Qt.Key_Return)
        check("Enter sends it as a typed request",
              wait_until(lambda: len(fake.requests) == before + 1, 5)
              and fake.requests[-1] == ("open chrome now", True) and not bar.isVisible()
              and not controller.typing, str(fake.requests[-1:]))
        wait_until(lambda: controller.state == IDLE, 5)
        pump(0.2)

        controller._on_key_down()
        pump(0.1)
        controller._on_key_up()
        controller._on_key_typed("x")
        pump(0.3)
        QTest.keyClick(controller._command_bar.input, Qt.Key_Escape)
        pump(0.1)
        check("Esc puts the box away and nothing is sent",
              not controller._command_bar.isVisible() and not controller.typing
              and len(fake.requests) == before + 1)
        controller._on_key_down()
        pump(0.1)
        controller._on_key_up()
        watched.append("mark")
        real_consider, real_settle = controller._consider, controller._settle_read_words
        controller._consider = lambda *a, **k: None         # (only the hearing matters here)
        controller._settle_read_words = lambda *a, **k: None
        try:
            controller._on_partial(controller.utterance, "Open Chrome and go to Gmail")
        finally:
            controller._consider, controller._settle_read_words = real_consider, real_settle
        check("once words are heard, the keys are left alone: they are speaking",
              watched[-1] is None and controller.state == LISTENING, str(watched[-2:]))
        controller._on_escape()
    finally:
        controller.hotkeys.watch_typing, controller.hotkeys.stop_typing = real_watch, real_unwatch
    pump(1.6)                               # (the "Cancelled." caption has gone)

    # A talk key made only of Ctrl/Shift is also the start of other shortcuts: listening
    # begins at once but is not shown until it is clear that is what the keys were for.
    listener = type(controller.hotkeys)
    real_kind = listener.modifier_only
    listener.modifier_only = property(lambda self: True)
    try:
        controller._on_key_down()
        check("with a modifier-only key, listening starts at the press, unseen",
              controller.state == LISTENING and controller.recorder.recording
              and not controller.overlay.showing)
        controller._on_key_cancel()             # ... it was Ctrl+Shift+arrow
        pump(0.3)
        check("another shortcut's keys leave no trace: nothing was shown",
              controller.state == IDLE and not controller.overlay.showing)
        controller._on_key_down()
        pump(0.35)
        check("held, it shows itself after a moment", controller.overlay.showing
              and controller.overlay.kind == "listening")
        controller._on_escape()
        controller._on_key_down()
        controller._on_key_up()
        check("tapped, it shows itself at the release",
              controller.overlay.showing and controller.latched)
        controller._on_escape()
    finally:
        listener.modifier_only = real_kind
    pump(0.2)

    # Starting while the user is still talking (pauses are read as they happen).
    def say_so_far(text: str) -> None:
        controller._on_partial(controller.utterance, text)

    # Readings are scripted here; the live microphone's own readings are held off.
    controller.ears.idle = lambda: False
    fake.mode = "reply"
    before = len(fake.requests)
    controller._start_listening()
    check("while listening, clicks wait for the talk keys to be let go",
          controller.computer.modifier_wait == 120.0)
    say_so_far("um so")
    say_so_far("okay open up the")
    pump(0.3)
    check("half a sentence starts nothing", controller.job is None
          and len(fake.requests) == before and controller.overlay.kind == "listening")
    say_so_far("okay search for ca")
    say_so_far("okay search for cats")
    pump(0.2)
    check("readings that disagree (a word still being spoken) start nothing",
          controller.job is None and len(fake.requests) == before)
    say_so_far("okay search for cats")
    check("two readings agreeing on a command start it at once, while still listening",
          wait_until(lambda: fake.partials[-1:] == ["okay search for cats"], 3)
          and controller.state == LISTENING and controller.recorder.recording)
    pump(0.3)
    check("it keeps listening while it works", controller.state == LISTENING
          and controller.agent_cursor.active)
    controller.ears.hear = lambda utterance, samples, rate, final, start=0.0, prefix="": (
        controller.bridge.final.emit(utterance, "okay search for cats and play the first one", None))
    controller._finish_listening()
    check("letting go hands over the whole request", controller.state == WORKING
          and controller.computer.modifier_wait == 3.0)
    check("what it had not done yet runs straight after", wait_until(
        lambda: controller.state == IDLE and len(fake.requests) == before + 2, 5))
    follow = fake.requests[-1][0]
    check("as a follow-up carrying everything that was said",
          "okay search for cats and play the first one" in follow and "not done yet" in follow
          and fake.requests[-1][1] is False, follow)
    check("in the same conversation (no model switch)", fake.continuing is True)
    pump(0.1)
    check("and its reply is shown", controller.overlay._text == "Chrome is open."
          and controller.overlay.kind == "ok")

    # Newer words reach it while it is still at work, so nothing needs redoing.
    fake.mode = "listen"
    before = len(fake.requests)
    controller._start_listening()
    say_so_far("search for cats")
    say_so_far("search for cats")
    wait_until(lambda: len(fake.requests) == before + 1, 3)
    say_so_far("search for cats and play the first one")
    check("words said meanwhile are handed over as an update", wait_until(
        lambda: fake.heard_updates and "play the first one" in fake.heard_updates[-1], 3)
        and "still speaking" in fake.heard_updates[-1])
    controller.ears.hear = lambda utterance, samples, rate, final, start=0.0, prefix="": (
        controller.bridge.final.emit(utterance, "Search for cats and play the first one.", None))
    controller._finish_listening()
    check("nothing new at the end means no follow-up", wait_until(
        lambda: controller.state == IDLE, 5) and len(fake.requests) == before + 1)
    pump(0.1)
    check("its reply is shown", controller.overlay._text == "Gmail is open.")

    # A polite ending is not a new instruction.
    fake.mode = "reply"
    before = len(fake.requests)
    controller._start_listening()
    say_so_far("search for cats")
    say_so_far("search for cats")
    wait_until(lambda: len(fake.requests) == before + 1, 3)
    controller.ears.hear = lambda utterance, samples, rate, final, start=0.0, prefix="": (
        controller.bridge.final.emit(utterance, "search for cats thanks", None))
    controller._finish_listening()
    check("'thanks' at the end does not run it again", wait_until(
        lambda: controller.state == IDLE, 5) and len(fake.requests) == before + 1)

    # Esc mid-sentence stops both the listening and the work already started.
    fake.mode = "slow"
    controller._start_listening()
    say_so_far("search for cats")
    say_so_far("search for cats")
    check("started", wait_until(lambda: fake.partials[-1:] == ["search for cats"]
                                and controller.job is not None, 3))
    controller._on_escape()
    check("Esc stops the early start and the listening", controller.state == IDLE
          and controller.job is None and not controller.recorder.recording
          and controller.overlay._text == "Cancelled." and not controller.agent_cursor.active)
    pump(0.3)
    check("nothing late from it is shown", controller.overlay._text == "Cancelled.")
    fake.mode = "reply"


    # Naming an app or a site opens it at once, without Claude; only what needs more
    # than opening something goes to Claude, told what is already done.
    opened: list[str] = []
    pressed: list[tuple[str, str]] = []
    real_open, real_front = vp_app.winapps.open_app, vp_app.winapps.foreground_window
    vp_app.winapps.open_app = lambda name, new_instance=False: (opened.append(name)
                                                                or f"Started {name}.")
    vp_app.winapps.foreground_window = lambda: vp_app.winapps.Window(1, "Edge", "msedge",
                                                                     False, True)
    hands = controller.hands.computer
    hands.key = lambda text, repeat=1: pressed.append(("key", text)) or "OK"
    hands.type = lambda text: pressed.append(("type", text)) or "OK"
    hands.wait_for_hands = lambda: None
    vp_app.winapps.APPS.wait(20)
    try:
        fake.mode = "reply"
        before = len(fake.requests)
        controller._start_listening()
        say_so_far("Oh, can you open up Ed")
        say_so_far("Oh, can you open up Edge")
        pump(0.2)
        check("an app name not yet surely finished opens nothing", opened == [])
        say_so_far("Oh, can you open up Edge and")
        check("the moment it surely is, the app opens", wait_until(
            lambda: opened == ["Microsoft Edge"], 2), str(opened))
        say_so_far("Oh, can you open up Edge and go to YouTube")
        say_so_far("Oh, can you open up Edge and go to YouTube and then can you")
        check("then the site, in a new tab, typed into the address bar", wait_until(
            lambda: pressed == [("key", "ctrl+t"), ("type", "youtube.com"), ("key", "Return")],
            2), str(pressed))
        check("none of that waited for Claude", len(fake.requests) == before)
        say_so_far("Oh, can you open up Edge and go to YouTube and then can you go to this video")
        say_so_far("Oh, can you open up Edge and go to YouTube and then can you go to this video")
        check("what needs more than opening goes to Claude while still listening",
              wait_until(lambda: len(fake.requests) == before + 1, 3)
              and controller.state == LISTENING)
        asked = fake.requests[-1][0]
        check("told what is already done, so it does not do it again",
              "this video" in asked and "opened Microsoft Edge" in asked
              and "youtube.com" in asked and "do not do it again" in asked, asked)
        controller.ears.hear = lambda utterance, samples, rate, final, start=0.0, prefix="": (
            controller.bridge.final.emit(utterance, "Oh, can you open up Edge and go to "
                                                    "YouTube and then can you go to this video?", None))
        controller._finish_listening()
        check("and it finishes", wait_until(lambda: controller.state == IDLE, 5))

        # Only opening things: no Claude at all.
        opened.clear()
        before = len(fake.requests)
        controller._start_listening()
        say_so_far("open notepad")
        controller.ears.hear = lambda utterance, samples, rate, final, start=0.0, prefix="": (
            controller.bridge.final.emit(utterance, "Open Notepad.", None))
        controller._finish_listening()
        check("'open Notepad' opens it on letting go, without asking Claude", wait_until(
            lambda: controller.state == IDLE, 5) and opened == ["Notepad"]
            and len(fake.requests) == before, str(opened))
        pump(0.1)
        check("and says so", controller.overlay._text == "Opened Notepad."
              and controller.overlay.kind == "ok", controller.overlay._text)

        # A correction stops Claude at once and starts again on the corrected request.
        opened.clear()
        fake.mode = "until_stopped"
        before = len(fake.requests)
        controller._start_listening()
        say_so_far("can you go to Claude Code and")
        say_so_far("can you go to Claude Code and")
        check("started on 'go to Claude Code'", wait_until(
            lambda: len(fake.requests) == before + 1, 3))
        say_so_far("can you go to Claude Code and, no, sorry, go to the desktop")
        pump(0.2)
        check("one reading of the new words only stops (they may be half-heard)",
              opened == [] and wait_until(lambda: fake.stopped_runs >= 1, 2))
        say_so_far("can you go to Claude Code and, no, sorry, go to the desktop")
        check("'no, sorry, ... the desktop' opens the Claude app once surely said", wait_until(
            lambda: opened == ["Claude"], 2), str(opened))
        check("and Claude's first try is stopped and started again on the correction",
              wait_until(lambda: len(fake.requests) == before + 2, 3)
              and fake.stopped_runs >= 1)
        again = fake.requests[-1][0]
        check("the new try says what changed and what is done",
              "corrected themselves" in again and "opened Claude" in again, again)
        controller.ears.hear = lambda utterance, samples, rate, final, start=0.0, prefix="": (
            controller.bridge.final.emit(utterance, "Can you go to Claude Code and, no, sorry, "
                                                    "go to the desktop?", None))
        controller._finish_listening()
        check("then it finishes, without running it a third time", wait_until(
            lambda: controller.state == IDLE, 5) and len(fake.requests) == before + 2)

        # A misheard first reading starts nothing; an app named while Claude works
        # still opens at once.
        fake.mode = "until_stopped"
        opened.clear()
        before = len(fake.requests)
        controller._start_listening()
        say_so_far("Take new open")
        say_so_far("Yeah. Can we go into Chrome and")
        pump(0.2)
        check("a misheard reading ('take new open') does not start Claude",
              len(fake.requests) == before)
        check("'can we go into Chrome and' opens Chrome at once",
              wait_until(lambda: opened == ["Google Chrome"], 2), str(opened))
        say_so_far("Yeah. Can we go into Chrome and delete all my tabs")
        say_so_far("Yeah. Can we go into Chrome and delete all my tabs")
        check("the rest goes to Claude, told Chrome is open", wait_until(
            lambda: len(fake.requests) == before + 1, 3)
            and "opened Google Chrome" in fake.requests[-1][0])
        controller._on_escape()
        pump(0.2)

        # "Stop" on its own stops.
        fake.mode = "until_stopped"
        before = len(fake.requests)
        controller._start_listening()
        say_so_far("search for cats and")
        say_so_far("search for cats and")
        wait_until(lambda: len(fake.requests) == before + 1, 3)
        say_so_far("search for cats and, stop.")
        say_so_far("search for cats and, stop.")
        check("'stop' stops the work under way", wait_until(lambda: fake.stopped_runs >= 2, 3))
        controller.ears.hear = lambda utterance, samples, rate, final, start=0.0, prefix="": (
            controller.bridge.final.emit(utterance, "Search for cats and, stop.", None))
        controller._finish_listening()
        check("and nothing starts again", wait_until(lambda: controller.state == IDLE, 5)
              and len(fake.requests) == before + 1)
        pump(0.1)
        check("it says it stopped", controller.overlay._text == "Stopped.",
              controller.overlay._text)
    finally:
        vp_app.winapps.open_app, vp_app.winapps.foreground_window = real_open, real_front
        controller.ears.hear = vp_app.Ears.hear.__get__(controller.ears)
        controller.ears.idle = vp_app.Ears.idle.__get__(controller.ears)
        fake.mode = "reply"

    # Settings applied in place.
    new = Settings(hotkey=[0x11, 0x5B], sounds=False, listen_mode="hold")
    controller._apply_settings(new)
    pump(0.3)
    check("settings applied to the live app", controller.settings.hotkey == [0x11, 0x5B]
          and controller.worker.settings is controller.settings
          and controller.hotkeys.modifier_only and fake.resets == 0)
    controller._refresh_menu()
    check("menu shows the new talk key", controller._hint_action.text() == "Tap Ctrl+Win and speak, or hold it while you speak")
    check("menu shows plan use, not dollars",
          controller._spend_action.text() == "On your Claude plan · 2 commands since launch")

    # The sign-in check at start-up: warm up if signed in, otherwise open Settings.
    account.remember(account.Status(signed_in=True, plan="Team"))
    controller._on_plan(account.cached())
    check("signed in at start-up: Claude Code is started early", fake.warmed == 1
          and controller._settings_dialog is None)
    account.remember(account.Status())
    controller._on_plan(account.cached())
    pump(0.2)
    check("not signed in at start-up: Settings opens on the Claude page",
          controller._settings_dialog is not None
          and controller._settings_dialog._pages.currentIndex() == 1 and fake.warmed == 1)
    controller._settings_dialog.reject()
    pump(0.1)
    check("closing Settings clears it", controller._settings_dialog is None)

    # Not connected: the talk key explains instead of listening.
    is_connected[0] = False
    controller._on_key_down()
    pump(0.2)
    check("talk key without a sign-in explains and opens Settings",
          controller.state == IDLE and "Sign in to Claude" in controller.overlay._text
          and controller._settings_dialog is not None)
    controller._settings_dialog.reject()
    is_connected[0] = True

    # The command bar.
    before = len(fake.requests)
    controller.type_command()
    pump(0.3)
    bar = controller._command_bar
    check("Type a command opens the bar", bar is not None and bar.isVisible())
    QTest.keyClicks(bar.input, "open the calculator")
    QTest.keyClick(bar.input, Qt.Key_Return)
    check("a typed command runs", wait_until(
        lambda: len(fake.requests) == before + 1 and controller.state == IDLE, 5)
        and fake.requests[-1] == ("open the calculator", True) and not bar.isVisible())

    # Switching the connection swaps the engine without restarting the app.
    made: list[FakeAgent] = []
    real_make = vp_app.make_agent

    def make(settings, computer, confirm, status):
        made.append(FakeAgent())
        made[-1].kind = settings.connection
        return made[-1]

    vp_app.make_agent = make
    switched = Settings(hotkey=[0x11, 0x5B], sounds=False, connection="api", theme="dark",
                        listen_mode="hold")
    controller._apply_settings(switched)
    check("changing the connection swaps the engine and closes the old one",
          wait_until(lambda: made and controller.worker.agent is made[0], 3)
          and fake.closed == 1 and made[0].kind == "api" and made[0].warmed == 1)
    check("changing the look applies at once", theme.current().dark)
    vp_app.make_agent = real_make
    fake = made[0]
    fake.confirm, fake.status = controller.worker._confirm, controller.worker._status
    controller._apply_settings(Settings(hotkey=[0x11, 0x5B], sounds=False, connection="api",
                                        listen_mode="hold",
                                        theme="light"))
    check("and back to light", not theme.current().dark)
    controller.new_conversation()
    wait_until(lambda: fake.resets == 1, 3)
    check("new conversation resets", fake.resets == 1)
    controller._refresh_hook()
    check("keyboard hook survives a refresh", wait_until(lambda: controller.hotkeys.running, 2))

    controller.quit()
    pump(0.3)
    check("quits cleanly", not controller.hotkeys.running and not controller.tray.isVisible()
          and fake.closed == 1)


if __name__ == "__main__":
    write_ico(ASSETS_DIR / "icon.ico")
    check("icon file written", (ASSETS_DIR / "icon.ico").stat().st_size > 2000)
    test_overlay()
    test_confirm()
    test_command_bar()
    test_settings()
    test_microphone()
    test_controller()
    print(f"\nALL PASSED ({passed} checks)")
