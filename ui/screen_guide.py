"""A click-through highlight, a small step bar, and the start warning for Windows guidance."""
from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, QPoint, QPointF, QRect, QRectF, QSize, QSizeF, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizeGrip,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

import config
from core.platform.windows_screen_guide import (
    Label,
    PrimaryClicks,
    Rect,
    Surface,
    WindowsOcr,
    WindowTarget,
    grab,
    intersection,
    native_window_rect,
    skip_fade_out,
    wait_for_next_frame,
)
from core.screen_guide import GuideStep, label_key, local_target, planned_label, read_plan
from ui.i18n import t
from ui.rewrite_annotation import _native_screen_rect_to_qt
from ui.shared.theme import theme_colors

log = logging.getLogger(__name__)

_FLOATING = (
    Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
    | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus
)
# Drop the Windows OCR engines (about 13 MB) when no guide has run for this long.
_OCR_IDLE_MS = 120_000
# How long Windows gets to activate the app before the guide asks for a click.
_FOCUS_GRACE_MS = 200
# The widest the step bar's text gets: a status line, or the plan when the user opens it.
_PLAN_WIDTH = 300
# The bar keeps this far (Qt pixels) from the highlighted control and its instruction.
_KEEP_CLEAR = 12
# The ring's line keeps this far from the words next to the highlighted ones and from the window's edge.
_RING_GAP = 2
_RING_CORNER = 8
# After the wheel turns, wait this long for the app to finish scrolling before reading it again.
_SCROLL_SETTLE_MS = 350
# When a step's control isn't found, look once more this much later before asking a model:
# the menu may still have been opening when the window was read.
_REREAD_MS = 180
# Windows fades and grows a new dialog into place: until then its words are missing or in the wrong spot.
_OPENING_MS = 250
# A step that still isn't found is looked for again, the AI included, after a wait
# the bar counts down: 5 s the first time, 10 s after that, three times in all. Then
# the bar offers Retry instead, so an idle guide doesn't keep sending the screen to a model.
_FIRST_WAIT_S = 5
_LATER_WAIT_S = 10
_AUTO_ASKS = 3
# How long "Done" stays up after the last click.
_DONE_MS = 1400
# The permission prompt closes itself as "Don't allow" after this long (9 minutes), before
# the supervisor stops waiting for it (10 minutes): an answer can't arrive too late to count.
_PROMPT_TIMEOUT_MS = 540_000
# A capture with no text is tried again this many times, this far apart (about 2 seconds in all):
# the app may still be drawing, or a page may be loading.
_EMPTY_RETRIES = 4
_EMPTY_RETRY_MS = 500
_VK_TAB, _VK_RETURN, _VK_MENU, _VK_ESCAPE = 0x09, 0x0D, 0x12, 0x1B
# Keys that can change what the app shows, so the window is read again once they are let go:
# Tab, Enter, Alt, Esc, and Page Up, Page Down, End, Home and the four arrows (0x21-0x28).
_RESCAN_KEYS = (_VK_TAB, _VK_RETURN, _VK_MENU, _VK_ESCAPE, *range(0x21, 0x29))

# The permission prompt's choices: Don't allow, Allow this time, Always allow.
CANCEL = "cancel"
CONTINUE = "continue"
NEVER = "never"


def _inside(box: Rect | None, point: tuple[int, int]) -> bool:
    return box is not None and box[0] <= point[0] < box[2] and box[1] <= point[1] < box[3]


def _screens(screens: Sequence | None = None) -> list:
    """The screens to place guide windows on; Qt lists the primary screen first."""
    return list(QGuiApplication.screens() if screens is None else screens)


def _logical_rect(box: Rect, screens: Sequence | None = None) -> QRectF:
    """Convert a box in physical screen pixels to Qt's coordinates, using the scale of the screen under its centre."""
    left, top, right, bottom = box
    coords = _native_screen_rect_to_qt({
        "left": left, "top": top, "width": right - left, "height": bottom - top,
        "endpoint_x": (left + right) / 2, "endpoint_y": (top + bottom) / 2,
    }, screens=_screens(screens))
    return QRectF(coords["left"], coords["top"], coords["width"], coords["height"])


def _screen_for(rect: QRectF, screens: Sequence | None = None):
    """The screen to show something about ``rect`` (Qt coordinates) on.

    The screen under its centre; when the centre is past every screen's edge
    (a window partly off the desktop), the screen showing most of it; the
    primary screen when no screen shows any of it.
    """
    screens = _screens(screens)
    center = rect.center().toPoint()
    for screen in screens:
        if screen.geometry().contains(center):
            return screen

    def shown(screen) -> float:
        part = QRectF(screen.geometry()).intersected(rect)
        return part.width() * part.height()

    best = max(screens, key=shown, default=None)
    if best is not None and shown(best) > 0:
        return best
    return screens[0] if screens else None


def prompt_position(size: QSize, box: Rect | None, screens: Sequence | None = None) -> QPoint | None:
    """Top-left for the permission prompt: centred over the app's window, inside the screen showing it."""
    screens = _screens(screens)
    center = None
    if box is not None:
        rect = _logical_rect(box, screens)
        screen = _screen_for(rect, screens)
        center = rect.center().toPoint()
    else:
        screen = screens[0] if screens else None
    if screen is None:
        return None
    area = screen.availableGeometry()
    if center is None or not screen.geometry().contains(center):
        center = area.center()
    # Keep the whole prompt on the screen; on a screen too small for it, keep its top-left corner.
    x = max(area.left(), min(center.x() - size.width() // 2, area.x() + area.width() - size.width()))
    y = max(area.top(), min(center.y() - size.height() // 2, area.y() + area.height() - size.height()))
    return QPoint(x, y)


def dock_position(
    size: QSize, area: QRect, near: QRectF | None = None, *, at_top: bool = False, bubble: QRectF | None = None,
) -> QPoint:
    """Top-left for the step bar: centred at the bottom of the screen's free area.

    It moves to the top only when it would sit on ``near`` (the highlighted
    control and its instruction, in Qt screen coordinates), and otherwise
    stays on the side it is already on (``at_top``). A control that is merely
    low on the screen, off to one side, does not move it. It also keeps off
    OpenWand's reply ``bubble`` when the other side is free.
    """
    x = area.center().x() - size.width() // 2
    bottom = area.bottom() - size.height() - 15
    top = area.top() + 15

    def clear(y: int) -> bool:
        if near is None:
            return True
        room = near.adjusted(-_KEEP_CLEAR, -_KEEP_CLEAR, _KEEP_CLEAR, _KEEP_CLEAR)
        return not QRectF(x, y, size.width(), size.height()).intersects(room)

    def off_bubble(y: int) -> bool:
        return bubble is None or not QRectF(x, y, size.width(), size.height()).intersects(bubble)

    first, second = (top, bottom) if at_top else (bottom, top)
    if clear(first) and clear(second):
        return QPoint(x, first if off_bubble(first) or not off_bubble(second) else second)
    return QPoint(x, first if clear(first) or not clear(second) else second)


def spotlight_area(box: QRectF, screen) -> tuple[QRect, QRectF]:
    """The spotlight covers the whole screen showing the control; the hole is in the spotlight's own coordinates."""
    geometry = screen.geometry()
    return geometry, box.translated(-geometry.x(), -geometry.y())


def caption_rect(hole: QRectF, area: QSize, size: QSizeF, others: Sequence[QRectF] = ()) -> QRectF:
    """Where the highlight's instruction goes: somewhere it covers none of the app's other words.

    ``others`` are the other labels read from the window. In order, it tries:
    right of the control, left, below, above. A menu's next item is under its
    control and a menu bar's next menu is beside it, so the first place that
    covers no other label wins; when every place covers some, the one covering
    least. Places that don't fit on the screen are left out.
    """
    width, height = size.width(), size.height()
    gap = 10.0
    level = max(8.0, min(hole.center().y() - height / 2, area.height() - height - 8))
    left = max(8.0, min(hole.left(), area.width() - width - 8))
    places = [
        QRectF(hole.right() + gap, level, width, height),
        QRectF(hole.left() - gap - width, level, width, height),
        QRectF(left, hole.bottom() + gap, width, height),
        QRectF(left, hole.top() - height - gap, width, height),
    ]
    screen = QRectF(8, 8, area.width() - 16, area.height() - 16)
    fitting = [place for place in places if screen.contains(place)]
    if not fitting:
        return QRectF(left, max(8.0, min(hole.bottom() + gap, area.height() - height - 8)), width, height)

    def covered(place: QRectF) -> float:
        total = 0.0
        for other in others:
            part = place.intersected(other)
            total += part.width() * part.height()
        return total

    return min(fitting, key=covered)


def click_area(label: Rect, control: Rect | None) -> Rect:
    """Where a click counts for a label: its control, or generous room around the text.

    A button extends past its text and may carry an icon, so the area covers
    typical padding. Clicks farther out are still caught by the next scan's
    look-ahead when the control did react.
    """
    if control is not None:
        return control
    height = max(1, label[3] - label[1])
    pad_x = max(12, height)
    pad_y = max(7, round(height * 0.6))
    return (label[0] - pad_x, label[1] - pad_y, label[2] + pad_x, label[3] + pad_y)


def ring_area(label: Rect, window: Rect, others: Sequence[Rect] = ()) -> Rect:
    """The ring around a label that has no control of its own: room around the words, but never on other words.

    The room follows the text's height, so it looks the same on any display
    scale, and stays inside ``click_area``: a click inside the ring always
    counts. ``others`` are the window's other labels. Where one is close, as
    in a tight list, the ring stops short of it. It also stays in ``window``,
    so a label at the edge of the screen has a whole ring.
    """
    left, top, right, bottom = label
    height = max(1, bottom - top)
    pad_x = max(11, round(height * 0.9))
    pad_y = max(7, int(height * 0.6))
    for other in others:
        if other[1] < bottom and other[3] > top:
            gap = max(other[0] - right, left - other[2])
            if gap >= 0:
                pad_x = min(pad_x, max(5, gap - _RING_GAP))
        elif other[0] < right and other[2] > left:
            gap = max(other[1] - bottom, top - other[3])
            if gap >= 0:
                pad_y = min(pad_y, max(4, gap - _RING_GAP))
    return (
        max(left - pad_x, min(left - 4, window[0] + _RING_GAP)), max(top - pad_y, min(top - 4, window[1] + _RING_GAP)),
        min(right + pad_x, max(right + 4, window[2] - _RING_GAP)), min(bottom + pad_y, max(bottom + 4, window[3] - _RING_GAP)),
    )


def _eye_icon(color: QColor, size: int, ratio: float) -> QPixmap:
    """A plain outlined eye for the permission row, drawn so no asset is needed."""
    pixmap = QPixmap(max(1, round(size * ratio)), max(1, round(size * ratio)))
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(color, 1.6))
    mid = size / 2
    outline = QPainterPath()
    outline.moveTo(1.5, mid)
    outline.quadTo(mid, mid - size * 0.62, size - 1.5, mid)
    outline.quadTo(mid, mid + size * 0.62, 1.5, mid)
    painter.drawPath(outline)
    painter.setBrush(color)
    painter.drawEllipse(QPointF(mid, mid), size * 0.15, size * 0.15)
    painter.end()
    return pixmap


class ScreenGuideWarning(QDialog):
    """Ask permission, like a browser's camera prompt, before a guide sees an app window."""

    def __init__(self, app_name: str) -> None:
        super().__init__(None)
        self.choice = CANCEL
        self.setObjectName("screenGuideWarning")
        self.setWindowTitle(t("Screen guide permission"))
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.setModal(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)
        # Whole sentences for an untitled window read better in every language
        # than a generic name dropped into the titled ones.
        if app_name:
            heading_text = t("OpenWand wants to guide you in {app}").format(app=app_name)
            permission_text = t("See your {app} window while the guide is open").format(app=app_name)
        else:
            heading_text = t("OpenWand wants to guide you in this app")
            permission_text = t("See this app's window while the guide is open")
        heading = QLabel(heading_text)
        heading.setObjectName("screenGuideWarningApp")
        heading.setTextFormat(Qt.TextFormat.PlainText)
        heading.setWordWrap(True)
        font = heading.font()
        font.setBold(True)
        heading.setFont(font)
        layout.addWidget(heading)
        row = QHBoxLayout()
        row.setSpacing(10)
        icon = QLabel()
        icon.setObjectName("screenGuideWarningIcon")
        icon.setFixedSize(20, 20)
        icon.setPixmap(_eye_icon(icon.palette().windowText().color(), 20, self.devicePixelRatioF()))
        permission = QLabel(permission_text)
        permission.setObjectName("screenGuideWarningPermission")
        permission.setTextFormat(Qt.TextFormat.PlainText)
        permission.setWordWrap(True)
        # Keep the text on the icon's line even when the label is given spare height.
        permission.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        permission.setMinimumHeight(icon.height())
        row.addWidget(icon, 0, Qt.AlignmentFlag.AlignTop)
        row.addWidget(permission, 1)
        layout.addLayout(row)
        detail = QLabel(t(
            "OpenWand reads the window's text on this computer to find each button, and you do every click. "
            "If it can't find a button, it sends that text (never the picture) to your AI model in this chat, "
            "and it stays in the chat's history."
        ))
        detail.setObjectName("screenGuideWarningDetail")
        detail.setTextFormat(Qt.TextFormat.PlainText)
        detail.setWordWrap(True)
        layout.addWidget(detail)
        buttons = QHBoxLayout()
        buttons.addStretch()
        # The choices keep their meanings: Cancel, Continue, and continue without asking again.
        self.cancel_button = QPushButton(t("Don't allow"))
        self.continue_button = QPushButton(t("Allow this time"))
        self.never_button = QPushButton(t("Always allow"))
        for button, choice in (
            (self.cancel_button, CANCEL),
            (self.continue_button, CONTINUE),
            (self.never_button, NEVER),
        ):
            button.setAccessibleName(button.text())
            button.setAutoDefault(False)
            button.clicked.connect(lambda _checked=False, value=choice: self.choose(value))
            buttons.addWidget(button)
        # No default button: a prompt that appears while the user is typing must not be
        # answered "Allow" by the Enter key they were about to press.
        layout.addLayout(buttons)
        self.setMinimumWidth(420)
        self.setMaximumWidth(560)

    def choose(self, choice: str) -> None:
        self.choice = choice
        if choice == CANCEL:
            self.reject()
            return
        # The guide brings the app to the front itself when it starts.
        self.accept()

    def reject(self) -> None:
        if self.choice not in {CONTINUE, NEVER}:
            self.choice = CANCEL
        super().reject()

    def done(self, result: int) -> None:
        # Every way of closing ends here. The guide reads the app 0.1 s later, and the
        # prompt sits right over it.
        skip_fade_out(int(self.winId()))
        super().done(result)

    def place_over(self, box: Rect | None) -> None:
        self.adjustSize()
        position = prompt_position(self.size(), box)
        if position is not None:
            self.move(position)


def ask_to_start(app_name: str, box: Rect | None) -> str:
    """Show the permission prompt and return CANCEL (Don't allow), CONTINUE (Allow this time) or NEVER (Always allow).

    An empty ``app_name`` means the window has no title.
    """
    dialog = ScreenGuideWarning(app_name)
    dialog.place_over(box)
    # Left unanswered, it closes as "Don't allow" before anything stops waiting for it.
    expiry = QTimer(dialog)
    expiry.setSingleShot(True)
    expiry.timeout.connect(dialog.reject)
    expiry.start(_PROMPT_TIMEOUT_MS)
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    dialog.exec()
    choice = dialog.choice
    dialog.deleteLater()
    return choice


def _fit(label: QLabel, limit: int) -> None:
    """Size a wrapping label to its words: one line when they fit in ``limit`` pixels, else wrapped to it.

    A see-through top-level window does not work out a wrapped label's height
    by itself, and the words would be cut off.
    """
    label.ensurePolished()
    width = max(1, min(limit, label.fontMetrics().horizontalAdvance(label.text()) + 4))
    label.setFixedWidth(width)
    label.setFixedHeight(max(1, label.heightForWidth(width)))


class _StatusLines(QWidget):
    """The bar's words: what to do, then, dimmer, what the guide is doing about it.

    Set and read as one text; a line break separates the two lines.
    """

    def __init__(self) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(1)
        self.main = QLabel()
        self.main.setObjectName("screenGuideStatus")
        self.detail = QLabel()
        self.detail.setObjectName("screenGuideStatusDetail")
        for label in (self.main, self.detail):
            # Words a model wrote may be in them: plain text, never markup.
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            layout.addWidget(label)
        self.detail.hide()
        self._text = ""

    def setText(self, text: str) -> None:
        self._text = text
        first, _, rest = text.partition("\n")
        self.main.setText(first)
        self.detail.setText(rest)
        self.detail.setVisible(bool(rest))

    def text(self) -> str:
        return self._text

    def fit(self, limit: int) -> None:
        _fit(self.main, limit)
        width, height = self.main.width(), self.main.height()
        if self.detail.text():
            _fit(self.detail, limit)
            width = max(width, self.detail.width())
            height += 1 + self.detail.height()
        self.setFixedSize(width, height)


class _Spotlight(QWidget):
    """The highlight: a ring around the control and its instruction beside it.

    Nothing else is drawn. The screen is not dimmed, so the app stays fully
    readable and nothing flashes when the highlight comes and goes.
    """

    def __init__(self) -> None:
        super().__init__(None, _FLOATING | Qt.WindowType.WindowTransparentForInput)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.hole = QRectF()
        self.instruction = ""
        self.number = 0
        self.others: list[QRectF] = []
        self.colors = theme_colors()

    def display(
        self, box: QRectF, instruction: str, screen, number: int = 0, others: Sequence[QRectF] = (),
    ) -> QRectF:
        """Show the ring and instruction; return where the instruction is, in Qt screen coordinates.

        ``others`` are the window's other labels, in Qt screen coordinates: the instruction keeps off them.
        """
        geometry, self.hole = spotlight_area(box, screen)
        self.others = [other.translated(-geometry.x(), -geometry.y()) for other in others]
        self.setGeometry(geometry)
        self.instruction = instruction
        self.number = number
        self.show()
        self.update()
        _text, caption = self._caption(geometry.size())
        return caption.translated(geometry.x(), geometry.y())

    def _badge(self) -> float:
        return self.fontMetrics().height() + 4.0 if self.number else 0.0

    def _caption(self, area: QSize) -> tuple[str, QRectF]:
        metrics = self.fontMetrics()
        text = metrics.elidedText(self.instruction, Qt.TextElideMode.ElideRight, max(80, min(320, area.width() - 60)))
        badge = self._badge()
        width = (7 + badge + 7 if badge else 12) + metrics.horizontalAdvance(text) + 12
        return text, caption_rect(self.hole, area, QSizeF(width, max(badge, metrics.height()) + 10), self.others)

    def paintEvent(self, event) -> None:
        colors = self.colors
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        accent = QColor(colors["accent_fill"])
        # A soft glow and a dark hairline keep the ring visible on any background.
        for width, alpha in ((10, 30), (6, 55)):
            glow = QColor(accent)
            glow.setAlpha(alpha)
            painter.setPen(QPen(glow, width))
            painter.drawRoundedRect(self.hole, _RING_CORNER, _RING_CORNER)
        painter.setPen(QPen(QColor(0, 0, 0, 120), 4))
        painter.drawRoundedRect(self.hole, _RING_CORNER, _RING_CORNER)
        painter.setPen(QPen(accent, 2))
        painter.drawRoundedRect(self.hole, _RING_CORNER, _RING_CORNER)

        text, caption = self._caption(self.size())
        painter.setPen(QPen(QColor(colors["border"]), 1))
        painter.setBrush(QColor(colors["surface"]))
        radius = caption.height() / 2
        painter.drawRoundedRect(caption, radius, radius)
        left = caption.left() + 12
        badge = self._badge()
        if badge:
            circle = QRectF(caption.left() + 7, caption.center().y() - badge / 2, badge, badge)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(accent)
            painter.drawEllipse(circle)
            font = painter.font()
            bold = painter.font()
            bold.setBold(True)
            painter.setFont(bold)
            painter.setPen(QColor(colors["on_accent"]))
            painter.drawText(circle, Qt.AlignmentFlag.AlignCenter, str(self.number))
            painter.setFont(font)
            left = circle.right() + 7
        painter.setPen(QColor(colors["text"]))
        painter.drawText(
            QRectF(left, caption.top(), caption.right() - left - 6, caption.height()),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text,
        )


class _Dock(QFrame):
    """The guide's step bar: a small rounded capsule on a see-through window.

    A style sheet can't do this for a top-level window: it fills the whole
    square window, or draws nothing once the window is see-through.
    """

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.colors = theme_colors()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(self.colors["border"]), 1))
        painter.setBrush(QColor(self.colors["surface"]))
        # Half a pixel in, so the 1 px border is sharp and stays inside the window.
        panel = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        # A full pill while it is one row; gentler corners once it holds more.
        radius = min(panel.height() / 2, 17.0)
        painter.drawRoundedRect(panel, radius, radius)


_REPLY_SIZE = QSize(560, 220)
_REPLY_MIN = QSize(340, 140)
_REPLY_STEPS_WIDTH = 200
_REPLY_RAIL = 40
_REPLY_GAP = 8
_GRIP = 14


def reply_layout(saved: str) -> tuple[QSize, int, bool]:
    """The reply panel's size, steps column width and collapsed state, from the saved text.

    The steps start collapsed, so the panel takes as little of the app as it can.
    """
    try:
        width, height, steps, collapsed = (int(part) for part in saved.split(","))
    except ValueError:
        return QSize(_REPLY_SIZE), _REPLY_STEPS_WIDTH, True
    return QSize(max(_REPLY_MIN.width(), width), max(_REPLY_MIN.height(), height)), max(120, steps), bool(collapsed)


def reply_position(size: QSize, area: QRect, dock: QRect, near: QRectF | None = None) -> QPoint:
    """Where the reply panel goes: beside the bar, away from the screen edge, off the highlight if it can.

    It tries above the bar, then below it, each centred on the bar and then
    pushed to either side of the screen; the first place that fits on the
    screen and keeps clear of ``near`` wins.
    """
    def fits(place: QRect) -> bool:
        return area.contains(place)

    def clear(place: QRect) -> bool:
        return near is None or not QRectF(place).adjusted(-_KEEP_CLEAR, -_KEEP_CLEAR, _KEEP_CLEAR, _KEEP_CLEAR).intersects(near)

    def clamp_x(x: int) -> int:
        return max(area.left(), min(x, area.right() - size.width() + 1))

    centred = clamp_x(dock.center().x() - size.width() // 2)
    xs = [centred, area.left(), area.right() - size.width() + 1]
    ys = [dock.top() - _REPLY_GAP - size.height(), dock.bottom() + 1 + _REPLY_GAP]
    places = [QRect(QPoint(x, y), size) for y in ys for x in xs]
    for place in places:
        if fits(place) and clear(place):
            return place.topLeft()
    for place in places:
        if fits(place):
            return place.topLeft()
    return QPoint(centred, max(area.top(), min(ys[0], area.bottom() - size.height() + 1)))


class _ReplyPanel(QFrame):
    """The AI's reply when the guide asked it something: the steps on the left, the reply on the right.

    The user can drag its outer corners to resize it and the line between the
    columns to share the width; the steps fold into a narrow column of
    numbers. It stays until the user closes it or the guide ends, so a long
    reply can be read at the user's pace, and how it was left is remembered.
    """

    def __init__(self, open_chat: Callable[[], None], closed: Callable[[], None]) -> None:
        super().__init__(None, _FLOATING)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setObjectName("screenGuideReply")
        self.setWindowTitle(t("AI’s reply"))
        self.setAccessibleName(t("AI’s reply"))
        self.colors = theme_colors()
        self.closed = closed
        # Set once the user resizes, drags the divider or folds the steps: only then is the layout saved.
        self.changed_by_user = False
        self.sizing = False
        # Which side of the bar it is on, so the grips are on its outer corners.
        self.below = False
        size, self.steps_width, self.collapsed = reply_layout(str(getattr(config, "SCREEN_GUIDE_REPLY_LAYOUT", "")))
        self.resize(size)
        self.setMinimumSize(_REPLY_MIN)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        self.split = QSplitter(Qt.Orientation.Horizontal)
        self.split.setChildrenCollapsible(False)
        self.split.setHandleWidth(11)
        self.split.splitterMoved.connect(self._split_moved)
        layout.addWidget(self.split)

        # Left: the steps, or a narrow column of their numbers.
        self.left = QWidget()
        left = QVBoxLayout(self.left)
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(6)
        head = QHBoxLayout()
        head.setSpacing(4)
        self.steps_title = QLabel(t("Steps"))
        self.steps_title.setObjectName("screenGuideReplyTitle")
        head.addWidget(self.steps_title)
        head.addStretch(1)
        self.fold = QPushButton()
        self.fold.setObjectName("screenGuideLink")
        self.fold.clicked.connect(self._toggle_steps)
        head.addWidget(self.fold)
        left.addLayout(head)
        self.list = QScrollArea()
        self.list.setWidgetResizable(True)
        self.list.setFrameShape(QFrame.Shape.NoFrame)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.rows_widget = QWidget()
        self.rows = QGridLayout(self.rows_widget)
        self.rows.setContentsMargins(0, 0, 0, 0)
        self.rows.setHorizontalSpacing(6)
        self.rows.setVerticalSpacing(5)
        self.rows.setColumnStretch(1, 1)
        self.list.setWidget(self.rows_widget)
        left.addWidget(self.list, 1)
        # Folded, the steps are a column of numbers, the current one marked.
        self.rail = QWidget()
        self.rail_rows = QVBoxLayout(self.rail)
        self.rail_rows.setContentsMargins(0, 0, 0, 0)
        self.rail_rows.setSpacing(4)
        left.addWidget(self.rail, 1)
        self.split.addWidget(self.left)

        # Right: what the AI said, scrolling in whatever room the user gave it.
        right_widget = QWidget()
        right = QVBoxLayout(right_widget)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(6)
        head = QHBoxLayout()
        self.title = QLabel(t("AI’s reply"))
        self.title.setObjectName("screenGuideReplyTitle")
        head.addWidget(self.title)
        head.addStretch(1)
        close = QPushButton(t("Close"))
        close.setObjectName("screenGuideButton")
        close.setToolTip(t("Close the AI’s reply"))
        close.clicked.connect(self.dismiss)
        head.addWidget(close)
        right.addLayout(head)
        self.text = QPlainTextEdit()
        self.text.setObjectName("screenGuideReplyText")
        # The model wrote it: shown as plain text, never as markup.
        self.text.setReadOnly(True)
        self.text.setFrameShape(QFrame.Shape.NoFrame)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        right.addWidget(self.text, 1)
        foot = QHBoxLayout()
        self.changed = QLabel()
        self.changed.setObjectName("screenGuideReplyNote")
        foot.addWidget(self.changed)
        foot.addStretch(1)
        self.chat = QPushButton(t("Open in chat"))
        self.chat.setObjectName("screenGuideLink")
        self.chat.clicked.connect(lambda _checked=False: open_chat())
        foot.addWidget(self.chat)
        right.addLayout(foot)
        self.split.addWidget(right_widget)
        self.split.setStretchFactor(1, 1)

        # Grips on the outer corners resize the panel; the ones beside the bar are hidden.
        self.grips = {corner: QSizeGrip(self) for corner in ("tl", "tr", "bl", "br")}
        for grip in self.grips.values():
            grip.setFixedSize(_GRIP, _GRIP)
            grip.setToolTip(t("Drag to resize"))
        for button in (self.fold, close, self.chat):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.marks: list[tuple[QLabel, QLabel]] = []
        self.numbers: list[QLabel] = []
        self.new_from = 0
        self.apply_theme(self.colors)

    def apply_theme(self, colors: dict[str, str]) -> None:
        self.colors = colors
        self.setStyleSheet(f"""
            QLabel {{ color: {colors['text']}; background: transparent; }}
            QLabel#screenGuideReplyTitle {{ font-weight: 600; }}
            QLabel#screenGuideReplyNote {{ color: {colors['text_dim']}; }}
            QLabel#screenGuideNew {{
                color: {colors['accent']}; background: {colors['accent_soft']}; font-size: 11px;
                border: 1px solid {colors['accent_strong']}; border-radius: 7px; padding: 0 4px;
            }}
            QLabel#screenGuideCurrent {{
                color: {colors['accent']}; background: {colors['accent_soft']};
                border: 1px solid {colors['accent_strong']}; border-radius: 10px;
            }}
            QPushButton {{
                color: {colors['text']}; background: transparent; border: 0; border-radius: 6px; padding: 3px 8px;
            }}
            QPushButton:hover {{ background: {colors['accent_soft']}; }}
            QPushButton#screenGuideLink {{ color: {colors['accent']}; font-weight: 600; }}
            QPlainTextEdit#screenGuideReplyText {{
                color: {colors['text']}; background: transparent; border: 0;
                selection-background-color: {colors['accent_strong']};
            }}
            QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; }}
            QScrollBar:vertical {{ background: transparent; width: 6px; margin: 2px 0; }}
            QScrollBar::handle:vertical {{ background: {colors['scroll_handle']}; border-radius: 3px; min-height: 18px; }}
            QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{
                background: transparent; height: 0;
            }}
            QSplitter::handle {{
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 transparent, stop:0.45 transparent,
                    stop:0.46 {colors['rule']}, stop:0.54 {colors['rule']}, stop:0.55 transparent, stop:1 transparent);
            }}
            QSplitter::handle:hover {{
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 transparent, stop:0.35 transparent,
                    stop:0.36 {colors['accent']}, stop:0.64 {colors['accent']}, stop:0.65 transparent, stop:1 transparent);
            }}
            QSizeGrip {{ background: transparent; image: none; }}
        """)
        self.update()

    def show_reply(self, reply: str, steps: Sequence[GuideStep], step: int, *, new_from: int | None) -> None:
        """Fill the panel with the AI's reply and the plan; ``new_from`` is the first step the AI sent."""
        self.title.setText(t("AI updated the plan") if new_from is not None else t("AI’s reply"))
        self.setAccessibleName(self.title.text())
        self.text.setPlainText(reply.strip())
        self.text.verticalScrollBar().setValue(0)
        self.new_from = len(steps) if new_from is None else new_from
        if new_from is None:
            self.changed.setText("")
        else:
            self.changed.setText(
                t("New steps from step {number}").format(number=new_from + 1) if new_from else t("A new plan")
            )
        self._fill(steps)
        self.refresh(step, done=False)
        self._apply_fold()

    def _fill(self, steps: Sequence[GuideStep]) -> None:
        for layout in (self.rows, self.rail_rows):
            while (item := layout.takeAt(0)) is not None:
                if item.widget() is not None:
                    item.widget().deleteLater()
        self.marks, self.numbers = [], []
        for index, step in enumerate(steps):
            mark = QLabel()
            mark.setFixedWidth(14)
            mark.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
            text = QLabel(f"{index + 1}. {step['instruction']}")
            text.setTextFormat(Qt.TextFormat.PlainText)
            text.setWordWrap(True)
            self.rows.addWidget(mark, index, 0, Qt.AlignmentFlag.AlignTop)
            self.rows.addWidget(text, index, 1, Qt.AlignmentFlag.AlignTop)
            if index >= self.new_from:
                # A short tag; "New" alone is already the verb "create a new one" elsewhere.
                tag = QLabel(t("new"))
                tag.setObjectName("screenGuideNew")
                self.rows.addWidget(tag, index, 2, Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
            # The same step as a number, for when the column is folded.
            number = QLabel(str(index + 1))
            number.setAlignment(Qt.AlignmentFlag.AlignCenter)
            number.setFixedSize(22, 22)
            self.rail_rows.addWidget(number, 0, Qt.AlignmentFlag.AlignHCenter)
            self.marks.append((mark, text))
            self.numbers.append(number)
        self.rows.setRowStretch(len(steps), 1)
        self.rail_rows.addStretch(1)

    def refresh(self, step: int, *, done: bool) -> None:
        """Tick the steps done and mark the current one."""
        colors = self.colors
        for index, ((mark, text), number) in enumerate(zip(self.marks, self.numbers, strict=True)):
            finished = done or index < step
            current = index == step and not done
            mark.setText("\u2713" if finished else "\u25b8" if current else "")
            mark.setStyleSheet(f"color: {colors['accent']};")
            text.setStyleSheet(f"color: {colors['text_dim'] if finished else colors['text']};"
                               + (" font-weight: 600;" if current else ""))
            number.setText("\u2713" if finished else str(index + 1))
            number.setObjectName("screenGuideCurrent" if current else "")
            number.setStyleSheet(
                "" if current else f"color: {colors['text_dim'] if finished else colors['text']};"
            )
            number.style().unpolish(number)
            number.style().polish(number)

    def _apply_fold(self) -> None:
        """Show the steps in full, or folded into a column of numbers."""
        folded = self.collapsed
        self.steps_title.setVisible(not folded)
        # An arrow either way, so the column header keeps its room in longer languages; the tooltip says it.
        self.fold.setText("\u203a" if folded else "\u2039")
        self.fold.setToolTip(t("Show steps") if folded else t("Hide steps"))
        self.list.setVisible(not folded)
        self.rail.setVisible(folded)
        if folded:
            self.left.setFixedWidth(_REPLY_RAIL)
            self.split.handle(1).setEnabled(False)
        else:
            self.left.setMinimumWidth(120)
            self.left.setMaximumWidth(16777215)
            self.split.handle(1).setEnabled(True)
            self.split.setSizes([self.steps_width, max(1, self.split.width() - self.steps_width)])

    def _toggle_steps(self) -> None:
        self.changed_by_user = True
        self.collapsed = not self.collapsed
        self._apply_fold()
        self.remember()

    def _split_moved(self, position: int, _index: int) -> None:
        if not self.collapsed:
            self.changed_by_user = True
            self.steps_width = max(120, position)

    def dismiss(self) -> None:
        self.hide()
        self.closed()

    def layout_text(self) -> str:
        return f"{self.width()},{self.height()},{self.steps_width},{1 if self.collapsed else 0}"

    def fit_to(self, size: QSize) -> None:
        """Resize from code (to fit a screen), which is not the user's choice and isn't saved."""
        self.sizing = True
        try:
            self.resize(size)
        finally:
            self.sizing = False

    def remember(self) -> None:
        """Keep how the user left the panel for the next guide, once they changed it."""
        if not self.changed_by_user or self.layout_text() == str(getattr(config, "SCREEN_GUIDE_REPLY_LAYOUT", "")):
            return
        try:
            config.set_screen_guide_reply_layout(self.width(), self.height(), self.steps_width, self.collapsed)
        except Exception:
            log.warning("Could not remember the screen guide reply layout", exc_info=True)

    def hideEvent(self, event) -> None:
        self.remember()
        super().hideEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.isVisible() and not self.sizing:
            self.changed_by_user = True
        self._place_grips()

    def set_side(self, below: bool) -> None:
        """Put the grips on the corners away from the bar."""
        self.below = below
        self._place_grips()

    def _place_grips(self) -> None:
        width, height = self.width(), self.height()
        places = {"tl": (0, 0), "tr": (width - _GRIP, 0), "bl": (0, height - _GRIP), "br": (width - _GRIP, height - _GRIP)}
        outer = ("bl", "br") if self.below else ("tl", "tr")
        for corner, grip in self.grips.items():
            grip.move(*places[corner])
            grip.setVisible(corner in outer)
            grip.raise_()
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(self.colors["border"]), 1))
        painter.setBrush(QColor(self.colors["surface"]))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 12, 12)
        # Three short lines in each outer corner say it can be resized from there.
        painter.setPen(QPen(QColor(self.colors["text_dim"]), 1.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        width, height = float(self.width()), float(self.height())
        for corner in (("bl", "br") if self.below else ("tl", "tr")):
            for d in (5.0, 9.0):
                if corner == "tl":
                    painter.drawLine(QPointF(4 + d, 5), QPointF(5, 4 + d))
                elif corner == "tr":
                    painter.drawLine(QPointF(width - 4 - d, 5), QPointF(width - 5, 4 + d))
                elif corner == "bl":
                    painter.drawLine(QPointF(4 + d, height - 5), QPointF(5, height - 4 - d))
                else:
                    painter.drawLine(QPointF(width - 4 - d, height - 5), QPointF(width - 5, height - 4 - d))


class ScreenGuide(QObject):
    """Own all guide windows and discard results from superseded captures."""

    def __init__(self, emit) -> None:
        super().__init__()
        self.emit = emit
        self.ocr = WindowsOcr()
        self.clicks = PrimaryClicks()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="Screen guide OCR")
        self.timer = QTimer(self, interval=16)
        self.timer.timeout.connect(self._tick)
        self.capture_timer = QTimer(self, singleShot=True)
        self.capture_timer.timeout.connect(self._capture)
        # Ticks once a second while the bar counts down to looking for a step again.
        self.ask_timer = QTimer(self, interval=1000)
        self.ask_timer.timeout.connect(self._count_down)
        self.countdown = 0
        self.idle_timer = QTimer(self, singleShot=True, interval=_OCR_IDLE_MS)
        self.idle_timer.timeout.connect(self._release_ocr)
        self.shade = _Spotlight()
        # The AI's reply to the guide's question, beside the bar until the user closes it.
        self.reply = _ReplyPanel(self._open_chat, self._reply_closed)
        self.reply_wanted = False
        # Opens the chat the guide came from. Set by the UI worker.
        self.open_chat: Callable[[], None] | None = None
        # The first step the AI's latest steps replaced, for the reply panel to mark as new.
        self.new_from: int | None = None
        # What the bar and the reply panel last had to keep clear of.
        self.keep_clear: QRectF | None = None
        self.dock = _Dock(None, _FLOATING)
        self.dock.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        # The corners outside the rounded panel show what is behind the bar.
        self.dock.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.dock.setObjectName("screenGuide")
        self.dock.setWindowTitle(t("OpenWand screen guide"))
        self.dock.setAccessibleName(t("OpenWand screen guide"))
        layout = QVBoxLayout(self.dock)
        layout.setContentsMargins(9, 4, 7, 4)
        layout.setSpacing(2)
        # One row is all the bar shows while a step is highlighted: where the user is,
        # back, skip and close. Everything else appears only when it is needed.
        controls = QHBoxLayout()
        controls.setSpacing(1)
        # No logo: the bar is small, and every bit of it should help the user.
        # Previous, counter and Skip stay together on the left; End is on the right.
        # Each button says what it does in a word or two: no symbols to decode.
        self.previous = QPushButton(t("Previous"))
        self.previous.setObjectName("screenGuideButton")
        self.previous.setAccessibleName(t("Previous"))
        self.previous.setToolTip(t("Previous"))
        self.previous.clicked.connect(self._previous)
        controls.addWidget(self.previous)
        # Where the user is in the plan. Clicking it opens and closes the whole plan.
        self.count = QPushButton()
        self.count.setObjectName("screenGuideCount")
        self.count.setToolTip(t("Show all steps"))
        self.count.clicked.connect(self._toggle_plan)
        controls.addWidget(self.count)
        # It moves on without the step being done, so it is called Skip, not Next.
        self.next = QPushButton(t("Skip"))
        self.next.setObjectName("screenGuideButton")
        self.next.setAccessibleName(t("Skip this step"))
        self.next.setToolTip(t("Skip this step"))
        self.next.clicked.connect(self._skip)
        controls.addWidget(self.next)
        # Always there, so the user knows they can ask for a fresh plan when this one has
        # gone wrong. Greyed out while the AI is already being asked.
        self.replan = QPushButton(t("Replan"))
        self.replan.setObjectName("screenGuideButton")
        self.replan.setToolTip(t("Ask AI for a new plan from the screen as it is now"))
        self.replan.clicked.connect(self._replan)
        controls.addWidget(self.replan)
        controls.addStretch(1)
        controls.addSpacing(8)
        cancel = QPushButton(t("End"))
        cancel.setObjectName("screenGuideButton")
        cancel.setAccessibleName(t("Cancel screen guide"))
        cancel.setToolTip(t("Cancel screen guide"))
        cancel.clicked.connect(lambda _checked=False: self.stop())
        controls.addWidget(cancel)
        layout.addLayout(controls)
        # A line of words only when there is something to say: paused, not found, done.
        self.notice = QWidget()
        notice = QHBoxLayout(self.notice)
        notice.setContentsMargins(2, 0, 2, 3)
        notice.setSpacing(8)
        self.status = _StatusLines()
        notice.addWidget(self.status)
        notice.addStretch(1)
        self.retry = QPushButton(t("Retry"))
        self.retry.setObjectName("screenGuideRetry")
        self.retry.clicked.connect(self._retry)
        notice.addWidget(self.retry, 0, Qt.AlignmentFlag.AlignVCenter)
        self.notice.hide()
        layout.addWidget(self.notice)
        # The whole plan, closed until the user asks for it so the bar stays small.
        self.plan = QWidget()
        self.plan.setObjectName("screenGuidePlan")
        self.plan_rows = QGridLayout(self.plan)
        self.plan_rows.setContentsMargins(2, 2, 2, 5)
        self.plan_rows.setHorizontalSpacing(6)
        self.plan_rows.setVerticalSpacing(3)
        self.plan_rows.setColumnStretch(1, 1)
        self.plan_labels: list[tuple[QLabel, QLabel]] = []
        self.plan_open = False
        self.plan.hide()
        layout.addWidget(self.plan)
        for button in (self.previous, self.count, self.next, cancel, self.retry):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
        # Which side of the screen the bar is on, and on which screen.
        self.dock_top = False
        self.dock_screen = None
        # The last control was clicked and "Done" is showing.
        self.done = False
        self.target: WindowTarget | None = None
        self.steps: list[GuideStep] = []
        self.step = 0
        # What the guide has learned while running, so a step is worked out once and
        # going back and forth costs nothing: the words each step's control really
        # shows, and the steps the AI has already been asked about since the user
        # last did something in the app.
        self.learned: dict[int, str] = {}
        self.asked: set[int] = set()
        # How the guide asks the AI: a message in the chat the guide came from, which
        # the AI answers there by calling the guide tool again. Set by the UI worker;
        # it returns False when there is no chat to ask in.
        self.ask_ai: Callable[[dict], bool] | None = None
        # What the AI was asked for: "find" (the steps from here) or "replan" (a new
        # plan), and the step it was asked about.
        self.pending_kind = ""
        self.ask_step = 0
        self.ask_again = False
        # How many times the current step has been looked for again on its own.
        self.auto_asks = 0
        # The step on show was reached with Back, which only shows it again.
        self.back_only = False
        self.advance_step = False
        self.box: Rect | None = None
        self.hit: Rect | None = None
        self.surface: Surface | None = None
        # The dialog last read, and when the guide first saw it.
        self.dialog = 0
        self.dialog_since = 0.0
        self.rows: list[Label] = []
        # Whether other windows covered part of the app in the capture the rows came from.
        self.capture_covered = False
        # Captures in a row that gave no text (or could not be taken) since the user's last input.
        self.empty_tries = 0
        # Labels read before the user's last click or key, for the look-ahead.
        self.seen: list[str] | None = None
        self.look_ahead = False
        self.allow_next_step = False
        self.session = ""
        self.token = ""
        self.furthest = 0
        # True while the AI is being asked: a step lookup or a new plan.
        self.asking = False
        self.replan_wanted = False
        self.pending = None
        self.down = False
        self.down_since = 0.0
        self.other_down = False
        self.pressed_box: Rect | None = None
        self.pressed_dock = False
        self.reviewing = False
        self.paused = False
        # The built-in first step that asks the user to click the app.
        self.focus_step = False
        self.app_name = ""
        # OpenWand's reply bubble stays on the screen during a guide, so the user sees what the
        # AI said about it. Both are set by the UI worker: where the bubble is, and how to take it
        # away when it is over something the guide needs.
        self.bubble: Callable[[], QWidget | None] = lambda: None
        self.hide_bubble: Callable[[], None] = lambda: None
        # Called when a guide ends. Set by the UI worker.
        self.ended: Callable[[], None] = lambda: None
        self._prewarm = None
        self._apply_theme()

    def _apply_theme(self) -> None:
        """Take the bar's and the highlight's colours from OpenWand's theme, light or dark."""
        colors = theme_colors()
        self.dock.colors = colors
        self.shade.colors = colors
        self.reply.apply_theme(colors)
        self.dock.setStyleSheet(f"""
            QLabel {{ color: {colors['text']}; }}
            QLabel#screenGuideStatus {{ color: {colors['text']}; }}
            QLabel#screenGuideStatusDetail {{ color: {colors['text_dim']}; }}
            QPushButton {{
                color: {colors['text']}; background: transparent; border: 0; border-radius: 6px; padding: 3px 8px;
            }}
            QPushButton:hover {{ background: {colors['accent_soft']}; }}
            QPushButton:disabled {{ color: {colors['disabled']}; }}
            QPushButton#screenGuideButton {{ padding: 3px 8px; }}
            QPushButton#screenGuideCount {{ color: {colors['accent']}; font-weight: 600; }}
            QPushButton#screenGuideRetry {{
                color: {colors['accent']}; border: 1px solid {colors['border']}; padding: 2px 9px;
            }}
        """)
        # Room for the longest thing the counter says, so the bar keeps its width from step to step.
        widest = max(1, len(self.steps))
        self.count.setMinimumWidth(
            self.count.fontMetrics().boundingRect(f"{widest} / {widest} \u2026 \u25be").width() + 26
        )

    def _fill_plan(self) -> None:
        """One row a step in the plan the user can open: a mark, then the numbered instruction."""
        while (item := self.plan_rows.takeAt(0)) is not None:
            if item.widget() is not None:
                item.widget().deleteLater()
        self.plan_labels = []
        for index, step in enumerate(self.steps):
            mark = QLabel()
            mark.setFixedWidth(14)
            mark.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
            text = QLabel(f"{index + 1}. {step['instruction']}")
            # The model wrote these words; they are shown as plain text, never as markup.
            text.setTextFormat(Qt.TextFormat.PlainText)
            text.setWordWrap(True)
            _fit(text, _PLAN_WIDTH - 20)
            self.plan_rows.addWidget(mark, index, 0, Qt.AlignmentFlag.AlignTop)
            self.plan_rows.addWidget(text, index, 1, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            self.plan_labels.append((mark, text))

    def _refresh_bar(self, *, busy: bool) -> None:
        """Bring the counter and the plan's marks up to date with the current step."""
        total = len(self.steps)
        if self.done:
            self.count.setText("\u2713")
        else:
            current = min(self.step + 1, total)
            self.count.setText(
                f"{current} / {total}" + (" \u2026" if busy else "") + (" \u25b4" if self.plan_open else " \u25be")
            )
        self.count.setAccessibleName(
            t("Done") if self.done else t("Step {current} of {total}").format(current=min(self.step + 1, total), total=total)
        )
        colors = self.dock.colors
        for index, (mark, text) in enumerate(self.plan_labels):
            if self.done or index < self.step:
                mark.setText("\u2713")
                color = colors["text_dim"]
            elif index == self.step and not self.focus_step:
                mark.setText("\u25b8")
                color = colors["text"]
            else:
                mark.setText("")
                color = colors["label"]
            mark.setStyleSheet(f"color: {colors['accent']};")
            text.setStyleSheet(f"color: {color};")
        self.plan.setAccessibleDescription(self._plan_text())
        self.plan.setVisible(self.plan_open and bool(self.steps))
        if self.reply_wanted:
            self.reply.refresh(self.step, done=self.done)

    def _toggle_plan(self) -> None:
        """Open or close the whole plan under the bar."""
        if self.target is None:
            return
        self.plan_open = not self.plan_open
        self._refresh_bar(busy=False)
        self._place_dock()

    def prepare(self) -> None:
        """Start the OCR engine while the user reads the warning."""
        self.idle_timer.stop()
        if self._prewarm is None or self._prewarm.done():
            self._prewarm = self.executor.submit(self.ocr.prewarm)

    def release_later(self) -> None:
        """Close the OCR engine soon unless a guide starts first."""
        if self.target is None:
            self.idle_timer.start()

    def _release_ocr(self) -> None:
        if self.target is None:
            self.executor.submit(self.ocr.close)

    @staticmethod
    def target_for(hwnd: int) -> WindowTarget | None:
        """Return the app to guide while its window still exists.

        It need not be in front or even restored: the guide brings it forward when it starts.
        """
        try:
            target = WindowTarget(hwnd)
        except (ValueError, OSError):
            return None
        return target if target.alive() else None

    def start(self, target: WindowTarget, plan: object) -> bool:
        """Start guiding: bring the app to the front, then show the plan's first step.

        The user needn't click the app first: the guide restores and activates
        it. Only when Windows refuses to activate it does the dock ask the user
        to click the app, and nothing is captured until they do.
        """
        steps = read_plan(plan)
        if not steps or not target.alive():
            return False
        self.stop()
        # While OpenWand's prompt still has focus, Windows lets it hand focus to the app.
        bring_forward = getattr(target, "bring_forward", None)
        if callable(bring_forward):
            try:
                bring_forward()
            except Exception:
                log.warning("Screen guide could not bring the app to the front", exc_info=True)
        self.idle_timer.stop()
        self.target = target
        self.app_name = target.name
        self.steps = steps
        self.step = 0
        self.learned = {}
        self.asked = set()
        self.auto_asks = 0
        self.back_only = False
        self.replan_wanted = False
        self.asking = False
        self.pending_kind = ""
        self.new_from = None
        self.furthest = 0
        self.paused = False
        self.seen = None
        self.reread = False
        self.executor.submit(self.ocr.forget_app)
        self.plan_open = False
        self.dock_top = False
        self.dock_screen = None
        # The theme may have changed since the last guide.
        self._apply_theme()
        self._fill_plan()
        self.session = f"screen-guide:{uuid.uuid4().hex}"
        if not self.clicks.start():
            log.info("Screen guide raw mouse input unavailable; polling the mouse instead")
        self.down, _ = target.mouse()
        self.down_since = time.monotonic()
        self.timer.start()
        if target.surface() is not None:
            self._scan()
        else:
            # Windows may still be activating the app; give it a moment before
            # asking the user to click it.
            self.paused = True
            self.focus_step = True
            QTimer.singleShot(_FOCUS_GRACE_MS, lambda: self._ask_for_focus(target))
        return True

    def first_label(self) -> dict:
        """Which of the plan's labels step 1 really has in the app, so the AI's reply can use the app's language.

        ``reading`` is true while the window is still being read, so it is worth asking again.
        """
        if self.target is None or not self.steps:
            return {"label": "", "reading": False}
        found = self.learned.get(0, "")
        label = planned_label(self.steps[0]["labels"], found) if found else ""
        return {"label": label, "reading": not found and not self.asking}

    def _ask_for_focus(self, target: WindowTarget) -> None:
        """Show the built-in first step: click the app. It is not one of the plan's steps."""
        if target is not self.target or not self.focus_step or not self.paused:
            return
        if self.app_name:
            text = t("Click the {app} window or its taskbar button to start.").format(app=self.app_name)
        else:
            text = t("Click this app's window or its taskbar button to start.")
        self.next.hide()
        self._show_status(text)

    def _discard_capture(self) -> None:
        self.capture_timer.stop()
        self.ask_timer.stop()
        self.token = ""
        self.rows = []
        self.capture_covered = False
        self.box = None
        self.hit = None
        if self.pending is not None:
            _, future = self.pending
            future.cancel()
        self.pending = None
        self.shade.hide()

    def stop(self) -> None:
        running = self.target is not None
        self.timer.stop()
        self.clicks.stop()
        self._discard_capture()
        self.target = None
        self.surface = None
        self.pressed_box = None
        self.pressed_dock = False
        self.other_down = False
        self.reviewing = False
        self.asking = False
        self.pending_kind = ""
        self.paused = False
        self.focus_step = False
        self.done = False
        self.next.show()
        self.seen = None
        self.dock.hide()
        self.reply_wanted = False
        self.reply.hide()
        if running:
            self.idle_timer.start()
            self.ended()

    def close(self) -> None:
        self.ended = lambda: None
        self.stop()
        self.idle_timer.stop()
        self.executor.submit(self.ocr.close)
        self.executor.shutdown(wait=False)

    def _show_status(
        self, status: str, box: QRectF | None = None, *, quiet: bool = False, retry: bool = False,
    ) -> None:
        """Bring the bar up to date and show it.

        ``box`` is what the bar must keep clear of: the highlighted control and
        its instruction, in Qt screen coordinates. ``quiet`` is for "Looking
        for the next step…": the counter shows it is busy and no line of words
        is added, so the bar does not grow and shrink with every click.
        ``retry`` offers the Retry button beside the words.
        """
        reference = self.surface.box if self.surface is not None else self.target.box() if self.target else None
        if reference is None:
            return
        anchor = box if box is not None else _logical_rect(reference)
        screen = _screen_for(anchor)
        if screen is None:
            return
        self.status.setText(status)
        self.status.setAccessibleName(status)
        self.retry.setVisible(retry)
        # The Retry button takes its share of the line.
        self.status.fit(_PLAN_WIDTH - (self.retry.sizeHint().width() + 8 if retry else 0))
        self.notice.setVisible(bool(status) and not quiet)
        running = self.target is not None and not self.done
        self.previous.setEnabled(running and self.step > 0 and not self.focus_step)
        # Skip is there whenever a guide is running in the app: also when a step can't be found.
        self.next.setEnabled(running and not self.paused and not self.focus_step)
        # After going back, the steps ahead were done already: moving on is "Next", not skipping.
        self.furthest = max(self.furthest, min(self.step, len(self.steps) - 1))
        revisit = self.step < self.furthest
        self.next.setText(t("Next") if revisit else t("Skip"))
        self.next.setAccessibleName(t("Next step") if revisit else t("Skip this step"))
        self.next.setToolTip(self.next.accessibleName())
        self.replan.setEnabled(running and not self.asking and not self.paused and not self.focus_step)
        self._refresh_bar(busy=quiet)
        self.keep_clear = box
        self._place_dock(screen, box)

    def _place_dock(self, screen=None, near: QRectF | None = None) -> None:
        """Size the bar to what it shows and put it on ``screen``, clear of ``near``.

        Without a screen it stays on the one it is on. It keeps to its side of
        the screen unless that would put it on top of ``near``.
        """
        if screen is None:
            screen = self.dock_screen
        if screen is None:
            return
        if screen is not self.dock_screen:
            self.dock_screen = screen
            self.dock_top = False
        # The line of words and the plan have layouts of their own; all must be current
        # before the bar is sized, or it keeps the size of what it showed before.
        self.notice.layout().activate()
        self.plan_rows.activate()
        self.dock.layout().activate()
        self.dock.adjustSize()
        area = screen.availableGeometry()
        bubble = self._visible_bubble()
        position = dock_position(
            self.dock.size(), area, near, at_top=self.dock_top,
            bubble=QRectF(bubble.frameGeometry()) if bubble is not None else None,
        )
        self.dock_top = position.y() < area.center().y()
        self.dock.move(position)
        self.dock.show()
        self.dock.raise_()
        if self.reply_wanted:
            self._place_reply(area)

    def _place_reply(self, area: QRect) -> None:
        """Put the reply panel beside the bar, on screen and clear of the highlight where it can be."""
        size = self.reply.size().boundedTo(area.size())
        if size != self.reply.size():
            self.reply.fit_to(size)
        position = reply_position(size, area, self.dock.geometry(), self.keep_clear)
        self.reply.set_side(position.y() > self.dock.geometry().top())
        self.reply.move(position)
        self.reply.show()
        self.reply.raise_()

    def _open_chat(self) -> None:
        if self.open_chat is not None:
            self.open_chat()

    def _reply_closed(self) -> None:
        self.reply_wanted = False

    def _plan_text(self) -> str:
        """Every planned step, numbered: done steps ticked, the current one marked."""
        lines = []
        for index, step in enumerate(self.steps):
            if index < self.step:
                mark = "✓"
            elif index == self.step and not self.focus_step:
                mark = "▶"
            else:
                mark = "  "
            lines.append(f"{mark} {index + 1}. {step['instruction']}")
        return "\n".join(lines)

    def _scan(self, *, after_input: bool = False, settle: int = 75, ask: bool = False) -> None:
        """Read the window and find the step. ``ask`` lets a model be asked even if it was asked before."""
        self._discard_capture()
        self.empty_tries = 0
        self.reread = False
        self.ask_again = ask
        surface = self.target.surface()
        if surface is not None:
            self.surface = surface
        self.look_ahead = after_input and self.seen is not None
        self.capture_timer.start(settle)
        self._show_status(t("Looking for the next step…"), quiet=True)

    def _pause(self) -> None:
        """Wait while another app is in front instead of ending the guide."""
        if self.paused:
            return
        self.paused = True
        self._discard_capture()
        self._show_status(t("Paused. Go back to {app} to continue.").format(app=self.app_name or t("the app")))

    def _capture(self) -> None:
        target = self.target
        if target is None or self.reviewing:
            return
        surface = target.surface()
        if surface is None:
            self._pause()
            return
        self.surface = surface
        if surface.dialog:
            now = time.monotonic()
            if surface.hwnd != self.dialog:
                self.dialog, self.dialog_since = surface.hwnd, now
            opening = _OPENING_MS - int((now - self.dialog_since) * 1000)
            if opening > 0:
                self.capture_timer.start(opening)
                return
        if not self._dock_over(surface):
            # The bar is beside the app, not on it: nothing of it can end up in the picture.
            self._read_pixels(target, surface)
            return
        # The guide's own words must not be read as the app's: take them off the screen first.
        # The bar puts the reply panel back when it shows again.
        self.dock.hide()
        self.reply.hide()
        QTimer.singleShot(25, lambda: self._read_pixels(target, surface, hidden=True))

    def _dock_over(self, surface: Surface) -> bool:
        """Whether the bar or the reply panel covers any part of the window about to be read."""
        for window in (self.dock, self.reply):
            if not window.isVisible():
                continue
            try:
                if intersection(native_window_rect(int(window.winId())), surface.box) is not None:
                    return True
            except (AttributeError, OSError):
                return True
        return False

    def _visible_bubble(self) -> QWidget | None:
        bubble = self.bubble()
        return bubble if bubble is not None and bubble.isVisible() else None

    def _bubble_areas(self) -> list[Rect]:
        """Where the reply bubble is on the screen: its words are not the app's."""
        bubble = self._visible_bubble()
        if bubble is None:
            return []
        try:
            return [native_window_rect(int(bubble.winId()))]
        except (AttributeError, OSError):
            return []

    def _clear_bubble(self, area: QRectF) -> bool:
        """Take the reply bubble away if it is over ``area``: the guide needs that spot more. The reply is in Chat."""
        bubble = self._visible_bubble()
        if bubble is None or not QRectF(bubble.frameGeometry()).intersects(area):
            return False
        self.hide_bubble()
        return True

    def bubble_changed(self) -> None:
        """The reply bubble opened or grew: keep it off what the guide points at, and the bar off the bubble."""
        if self.target is None:
            return
        if self.keep_clear is not None:
            self._clear_bubble(self.keep_clear)
        bubble = self._visible_bubble()
        if bubble is not None and self.dock.isVisible() and bubble.frameGeometry().intersects(self.dock.geometry()):
            self._place_dock(None, self.keep_clear)

    def _read_pixels(self, target: WindowTarget, surface: Surface, *, hidden: bool = False) -> None:
        if target is not self.target or self.surface != surface or self.capture_timer.isActive():
            return
        if hidden:
            # Wait for Windows to draw frames without the bar, rather than trusting a fixed delay.
            wait_for_next_frame()
        if target.surface() != surface:
            self._scan(after_input=self.look_ahead)
            return
        if target.capture_blocked(surface):
            if self.app_name:
                self._show_status(t("{app} doesn't allow OpenWand to read its window.").format(app=self.app_name))
            else:
                self._show_status(t("This app doesn't allow OpenWand to read its window."))
            return
        try:
            # Read only the app: other windows on top of it are blanked first, and so is the reply bubble.
            frame = grab(surface, [*target.covered_areas(surface), *self._bubble_areas()])
        except Exception:
            log.warning("Screen guide could not capture the foreground window")
            if not self._try_again():
                self._show_status(t("OpenWand couldn’t read this window."), retry=True)
            return
        if target.surface() != surface:
            self._scan(after_input=self.look_ahead)
            return
        self.token = uuid.uuid4().hex
        self.capture_covered = bool(frame.covered)
        # Match the planner's labels when the app uses English on a localized desktop.
        english = all(
            char.isascii()
            for step in self.steps[self.step:self.step + 2]
            for label in step["labels"]
            for char in label if char.isalpha()
        )
        self.pending = (self.token, self.executor.submit(self.ocr.recognize, frame, english=english))
        self._show_status(t("Looking for the next step…"), quiet=True)

    def _poll_ocr(self) -> None:
        if self.pending is None:
            return
        token, future = self.pending
        if not future.done():
            return
        self.pending = None
        if token != self.token:
            return
        try:
            self.rows = future.result()
        except Exception:
            log.warning("Windows OCR failed in the screen guide", exc_info=True)
            self._show_status(t("Windows couldn’t read text in this window."), retry=True)
            return
        if self.replan_wanted:
            # The user pressed Replan: the AI writes a new plan from what was just read.
            self.replan_wanted = False
            self._ask("replan", [row.text for row in self.rows])
            return
        if not self.rows:
            # A blank picture: the app may be drawing, loading, minimizing or
            # simply dark or empty. Look again before giving up; it is not
            # "blocked" unless the app's display affinity says so.
            if not (self._try_again() or (self._uncover() and self._try_again())):
                self._not_found_yet()
            return
        self.empty_tries = 0
        texts = [row.text for row in self.rows]
        previous = list(self.seen or []) if self.look_ahead else None
        self.allow_next_step = self.look_ahead
        # The model planned every step before the guide began. Find this step's control
        # here, from the text just read: no model and no round trip, so a click is
        # followed by the next highlight as soon as the window has been read.
        boxes = [row.box for row in self.rows]
        dialog = self.surface.dialog
        local = local_target(
            self._known_steps(), texts, self.step, dialog=dialog,
            previous=previous, boxes=boxes,
        )
        if local:
            self.seen = texts
            self.result(token, local)
            return
        if not self.reread or self._uncover():
            # The menu may still be opening, or the reader took this window for the wrong
            # language. Looking again costs a fraction of a second; a model costs seconds.
            # If it isn't there the second time either, it may be under the reply bubble.
            self.reread = True
            self.executor.submit(self.ocr.forget_app)
            self.capture_timer.start(_REREAD_MS)
            return
        if not self.ask_again and self.back_only and self.step in self.learned:
            # The user went back to a step whose control is not on screen now (its menu has
            # closed). There is nothing to highlight, so the bar tells them what the step is,
            # in the words the app really shows: then they know what to click. No model is asked.
            self._show_status(t("Click {label}").format(label=self.learned[self.step]))
            return
        if not self.ask_again and self.step in self.asked:
            # A model has nothing new to say: it already answered for this step and the
            # user has done nothing in the app since. Going back and forth in the bar
            # never asks it again; the countdown does, when it runs out.
            self._not_found_yet()
            return
        # Last resort: the plan's words are not on screen as written (a translated app,
        # a renamed menu). Ask the AI in the chat, with the text just read.
        self.ask_again = False
        self._ask("find", texts)

    def _uncover(self) -> bool:
        """Take the reply bubble off the window being read. True when it was there, so it is worth looking again."""
        return self.surface is not None and self._clear_bubble(_logical_rect(self.surface.box))

    def _ask(self, kind: str, texts: list[str]) -> None:
        """Ask the AI in the chat the guide came from, with the window's text.

        ``kind`` is "find" (this step isn't on screen: send the steps from here) or
        "replan" (a new plan from the screen as it is now). The AI answers by calling
        the guide tool again, which brings its steps here through ``new_plan``.
        """
        self.seen = texts
        if self.asking:
            # The AI is already answering; its steps will come here.
            self._show_status(f"{self._not_found()}\n{t('Asking AI…')}")
            return
        surface = self.surface
        question = {
            "kind": kind, "step": self.step, "steps": self.steps, "rows": texts,
            "dialog": bool(surface and surface.dialog), "session": self.session,
        }
        if kind == "find":
            self.asked.add(self.step)
        ask = self.ask_ai
        if ask is None or not ask(question):
            # No chat to ask in: say what the step is; Retry looks again.
            if kind == "replan":
                self._show_status(f"{self._not_found()}\n{t('AI couldn’t make a new plan.')}", retry=True)
            else:
                self._show_status(self._not_found(), retry=True)
            return
        self.asking = True
        self.pending_kind = kind
        self.ask_step = self.step
        self.new_from = None
        # Say so: the user waits on the AI now, and the window's text is being sent to it.
        if kind == "replan":
            self._show_status(t("Asking AI for a new plan…"))
        else:
            self._show_status(f"{self._not_found()}\n{t('Asking AI…')}")

    def _known_steps(self) -> list[GuideStep]:
        """The plan, with the words each step's control was really found under put first."""
        return [
            {"instruction": step["instruction"], "labels": [self.learned[index], *step["labels"]]}
            if index in self.learned else step
            for index, step in enumerate(self.steps)
        ]

    def begin_review(self) -> bool:
        """Make way for the privacy review of the text the guide is sending to the AI."""
        if self.target is None or not self.asking:
            return False
        self.reviewing = True
        self.dock.hide()
        return True

    def end_review(self, *, cancelled: bool = False) -> bool:
        """Carry on after a privacy review without pulling the app forward.

        True when the app is still in front on the window that was read, so the
        reviewed text may be sent. Otherwise the guide pauses until the user goes
        back to the app (or rescans a different window). It ends when the review
        was cancelled or the app window is gone.
        """
        self.reviewing = False
        target = self.target
        if target is None:
            return False
        if cancelled or not target.alive():
            self.stop()
            return False
        self.down, _ = target.mouse()
        self.clicks.drain()
        current = target.surface()
        if current is None:
            self._pause()
            return False
        if current != self.surface:
            self._scan()
            return False
        self._show_status(f"{self._not_found()}\n{t('Asking AI…')}")
        return True

    def result(self, token: str, result: dict) -> None:
        """Show the control found for a step in the window just read."""
        if self.target is None or not token or token != self.token:
            return
        if self.target.surface() != self.surface:
            return
        index = result.get("row")
        step = result.get("step")
        last = min(self.step + 1, len(self.steps) - 1) if self.allow_next_step else self.step
        if type(index) is not int or not 0 <= index < len(self.rows) or type(step) is not int or not 0 <= step <= last:
            self._not_found_yet()
            return
        row = self.rows[index]
        # The ring and the instruction keep off the window's other words, such as the next menu on a menu bar.
        other_words = [other.box for number, other in enumerate(self.rows) if number != index]
        others = [_logical_rect(other) for other in other_words]
        self.rows = []
        surface = self.surface
        if surface is None:
            return
        left, top, right, bottom = row.box
        ring = ring_area(row.box, surface.box, other_words)
        # Move the bar off the control before asking Windows what is at that point:
        # otherwise the bar itself is what "covers" it.
        found = _logical_rect(ring)
        self._place_dock(_screen_for(found), found)
        self._clear_bubble(found)
        if not self.target.accepts_point(surface, (left + right) // 2, (top + bottom) // 2):
            self._show_status(t("The next control is covered."), retry=True)
            return
        self.step = step
        self.advance_step = result.get("advance") is True
        if self.advance_step:
            # Remember what was found, so this step never has to be worked out again.
            self.learned[step] = row.text
        instruction = t("Click {label}").format(label=row.text)
        if self.advance_step:
            expected = {label_key(label) for label in self.steps[self.step]["labels"]}
            if label_key(row.text) in expected:
                instruction = self.steps[self.step]["instruction"]
        control = self.target.control_box(surface, row.box)
        self.box = control or ring
        self.hit = click_area(row.box, control)
        box = _logical_rect(self.box)
        screen = _screen_for(box)
        if screen is None:
            self.box = None
            self.hit = None
            return
        caption = self.shade.display(box, instruction, screen, self.step + 1, others)
        self._clear_bubble(box.united(caption))
        self._show_status("", box.united(caption))

    def _try_again(self) -> bool:
        """Capture again shortly, up to about 2 seconds after the last input. False when out of tries."""
        if self.empty_tries >= _EMPTY_RETRIES:
            self.empty_tries = 0
            return False
        self.empty_tries += 1
        self.capture_timer.start(_EMPTY_RETRY_MS)
        return True

    def _not_found(self) -> str:
        """What the bar says while a step's control can't be found: what the step is, so the user can still do it.

        Once the control has been found, its words as the app shows them say it best.
        """
        if self.step in self.learned:
            instruction = t("Click {label}").format(label=self.learned[self.step])
        else:
            instruction = self.steps[self.step]["instruction"] if self.step < len(self.steps) else ""
        if self.capture_covered:
            # Covered parts were blanked, so a label under another window can't be read.
            return f"{instruction} {t('Another window may be covering it.')}".strip()
        return instruction

    def _not_found_yet(self) -> None:
        """The step's control isn't on screen: say what the step is, and when the guide will look again.

        The menu may still be loading, or the user may be on their way there.
        The bar counts down, 5 s the first time and 10 s after, then the guide
        reads the window again and asks a model if it comes to that. Retry does
        it at once. After three tries it stops and leaves Retry to the user.
        """
        if self.auto_asks < _AUTO_ASKS:
            self.countdown = _FIRST_WAIT_S if self.auto_asks == 0 else _LATER_WAIT_S
            self.auto_asks += 1
            self.ask_timer.start()
            self._show_countdown()
        else:
            self._show_status(f"{self._not_found()}\n{t('Press Retry to ask AI again.')}", retry=True)

    def _show_countdown(self) -> None:
        line = t("Asking AI in {seconds} s").format(seconds=self.countdown)
        self._show_status(f"{self._not_found()}\n{line}", retry=True)

    def _count_down(self) -> None:
        self.countdown -= 1
        if self.countdown > 0:
            self._show_countdown()
            return
        self.ask_timer.stop()
        self._auto_ask()

    def _auto_ask(self) -> None:
        if self.target is not None and not self.paused and not self.done and not self.reviewing:
            rounds = self.auto_asks
            self.back_only = False
            self._scan(ask=True)
            self.auto_asks = rounds
            # Keep saying what the step is, and what is happening. The window is read and
            # matched once more first; the AI is asked only if that still finds nothing.
            self._show_status(f"{self._not_found()}\n{t('Asking AI…')}")

    def _replan(self) -> None:
        """Ask the AI for a new plan: read the window first, so it plans from what is there now."""
        if self.target is None or self.asking or self.paused or self.focus_step:
            return
        self._scan(settle=0)
        self.replan_wanted = True

    def new_plan(self, plan: object) -> bool:
        """Take the steps the AI sent from the chat by calling the guide tool again.

        After "find" they replace the steps from the current one on; the steps done so
        far stay. After Replan, or when the AI sends steps unasked, they replace the
        whole plan and the guide starts again from the first. False when no guide is
        running or the steps can't be used.
        """
        if self.target is None:
            return False
        steps = read_plan(plan)
        if not steps:
            return False
        kind = self.pending_kind if self.asking else "replan"
        self.asking = False
        self.pending_kind = ""
        if kind == "find":
            # From the step the AI was asked about, even if the user has moved on since.
            self.step = min(self.ask_step, len(self.steps))
            self.new_from = self.step
            self.steps = [*self.steps[:self.step], *steps]
            self.learned = {index: label for index, label in self.learned.items() if index < self.step}
            self.furthest = self.step
        else:
            self.steps = steps
            self.step = 0
            self.new_from = 0
            self.learned = {}
            self.furthest = 0
            self.auto_asks = 0
        # The AI just saw the window: if its step still isn't found, the countdown
        # asks again, not this read.
        self.asked = {self.step}
        self.back_only = False
        self.seen = None
        self._apply_theme()
        self._fill_plan()
        self._scan(settle=0)
        return True

    def ask_finished(self, reply: str = "") -> None:
        """The AI's reply in the chat ended: show what it said, and carry on without steps if it sent none."""
        if self.target is None:
            return
        new_from, self.new_from = self.new_from, None
        if reply.strip():
            self.reply.show_reply(reply, self.steps, self.step, new_from=new_from)
            self.reply_wanted = True
            self._place_dock()
        if not self.asking:
            return
        kind = self.pending_kind
        self.asking = False
        self.pending_kind = ""
        if kind == "replan":
            # The old plan stays. Retry looks for its step again; Replan asks once more.
            self._show_status(f"{self._not_found()}\n{t('AI couldn’t make a new plan.')}", retry=True)
        else:
            self._not_found_yet()

    def _advance(self) -> None:
        """The user clicked the highlighted control."""
        if self.target is None or self.box is None or self.done:
            return
        # The app has changed under the user's own click: a model may be asked afresh.
        self.asked.clear()
        self.auto_asks = 0
        self.back_only = False
        if self.advance_step:
            self.step += 1
        if self.step >= len(self.steps):
            self._finish()
        else:
            self._scan()

    def _skip(self) -> None:
        """The Skip button: go on to the next step, whether or not this one was found or done."""
        if self.target is None or self.paused or self.focus_step or self.done:
            return
        # Back on a step already done, this is "Next": the next step was found before, so it is
        # only shown again, like going back, and no AI is asked.
        revisit = self.step < self.furthest
        self.step += 1
        self.auto_asks = 0
        self.back_only = revisit
        if self.step >= len(self.steps):
            # Nothing was done to say "Done" about.
            self.stop()
        else:
            self._scan()

    def _retry(self) -> None:
        """The Retry button: read the window again for the same step, and ask a model again if it comes to that."""
        if self.target is not None and not self.paused and not self.done:
            self.auto_asks = 0
            self.back_only = False
            self._scan(ask=True)

    def _finish(self) -> None:
        """The last control was clicked: say so for a moment, then leave."""
        session = self.session
        self.timer.stop()
        self.clicks.stop()
        self._discard_capture()
        self.done = True
        self.step = len(self.steps)
        self._show_status(t("Done"))
        QTimer.singleShot(_DONE_MS, lambda: self.stop() if self.done and self.session == session else None)

    def _previous(self) -> None:
        """The Back button: show the step before this one again.

        It only shows it. It does not lead the user back through the app, and
        it asks no model: the step was found once already, and the words it
        was found under are remembered.
        """
        if self.target is not None and self.step > 0:
            self.step -= 1
            self.auto_asks = 0
            self.back_only = True
            self._scan()

    def _on_dock(self, point: tuple[int, int]) -> bool:
        """Whether the point is on one of the guide's windows or the reply bubble: not a click in the app."""
        return any(
            window.isVisible() and _inside(native_window_rect(int(window.winId())), point)
            for window in (self.dock, self.reply, self.bubble()) if window is not None
        )

    def _back_from_bubble(self, target: WindowTarget) -> bool:
        """After a click on the reply bubble, put the app back in front instead of pausing the guide."""
        bubble = self.bubble()
        if bubble is None or QApplication.activeWindow() is not bubble:
            return False
        # A right-click menu on the bubble is still open: leave it alone.
        return QApplication.activePopupWidget() is not None or target.bring_forward()

    def _mouse_events(self, target: WindowTarget) -> list[tuple[bool, tuple[int, int]]]:
        if self.clicks.running:
            events = self.clicks.drain()
            if not events and self.down and time.monotonic() - self.down_since > 2.0 and not target.mouse()[0]:
                # A release raw input never reported; don't wait on it forever.
                self.down = False
            return events
        down, point = target.mouse()
        return [(down, point)] if down != self.down else []

    def _tick(self) -> None:
        target = self.target
        if target is None or self.reviewing:
            return
        scrolled = self.clicks.take_wheel()
        clicked = False
        for down, point in self._mouse_events(target):
            if down:
                if self.down:
                    continue
                self.down = True
                self.down_since = time.monotonic()
                self.pressed_dock = self._on_dock(point)
                self.pressed_box = self.box if not self.pressed_dock and _inside(self.hit, point) else None
                continue
            if not self.down:
                continue
            self.down = False
            if self.pressed_dock:
                self.pressed_dock = False
                continue
            if self.pressed_box is not None and self.pressed_box == self.box and _inside(self.hit, point):
                self.pressed_box = None
                self._advance()
                return
            self.pressed_box = None
            clicked = True
        if self.down:
            return
        surface = target.surface()
        if surface is None:
            if not target.alive():
                self.stop()
            elif not self.capture_timer.isActive() and not self._back_from_bubble(target):
                self._pause()
            return
        if self.paused:
            # The app is active again, or for the first time: carry on with the plan.
            self.paused = False
            self.focus_step = False
            self.next.show()
            self._scan()
            return
        keys = target.secondary_down() or any(target.key_down(code) for code in _RESCAN_KEYS)
        key_released = self.other_down and not keys
        self.other_down = keys
        if clicked or key_released or surface != self.surface:
            # The user did something in the app, so what a model said about the old screen is spent.
            self.asked.clear()
            self.auto_asks = 0
            self.back_only = False
            self._scan(after_input=True)
            return
        if scrolled and _inside(surface.box, target.mouse()[1]) and not self._on_dock(target.mouse()[1]):
            # The app scrolled under the highlight, which now points at the wrong place.
            # Read the window again once the scrolling has settled. Scrolling is not doing
            # a step, so this never counts as moving on.
            self._scan(settle=_SCROLL_SETTLE_MS)
            return
        self._poll_ocr()
