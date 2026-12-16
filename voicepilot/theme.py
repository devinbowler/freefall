"""The look of every window: colours, type, the stylesheet and a few small widgets.

All colours live in two :class:`Palette` objects (light and dark). To restyle the
whole app, change them; nothing else names a colour.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
from string import Template

from PySide6.QtCore import QEasingCurve, QPointF, QRectF, QSize, Qt, QVariantAnimation, Signal
from PySide6.QtGui import (QColor, QFont, QFontMetrics, QGuiApplication, QPainter, QPainterPath,
                           QPalette, QPen)
from PySide6.QtWidgets import (QAbstractButton, QApplication, QButtonGroup, QComboBox, QFrame,
                               QHBoxLayout, QLabel, QListView, QPushButton, QSizePolicy,
                               QVBoxLayout, QWidget)

TEXT_FONTS = ["Segoe UI Variable Text", "Segoe UI"]
DISPLAY_FONTS = ["Segoe UI Variable Display", "Segoe UI"]
ICON_FONTS = ["Segoe Fluent Icons", "Segoe MDL2 Assets"]

# Glyphs from the Windows icon font.
ICON_GENERAL, ICON_ACCOUNT, ICON_MIC, ICON_SHIELD = "", "", "", ""
ICON_CHECK, ICON_CLOSE, ICON_CHEVRON, ICON_SEND = "", "", "", ""
ICON_WARNING, ICON_INFO, ICON_OPEN = "", "", ""

MODES = ("system", "light", "dark")


@dataclass(frozen=True)
class Palette:
    dark: bool
    bg: str             # window
    sidebar: str
    surface: str        # cards, inputs, menus
    raised: str         # hover, segmented track, key caps
    border: str
    border_strong: str
    text: str
    text2: str          # secondary
    text3: str          # hints, disabled
    accent: str
    accent_hover: str
    accent_pressed: str
    accent_soft: str    # tinted background
    accent_line: str    # border on tinted background
    on_accent: str
    ok: str
    warn: str
    danger: str


LIGHT = Palette(
    dark=False, bg="#FAF9F6", sidebar="#F2F0EA", surface="#FFFFFF", raised="#F1EFE9",
    border="#E7E3DA", border_strong="#D6D1C5", text="#1F1E1B", text2="#6A665D", text3="#9A958A",
    accent="#D4622B", accent_hover="#C2561F", accent_pressed="#A94A1A", accent_soft="#FCEFE7",
    accent_line="#F3CDB8", on_accent="#FFFFFF", ok="#23855A", warn="#B7791F", danger="#CF3F3F")

DARK = Palette(
    dark=True, bg="#1D1C1A", sidebar="#171614", surface="#272624", raised="#32312E",
    border="#383734", border_strong="#4B4A46", text="#F4F2ED", text2="#B6B2A8", text3="#868279",
    accent="#EA7B4B", accent_hover="#F08C60", accent_pressed="#D96A3B", accent_soft="#3A2A22",
    accent_line="#5E3D2D", on_accent="#1D1C1A", ok="#4CC38A", warn="#F0B04A", danger="#F26D6D")

_palette: Palette = LIGHT


def system_is_dark() -> bool:
    try:
        return QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
    except Exception:
        return False


def resolve(mode: str) -> Palette:
    if mode == "dark":
        return DARK
    if mode == "light":
        return LIGHT
    return DARK if system_is_dark() else LIGHT


def current() -> Palette:
    return _palette


def ui_font(points: float, weight: QFont.Weight = QFont.Normal, display: bool = False) -> QFont:
    font = QFont()
    font.setFamilies(DISPLAY_FONTS if display else TEXT_FONTS)
    font.setPointSizeF(points)
    font.setWeight(weight)
    return font


def icon_font(pixels: int) -> QFont:
    font = QFont()
    font.setFamilies(ICON_FONTS)
    font.setPixelSize(pixels)
    return font


def mix(a: str | QColor, b: str | QColor, t: float) -> QColor:
    """The colour ``t`` of the way from ``a`` to ``b``."""
    ca, cb = QColor(a), QColor(b)
    return QColor(round(ca.red() + (cb.red() - ca.red()) * t),
                  round(ca.green() + (cb.green() - ca.green()) * t),
                  round(ca.blue() + (cb.blue() - ca.blue()) * t),
                  round(ca.alpha() + (cb.alpha() - ca.alpha()) * t))


def apply(app: QApplication, mode: str = "system") -> Palette:
    """Style the whole application. Safe to call again when the mode changes."""
    global _palette
    _palette = p = resolve(mode)
    app.setStyle("Fusion")
    app.setFont(ui_font(10))
    qp = QPalette()
    for role, colour in ((QPalette.Window, p.bg), (QPalette.Base, p.surface),
                         (QPalette.AlternateBase, p.raised), (QPalette.Button, p.surface),
                         (QPalette.WindowText, p.text), (QPalette.Text, p.text),
                         (QPalette.ButtonText, p.text), (QPalette.ToolTipBase, p.surface),
                         (QPalette.ToolTipText, p.text), (QPalette.Highlight, p.accent),
                         (QPalette.HighlightedText, p.on_accent),
                         (QPalette.PlaceholderText, p.text3), (QPalette.Link, p.accent)):
        qp.setColor(role, QColor(colour))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        qp.setColor(QPalette.Disabled, role, QColor(p.text3))
    app.setPalette(qp)
    app.setStyleSheet(_stylesheet(p))
    for window in app.topLevelWidgets():
        if window.property("chrome"):
            polish_window(window)
        window.update()
    return p


# --------------------------------------------------------------- window chrome

def _colorref(colour: str) -> ctypes.c_uint:
    c = QColor(colour)
    return ctypes.c_uint(c.red() | (c.green() << 8) | (c.blue() << 16))


def polish_window(widget: QWidget) -> None:
    """Tint the Windows title bar and border so they belong to the window."""
    widget.setProperty("chrome", True)
    p = _palette
    try:
        hwnd = ctypes.c_void_p(int(widget.winId()))
        set_attribute = ctypes.windll.dwmapi.DwmSetWindowAttribute
        dark = ctypes.c_int(1 if p.dark else 0)
        set_attribute(hwnd, 20, ctypes.byref(dark), 4)                    # dark title bar
        for attribute, colour in ((35, p.bg), (36, p.text), (34, p.border_strong)):
            value = _colorref(colour)                    # caption, caption text, border
            set_attribute(hwnd, attribute, ctypes.byref(value), 4)
    except Exception:
        pass                                             # older Windows: plain title bar


def make_popup_rounded(widget: QWidget) -> None:
    """Let a menu or drop-down list show its rounded corners."""
    widget.setWindowFlags(widget.windowFlags() | Qt.FramelessWindowHint
                          | Qt.NoDropShadowWindowHint)
    widget.setAttribute(Qt.WA_TranslucentBackground)


def paint_card(painter: QPainter, rect: QRectF, radius: float, fill: QColor | str,
               border: QColor | str, shadow: int = 0) -> None:
    """A rounded panel with an optional soft shadow painted around ``rect``."""
    painter.setRenderHint(QPainter.Antialiasing)
    if shadow:
        painter.setPen(Qt.NoPen)
        for i in range(shadow, 0, -2):
            alpha = int(26 * (1 - i / shadow) ** 2) + 1
            painter.setBrush(QColor(0, 0, 0, alpha))
            grown = rect.adjusted(-i, -i + shadow * 0.25, i, i + shadow * 0.25)
            painter.drawRoundedRect(grown, radius + i, radius + i)
    path = QPainterPath()
    path.addRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
    painter.fillPath(path, QColor(fill))
    painter.setPen(QPen(QColor(border), 1))
    painter.setBrush(Qt.NoBrush)
    painter.drawPath(path)


# ------------------------------------------------------------------ stylesheet

_QSS = Template("""
QWidget { color: $text; font-family: "Segoe UI Variable Text", "Segoe UI"; font-size: 13px; }
QDialog, QMessageBox, QWidget#window { background: $bg; }
QDialog#floating, QWidget#floating { background: transparent; }
QWidget#sidebar { background: $sidebar; }
QFrame#sidebarEdge { background: $border; border: none; }
QLabel { background: transparent; }
QLabel[role="brand"] { font-size: 14px; font-weight: 600; }
QLabel[role="title"] { font-family: "Segoe UI Variable Display", "Segoe UI"; font-size: 24px;
                       font-weight: 600; }
QLabel[role="subtitle"] { color: $text2; font-size: 13px; }
QLabel[role="heading"] { font-family: "Segoe UI Variable Display", "Segoe UI"; font-size: 19px;
                         font-weight: 600; }
QLabel[role="rowTitle"] { font-size: 13px; font-weight: 600; }
QLabel[role="rowDesc"], QLabel[role="note"] { color: $text2; font-size: 12px; }
QLabel[role="hint"] { color: $text3; font-size: 12px; }
QLabel[role="section"] { color: $text3; font-size: 11px; font-weight: 600; }
QLabel[tone="ok"] { color: $ok; }
QLabel[tone="warn"] { color: $warn; }
QLabel[tone="danger"] { color: $danger; }
QLabel[tone="muted"] { color: $text2; }
QLabel[tone="accent"] { color: $accent; }
QLabel[role="keyhint"] { background: $raised; color: $text2; border: 1px solid $border_strong;
                         border-radius: 5px; font-size: 11px; font-weight: 600; }
QLabel[role="keyhintPrimary"] { background: $hint_on_accent; color: $on_accent; border-radius: 5px;
                                font-size: 11px; font-weight: 700; }
QLabel[role="buttonText"] { font-size: 14px; font-weight: 600; }
QLabel[role="buttonPrimaryText"] { font-size: 14px; font-weight: 600; color: $on_accent; }

QFrame#card { background: $surface; border: 1px solid $border; border-radius: 12px; }
QFrame#divider { background: $border; border: none; min-height: 1px; max-height: 1px; }
QFrame#banner { background: $accent_soft; border: 1px solid $accent_line; border-radius: 10px; }
QFrame#inset { background: $raised; border: none; border-radius: 8px; }

QPushButton { background: $surface; border: 1px solid $border_strong; border-radius: 8px;
              padding: 6px 14px; min-height: 20px; font-weight: 600; }
QPushButton:hover { background: $raised; }
QPushButton:pressed { background: $border; }
QPushButton:disabled { color: $text3; border-color: $border; background: $bg; }
QPushButton:focus { outline: none; }
QPushButton[variant="primary"] { background: $accent; border-color: $accent; color: $on_accent; }
QPushButton[variant="primary"]:hover { background: $accent_hover; border-color: $accent_hover; }
QPushButton[variant="primary"]:pressed { background: $accent_pressed;
                                         border-color: $accent_pressed; }
QPushButton[variant="primary"]:disabled { background: $border_strong; border-color: $border_strong;
                                          color: $bg; }
QPushButton[variant="ghost"] { background: transparent; border-color: transparent; color: $text2; }
QPushButton[variant="ghost"]:hover { background: $raised; color: $text; }
QPushButton[variant="ghost"]:disabled { color: $text3; background: transparent; }
QPushButton[variant="large"], QPushButton[variant="largePrimary"] {
    padding: 9px 18px; font-size: 14px; border-radius: 10px; }
QPushButton[variant="largePrimary"] { background: $accent; border-color: $accent;
                                      color: $on_accent; }
QPushButton[variant="largePrimary"]:hover { background: $accent_hover;
                                            border-color: $accent_hover; }

QFrame#segmented { background: $raised; border: none; border-radius: 9px; }
QPushButton[seg="true"] { background: transparent; border: 1px solid transparent;
                          border-radius: 7px; padding: 4px 14px; color: $text2; font-weight: 600; }
QPushButton[seg="true"]:hover { color: $text; background: transparent; }
QPushButton[seg="true"]:checked { background: $surface; border-color: $border; color: $text; }
QPushButton[seg="true"]:disabled { color: $text3; background: transparent; }

QLineEdit { background: $surface; border: 1px solid $border_strong; border-radius: 8px;
            padding: 7px 10px; selection-background-color: $accent; selection-color: $on_accent; }
QLineEdit:focus { border-color: $accent; }
QLineEdit:disabled { color: $text3; background: $bg; }
QLineEdit#commandInput { border: none; background: transparent; font-size: 17px; padding: 0; }

QComboBox { background: $surface; border: 1px solid $border_strong; border-radius: 8px;
            padding: 6px 30px 6px 10px; min-height: 20px; }
QComboBox:hover { background: $raised; }
QComboBox:focus { border-color: $accent; }
QComboBox::drop-down { border: none; width: 28px; }
QComboBox::down-arrow { image: none; width: 0; height: 0; }
QComboBox QAbstractItemView { background: $surface; border: 1px solid $border_strong;
                              border-radius: 10px; padding: 5px; outline: none; }
QComboBox QAbstractItemView::item { min-height: 30px; padding: 0 10px; border-radius: 6px;
                                    color: $text; }
QComboBox QAbstractItemView::item:selected, QComboBox QAbstractItemView::item:hover {
    background: $raised; color: $text; }

QMenu { background: $surface; border: 1px solid $border_strong; border-radius: 10px;
        padding: 6px; }
QMenu::item { padding: 7px 30px 7px 12px; border-radius: 6px; margin: 1px 0; }
QMenu::item:selected { background: $raised; }
QMenu::item:disabled { color: $text3; background: transparent; }
QMenu::separator { height: 1px; background: $border; margin: 5px 8px; }

QToolTip { background: $surface; color: $text; border: 1px solid $border_strong;
           border-radius: 6px; padding: 5px 8px; }
QScrollArea { background: transparent; border: none; }
QScrollArea > QWidget > QWidget { background: transparent; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: $border_strong; border-radius: 3px; min-height: 28px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
""")


def _stylesheet(p: Palette) -> str:
    tokens = {name: getattr(p, name) for name in p.__dataclass_fields__ if name != "dark"}
    tokens["hint_on_accent"] = "rgba(0, 0, 0, 0.16)" if p.dark else "rgba(255, 255, 255, 0.26)"
    return _QSS.substitute(tokens)


def set_props(widget: QWidget, **props) -> QWidget:
    """Set stylesheet properties (role, tone, variant, ...) and re-apply the style."""
    for name, value in props.items():
        widget.setProperty(name, value)
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    return widget


def label(text: str = "", role: str = "", wrap: bool = False, tone: str = "") -> QLabel:
    widget = QLabel(text)
    if role:
        widget.setProperty("role", role)
    if tone:
        widget.setProperty("tone", tone)
    widget.setWordWrap(wrap)
    return widget


def button(text: str, variant: str = "", on_click=None) -> QPushButton:
    widget = QPushButton(text)
    widget.setAutoDefault(False)
    widget.setCursor(Qt.PointingHandCursor)
    if variant:
        widget.setProperty("variant", variant)
    if on_click is not None:
        widget.clicked.connect(on_click)
    return widget


def divider() -> QFrame:
    line = QFrame()
    line.setObjectName("divider")
    line.setFixedHeight(1)
    return line


# --------------------------------------------------------------------- widgets

class Toggle(QAbstractButton):
    """An on/off switch."""

    def __init__(self, checked: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(checked)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(40, 22)
        self._at = 1.0 if checked else 0.0
        self._slide = QVariantAnimation(self)
        self._slide.setDuration(140)
        self._slide.setEasingCurve(QEasingCurve.OutCubic)
        self._slide.valueChanged.connect(self._moved)
        self.toggled.connect(self._animate)

    def sizeHint(self) -> QSize:
        return QSize(40, 22)

    def _moved(self, value) -> None:
        self._at = float(value)
        self.update()

    def _animate(self, checked: bool) -> None:
        target = 1.0 if checked else 0.0
        if not self.isVisible():
            self._at = target
            self.update()
            return
        self._slide.stop()
        self._slide.setStartValue(self._at)
        self._slide.setEndValue(target)
        self._slide.start()

    def paintEvent(self, _event) -> None:
        p = _palette
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        if not self.isEnabled():
            painter.setOpacity(0.45)
        track = QRectF(0, 0, self.width(), self.height())
        painter.setPen(Qt.NoPen)
        painter.setBrush(mix(p.border_strong, p.accent, self._at))
        painter.drawRoundedRect(track, track.height() / 2, track.height() / 2)
        size = track.height() - 6
        x = 3 + self._at * (track.width() - size - 6)
        painter.setBrush(QColor("#FFFFFF"))
        painter.drawEllipse(QRectF(x, 3, size, size))
        painter.end()


class KeyCaps(QWidget):
    """A key combination drawn as key caps, or a line of placeholder text."""

    def __init__(self, labels: list[str] | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._labels: list[str] = list(labels or [])
        self._placeholder = ""
        self._font = ui_font(11, QFont.DemiBold)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

    def set_labels(self, labels: list[str]) -> None:
        self._labels, self._placeholder = list(labels), ""
        self.updateGeometry()
        self.update()

    def set_placeholder(self, text: str) -> None:
        self._placeholder = text
        self.updateGeometry()
        self.update()

    def text(self) -> str:
        return self._placeholder or "+".join(self._labels)

    def _widths(self) -> list[int]:
        metrics = QFontMetrics(self._font)
        return [max(metrics.horizontalAdvance(text) + 22, 38) for text in self._labels]

    def sizeHint(self) -> QSize:
        if self._placeholder:
            return QSize(QFontMetrics(self._font).horizontalAdvance(self._placeholder) + 4, 38)
        widths = self._widths()
        return QSize(sum(widths) + 18 * max(len(widths) - 1, 0) + 2, 38)

    minimumSizeHint = sizeHint

    def paintEvent(self, _event) -> None:
        p = _palette
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setFont(self._font)
        if self._placeholder:
            painter.setPen(QColor(p.accent))
            painter.drawText(self.rect(), Qt.AlignVCenter | Qt.AlignLeft, self._placeholder)
            painter.end()
            return
        x = 1.0
        for index, (text, width) in enumerate(zip(self._labels, self._widths())):
            if index:
                painter.setPen(QColor(p.text3))
                painter.drawText(QRectF(x, 0, 18, 34), Qt.AlignCenter, "+")
                x += 18
            cap = QRectF(x, 1, width, 32)
            painter.setPen(Qt.NoPen)                     # the key's lower edge
            painter.setBrush(QColor(p.border_strong))
            painter.drawRoundedRect(cap.translated(0, 2.5), 8, 8)
            painter.setPen(QPen(QColor(p.border_strong), 1))
            painter.setBrush(QColor(p.surface))
            painter.drawRoundedRect(cap, 8, 8)
            painter.setPen(QColor(p.text))
            painter.drawText(cap, Qt.AlignCenter, text)
            x += width
        painter.end()


class NavItem(QAbstractButton):
    """One entry in the settings sidebar."""

    def __init__(self, glyph: str, text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._glyph = glyph
        self.setText(text)
        self.setCheckable(True)
        self.setAutoExclusive(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(36)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setAttribute(Qt.WA_Hover)

    def sizeHint(self) -> QSize:
        return QSize(170, 36)

    def paintEvent(self, _event) -> None:
        p = _palette
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        box = QRectF(self.rect())
        if self.isChecked() or self.underMouse():
            painter.setPen(Qt.NoPen)
            fill = QColor(p.surface if self.isChecked() else p.raised)
            painter.setBrush(fill)
            painter.drawRoundedRect(box, 8, 8)
            if self.isChecked():
                painter.setPen(QPen(QColor(p.border), 1))
                painter.setBrush(Qt.NoBrush)
                painter.drawRoundedRect(box.adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)
        colour = QColor(p.text if self.isChecked() else p.text2)
        painter.setPen(QColor(p.accent) if self.isChecked() else colour)
        painter.setFont(icon_font(15))
        painter.drawText(QRectF(11, 0, 20, box.height()), Qt.AlignCenter, self._glyph)
        painter.setPen(colour)
        painter.setFont(ui_font(10, QFont.DemiBold if self.isChecked() else QFont.Medium))
        painter.drawText(QRectF(40, 0, box.width() - 46, box.height()),
                         Qt.AlignVCenter | Qt.AlignLeft, self.text())
        painter.end()


class Segmented(QFrame):
    """A row of mutually exclusive choices."""

    changed = Signal(object)

    def __init__(self, options: list[tuple[object, str]], current=None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("segmented")
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        row = QHBoxLayout(self)
        row.setContentsMargins(3, 3, 3, 3)
        row.setSpacing(2)
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: dict[object, QPushButton] = {}
        for data, text in options:
            item = QPushButton(text)
            item.setProperty("seg", True)
            item.setCheckable(True)
            item.setAutoDefault(False)
            item.setCursor(Qt.PointingHandCursor)
            item.setFocusPolicy(Qt.TabFocus)
            self._group.addButton(item)
            self._buttons[data] = item
            row.addWidget(item)
            item.clicked.connect(lambda _checked=False, d=data: self.changed.emit(d))
        self.setCurrentData(current if current in self._buttons else options[0][0])

    def currentData(self):
        for data, item in self._buttons.items():
            if item.isChecked():
                return data
        return None

    def setCurrentData(self, data) -> None:
        item = self._buttons.get(data)
        if item is not None:
            item.setChecked(True)

    def setOptionEnabled(self, data, enabled: bool, tip: str = "") -> None:
        item = self._buttons.get(data)
        if item is not None:
            item.setEnabled(enabled)
            item.setToolTip(tip)


class Combo(QComboBox):
    """A drop-down with a drawn chevron and a rounded list."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setView(QListView())                        # lets the stylesheet reach the items
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumWidth(240)
        make_popup_rounded(self.view().window())

    def wheelEvent(self, event) -> None:
        event.ignore()                                   # scrolling must not change settings

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setPen(QColor(_palette.text2 if self.isEnabled() else _palette.text3))
        painter.setFont(icon_font(11))
        painter.drawText(QRectF(self.width() - 30, 0, 24, self.height()), Qt.AlignCenter,
                         ICON_CHEVRON)
        painter.end()


class Icon(QWidget):
    """One glyph from the Windows icon font, in a palette colour."""

    def __init__(self, glyph: str, pixels: int = 15, tone: str = "accent",
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._glyph, self._pixels, self._tone = glyph, pixels, tone
        self.setFixedSize(pixels + 4, pixels + 4)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)

    def paintEvent(self, _event) -> None:
        p = _palette
        colour = {"accent": p.accent, "ok": p.ok, "warn": p.warn, "danger": p.danger,
                  "muted": p.text2}.get(self._tone, p.text)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.TextAntialiasing)
        painter.setPen(QColor(colour))
        painter.setFont(icon_font(self._pixels))
        painter.drawText(self.rect(), Qt.AlignCenter, self._glyph)
        painter.end()


class StatusLine(QWidget):
    """A coloured dot followed by a short status."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._tone = "muted"
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self._dot = QWidget()
        self._dot.setFixedSize(8, 8)
        self._text = label("", "rowTitle")
        row.addWidget(self._dot, 0, Qt.AlignVCenter)
        row.addWidget(self._text, 1)
        self.set("muted", "")

    def set(self, tone: str, text: str) -> None:
        self._tone = tone
        p = _palette
        colour = {"ok": p.ok, "warn": p.warn, "danger": p.danger}.get(tone, p.text3)
        self._dot.setStyleSheet(f"background: {colour}; border-radius: 4px;")
        self._text.setText(text)

    def text(self) -> str:
        return self._text.text()

    @property
    def tone(self) -> str:
        return self._tone


def card(*rows: QWidget) -> QFrame:
    """A rounded panel holding ``rows`` separated by hairlines."""
    frame = QFrame()
    frame.setObjectName("card")
    box = QVBoxLayout(frame)
    box.setContentsMargins(1, 1, 1, 1)
    box.setSpacing(0)
    for index, item in enumerate(rows):
        if index:
            line = divider()
            holder = QHBoxLayout()
            holder.setContentsMargins(16, 0, 16, 0)
            holder.addWidget(line)
            box.addLayout(holder)
        box.addWidget(item)
    return frame


def row(title: str, description: str = "", control: QWidget | None = None,
        below: QWidget | None = None) -> QWidget:
    """A setting: what it is on the left, its control on the right."""
    widget = QWidget()
    outer = QVBoxLayout(widget)
    outer.setContentsMargins(16, 13, 16, 13)
    outer.setSpacing(10)
    line = QHBoxLayout()
    line.setSpacing(16)
    words = QVBoxLayout()
    words.setSpacing(2)
    words.addWidget(label(title, "rowTitle"))
    if description:
        words.addWidget(label(description, "rowDesc", wrap=True))
    line.addLayout(words, 1)
    if control is not None:
        line.addWidget(control, 0, Qt.AlignVCenter | Qt.AlignRight)
    outer.addLayout(line)
    if below is not None:
        outer.addWidget(below)
    return widget


def spinner_arc(painter: QPainter, centre: QPointF, radius: float, phase: float,
                colour: QColor, width: float = 2.2) -> None:
    """Three quarters of a circle, rotated by ``phase`` (0..1)."""
    pen = QPen(colour, width)
    pen.setCapStyle(Qt.RoundCap)
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)
    box = QRectF(centre.x() - radius, centre.y() - radius, 2 * radius, 2 * radius)
    painter.drawArc(box, int(-phase * 360 * 16), 270 * 16)
