"""Real keyboard hook and real mouse/keyboard input, aimed only at this script's own window.

A small test window opens, the mouse moves to it and text is typed into it; then the
mouse is put back. Before every action the script checks that its own window is the
active one and gives up rather than type anywhere else. Run:

    .venv\\Scripts\\python.exe tests\\test_input.py
"""
from __future__ import annotations

import ctypes
import os
import re
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import (QApplication, QLineEdit, QPlainTextEdit, QPushButton, QVBoxLayout,
                               QWidget)

from voicepilot import tools, uia, winapps
from voicepilot.computer import (INPUT, INPUT_KEYBOARD, KEYBDINPUT, KEYEVENTF_KEYUP, Computer,
                                 Stopped, _EXTENDED_VKS, KEYEVENTF_EXTENDEDKEY, cursor_pos,
                                 foreground_blocks_input, user32)
from voicepilot.hotkeys import HotkeyListener

app = QApplication(sys.argv)
passed = 0
CTRL, SHIFT, SPACE, ESC, F9, KEY_A, KEY_D = 0x11, 0x10, 0x20, 0x1B, 0x78, 0x41, 0x44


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
        time.sleep(0.005)


def act(action):
    """Run ``action`` off the UI thread while the test window keeps processing messages."""
    box: dict = {}

    def work() -> None:
        try:
            box["value"] = action()
        except BaseException as err:
            box["error"] = err

    thread = threading.Thread(target=work)
    thread.start()
    while thread.is_alive():
        app.processEvents()
        time.sleep(0.002)
    if "error" in box:
        raise box["error"]
    return box.get("value")


def user_key(vk: int, up: bool = False) -> None:
    """Press a key the way a person would: no tag marking it as the assistant's."""
    flags = (KEYEVENTF_KEYUP if up else 0) | (KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0)
    event = INPUT(type=INPUT_KEYBOARD)
    event.ki = KEYBDINPUT(wVk=vk, wScan=user32.MapVirtualKeyW(vk, 0), dwFlags=flags, time=0,
                          dwExtraInfo=0)
    assert user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(INPUT)) == 1
    pump(0.06)


class KeyLog(QObject):
    """Records which key presses actually reach the test window."""

    def __init__(self) -> None:
        super().__init__()
        self.keys: list[int] = []

    def eventFilter(self, _obj, event) -> bool:
        if event.type() == QEvent.KeyPress and not event.isAutoRepeat():
            self.keys.append(event.key())
        return False


class TestWindow(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Voice Pilot input test")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.resize(520, 360)
        self.clicks = 0
        self.edit = QPlainTextEdit()
        self.secret = QLineEdit()
        self.secret.setEchoMode(QLineEdit.Password)
        self.secret.setAccessibleName("Password")
        self.button = QPushButton("Send")
        self.button.setMinimumHeight(40)
        self.button.clicked.connect(self._clicked)
        layout = QVBoxLayout(self)
        layout.addWidget(self.edit)
        layout.addWidget(self.secret)
        layout.addWidget(self.button)
        self.log = KeyLog()
        for widget in (self, self.edit, self.secret, self.button):
            widget.installEventFilter(self.log)

    def _clicked(self) -> None:
        self.clicks += 1

    def screen_point(self, widget) -> tuple[int, int]:
        point = widget.mapToGlobal(widget.rect().center())
        ratio = self.devicePixelRatioF()
        return int(point.x() * ratio), int(point.y() * ratio)


window = TestWindow()
window.show()
pump(0.4)
HWND = int(window.winId())


def ensure_front() -> None:
    if user32.GetForegroundWindow() != HWND:
        winapps.focus(HWND)
        pump(0.2)
    if user32.GetForegroundWindow() != HWND:
        print("GAVE UP: the test window is not the active window, so nothing more was typed "
              "or clicked. Leave the keyboard and mouse alone for a few seconds and rerun.")
        sys.exit(2)


# --------------------------------------------------------------------- keyboard hook

def test_hook() -> None:
    print("keyboard hook (talk key, Esc, the assistant's own key presses)")
    fired = {"down": 0, "up": 0, "cancel": 0, "escape": 0}
    armed = [False]

    def bump(name: str):
        return lambda: fired.__setitem__(name, fired[name] + 1)

    listener = HotkeyListener([CTRL, SHIFT, SPACE], bump("down"), bump("up"), bump("cancel"),
                              bump("escape"), lambda: armed[0])
    listener.start()
    pump(0.4)
    check("hook installed", listener.running)
    try:
        ensure_front()
        window.edit.setFocus()
        pump(0.1)
        log = window.log

        user_key(KEY_A)
        user_key(KEY_A, up=True)
        # (Either case: Caps Lock may be on, and that is the user's business.)
        check("ordinary typing passes straight through", window.edit.toPlainText().lower() == "a"
              and fired == {"down": 0, "up": 0, "cancel": 0, "escape": 0}, window.edit.toPlainText())

        ensure_front()
        log.keys.clear()
        user_key(CTRL)
        user_key(SHIFT)
        check("modifiers alone do not trigger", fired["down"] == 0)
        user_key(SPACE)
        check("talk key down fires once", fired["down"] == 1 and fired["up"] == 0)
        user_key(SPACE)
        user_key(SPACE)
        check("holding it (auto-repeat) does not fire again", fired["down"] == 1)
        user_key(SPACE, up=True)
        check("letting go fires key up", fired["up"] == 1)
        user_key(SHIFT, up=True)
        user_key(CTRL, up=True)
        check("the talk key never reaches the app underneath", Qt.Key_Space not in log.keys
              and window.edit.toPlainText() == "a", str(log.keys))
        check("no stray events", fired == {"down": 1, "up": 1, "cancel": 0, "escape": 0}, str(fired))

        ensure_front()
        log.keys.clear()
        user_key(ESC)
        user_key(ESC, up=True)
        check("Esc is left alone while idle", Qt.Key_Escape in log.keys and fired["escape"] == 0)
        armed[0] = True
        log.keys.clear()
        user_key(ESC)
        user_key(ESC, up=True)
        check("Esc is taken while the assistant is active", fired["escape"] == 1
              and Qt.Key_Escape not in log.keys, str(log.keys))

        # Keys the assistant itself presses carry a tag and must never count.
        ensure_front()
        assistant = Computer(detect_takeover=False)
        assistant.key("ctrl+shift+space")
        assistant.key("Escape")
        pump(0.2)
        check("the assistant cannot press its own talk key or stop itself",
              fired == {"down": 1, "up": 1, "cancel": 0, "escape": 1}, str(fired))
        armed[0] = False

        # A talk key made only of modifiers.
        listener.set_combo([CTRL, SHIFT])
        ensure_front()
        user_key(CTRL)
        user_key(SHIFT)
        check("modifier-only talk key fires", fired["down"] == 2)
        user_key(SHIFT, up=True)
        check("and releases", fired["up"] == 2)
        user_key(CTRL, up=True)
        user_key(CTRL)
        user_key(SHIFT)
        user_key(KEY_D)
        check("a real shortcut that starts with the talk keys cancels listening",
              fired["down"] == 3 and fired["cancel"] == 1)
        for vk in (KEY_D, SHIFT, CTRL):
            user_key(vk, up=True)
        check("and does not then report a key up", fired["up"] == 2)

        # Started while the talk key is still held: Windows is told its modifiers are up,
        # so the assistant's clicks and typing are not shortcuts; the key still ends when
        # the user lets go.
        ensure_front()
        before = dict(fired)
        user_key(CTRL)
        user_key(SHIFT)
        check("held talk key fires", fired["down"] == before["down"] + 1)
        check("Windows sees Ctrl and Shift held",
              user32.GetAsyncKeyState(CTRL) & 0x8000 and user32.GetAsyncKeyState(SHIFT) & 0x8000)
        check("releasing them for the assistant works", listener.release_modifiers())
        pump(0.1)
        check("now Windows sees them up, though they are still held",
              not user32.GetAsyncKeyState(CTRL) & 0x8000
              and not user32.GetAsyncKeyState(SHIFT) & 0x8000)
        for _ in range(3):              # the keyboard's auto-repeat while they are held
            user_key(CTRL)
            user_key(SHIFT)
        check("auto-repeat of the held keys is swallowed",
              not user32.GetAsyncKeyState(CTRL) & 0x8000
              and not user32.GetAsyncKeyState(SHIFT) & 0x8000
              and fired["down"] == before["down"] + 1 and fired["cancel"] == before["cancel"])
        window.edit.clear()
        log.keys.clear()
        Computer(detect_takeover=False).type("ab")
        pump(0.2)
        check("the assistant types plain letters meanwhile, not shortcuts",
              window.edit.toPlainText() == "ab", repr(window.edit.toPlainText()))
        user_key(SHIFT, up=True)
        check("letting go still ends the talk key", fired["up"] == before["up"] + 1)
        user_key(CTRL, up=True)
        pump(0.1)
        user_key(KEY_A)
        user_key(KEY_A, up=True)
        check("afterwards the keyboard is back to normal",
              window.edit.toPlainText() == "aba" and fired["up"] == before["up"] + 1,
              repr(window.edit.toPlainText()))
        user_key(CTRL)
        check("a fresh Ctrl press counts normally again", user32.GetAsyncKeyState(CTRL) & 0x8000)
        user_key(CTRL, up=True)

        # Recording a new talk key in Settings.
        ensure_front()
        captured: list = []
        log.keys.clear()
        listener.capture(captured.append)
        user_key(CTRL)
        user_key(F9)
        user_key(F9, up=True)
        user_key(CTRL, up=True)
        check("a new talk key can be recorded", captured == [[CTRL, F9]], str(captured))
        check("and the keys pressed for it are swallowed", Qt.Key_F9 not in log.keys, str(log.keys))
        listener.capture(captured.append)
        user_key(ESC)
        user_key(ESC, up=True)
        check("Esc cancels recording", captured[-1] is None)

        # Typing instead of talking: after a tap, typed keys are ours, not the app's.
        ensure_front()
        window.edit.clear()
        window.edit.setFocus()
        pump(0.1)
        typed: list[str] = []
        listener.watch_typing(typed.append)
        user_key(0x25)                          # Left arrow: types nothing
        user_key(0x25, up=True)
        user_key(CTRL)
        user_key(KEY_A)                         # Ctrl+A: a shortcut
        user_key(KEY_A, up=True)
        user_key(CTRL, up=True)
        check("before the first character, keys that type nothing and shortcuts are left alone",
              typed == [] and not listener.taking_typing, str(typed))
        user_key(KEY_A)
        user_key(KEY_A, up=True)
        check("the first character typed is taken, and kept from the app in front",
              [t.lower() for t in typed] == ["a"] and listener.taking_typing
              and window.edit.toPlainText() == "", f"{typed} {window.edit.toPlainText()!r}")
        user_key(KEY_D)
        user_key(KEY_D, up=True)
        user_key(SPACE)
        user_key(SPACE, up=True)
        user_key(0x08)                          # Backspace
        user_key(0x08, up=True)
        user_key(0x0D)                          # Return
        user_key(0x0D, up=True)
        check("then every key is, with Backspace and Return as themselves",
              [t.lower() for t in typed] == ["a", "d", " ", "\b", "\n"]
              and window.edit.toPlainText() == "", f"{typed} {window.edit.toPlainText()!r}")
        armed[0] = False
        before = fired["escape"]
        user_key(ESC)
        user_key(ESC, up=True)
        check("Esc is left to whoever is listening for it", [t.lower() for t in typed][-1] == "\n"
              and len(typed) == 5 and fired["escape"] == before)
        listener.stop_typing()
        user_key(KEY_D)
        user_key(KEY_D, up=True)
        check("once the text box has the keyboard, keys go where the keyboard is again",
              window.edit.toPlainText().lower() == "d" and len(typed) == 5,
              f"{typed} {window.edit.toPlainText()!r}")
        window.edit.clear()
    finally:
        for vk in (SPACE, KEY_D, F9, SHIFT, CTRL, ESC):
            if user32.GetAsyncKeyState(vk) & 0x8000:
                user_key(vk, up=True)
        listener.stop()
    pump(0.2)
    check("hook removed", not listener.running)


# ------------------------------------------------------------------ mouse and keys

def test_input() -> None:
    print("real mouse and keyboard input")
    comp = Computer(detect_takeover=False)
    home = cursor_pos()
    try:
        ensure_front()
        window.edit.clear()
        comp.capture()
        check("active window is not blocking input", not foreground_blocks_input())
        on_display = comp.monitor.contains(*window.screen_point(window.button))
        check("screenshot is of the test window's display", on_display)

        bx, by = comp.to_shot(*window.screen_point(window.button))
        act(lambda: comp.left_click([bx, by]))
        pump(0.2)
        check("click lands on the button", window.clicks == 1, f"{window.clicks}")
        check("pointer reports where it is", comp.cursor_position() == f"X={bx}, Y={by}",
              comp.cursor_position())

        ensure_front()
        ex, ey = comp.to_shot(*window.screen_point(window.edit))
        act(lambda: comp.left_click([ex, ey]))
        pump(0.15)
        check("click focuses the text box", window.edit.hasFocus())
        text = "Hello, wörld! 123 – café \U0001F600\nLine two\tTabbed"
        started = time.perf_counter()
        act(lambda: comp.type(text))
        typing = time.perf_counter() - started
        pump(0.3)
        check("typing arrives exactly, accents, emoji, Enter and Tab included",
              window.edit.toPlainText() == text, repr(window.edit.toPlainText()))
        print(f"      typed {len(text)} characters in {typing * 1000:.0f} ms")

        ensure_front()
        act(lambda: comp.key("ctrl+a"))
        act(lambda: comp.key("BackSpace"))
        pump(0.15)
        check("Ctrl+A then Backspace clears it", window.edit.toPlainText() == "")
        act(lambda: comp.type("abc"))
        act(lambda: comp.key("Left Left"))
        act(lambda: comp.type("X"))
        pump(0.15)
        check("arrow keys move the caret", window.edit.toPlainText() == "aXbc", window.edit.toPlainText())
        act(lambda: comp.key("shift+Home"))
        act(lambda: comp.key("Delete"))
        pump(0.15)
        check("Shift+Home selects, Delete removes", window.edit.toPlainText() == "bc", window.edit.toPlainText())
        act(lambda: comp.key("End"))
        act(lambda: comp.key("Return", repeat=3))
        pump(0.15)
        check("repeat presses a key several times", window.edit.toPlainText() == "bc\n\n\n")

        ensure_front()
        window.edit.setPlainText("\n".join(f"line {i}" for i in range(300)))
        pump(0.1)
        bar = window.edit.verticalScrollBar()
        check("starts at the top", bar.value() == 0)
        act(lambda: comp.scroll("down", 5, coordinate=[ex, ey]))
        pump(0.3)
        down = bar.value()
        check("scrolling down moves the text", down > 0, str(down))
        act(lambda: comp.scroll("up", 2, coordinate=[ex, ey]))
        pump(0.3)
        check("scrolling up moves it back", 0 < bar.value() < down, f"{bar.value()} vs {down}")

        ensure_front()
        window.edit.setPlainText("alpha beta gamma")
        pump(0.1)
        rect = window.edit.cursorRect(window.edit.textCursor())
        word = window.edit.viewport().mapToGlobal(rect.center())
        ratio = window.devicePixelRatioF()
        wx, wy = comp.to_shot(int((word.x() + 12) * ratio), int(word.y() * ratio))
        act(lambda: comp.double_click([wx, wy]))
        pump(0.25)
        check("double-click selects a word", window.edit.textCursor().selectedText() == "alpha",
              repr(window.edit.textCursor().selectedText()))
        act(lambda: comp.triple_click([wx, wy]))
        pump(0.25)
        check("triple-click selects the line", window.edit.textCursor().selectedText() == "alpha beta gamma",
              repr(window.edit.textCursor().selectedText()))
        # Start from a clean slate: pressing inside an existing selection would begin a
        # drag-and-drop of that text, and a press too soon would count as a fourth click.
        window.edit.setPlainText("alpha beta gamma")
        pump(0.7)
        act(lambda: comp.left_click_drag([wx - 12, wy], [wx + 60, wy]))
        pump(0.25)
        check("dragging selects text", len(window.edit.textCursor().selectedText()) >= 4,
              repr(window.edit.textCursor().selectedText()))

        blocks = comp.zoom([max(bx - 100, 0), max(by - 40, 0), bx + 100, by + 40])
        check("zoom returns an enlarged image", blocks[0]["type"] == "image"
              and len(blocks[0]["source"]["data"]) > 500)

        # Taking over: the pointer is somewhere the assistant did not leave it.
        watchful = Computer(detect_takeover=True)
        watchful.capture()
        watchful.begin_batch()
        act(lambda: watchful.mouse_move([bx, by]))
        user32.SetCursorPos(cursor_pos()[0] - 150, cursor_pos()[1] - 90)
        try:
            watchful.left_click([bx, by])
            took_over = False
        except Stopped as stop:
            took_over = "moved the mouse" in str(stop)
        pump(0.1)
        check("moving the mouse stops the assistant before its next action",
              took_over and watchful.stop_event.is_set() and window.clicks == 1)
        watchful.begin_batch()
        check("a stopped assistant does nothing more", _raises_stopped(lambda: watchful.run("left_click", {"coordinate": [bx, by]}))
              and window.clicks == 1)

        # The pointer glides to its target in view instead of jumping there.
        comp.pace = "normal"
        far = (comp.monitor.left + 40, comp.monitor.top + 40)
        user32.SetCursorPos(*far)
        seen: list[tuple[int, int]] = []
        clicks: list[str] = []
        comp.on_pointer = clicks.append
        sampling = threading.Event()

        def sample() -> None:
            while not sampling.is_set():
                seen.append(cursor_pos())
                time.sleep(0.004)

        ensure_front()
        sampler = threading.Thread(target=sample)
        sampler.start()
        started = time.perf_counter()
        act(lambda: comp.left_click([bx, by]))
        took = time.perf_counter() - started
        sampling.set()
        sampler.join()
        pump(0.2)
        target = comp.to_screen([bx, by])
        between = {p for p in seen if p != far and p != target}
        check("the pointer glides through the points between", len(between) >= 8,
              f"{len(between)} in-between positions")
        check("it lands exactly on the target and clicks it",
              cursor_pos() == target and window.clicks == 2, f"{cursor_pos()} vs {target}")
        check("the click is announced for the on-screen pointer", clicks == ["click"], str(clicks))
        check("the glide takes a visible moment but not long", 0.05 <= took <= 0.6, f"{took:.2f}s")
        print(f"      glided and clicked in {took * 1000:.0f} ms")
        comp.on_pointer = None

        # Moving the mouse while it glides stops it, before it clicks.
        glider = Computer(detect_takeover=True)
        glider.pace = "relaxed"
        glider.capture()
        glider.begin_batch()
        user32.SetCursorPos(*far)
        box: dict = {}

        def glide() -> None:
            try:
                glider.left_click([bx, by])
                box["stopped"] = False
            except Stopped as stop:
                box["stopped"] = "moved the mouse" in str(stop)

        mover = threading.Thread(target=glide)
        mover.start()
        pump(0.15)
        for _ in range(8):              # a person's hand: several moves, not one
            user32.SetCursorPos(far[0] + 5, far[1] + 300)
            pump(0.02)
        mover.join(3)
        pump(0.1)
        check("moving the mouse mid-glide stops it before it clicks",
              box.get("stopped") is True and window.clicks == 2, str(box))

        # Typing is paced so it can be followed, except on Fast.
        ensure_front()
        act(lambda: comp.left_click([ex, ey]))
        act(lambda: comp.key("ctrl+a"))
        act(lambda: comp.key("BackSpace"))
        sentence = "Typed at a pace a person can follow on screen."
        comp.pace = "relaxed"
        started = time.perf_counter()
        act(lambda: comp.type(sentence))
        paced = time.perf_counter() - started
        pump(0.2)
        check("paced typing still arrives exactly", window.edit.toPlainText() == sentence,
              repr(window.edit.toPlainText()))
        act(lambda: comp.key("ctrl+a"))
        act(lambda: comp.key("BackSpace"))
        comp.pace = "fast"
        started = time.perf_counter()
        act(lambda: comp.type(sentence))
        quick = time.perf_counter() - started
        pump(0.2)
        check("fast typing arrives exactly too", window.edit.toPlainText() == sentence)
        check("relaxed pace types visibly, fast does not wait",
              paced >= 0.3 and quick < paced / 2, f"{paced:.2f}s vs {quick:.2f}s")
        print(f"      {len(sentence)} characters: {paced * 1000:.0f} ms at relaxed pace, "
              f"{quick * 1000:.0f} ms fast")
        comp.pace = "normal"
    finally:
        comp.release_all()
        user32.SetCursorPos(*home)


def test_glide_path() -> None:
    print("the pointer's path")
    from voicepilot.computer import Monitor, glide_path
    screen = Monitor(1, 0, 0, 1920, 1080)
    for start, end in (((10, 10), (1900, 1070)), ((1910, 5), (3, 1075)), ((960, 0), (960, 1079)),
                       ((0, 540), (1919, 540))):
        path = glide_path(*start, *end, screen)
        points = [path(i / 200) for i in range(201)]
        check(f"{start} to {end}: starts and ends exactly, never leaves the display",
              points[0] == start and points[-1] == end
              and all(screen.contains(x, y) for x, y in points))
    path = glide_path(100, 100, 900, 100, screen)
    middle = path(0.5)
    check("it bows a little to one side, not a ruler-straight line",
          0 < abs(middle[1] - 100) <= 40, str(middle))
    early, late = path(0.05), path(0.95)
    check("it eases in and out (slow at the ends, quick in the middle)",
          early[0] - 100 < 20 and 900 - late[0] < 20, f"{early} {late}")


def _raises_stopped(action) -> bool:
    try:
        action()
    except Stopped:
        return True
    return False


# ------------------------------------------------- accessibility and the guards

def test_accessibility_and_guards() -> None:
    print("reading controls, and the guards that depend on it")
    act(uia.warm_up)
    ensure_front()
    window.edit.setPlainText("some text")
    window.edit.setFocus()
    pump(0.2)
    comp = Computer(detect_takeover=False)
    comp.capture()
    home = cursor_pos()
    try:
        sx, sy = window.screen_point(window.button)
        act(lambda: uia.read_window(HWND))   # the first query switches the window's accessibility on
        element = act(lambda: uia.element_at(sx, sy))
        check("the control under a point is identified", element == {"type": "Button", "name": "Send"},
              str(element))
        check("a text box is not mistaken for a button",
              act(lambda: uia.element_at(*window.screen_point(window.edit))) is None)

        # Voice Pilot's own pointer badge must never hide the control under the pointer
        # from that check, or a click on "Send" would go unasked.
        from voicepilot.overlay import AgentCursor
        badge = AgentCursor()
        try:
            user32.SetCursorPos(sx, sy)
            badge.start()
            pump(0.3)
            ratio = badge.devicePixelRatioF()
            frame = badge.frameGeometry()
            left, top = frame.left() * ratio, frame.top() * ratio
            check("the pointer badge sits beside the pointer's tip, never on it",
                  badge.isVisible() and left > sx and top > sy, f"{left},{top} vs {sx},{sy}")
            check("it is left out of screenshots", badge.capture_excluded)
            element = act(lambda: uia.element_at(sx, sy))
            check("with the badge showing, the control under the pointer is still seen",
                  element == {"type": "Button", "name": "Send"}, str(element))
            # Point at the badge itself (as if it lagged over a target): never mistaken
            # for the app's control, and the check waits rather than report the badge.
            bx2, by2 = int((frame.left() + 40) * ratio), int((frame.top() + 33) * ratio)
            started = time.perf_counter()
            covered = act(lambda: uia.element_at(bx2, by2))
            check("a point under the badge is never reported as the badge",
                  covered is None or covered.get("name") not in ("Voice Pilot", "Freefall"),
                  str(covered))
            print(f"      point under the badge answered in "
                  f"{(time.perf_counter() - started) * 1000:.0f} ms")
        finally:
            badge.stop()
            badge.hide()
            pump(0.1)
        check("ordinary text box: typing allowed", act(uia.focused_is_password) is False)

        items = act(lambda: uia.read_window(HWND))
        names = {(i["type"], i["name"]) for i in items}
        check("window controls are listed", ("Button", "Send") in names, str(names))
        send = next(i for i in items if i["name"] == "Send")
        check("with accurate click points", abs(send["center"][0] - sx) <= 2 and abs(send["center"][1] - sy) <= 2,
              f"{send['center']} vs {(sx, sy)}")
        secret = [i for i in items if i["type"] == "Edit" and i["value"] == "(hidden)"]
        window.secret.setText("hunter2")
        pump(0.1)
        items = act(lambda: uia.read_window(HWND))
        check("password contents are never read out",
              not any("hunter2" in (i["value"] + i["name"]) for i in items), str(items))

        asked: list[tuple[str, str]] = []
        answer = [False]

        def confirm(action: str, details: str) -> bool:
            asked.append((action, details))
            return answer[0]

        executor = tools.Executor(comp, confirm)
        executor.settle = lambda max_wait, first=0.08, still_for=0.0: None

        class Call:
            def __init__(self, call_id, name, toolset=None, **inp):
                self.id, self.name, self.toolset_name, self.input = call_id, name, toolset, inp

        bx, by = comp.to_shot(sx, sy)
        before = window.clicks
        ensure_front()
        results, stopped = act(lambda: executor.run_batch([Call("c1", "left_click", "computer", coordinate=[bx, by])]))
        pump(0.2)
        check("clicking a real Send button asks first", len(asked) == 1 and "Send" in asked[0][0]
              and "Voice Pilot input test" in asked[0][1], str(asked))
        check("declined: the button is not clicked", window.clicks == before
              and results[0]["is_error"] is True and stopped is None)
        answer[0] = True
        ensure_front()
        results, _ = act(lambda: executor.run_batch([Call("c2", "left_click", "computer", coordinate=[bx, by])]))
        pump(0.2)
        check("approved: the button is clicked", window.clicks == before + 1 and "is_error" not in results[0])

        ensure_front()
        window.secret.setFocus()
        pump(0.2)
        check("password box is recognised", act(uia.focused_is_password) is True)
        results, _ = act(lambda: executor.run_batch([Call("c3", "type", "computer", text="oops")]))
        pump(0.2)
        check("nothing is typed into a password box", window.secret.text() == "hunter2"
              and results[0]["is_error"] is True and "password" in results[0]["content"])

        ensure_front()
        window.edit.setFocus()
        pump(0.1)
        results, _ = act(lambda: executor.run_batch([Call("c4", "read_ui"), Call("c5", "list_windows")]))
        listing = results[0]["content"]
        found = re.search(r'Button "Send" at \[(\d+), (\d+)\]', listing)
        check("read_ui gives names and screenshot click points", bool(found)
              and abs(int(found[1]) - bx) <= 2 and abs(int(found[2]) - by) <= 2, listing)
        check("read_ui hides the password", "hunter2" not in listing and '"(hidden)"' in listing, listing)
        check("looking only: no screenshot attached", isinstance(results[1]["content"], str))
        executor.settle = lambda max_wait, first=0.08, still_for=0.0: None
        results, _ = act(lambda: executor.run_batch([Call("c6", "mouse_move", "computer", coordinate=[bx, by])]))
        content = results[0]["content"]
        check("after an action a fresh screenshot is attached, with the window's controls",
              isinstance(content, list)
              and [b["type"] for b in content] == ["text", "text", "image", "text"]
              and 'Button "Send" at [' in content[-1]["text"], str(content[-1])[:300])
    finally:
        user32.SetCursorPos(*home)


if __name__ == "__main__":
    if ctypes.WinDLL("user32").GetKeyState(0x14) & 1:
        # These checks press real letter keys and compare what arrives, letter for letter.
        window.close()
        print("NOT RUN: Caps Lock is on. Turn it off and run this again.")
        sys.exit(2)
    try:
        test_glide_path()
        test_hook()
        test_input()
        test_accessibility_and_guards()
    finally:
        window.close()
        pump(0.1)
    print(f"\nALL PASSED ({passed} checks)")
