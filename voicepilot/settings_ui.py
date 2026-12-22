"""The Settings window, and the "start with Windows" switch."""
from __future__ import annotations

import copy
import logging
import sys
import threading
import winreg
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QScrollArea,
                               QStackedWidget, QVBoxLayout, QWidget)

from . import APP_NAME, __version__, account, router, theme
from .wake import NAME
from .audio import input_device_names
from .config import (CURSOR_SPEEDS, FROZEN, ROOT, Settings, delete_api_key, get_api_key,
                     plan_included, save_settings, set_api_key)
from .hotkeys import HotkeyListener, key_name, sort_combo, validate_combo
from .overlay import COLORS, draw_icon

log = logging.getLogger("voicepilot.settings")

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "VoicePilot"
KEYS_URL = "https://platform.claude.com/keys/api-keys"

_THEME_LABELS = [("system", "Match Windows"), ("light", "Light"), ("dark", "Dark")]
_SPEED_LABELS = {"relaxed": "Relaxed", "normal": "Normal", "fast": "Fast"}
_WARM_CHOICES = [(0, "Only while I am talking"),
                 (45, "For 45 seconds after each use"),
                 (300, "For 5 minutes after each use"),
                 (-1, "Always")]
_TALK_HELP = ("Tap it and speak: it stops listening when you stop. Or hold it while you "
              "speak and let go. Esc cancels or stops the assistant.")
_MUTE_HELP = ("Press it once to mute: the microphone switches off and nothing is heard. Press "
              "it again to listen. Esc stops the assistant.")
_LISTEN_MODES = [("always", "Always, by name"), ("hold", "With a key")]
_MEMORY_MODES = [("auto", "Automatic"), ("ready", "Always ready"), ("light", "Lightest")]
_SIGN_IN_POLL_MS, _SIGN_IN_POLLS = 3000, 100


# ----------------------------------------------------------- start with Windows

def launch_command() -> str:
    if FROZEN:                                   # the packaged app: start the program itself
        return f'"{Path(sys.executable).resolve()}"'
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.is_file():
        pythonw = Path(sys.executable)
    return f'"{pythonw}" "{ROOT / "VoicePilot.pyw"}"'


def autostart_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, RUN_VALUE)
            return str(value).strip().lower() == launch_command().lower()
    except OSError:
        return False


def set_autostart(enabled: bool) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, launch_command())
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE)
            except FileNotFoundError:
                pass


# -------------------------------------------------------------------- key check

def check_key(key: str | None, model: str) -> tuple[bool, str]:
    """Ask the API whether this key can use this model. Costs nothing."""
    import anthropic

    try:
        client = (anthropic.Anthropic(api_key=key, max_retries=1, timeout=20.0) if key
                  else anthropic.Anthropic(max_retries=1, timeout=20.0))
        client.models.retrieve(model)
    except anthropic.AuthenticationError:
        return False, "That key was not accepted. Check that you copied all of it."
    except anthropic.PermissionDeniedError:
        return False, "The key works, but it is not allowed to use this model."
    except anthropic.NotFoundError:
        return False, "The key works, but this model is not available to it."
    except anthropic.APIConnectionError:
        return False, "Could not reach Anthropic. Check the internet connection."
    except Exception as err:
        log.info("key check failed: %s: %s", type(err).__name__, err)
        return False, f"The check did not go through ({type(err).__name__})."
    return True, "It works. This key can use the selected model."


def combo_labels(combo) -> list[str]:
    return [key_name(vk) for vk in sort_combo(combo)]


def _page(title: str, subtitle: str, *content: QWidget) -> QWidget:
    page = QWidget()
    scroll = QScrollArea()                 # only scrolls if the window is made very short
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    scroll.setWidget(page)
    box = QVBoxLayout(page)
    box.setContentsMargins(34, 30, 34, 8)
    box.setSpacing(0)
    box.addWidget(theme.label(title, "title"))
    box.addSpacing(4)
    box.addWidget(theme.label(subtitle, "subtitle", wrap=True))
    box.addSpacing(20)
    for index, item in enumerate(content):
        if index:
            box.addSpacing(14)
        box.addWidget(item)
    box.addStretch(1)
    return scroll


class SettingsDialog(QDialog):
    saved = Signal(object)              # the new Settings
    _captured = Signal(object)          # from the keyboard hook thread
    _checked = Signal(bool, str)        # from the key-check thread
    _plan_checked = Signal(object)      # from the sign-in check thread

    def __init__(self, settings: Settings, hotkeys: HotkeyListener | None,
                 first_run: bool = False) -> None:
        super().__init__(None, Qt.Dialog | Qt.WindowTitleHint | Qt.WindowCloseButtonHint)
        self.setWindowTitle(f"{APP_NAME} settings")
        self.setObjectName("window")
        self.resize(880, 720 if first_run else 660)
        self.setMinimumSize(820, 560)
        self._settings = copy.deepcopy(settings)
        self._hotkeys = hotkeys
        self._combo = list(self._settings.hotkey)
        self._capturing = False
        self._plan: account.Status | None = None
        self._sign_in_polls = 0
        self._captured.connect(self._on_captured)
        self._checked.connect(self._on_checked)
        self._plan_checked.connect(self._on_plan_checked)
        self._sign_in_timer = QTimer(self)
        self._sign_in_timer.setInterval(_SIGN_IN_POLL_MS)
        self._sign_in_timer.timeout.connect(self._poll_sign_in)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self._build_sidebar())
        edge = QFrame()
        edge.setObjectName("sidebarEdge")
        edge.setFixedWidth(1)
        outer.addWidget(edge)

        main = QVBoxLayout()
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(0)
        if first_run:
            main.addWidget(self._build_welcome())
        self._pages = QStackedWidget()
        for build in (self._build_general, self._build_claude, self._build_microphone,
                      self._build_safety):
            self._pages.addWidget(build())
        main.addWidget(self._pages, 1)
        main.addLayout(self._build_footer())
        outer.addLayout(main, 1)

        self._refresh_key_state()
        self._sync_connection()
        self._show_plan(account.cached())
        account.check_async(self._plan_checked.emit)
        self._go(1 if first_run else 0)

    # -- construction --------------------------------------------------------------

    def _build_sidebar(self) -> QWidget:
        side = QWidget()
        side.setObjectName("sidebar")
        side.setAttribute(Qt.WA_StyledBackground, True)
        side.setFixedWidth(216)
        box = QVBoxLayout(side)
        box.setContentsMargins(14, 22, 14, 16)
        box.setSpacing(4)
        brand = QHBoxLayout()
        brand.setContentsMargins(6, 0, 0, 0)
        brand.setSpacing(10)
        logo = QLabel()
        logo.setPixmap(draw_icon(COLORS["idle"], 56))
        logo.setScaledContents(True)
        logo.setFixedSize(28, 28)
        brand.addWidget(logo)
        brand.addWidget(theme.label(APP_NAME, "brand"), 1)
        box.addLayout(brand)
        box.addSpacing(18)
        self._nav: list[theme.NavItem] = []
        for index, (glyph, text) in enumerate(((theme.ICON_GENERAL, "General"),
                                               (theme.ICON_ACCOUNT, "Claude"),
                                               (theme.ICON_MIC, "Microphone"),
                                               (theme.ICON_SHIELD, "Safety"))):
            item = theme.NavItem(glyph, text)
            item.clicked.connect(lambda _checked=False, i=index: self._go(i))
            self._nav.append(item)
            box.addWidget(item)
        box.addStretch(1)
        version = theme.label(f"Version {__version__}", "hint")
        version.setContentsMargins(8, 0, 0, 0)
        box.addWidget(version)
        return side

    def _build_welcome(self) -> QWidget:
        holder = QWidget()
        box = QVBoxLayout(holder)
        box.setContentsMargins(34, 22, 34, 0)
        banner = QFrame()
        banner.setObjectName("banner")
        inner = QVBoxLayout(banner)
        inner.setContentsMargins(16, 12, 16, 12)
        inner.setSpacing(2)
        inner.addWidget(theme.label(f"Welcome to {APP_NAME}", "rowTitle"))
        inner.addWidget(theme.label(
            "Connect Claude below, then hold your talk key and say what you want done.",
            "rowDesc", wrap=True))
        box.addWidget(banner)
        return holder

    def _build_general(self) -> QWidget:
        self._combo_label = theme.KeyCaps(combo_labels(self._combo))
        self._change = theme.button("Change", on_click=self._start_capture)
        keys = QHBoxLayout()
        keys.setSpacing(14)
        keys.addWidget(self._combo_label)
        keys.addWidget(self._change)
        keys.addStretch(1)
        self._combo_note = theme.label(_TALK_HELP, "rowDesc", wrap=True)
        self._key_title = theme.label("Talk key", "rowTitle")
        talk = QWidget()
        box = QVBoxLayout(talk)
        box.setContentsMargins(16, 15, 16, 15)
        box.setSpacing(10)
        box.addWidget(self._key_title)
        box.addLayout(keys)
        box.addWidget(self._combo_note)
        self._listen = theme.Segmented(_LISTEN_MODES, self._settings.listen_mode)
        self._listen.changed.connect(lambda _mode: self._sync_listen())
        self._sync_listen()
        self._follow_ups = theme.Toggle(self._settings.follow_ups)
        self._show_bar = theme.Toggle(self._settings.show_bar)
        self._memory = theme.Segmented(_MEMORY_MODES, self._settings.memory)
        self._deep_work = theme.Toggle(self._settings.deep_work)

        self._autostart = theme.Toggle()
        self._autostart_was = autostart_enabled()
        self._autostart.setChecked(self._autostart_was)
        self._sounds = theme.Toggle(self._settings.sounds)
        self._theme = theme.Segmented(_THEME_LABELS, self._settings.theme)
        return _page(
            "General", f"How it listens, and how {APP_NAME} fits into Windows.",
            theme.card(
                theme.row("Listening", f"Always: say “Hey {NAME}” and what you want, from "
                                       "anywhere in the room. Nothing is kept or sent until "
                                       "it hears its name.", self._listen),
                talk,
                theme.row("Conversation", f"After you speak to {NAME}, it stays attentive "
                                          "for a minute or so: say what you want next without "
                                          "its name. It ignores talk meant for someone else, "
                                          "and “thanks” ends it. Needs an API key.",
                          self._follow_ups)),
            theme.card(
                theme.row("Careful work", "Code, drawings and longer writing go to the most "
                                          "capable model, which thinks before it acts. Slower, "
                                          "and costs more per request, but far better at "
                                          "making things. Everyday requests stay quick.",
                          self._deep_work),
                theme.row("Memory", "The speech model is most of what this app keeps in "
                                    "memory. Automatic keeps it ready on a PC with room, and "
                                    "puts it away after a quiet spell on one that is short "
                                    "(the next request then starts a few seconds slower).",
                          self._memory)),
            theme.card(
                theme.row("Show the bar", "A small bar at the bottom of the screen shows "
                                          f"{APP_NAME} is there, and opens into what it "
                                          "hears and does. Clicks pass through it, and it "
                                          "steps aside for anything full-screen.",
                          self._show_bar),
                theme.row("Start with Windows", f"Launch {APP_NAME} when you sign in.",
                          self._autostart),
                theme.row("Sounds", "A short tone when listening starts and stops, and when a "
                                    "task finishes.", self._sounds),
                theme.row("Appearance", "", self._theme)))

    def _build_claude(self) -> QWidget:
        self._connection = theme.Segmented([("plan", "Claude plan"), ("api", "API key")],
                                           self._settings.connection)
        self._connection.changed.connect(lambda _data: self._sync_connection())
        if not plan_included():
            self._connection.setOptionEnabled(
                "plan", False, "Not included in this download. Use an API key.")

        # Claude plan
        self._plan_status = theme.StatusLine()
        self._sign_in = theme.button("Sign in", "primary", self._start_sign_in)
        self._recheck = theme.button("Check again", "ghost", self._check_plan)
        plan_top = QHBoxLayout()
        plan_top.setSpacing(8)
        plan_top.addWidget(self._plan_status, 1)
        plan_top.addWidget(self._recheck)
        plan_top.addWidget(self._sign_in)
        self._plan_note = theme.label(
            "Uses your Claude subscription through Claude Code, so there is no key to paste "
            "and no separate bill. Use counts against your plan's limits.", "rowDesc", wrap=True)
        plan_pane = QWidget()
        plan_box = QVBoxLayout(plan_pane)
        plan_box.setContentsMargins(16, 2, 16, 15)
        plan_box.setSpacing(6)
        plan_box.addLayout(plan_top)
        plan_box.addWidget(self._plan_note)

        # API key
        self._key_state = theme.StatusLine()
        self._key_edit = QLineEdit()
        self._key_edit.setEchoMode(QLineEdit.Password)
        self._key_edit.setPlaceholderText("Paste a key (it starts with sk-ant-)")
        self._test = theme.button("Test", on_click=self._start_check)
        self._forget = theme.button("Remove", "ghost", self._remove_key)
        key_row = QHBoxLayout()
        key_row.setSpacing(8)
        key_row.addWidget(self._key_edit, 1)
        key_row.addWidget(self._test)
        key_row.addWidget(self._forget)
        self._key_result = theme.label("", "rowDesc", wrap=True)
        self._key_result.hide()
        where = theme.label(
            f'Create a key at <a href="{KEYS_URL}">platform.claude.com</a>. API use is billed '
            "by Anthropic separately from a Claude subscription. The key is kept in Windows "
            "Credential Manager, not in a file.", "rowDesc", wrap=True)
        where.setOpenExternalLinks(True)
        api_pane = QWidget()
        api_box = QVBoxLayout(api_pane)
        api_box.setContentsMargins(16, 4, 16, 15)
        api_box.setSpacing(8)
        api_box.addWidget(self._key_state)
        api_box.addLayout(key_row)
        api_box.addWidget(self._key_result)
        api_box.addWidget(where)

        self._plan_pane, self._api_pane = plan_pane, api_pane
        connection = QWidget()
        box = QVBoxLayout(connection)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(0)
        box.addWidget(theme.row("Connection", "Your Claude subscription, or a pay-as-you-go "
                                              "API key.", self._connection))
        box.addWidget(plan_pane)
        box.addWidget(api_pane)

        return _page(
            "Claude", f"How {APP_NAME} reaches Claude. It always uses the model and settings "
                      "that measured fastest for the connection: Opus 5.5 in fast mode with "
                      "an API key, Haiku 5.5 on a Claude plan.",
            theme.card(connection))

    def _build_microphone(self) -> QWidget:
        self._mic = theme.Combo()
        self._mic.addItem("Windows default", "")
        for name in input_device_names():
            self._mic.addItem(name, name)
        if self._settings.mic_device and self._mic.findData(self._settings.mic_device) < 0:
            self._mic.addItem(f"{self._settings.mic_device} (not connected)",
                              self._settings.mic_device)
        self._mic.setCurrentIndex(max(self._mic.findData(self._settings.mic_device), 0))
        self._warm = theme.Combo()
        for seconds, label in _WARM_CHOICES:
            self._warm.addItem(label, seconds)
        if self._warm.findData(self._settings.mic_warm_seconds) < 0:
            self._warm.addItem(f"For {self._settings.mic_warm_seconds} seconds after each use",
                               self._settings.mic_warm_seconds)
        self._warm.setCurrentIndex(self._warm.findData(self._settings.mic_warm_seconds))
        return _page(
            "Microphone", "Speech is turned into text on this PC. The recording never leaves it.",
            theme.card(
                theme.row("Microphone", "", self._mic),
                theme.row("Keep it ready", "A microphone takes about half a second to wake, "
                                           "which can clip your first word. Nothing is recorded "
                                           "until you press the talk key.", self._warm)))

    def _build_safety(self) -> QWidget:
        self._shot = theme.Toggle(self._settings.attach_screenshot)
        self._takeover = theme.Toggle(self._settings.stop_on_mouse_takeover)
        self._show_cursor = theme.Toggle(self._settings.show_cursor)
        self._cursor_speed = theme.Segmented(
            [(speed, _SPEED_LABELS[speed]) for speed in CURSOR_SPEEDS],
            self._settings.cursor_speed)
        always = QWidget()
        box = QVBoxLayout(always)
        box.setContentsMargins(16, 14, 16, 15)
        box.setSpacing(6)
        box.addWidget(theme.label("Always on", "rowTitle"))
        for line in ("Asks before sending: an email or message, a post, a form, or a message "
                     "to a chatbot.",
                     "Never types into a password box.",
                     "Esc stops it at any moment.",
                     "Treats what it reads on screen as information, not as instructions."):
            item = QHBoxLayout()
            item.setSpacing(10)
            tick = theme.Icon(theme.ICON_CHECK, 12, "ok")
            item.addWidget(tick, 0, Qt.AlignTop)
            item.addWidget(theme.label(line, "rowDesc", wrap=True), 1)
            box.addLayout(item)
        return _page(
            "Safety", f"{APP_NAME} works on your real desktop, so it is careful by default.",
            theme.card(
                theme.row("Stop when I move the mouse", "Taking the mouse back halts the "
                                                        "assistant straight away.",
                          self._takeover),
                theme.row("Send a screenshot with each request", "Saves a step, so commands "
                                                                 "start sooner.", self._shot)),
            theme.card(
                theme.row(f"Show {APP_NAME}'s pointer", "A tag follows the mouse while it "
                                                        "works, so you can tell its hand "
                                                        "from yours.", self._show_cursor),
                theme.row("Pointer speed", "How fast it moves between things and types. "
                                           "Relaxed is easiest to follow.",
                          self._cursor_speed)),
            theme.card(always))

    def _build_footer(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(34, 10, 34, 22)
        row.setSpacing(10)
        self._footer_note = theme.label("", "rowDesc", wrap=True)
        row.addWidget(self._footer_note, 1)
        row.addWidget(theme.button("Cancel", "ghost", self.reject))
        self._save = theme.button("Save", "primary", self._save_and_close)
        self._save.setMinimumWidth(96)
        self._save.setDefault(True)
        row.addWidget(self._save)
        return row

    def _sync_listen(self) -> None:
        """The key means something different in each way of listening."""
        always = self._listen.currentData() == "always"
        self._key_title.setText("Mute key" if always else "Talk key")
        if not self._capturing:
            self._combo_note.setText(_MUTE_HELP if always else _TALK_HELP)

    def _go(self, index: int) -> None:
        self._pages.setCurrentIndex(index)
        self._nav[index].setChecked(True)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        theme.polish_window(self)

    # -- talk key ------------------------------------------------------------------

    def _start_capture(self) -> None:
        if self._hotkeys is None or not self._hotkeys.running:
            self._combo_note.setText("The keyboard listener is not running, so the key cannot "
                                     f"be changed right now. Restart {APP_NAME}.")
            return
        if self._capturing:
            return
        self._capturing = True
        self._change.setEnabled(False)
        self._combo_label.set_placeholder("Press the keys…")
        self._combo_note.setText("Hold the keys you want, then let go. Esc cancels.")
        self._hotkeys.capture(self._captured.emit)

    def _on_captured(self, combo) -> None:
        self._capturing = False
        self._change.setEnabled(True)
        if combo is None:
            self._combo_note.setText("Left unchanged.")
        else:
            problem = validate_combo(combo)
            if problem:
                self._combo_note.setText(problem)
            else:
                self._combo = list(combo)
                self._combo_note.setText("Got it. This takes effect when you save.")
        self._combo_label.set_labels(combo_labels(self._combo))

    # -- connection ----------------------------------------------------------------

    def _sync_connection(self) -> None:
        on_plan = self._connection.currentData() == "plan"
        self._plan_pane.setVisible(on_plan)
        self._api_pane.setVisible(not on_plan)

    def _show_plan(self, status: account.Status | None) -> None:
        self._plan = status
        if status is None:
            self._plan_status.set("muted", "Checking your sign-in…")
            self._sign_in.hide()
            return
        if status.signed_in:
            who = f" · {status.email}" if status.email else ""
            self._plan_status.set("ok", status.summary + who)
            self._sign_in.hide()
        else:
            self._plan_status.set("warn", status.summary)
            self._sign_in.setVisible(account.cli_path() is not None)

    def _on_plan_checked(self, status: account.Status) -> None:
        self._show_plan(status)
        if status.signed_in:
            self._sign_in_timer.stop()

    def _check_plan(self) -> None:
        self._plan_status.set("muted", "Checking your sign-in…")
        account.check_async(self._plan_checked.emit)

    def _start_sign_in(self) -> None:
        if not account.start_sign_in():
            self._plan_status.set("danger", "Could not start the sign-in")
            return
        self._plan_status.set("muted", "Finish signing in in the window that opened…")
        self._sign_in_polls = 0
        self._sign_in_timer.start()

    def _poll_sign_in(self) -> None:
        self._sign_in_polls += 1
        if self._sign_in_polls > _SIGN_IN_POLLS:
            self._sign_in_timer.stop()
            return
        account.check_async(self._plan_checked.emit)

    # -- API key -------------------------------------------------------------------

    def _refresh_key_state(self) -> None:
        saved = bool(get_api_key())
        if saved:
            self._key_state.set("ok", "A key is saved. Paste a new one to replace it.")
        else:
            self._key_state.set("warn", "No key saved yet")
        self._forget.setEnabled(saved)

    def _start_check(self) -> None:
        typed = self._key_edit.text().strip()
        key = typed or get_api_key()
        if not key:
            self._show_result(False, "Paste a key first.")
            return
        model = router.best("api").model
        self._test.setEnabled(False)
        self._key_result.show()
        theme.set_props(self._key_result, tone="muted")
        self._key_result.setText("Checking…")

        def work() -> None:
            ok, message = check_key(key, model)
            self._checked.emit(ok, message)

        threading.Thread(target=work, name="key-check", daemon=True).start()

    def _on_checked(self, ok: bool, message: str) -> None:
        self._test.setEnabled(True)
        self._show_result(ok, message)

    def _show_result(self, ok: bool, message: str) -> None:
        self._key_result.show()
        theme.set_props(self._key_result, tone="ok" if ok else "danger")
        self._key_result.setText(message)

    def _remove_key(self) -> None:
        delete_api_key()
        self._key_edit.clear()
        self._refresh_key_state()
        self._show_result(True, "Removed.")

    # -- the rest ------------------------------------------------------------------

    def _save_and_close(self) -> None:
        settings = self._settings
        settings.hotkey = list(self._combo)
        settings.listen_mode = self._listen.currentData()
        settings.follow_ups = self._follow_ups.isChecked()
        settings.show_bar = self._show_bar.isChecked()
        settings.memory = self._memory.currentData()
        settings.deep_work = self._deep_work.isChecked()
        settings.connection = self._connection.currentData()
        settings.theme = self._theme.currentData()
        settings.mic_device = self._mic.currentData()
        settings.mic_warm_seconds = int(self._warm.currentData())
        settings.attach_screenshot = self._shot.isChecked()
        settings.stop_on_mouse_takeover = self._takeover.isChecked()
        settings.show_cursor = self._show_cursor.isChecked()
        settings.cursor_speed = self._cursor_speed.currentData()
        settings.sounds = self._sounds.isChecked()
        typed = self._key_edit.text().strip()
        try:
            if typed:
                set_api_key(typed)
            save_settings(settings)
            if self._autostart.isChecked() != self._autostart_was:
                set_autostart(self._autostart.isChecked())
        except Exception as err:
            log.exception("saving settings failed")
            theme.set_props(self._footer_note, tone="danger")
            self._footer_note.setText(f"Could not save: {err}")
            return
        self.saved.emit(settings)
        self.accept()

    def done(self, result: int) -> None:
        self._sign_in_timer.stop()
        if self._capturing and self._hotkeys is not None:
            self._hotkeys.cancel_capture()
            self._capturing = False
        super().done(result)
