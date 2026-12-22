"""What the user sees while working: the bar at the bottom of the screen and the
caption it opens into, the yes/no prompt, the type-a-command bar and the tray icons."""
from __future__ import annotations

import ctypes
import io
import math
from pathlib import Path

from PySide6.QtCore import (QBuffer, QEasingCurve, QEvent, QPointF, QRect, QRectF, Qt, QTimer,
                            QVariantAnimation, Signal)
from PySide6.QtGui import (QColor, QCursor, QFont, QFontMetrics, QGuiApplication, QIcon,
                           QLinearGradient, QPainter, QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import (QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QVBoxLayout, QWidget)

from . import APP_NAME, theme, uia

WDA_EXCLUDEFROMCAPTURE = 0x11

# Tray icon colours by state. These do not follow the light/dark theme: the icon sits
# on the taskbar, and red has to mean "the microphone is live" everywhere.
COLORS = {
    "idle": "#D4622B",
    "listening": "#E5484D",
    "busy": "#E9A23B",
    "ok": "#3DBB7E",
    "error": "#F26D6D",
    "info": "#9A958A",
    "muted": "#8E8A82",
    "attentive": "#2FA36B",       # in conversation: follow-ups need no name
}

# The caption is a dark panel in both themes, like a media overlay.
_PANEL, _PANEL_EDGE, _PANEL_TEXT = QColor(27, 26, 24, 244), QColor(255, 255, 255, 30), "#F4F2ED"
_SHADOW = 22                      # room around the panel for its shadow
_PAD_X, _PAD_Y, _MARK_W, _MAX_TEXT_W, _MAX_CHARS = 18, 13, 34, 560, 360
_BARS = (0.5, 0.85, 1.0, 0.85, 0.5)
# The bar at rest: a small pill at the bottom centre of the screen the mouse is on,
# always there so the user knows the assistant is. A caption opens out of it and
# closes back into it; nothing is created or shown at the moment a key is pressed.
_REST_W, _REST_H = 46, 9
_REST_GAP = 10                    # from the pill to the bottom of the work area
_CAPTION_GAP = 40                 # from a caption to the bottom of the work area
_OPEN_MS, _CLOSE_MS = 150, 120
_REST_FILL = {"idle": QColor(27, 26, 24, 205), "muted": QColor(60, 58, 54, 150),
              "attentive": QColor(27, 26, 24, 225)}
_REST_DOT = {"idle": None, "muted": None, "attentive": QColor(47, 163, 107)}
HWND_TOPMOST = -1
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010
ctypes.windll.user32.SetWindowPos.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
                                              ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                              ctypes.c_uint)


def screen_is_taken() -> bool:
    """Is something using the whole screen (a film, a game, a slide show)? Then the
    bar stays out of the way."""
    state = ctypes.c_int(0)
    try:
        if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) != 0:
            return False
    except (AttributeError, OSError):
        return False
    return state.value in (2, 3, 4)       # busy full screen, Direct3D full screen, presenting


class Overlay(QWidget):
    """A small caption that never takes focus, never catches clicks and is left out
    of screenshots, so the assistant does not see (or click) its own status text."""

    def __init__(self) -> None:
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                         | Qt.WindowDoesNotAcceptFocus | Qt.WindowTransparentForInput)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self._kind = "info"
        self._text = ""
        self._level = 0.0
        self._phase = 0.0
        self._heights = [0.0] * len(_BARS)
        self._font = theme.ui_font(10.5, QFont.Medium)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._fade_out)
        self._tick = QTimer(self)
        self._tick.setInterval(33)
        self._tick.timeout.connect(self._animate)
        self._fade = QVariantAnimation(self)
        self._fade.setEasingCurve(QEasingCurve.OutCubic)
        self._fade.valueChanged.connect(lambda value: self.setWindowOpacity(float(value)))
        self._fade.finished.connect(self._faded)
        self._leaving = False
        # The bar at rest, and the opening and closing between it and a caption.
        self._resting = False           # is the bar kept on screen between captions?
        self._rest_look = "idle"        # "idle", "muted" or "attentive"
        self._open = 1.0                # 0: the pill at rest; 1: a caption fully open
        self._closing = False
        self._morph = QVariantAnimation(self)
        self._morph.setEasingCurve(QEasingCurve.OutCubic)
        self._morph.valueChanged.connect(self._morphed)
        self._morph.finished.connect(self._morph_done)
        self._rest_timer = QTimer(self)
        self._rest_timer.setInterval(1000)
        self._rest_timer.timeout.connect(self._keep_in_place)
        self._rest_screen = None
        self._out_of_the_way = False
        # Creating the native window now lets us mark it before it is ever shown.
        hwnd = int(self.winId())
        self._hwnd = hwnd
        self.capture_excluded = bool(
            ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))
        uia.register_pass_through(hwnd)

    # -- public ------------------------------------------------------------------

    def show_message(self, kind: str, text: str, timeout_ms: int = 0) -> None:
        """Show ``text``. ``timeout_ms`` of 0 keeps it up until replaced or hidden."""
        text = " ".join(text.split())
        if len(text) > _MAX_CHARS:
            text = text[: _MAX_CHARS - 1].rstrip() + "…"
        was_resting = self._kind == "rest" or self._closing
        self._kind, self._text = kind, text
        if kind != "listening":
            self._level = 0.0
        self._layout()
        if kind in ("listening", "busy"):
            if not self._tick.isActive():
                self._tick.start()
        else:
            self._tick.stop()
        self._hide_timer.stop()
        if timeout_ms > 0:
            self._hide_timer.start(timeout_ms)
        if self._resting and self.isVisible() and (was_resting or self._open < 1.0):
            # Out of the pill: the same window, already on screen, grows into the
            # caption. Nothing waits on a window being shown.
            self._run_morph(1.0, _OPEN_MS)
            if self.windowOpacity() < 1.0:
                self.setWindowOpacity(1.0)
        elif not self.isVisible():
            self._open = 1.0
            self.setWindowOpacity(0.0)
            self.show()
            self._raise()
            self._run_fade(1.0, 130)
        elif self._leaving or self.windowOpacity() < 1.0:
            self._run_fade(1.0, 90)
        self.update()

    def set_level(self, rms: float) -> None:
        """Microphone loudness, for the bars shown while listening."""
        self._level = max(min(rms * 14.0, 1.0), self._level * 0.7)

    def hide_now(self) -> None:
        """Take the caption away at once (back to the bar at rest, if it is kept)."""
        self._hide_timer.stop()
        self._tick.stop()
        self._fade.stop()
        self._morph.stop()
        self._leaving = self._closing = False
        if self._resting:
            self._rest()
        else:
            self.hide()

    def set_resting(self, on: bool, look: str = "idle") -> None:
        """Keep the bar on screen between captions (``on``), and how it looks at rest:
        "idle", "muted" or "attentive"."""
        look = look if look in _REST_FILL else "idle"
        changed = on != self._resting or look != self._rest_look
        self._resting, self._rest_look = on, look
        if not changed:
            return
        if on:
            self._rest_timer.start()
            if not self.showing:
                self._rest()
        else:
            self._rest_timer.stop()
            if self._kind == "rest":
                self.hide()
        self.update()

    @property
    def kind(self) -> str:
        return self._kind

    @property
    def showing(self) -> bool:
        """Is a caption up (not just the bar at rest)?"""
        return self.isVisible() and self._kind != "rest" and not self._closing

    @property
    def resting(self) -> bool:
        return self._resting

    # -- internals ---------------------------------------------------------------

    def _run_fade(self, target: float, duration: int) -> None:
        self._leaving = target == 0.0
        self._fade.stop()
        self._fade.setDuration(duration)
        self._fade.setStartValue(self.windowOpacity())
        self._fade.setEndValue(target)
        self._fade.start()

    def _fade_out(self) -> None:
        self._tick.stop()
        if self._resting:
            self._closing = True
            self._run_morph(0.0, _CLOSE_MS)      # back into the pill
        else:
            self._run_fade(0.0, 180)

    def _run_morph(self, target: float, duration: int) -> None:
        self._closing = target == 0.0
        self._morph.stop()
        self._morph.setDuration(max(int(duration * abs(target - self._open)), 1))
        self._morph.setStartValue(self._open)
        self._morph.setEndValue(target)
        self._morph.start()

    def _morphed(self, value) -> None:
        self._open = float(value)
        self.update()

    def _morph_done(self) -> None:
        if self._closing:
            self._closing = False
            self._rest()

    def _rest(self) -> None:
        """Become the pill at rest (or nothing, while something has the whole screen)."""
        self._kind, self._text, self._open = "rest", "", 0.0
        self._tick.stop()
        self._out_of_the_way = screen_is_taken()
        if self._out_of_the_way:
            self.hide()
            return
        self._layout()
        self.setWindowOpacity(1.0)
        if not self.isVisible():
            self.show()
        self._raise()
        self.update()

    def _raise(self) -> None:
        """Back to the top of the pile, without taking the keyboard from anyone."""
        ctypes.windll.user32.SetWindowPos(self._hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                                          SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)

    def _keep_in_place(self) -> None:
        """Once a second at rest: follow the mouse to another screen, step aside for
        anything full-screen, and stay above windows that opened since."""
        if not self._resting or self._kind != "rest":
            return
        taken = screen_is_taken()
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        if taken != self._out_of_the_way or screen is not self._rest_screen:
            self._rest()
        elif not taken:
            self._raise()

    def _faded(self) -> None:
        if self._leaving:
            self._leaving = False
            self.hide()

    def _animate(self) -> None:
        self._phase += 0.033
        if self._kind == "listening":
            self._level *= 0.9
            for index, weight in enumerate(_BARS):
                ripple = 0.5 + 0.5 * math.sin(self._phase * 9.0 + index * 1.3)
                target = min(1.0, self._level * weight * (0.65 + 0.5 * ripple) + 0.10 * ripple)
                self._heights[index] += (target - self._heights[index]) * 0.45
        self.update()

    def _text_rect(self) -> QRect:
        metrics = QFontMetrics(self._font)
        return metrics.boundingRect(QRect(0, 0, _MAX_TEXT_W, 4000),
                                    Qt.TextWordWrap | Qt.AlignLeft, self._text or " ")

    def _layout(self) -> None:
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        area = screen.availableGeometry()
        self._rest_screen = screen
        if self._kind == "rest":
            width, height = _REST_W + 2 * _SHADOW, _REST_H + 2 * _SHADOW
            self.setGeometry(area.center().x() - width // 2,
                             area.bottom() - height - _REST_GAP + _SHADOW, width, height)
            return
        rect = self._text_rect()
        width = _PAD_X + _MARK_W + rect.width() + _PAD_X + 4 + 2 * _SHADOW
        height = max(rect.height() + 2 * _PAD_Y, 46) + 2 * _SHADOW
        # With the bar kept, the window reaches down to where the pill sits, so the
        # caption can open out of it and close back into it.
        drop = (_CAPTION_GAP - _REST_GAP) if self._resting else 0
        self.setGeometry(area.center().x() - width // 2,
                         area.bottom() - height - _CAPTION_GAP + _SHADOW, width, height + drop)

    def _caption_rect(self) -> QRectF:
        """Where a fully open caption is drawn in the window."""
        drop = (_CAPTION_GAP - _REST_GAP) if self._resting and self._kind != "rest" else 0
        return QRectF(self.rect()).adjusted(_SHADOW, _SHADOW, -_SHADOW, -_SHADOW - drop)

    def _pill_rect(self) -> QRectF:
        """Where the pill at rest is drawn in the window."""
        bottom = self.height() - _SHADOW
        return QRectF(self.width() / 2 - _REST_W / 2, bottom - _REST_H, _REST_W, _REST_H)

    def panel_rect(self) -> QRectF:
        """The visible panel, inside the margin kept for its shadow: the caption, the
        pill, or on the way between them."""
        if self._kind == "rest":
            return self._pill_rect()
        full = self._caption_rect()
        if self._open >= 1.0 or not self._resting:
            return full
        pill, t = self._pill_rect(), self._open
        return QRectF(pill.left() + (full.left() - pill.left()) * t,
                      pill.top() + (full.top() - pill.top()) * t,
                      pill.width() + (full.width() - pill.width()) * t,
                      pill.height() + (full.height() - pill.height()) * t)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        box = self.panel_rect()
        radius = min(box.height() / 2, 23.0)
        if self._kind == "rest":
            theme.paint_card(painter, box, radius, _REST_FILL[self._rest_look],
                             QColor(255, 255, 255, 46), shadow=6)
            dot = _REST_DOT[self._rest_look]
            if dot is not None:
                painter.setPen(Qt.NoPen)
                painter.setBrush(dot)
                painter.drawEllipse(box.center(), 2.2, 2.2)
            painter.end()
            return
        opened = self._open if self._resting else 1.0
        theme.paint_card(painter, box, radius, _PANEL, _PANEL_EDGE,
                         shadow=max(int(_SHADOW * opened) // 2 * 2, 6))
        if opened < 0.55:               # still mostly the pill: no room for words yet
            painter.end()
            return
        painter.setOpacity(min((opened - 0.55) / 0.35, 1.0))

        accent = QColor(theme.DARK.accent)
        centre = QPointF(box.left() + _PAD_X + 9, box.center().y())
        painter.setPen(Qt.NoPen)
        if self._kind == "listening":
            x = box.left() + _PAD_X - 2
            for height in self._heights:
                tall = 4 + 18 * height
                painter.setBrush(accent)
                painter.drawRoundedRect(QRectF(x, centre.y() - tall / 2, 3, tall), 1.5, 1.5)
                x += 5.6
        elif self._kind == "busy":
            theme.spinner_arc(painter, centre, 7.5, (self._phase * 1.4) % 1.0, accent)
        elif self._kind in ("ok", "error"):
            painter.setBrush(QColor(theme.DARK.ok if self._kind == "ok" else theme.DARK.danger))
            painter.drawEllipse(centre, 9, 9)
            painter.setPen(QColor(27, 26, 24))
            if self._kind == "ok":
                painter.setFont(theme.icon_font(11))
                painter.drawText(QRectF(centre.x() - 9, centre.y() - 9, 18, 18), Qt.AlignCenter,
                                 theme.ICON_CHECK)
            else:
                painter.setFont(theme.ui_font(10, QFont.Bold))
                painter.drawText(QRectF(centre.x() - 9, centre.y() - 9.5, 18, 18),
                                 Qt.AlignCenter, "!")
        else:
            painter.setBrush(QColor(theme.DARK.text3))
            painter.drawEllipse(centre, 4, 4)

        painter.setPen(QColor(_PANEL_TEXT))
        painter.setFont(self._font)
        text_box = QRectF(box.left() + _PAD_X + _MARK_W, box.top() + _PAD_Y,
                          box.width() - 2 * _PAD_X - _MARK_W, box.height() - 2 * _PAD_Y)
        painter.drawText(text_box, Qt.TextWordWrap | Qt.AlignLeft | Qt.AlignVCenter, self._text)
        painter.end()


# --------------------------------------------------------------- agent's pointer

# The mouse pointer's tip is never inside this window: the window starts a few pixels
# below and right of it. Windows' "what is under this point" checks (used to ask before
# clicking Send, Delete, ...) must see the app, never this badge.
_TIP_GAP = 3
# A standard Windows arrow, tip at (0, 0), in logical pixels.
_ARROW = ((0, 0), (0, 17.5), (4.2, 13.6), (7.0, 20.0), (10.0, 18.8), (7.4, 12.6), (12.6, 12.6))


class AgentCursor(QWidget):
    """Voice Pilot's own pointer, drawn while it works so the user can tell its hand
    from theirs: an accent glow around the arrow and a "Voice Pilot" tag that follows
    it, which pulses on each click.

    It decorates the real mouse pointer (the assistant drives the real one), never
    takes focus or clicks, and is left out of screenshots so Claude does not see it.
    """

    WIDTH, HEIGHT = 170, 64

    def __init__(self) -> None:
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                         | Qt.WindowDoesNotAcceptFocus | Qt.WindowTransparentForInput
                         | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setFixedSize(self.WIDTH, self.HEIGHT)
        self._font = theme.ui_font(9, QFont.DemiBold)
        self._label = APP_NAME
        self._pulse = 0.0
        self._active = False
        self._follow = QTimer(self)
        self._follow.setTimerType(Qt.PreciseTimer)
        self._follow.setInterval(8)
        self._follow.timeout.connect(self._track)
        self._fade = QVariantAnimation(self)
        self._fade.setEasingCurve(QEasingCurve.OutCubic)
        self._fade.valueChanged.connect(lambda value: self.setWindowOpacity(float(value)))
        self._fade.finished.connect(self._faded)
        hwnd = int(self.winId())
        self.capture_excluded = bool(
            ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))
        uia.register_pass_through(hwnd)

    # -- public ------------------------------------------------------------------

    def start(self) -> None:
        """Show the pointer and keep it on the mouse until :meth:`stop`."""
        if self._active:
            return
        self._active = True
        self._track()
        self._follow.start()
        if not self.isVisible():
            self.setWindowOpacity(0.0)
            self.show()
        self._run_fade(1.0, 160)

    def stop(self) -> None:
        if not self._active:
            return
        self._active = False
        self._run_fade(0.0, 200)

    def pulse(self) -> None:
        """Show a click."""
        if self._active:
            self._pulse = 1.0
            self.update()

    @property
    def active(self) -> bool:
        return self._active

    # -- internals ---------------------------------------------------------------

    def _run_fade(self, target: float, duration: int) -> None:
        self._fade.stop()
        self._fade.setDuration(duration)
        self._fade.setStartValue(self.windowOpacity())
        self._fade.setEndValue(target)
        self._fade.start()

    def _faded(self) -> None:
        if not self._active:
            self._follow.stop()
            self.hide()

    def _track(self) -> None:
        tip = QCursor.pos()
        target = (tip.x() + _TIP_GAP, tip.y() + _TIP_GAP)
        if (self.x(), self.y()) != target:
            self.move(*target)
        if self._pulse > 0.0:
            self._pulse = max(0.0, self._pulse - 0.045)
            self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        accent = QColor(theme.current().accent)
        pulse = self._pulse

        # A glow in the accent colour behind the system arrow (which Windows draws on
        # top). Coordinates are relative to the tip, which is just off the top-left.
        arrow = QPainterPath()
        scale = 1.18 + 0.25 * pulse
        first = True
        for x, y in _ARROW:
            point = QPointF(x * scale - _TIP_GAP, y * scale - _TIP_GAP)
            if first:
                arrow.moveTo(point)
                first = False
            else:
                arrow.lineTo(point)
        arrow.closeSubpath()
        glow = QColor(accent)
        for width, alpha in ((9.0, 40), (5.0, 80)):
            glow.setAlpha(alpha)
            pen = QPen(glow, width)
            pen.setJoinStyle(Qt.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(arrow)
        fill = QColor(accent)
        fill.setAlpha(235)
        painter.setPen(QPen(QColor(255, 255, 255, 230), 1.4))
        painter.setBrush(fill)
        painter.drawPath(arrow)

        # The name tag, below and to the right of the arrow.
        metrics = QFontMetrics(self._font)
        text_w = metrics.horizontalAdvance(self._label)
        tag = QRectF(15, 22, text_w + 22, 22)
        grow = 2.0 * pulse
        tag.adjust(-grow, -grow, grow, grow)
        if pulse > 0.0:
            ring = QColor(accent)
            ring.setAlpha(int(110 * pulse))
            painter.setPen(QPen(ring, 2.0))
            painter.setBrush(Qt.NoBrush)
            spread = 7.0 * (1.0 - pulse)
            painter.drawRoundedRect(tag.adjusted(-spread, -spread, spread, spread),
                                    11 + spread, 11 + spread)
        painter.setPen(Qt.NoPen)
        painter.setBrush(accent)
        painter.drawRoundedRect(tag, tag.height() / 2, tag.height() / 2)
        painter.setPen(QColor("white"))
        painter.setFont(self._font)
        painter.drawText(tag, Qt.AlignCenter, self._label)
        painter.end()


# --------------------------------------------------------------- floating cards

class _Floating:
    """Shared by the frameless windows: a rounded card with a shadow painted around it."""

    SHADOW = 26
    RADIUS = 16.0

    def _init_floating(self) -> None:
        self.setObjectName("floating")
        self.setAttribute(Qt.WA_TranslucentBackground)

    def card_rect(self) -> QRectF:
        s = self.SHADOW
        return QRectF(self.rect()).adjusted(s, s, -s, -s)

    def _paint_card(self) -> QPainter:
        p = theme.current()
        painter = QPainter(self)
        theme.paint_card(painter, self.card_rect(), self.RADIUS, p.surface, p.border_strong,
                         shadow=self.SHADOW)
        return painter

    def _centre_on_screen(self, fraction_from_top: float) -> None:
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        area = screen.availableGeometry()
        top = area.top() + int((area.height() - self.height()) * fraction_from_top)
        self.move(area.center().x() - self.width() // 2, top)


def _key_button(text: str, key: str, primary: bool) -> QPushButton:
    """A button that also shows which key presses it."""
    button = QPushButton()
    button.setProperty("variant", "largePrimary" if primary else "large")
    button.setCursor(Qt.PointingHandCursor)
    button.setAutoDefault(False)
    button.setDefault(False)
    button.setFocusPolicy(Qt.NoFocus)
    button.setMinimumSize(150, 42)
    row = QHBoxLayout(button)
    row.setContentsMargins(16, 0, 12, 0)
    row.setSpacing(10)
    words = QLabel(text)
    words.setProperty("role", "buttonPrimaryText" if primary else "buttonText")
    hint = QLabel(key)
    hint.setProperty("role", "keyhintPrimary" if primary else "keyhint")
    hint.setAlignment(Qt.AlignCenter)
    hint.setFixedSize(22, 22)
    for part in (words, hint):
        part.setAttribute(Qt.WA_TransparentForMouseEvents)
    row.addWidget(words, 1)
    row.addWidget(hint)
    return button


class ConfirmDialog(QDialog, _Floating):
    """Asks before the assistant does something that cannot be taken back.

    There is deliberately no default button: a stray Enter or Space (the user may
    be mid-sentence in another window) must not approve anything. Y or a click
    approves; N, Esc, closing the window or two minutes of silence decline.
    """

    answered = Signal(bool)

    def __init__(self, action: str, details: str, timeout_s: int = 120) -> None:
        super().__init__(None, Qt.Dialog | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self._init_floating()
        self.setWindowTitle(APP_NAME)
        self._done = False
        self._timeout = max(timeout_s * 1000, 1)
        self._left = 1.0

        badge = theme.Icon(theme.ICON_SHIELD, 15)
        heading = theme.label(f"{APP_NAME} wants to", "hint")
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(badge)
        top.addWidget(heading, 1)

        what = theme.label(action, "heading", wrap=True)
        what.setTextFormat(Qt.PlainText)

        s = self.SHADOW
        layout = QVBoxLayout(self)
        layout.setContentsMargins(s + 26, s + 22, s + 26, s + 24)
        layout.setSpacing(12)
        layout.addLayout(top)
        layout.addWidget(what)
        if details:
            inset = QFrame()
            inset.setObjectName("inset")
            box = QVBoxLayout(inset)
            box.setContentsMargins(12, 9, 12, 9)
            more = theme.label(details, "rowDesc", wrap=True)
            more.setTextFormat(Qt.PlainText)
            box.addWidget(more)
            layout.addWidget(inset)

        yes = _key_button("Yes, do it", "Y", primary=True)
        no = _key_button("No", "N", primary=False)
        yes.clicked.connect(lambda: self._finish(True))
        no.clicked.connect(lambda: self._finish(False))
        self._yes, self._no = yes, no
        row = QHBoxLayout()
        row.setSpacing(10)
        row.addWidget(no, 1)
        row.addWidget(yes, 1)
        layout.addSpacing(6)
        layout.addLayout(row)

        self.setMinimumWidth(460 + 2 * s)
        self.setMaximumWidth(560 + 2 * s)
        self.setFocusPolicy(Qt.StrongFocus)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(lambda: self._finish(False))
        self._timer.start(self._timeout)
        self._countdown = QTimer(self)
        self._countdown.setInterval(250)
        self._countdown.timeout.connect(self._count)
        self._countdown.start()

    def present(self) -> None:
        self.adjustSize()
        self._centre_on_screen(0.42)
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus()

    def decline(self) -> None:
        self._finish(False)

    def _count(self) -> None:
        self._left = max(self._timer.remainingTime(), 0) / self._timeout
        self.update()

    def _finish(self, approved: bool) -> None:
        if self._done:
            return
        self._done = True
        self._timer.stop()
        self._countdown.stop()
        self.answered.emit(approved)
        QDialog.done(self, 1 if approved else 0)      # hides the window

    def paintEvent(self, _event) -> None:
        painter = self._paint_card()
        # A thin line along the bottom shows how long is left to answer.
        card = self.card_rect()
        clip = QPainterPath()
        clip.addRoundedRect(card, self.RADIUS, self.RADIUS)
        painter.setClipPath(clip)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(theme.current().accent))
        painter.drawRect(QRectF(card.left(), card.bottom() - 3, card.width() * self._left, 3))
        painter.end()

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key == Qt.Key_Y:
            self._finish(True)
        elif key in (Qt.Key_N, Qt.Key_Escape):
            self._finish(False)
        else:
            event.ignore()       # Enter and Space do nothing on purpose

    def closeEvent(self, event) -> None:
        self._finish(False)
        event.accept()

    def reject(self) -> None:
        self._finish(False)


class CommandBar(QWidget, _Floating):
    """A one-line box for typing a request instead of saying it. Opened from the tray
    menu, or by simply starting to type after a tap of the talk key: then it opens low
    on the screen, where the bar is, and the first keys reach it through :meth:`feed`
    until it has the keyboard itself."""

    submitted = Signal(str)
    dismissed = Signal()            # put away without sending anything

    def __init__(self) -> None:
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self._init_floating()
        self.setWindowTitle(APP_NAME)
        s = self.SHADOW
        row = QHBoxLayout(self)
        row.setContentsMargins(s + 20, s + 16, s + 16, s + 16)
        row.setSpacing(14)
        mark = theme.Icon(theme.ICON_MIC, 19)
        self.input = QLineEdit()
        self.input.setObjectName("commandInput")
        self.input.setPlaceholderText("What should I do?")
        self.input.returnPressed.connect(self._submit)
        self.input.installEventFilter(self)
        hint = QLabel("Enter")
        hint.setProperty("role", "keyhint")
        hint.setAlignment(Qt.AlignCenter)
        hint.setFixedSize(46, 24)
        row.addWidget(mark)
        row.addWidget(self.input, 1)
        row.addWidget(hint)
        self.setFixedSize(640 + 2 * s, 60 + 2 * s)

    def present(self, low: bool = False) -> None:
        """Show the box, empty. ``low``: where the bar is, opened by typing."""
        self.input.clear()
        self._fed = low                 # its first keys may come through feed()
        self._was_active = False
        self._sending = False
        if low:
            screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
            area = screen.availableGeometry()
            self.move(area.center().x() - self.width() // 2,
                      area.bottom() - _CAPTION_GAP - self.height() + self.SHADOW)
        else:
            self._centre_on_screen(0.26)
        self.show()
        self.raise_()
        self.activateWindow()
        self.input.setFocus()

    def feed(self, text: str) -> None:
        """Keys typed before the box had the keyboard ("\\b": Backspace, "\\n": Return)."""
        for ch in text:
            if ch == "\b":
                self.input.backspace()
            elif ch == "\n":
                self._submit()
            elif ch.isprintable():
                self.input.insert(ch)

    def _submit(self) -> None:
        text = self.input.text().strip()
        if text:
            self._sending = True
            self.hide()
            self.submitted.emit(text)

    def hideEvent(self, event) -> None:
        if not getattr(self, "_sending", False):
            self.dismissed.emit()
        super().hideEvent(event)

    def paintEvent(self, _event) -> None:
        self._paint_card().end()

    def eventFilter(self, watched, event) -> bool:
        if watched is self.input and event.type() == QEvent.KeyPress \
                and event.key() == Qt.Key_Escape:
            self.hide()
            return True
        return False

    def changeEvent(self, event) -> None:
        # Clicking anywhere else puts the bar away. (Opened by typing, it may not have
        # the keyboard yet: then it stays until it has had it once.)
        if event.type() == QEvent.ActivationChange:
            if self.isActiveWindow():
                self._was_active = True
            elif getattr(self, "_was_active", True) or not getattr(self, "_fed", False):
                self.hide()
        super().changeEvent(event)


# ---------------------------------------------------------------------- icons

def draw_icon(color: str, size: int = 64) -> QPixmap:
    """A rounded square in ``color`` with a white microphone."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    scale = size / 64.0
    painter.scale(scale, scale)
    base = QColor(color)
    shade = QLinearGradient(0, 2, 0, 62)
    shade.setColorAt(0.0, base.lighter(116))
    shade.setColorAt(1.0, base.darker(108))
    painter.setPen(Qt.NoPen)
    painter.setBrush(shade)
    painter.drawRoundedRect(QRectF(3, 3, 58, 58), 17, 17)
    white = QColor("white")
    painter.setBrush(white)
    painter.drawRoundedRect(QRectF(26, 14, 12, 23), 6, 6)           # capsule
    pen = QPen(white, 3.4)
    pen.setCapStyle(Qt.RoundCap)
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)
    painter.drawArc(QRectF(20.5, 20, 23, 23), 180 * 16, 180 * 16)   # cradle
    painter.drawLine(QPointF(32, 43.5), QPointF(32, 49))            # stem
    painter.drawLine(QPointF(26.5, 49.5), QPointF(37.5, 49.5))      # base
    painter.end()
    return pixmap


def state_icon(state: str) -> QIcon:
    return QIcon(draw_icon(COLORS.get(state, COLORS["idle"])))


def write_ico(path: Path) -> None:
    """Save the app icon as a Windows .ico (for the shortcut)."""
    from PIL import Image

    buffer = QBuffer()
    buffer.open(QBuffer.ReadWrite)
    draw_icon(COLORS["idle"], 256).save(buffer, "PNG")
    image = Image.open(io.BytesIO(bytes(buffer.data())))
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64),
                                          (128, 128), (256, 256)])
