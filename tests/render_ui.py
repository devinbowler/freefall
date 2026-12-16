"""Draw every Voice Pilot window to PNG files, in light and dark, without showing them
for more than a blink. Handy when changing colours in voicepilot/theme.py. Run:

    .venv\\Scripts\\python.exe tests\\render_ui.py [output folder]
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QAction, QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QMenu

from voicepilot import account, theme
from voicepilot.config import ROOT, Settings
from voicepilot.overlay import (AgentCursor, CommandBar, ConfirmDialog, Overlay, draw_icon,
                                COLORS)
from voicepilot.settings_ui import SettingsDialog

OUT = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "data" / "preview")
app = QApplication(sys.argv)
account.check_async = lambda done=None: None           # do not start Claude Code for a picture


def pump(seconds: float = 0.15) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def save(widget, name: str, backdrop: str | None = None) -> None:
    """Save ``widget`` as a PNG; see-through windows are laid over ``backdrop``."""
    shot = widget.grab().toImage()
    if backdrop:
        canvas = QImage(shot.size(), QImage.Format_ARGB32_Premultiplied)
        canvas.setDevicePixelRatio(shot.devicePixelRatio())
        canvas.fill(QColor(backdrop))
        painter = QPainter(canvas)
        painter.drawImage(0, 0, shot)
        painter.end()
        shot = canvas
    path = os.path.join(OUT, name + ".png")
    shot.save(path)
    print(path)


def render(mode: str) -> None:
    palette = theme.apply(app, mode)
    desk = "#3A4A5C" if not palette.dark else "#10161D"

    for state, status in (("signed-in", account.Status(signed_in=True, plan="Team")),
                          ("signed-out", account.Status())):
        account.remember(status)
        first = state == "signed-out"
        dialog = SettingsDialog(Settings(), None, first_run=first)
        dialog.show()
        pump()
        pages = ("general", "claude", "microphone", "safety") if not first else ("claude",)
        for name in pages:
            dialog._go(("general", "claude", "microphone", "safety").index(name))
            pump()
            save(dialog, f"{mode}-settings-{name}" + ("-first-run" if first else ""))
        if not first:
            dialog._go(1)
            dialog._connection.setCurrentData("api")
            dialog._sync_connection()
            pump()
            save(dialog, f"{mode}-settings-claude-api")
        dialog.reject()

    prompt = ConfirmDialog("Send this email to Dana Lee",
                           "To: dana@example.org\nSubject: Friday's agenda\nNo attachments")
    prompt.present()
    pump(0.3)
    save(prompt, f"{mode}-prompt", desk)
    prompt.decline()

    bar = CommandBar()
    bar.present()
    bar.input.setText("Open Chrome and go to Gmail")
    pump(0.3)
    save(bar, f"{mode}-command-bar", desk)
    bar.hide()
    bar.input.clear()
    bar.show()
    pump(0.2)
    save(bar, f"{mode}-command-bar-empty", desk)
    bar.hide()

    menu = QMenu()
    theme.make_popup_rounded(menu)
    hint = QAction("Hold Ctrl+Shift+Space and speak", menu)
    hint.setEnabled(False)
    menu.addAction(hint)
    menu.addSeparator()
    menu.addAction("Type a command…")
    stop = menu.addAction("Stop")
    stop.setEnabled(False)
    menu.addAction("New conversation")
    menu.addSeparator()
    menu.addAction("Settings…")
    menu.addAction("Open the log")
    usage = QAction("On your Claude plan · 3 commands since launch", menu)
    usage.setEnabled(False)
    menu.addAction(usage)
    menu.addSeparator()
    menu.addAction("Quit")
    menu.popup(QPoint(200, 200))
    pump(0.3)
    save(menu, f"{mode}-tray-menu", desk)
    menu.hide()


def render_captions() -> None:
    overlay = Overlay()
    for kind, text in (("listening", "Listening"),
                       ("busy", "“Open Chrome and go to Gmail”  ·  Opening Chrome…"),
                       ("ok", "Gmail is open in Chrome with a new draft to Dana."),
                       ("error", "Your Claude sign-in needs renewing. Open Settings and sign in "
                                 "again."),
                       ("info", "Stopped.")):
        overlay.show_message(kind, text)
        if kind == "listening":
            for level in (0.03, 0.06, 0.09, 0.07, 0.08):
                overlay.set_level(level)
                pump(0.07)
        pump(0.3)
        save(overlay, f"caption-{kind}", "#3A4A5C")
    overlay.hide_now()


def render_pointer() -> None:
    """Voice Pilot's pointer badge, resting and mid-click. The real mouse arrow, which
    Windows draws over it, is not in the picture."""
    for mode in ("light", "dark"):
        theme.apply(app, mode)
        badge = AgentCursor()
        badge.start()
        pump(0.3)
        save(badge, f"{mode}-pointer", "#F3F1EC" if mode == "light" else "#26292E")
        badge.pulse()
        pump(0.1)
        save(badge, f"{mode}-pointer-click", "#F3F1EC" if mode == "light" else "#26292E")
        badge.stop()
        pump(0.3)


def render_icons() -> None:
    sheet = QImage(5 * 96, 96, QImage.Format_ARGB32_Premultiplied)
    sheet.fill(QColor("#E9EDF2"))
    painter = QPainter(sheet)
    for index, state in enumerate(("idle", "listening", "busy")):
        painter.drawPixmap(16 + index * 96, 16, draw_icon(COLORS[state], 64))
    painter.drawPixmap(16 + 3 * 96 + 16, 32, draw_icon(COLORS["idle"], 32))
    painter.drawPixmap(16 + 4 * 96 + 24, 40, draw_icon(COLORS["idle"], 16))
    painter.end()
    path = os.path.join(OUT, "icons.png")
    sheet.save(path)
    print(path)


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    for mode in ("light", "dark"):
        render(mode)
    render_captions()
    render_pointer()
    render_icons()
