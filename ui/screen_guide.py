"""A click-through spotlight, a small control dock, and the start warning for Windows guidance."""
from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QPoint, QPointF, QRect, QRectF, QSize, QSizeF, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from core.platform.windows_screen_guide import (
    Label,
    PrimaryClicks,
    Rect,
    Surface,
    WindowsOcr,
    WindowTarget,
    grab,
    native_window_rect,
    skip_fade_out,
)
from core.screen_guide import GuideStep, label_key, read_plan
from core.system.paths import ASSETS_DIR
from ui.i18n import t
from ui.rewrite_annotation import _native_screen_rect_to_qt

log = logging.getLogger(__name__)

_FLOATING = (
    Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
    | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus
)
# Drop the Windows OCR engines (about 13 MB) when no guide has run for this long.
_OCR_IDLE_MS = 120_000
# How long Windows gets to activate the app after Chat hides before the guide asks for a click.
_FOCUS_GRACE_MS = 200
# Wide enough for a step instruction (at most 120 characters) on two lines.
_PLAN_WIDTH = 380
# A capture with no text is tried again this many times, this far apart (about 2 seconds in all):
# the app may still be drawing, or a page may be loading.
_EMPTY_RETRIES = 4
_EMPTY_RETRY_MS = 500
_VK_TAB, _VK_RETURN, _VK_MENU = 0x09, 0x0D, 0x12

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


def dock_position(size: QSize, area: QRect, near: QRectF | None = None) -> QPoint:
    """Top-left for the step dock: bottom centre of the screen's free area, or top centre when the highlighted control is near the bottom."""
    x = area.center().x() - size.width() // 2
    bottom = area.bottom() - size.height() - 15
    top = area.top() + 15
    near_target = near is not None and near.bottom() + 45 >= bottom
    return QPoint(x, top if near_target else bottom)


def spotlight_area(box: QRectF, screen) -> tuple[QRect, QRectF]:
    """The spotlight covers the whole screen showing the control; the hole is in the spotlight's own coordinates."""
    geometry = screen.geometry()
    return geometry, box.translated(-geometry.x(), -geometry.y())


def caption_rect(hole: QRectF, area: QSize, size: QSizeF) -> QRectF:
    """Where the spotlight's instruction goes: under the highlighted control, or above it near the screen's bottom."""
    width, height = size.width(), size.height()
    left = max(8.0, min(hole.left(), area.width() - width - 8))
    top = hole.bottom() + 9
    if top + height > area.height() - 8:
        top = max(8.0, hole.top() - height - 9)
    return QRectF(left, top, width, height)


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
            "If it can't find a button, it may send that text (never the picture) to your AI model."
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
        self.continue_button.setDefault(True)
        layout.addLayout(buttons)
        self.setMinimumWidth(420)
        self.setMaximumWidth(560)

    def choose(self, choice: str) -> None:
        self.choice = choice
        if choice == CANCEL:
            self.reject()
            return
        # OpenWand does not pull the app to the front: the guide starts by
        # asking the user to click it when it is not already active.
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
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    dialog.exec()
    choice = dialog.choice
    dialog.deleteLater()
    return choice


class _Spotlight(QWidget):
    def __init__(self) -> None:
        super().__init__(None, _FLOATING | Qt.WindowType.WindowTransparentForInput)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.hole = QRectF()
        self.instruction = ""

    def display(self, box: QRectF, instruction: str, screen) -> None:
        geometry, self.hole = spotlight_area(box, screen)
        self.setGeometry(geometry)
        self.instruction = instruction
        self.show()
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        shade = QPainterPath()
        shade.setFillRule(Qt.FillRule.OddEvenFill)
        shade.addRect(QRectF(self.rect()))
        shade.addRoundedRect(self.hole, 5, 5)
        painter.fillPath(shade, QColor(10, 13, 22, 105))
        painter.setPen(QPen(QColor("#a5b4fc"), 2))
        painter.drawRoundedRect(self.hole, 5, 5)

        metrics = painter.fontMetrics()
        text = metrics.elidedText(self.instruction, Qt.TextElideMode.ElideRight, max(80, min(410, self.width() - 44)))
        size = QSizeF(metrics.horizontalAdvance(text) + 24, metrics.height() + 16)
        caption = caption_rect(self.hole, self.size(), size)
        painter.setBrush(QColor("#171b2e"))
        painter.drawRoundedRect(caption, 8, 8)
        painter.setPen(QColor("#f7f8ff"))
        painter.drawText(caption, Qt.AlignmentFlag.AlignCenter, text)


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
        self.idle_timer = QTimer(self, singleShot=True, interval=_OCR_IDLE_MS)
        self.idle_timer.timeout.connect(self._release_ocr)
        self.shade = _Spotlight()
        self.dock = QFrame(None, _FLOATING)
        self.dock.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.dock.setObjectName("screenGuide")
        self.dock.setWindowTitle(t("OpenWand screen guide"))
        self.dock.setAccessibleName(t("OpenWand screen guide"))
        self.dock.setStyleSheet("""
            QFrame#screenGuide { background: #171b2e; border: 1px solid #606e9d; border-radius: 10px; }
            QLabel { color: #f7f8ff; }
            QPushButton { color: #f7f8ff; background: #303857; padding: 5px 9px; border: 0; border-radius: 5px; }
            QPushButton:hover { background: #495681; }
            QPushButton:disabled { color: #8992b2; background: #242b45; }
        """)
        layout = QVBoxLayout(self.dock)
        layout.setContentsMargins(9, 7, 9, 7)
        layout.setSpacing(4)
        controls = QHBoxLayout()
        icon = QLabel()
        icon.setPixmap(QPixmap(str(Path(ASSETS_DIR) / "branding" / "openwand-icon-rounded.png")).scaled(
            25, 25, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation,
        ))
        icon.setAccessibleName("OpenWand")
        controls.addWidget(icon)
        self.previous = QPushButton(t("Previous"))
        self.previous.clicked.connect(self._previous)
        controls.addWidget(self.previous)
        self.next = QPushButton(t("Next"))
        self.next.clicked.connect(self._advance)
        controls.addWidget(self.next)
        cancel = QPushButton("×")
        cancel.setAccessibleName(t("Cancel screen guide"))
        cancel.setToolTip(t("Cancel screen guide"))
        cancel.clicked.connect(lambda _checked=False: self.stop())
        controls.addWidget(cancel)
        for button in (self.previous, self.next, cancel):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout.addLayout(controls)
        # The whole plan, so the user sees every step and where they are.
        self.plan = QLabel()
        self.plan.setTextFormat(Qt.TextFormat.PlainText)
        self.plan.setWordWrap(True)
        self.plan.setMaximumWidth(_PLAN_WIDTH)
        self.plan.setStyleSheet("color: #c9cfee;")
        self.plan.hide()
        layout.addWidget(self.plan)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.status)
        self.target: WindowTarget | None = None
        self.steps: list[GuideStep] = []
        self.step = 0
        self.returning = False
        self.advance_step = False
        self.box: Rect | None = None
        self.hit: Rect | None = None
        self.surface: Surface | None = None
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
        self.request_id: Any = None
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
        self.restore_prompt: Callable[[], None] | None = None
        self._prewarm = None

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

        It need not be in front: the guide's first step asks the user to click it.
        """
        try:
            target = WindowTarget(hwnd)
        except (ValueError, OSError):
            return None
        return target if target.alive() else None

    def start(self, target: WindowTarget, plan: object, hide_prompt: Callable[[], Callable[[], None] | None]) -> bool:
        """Start guiding: bring the app to the front, then show the plan's first step.

        The user needn't click the app first: the guide restores and activates
        it. Only when Windows refuses to activate it does the dock ask the user
        to click the app, and nothing is captured until they do.
        """
        steps = read_plan(plan)
        if not steps or not target.alive():
            return False
        earlier, self.restore_prompt = self.restore_prompt, None
        self.stop(restore=False)
        # While OpenWand's prompt still has focus, Windows lets it hand focus to the app.
        bring_forward = getattr(target, "bring_forward", None)
        if callable(bring_forward):
            try:
                bring_forward()
            except Exception:
                log.warning("Screen guide could not bring the app to the front", exc_info=True)
        hidden = hide_prompt()
        # A guide that replaces another keeps the first one's way back to Chat.
        self.restore_prompt = earlier or hidden
        self.idle_timer.stop()
        self.target = target
        self.app_name = target.name
        self.steps = steps
        self.step = 0
        self.returning = False
        self.paused = False
        self.seen = None
        self.session = f"screen-guide:{uuid.uuid4().hex}"
        if not self.clicks.start():
            log.info("Screen guide raw mouse input unavailable; polling the mouse instead")
        self.down, _ = target.mouse()
        self.down_since = time.monotonic()
        self.timer.start()
        if target.surface() is not None:
            self._scan()
        else:
            # Windows may still be activating the app after Chat hid; give it a
            # moment before asking the user to click it.
            self.paused = True
            self.focus_step = True
            QTimer.singleShot(_FOCUS_GRACE_MS, lambda: self._ask_for_focus(target))
        return True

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
        if self.request_id is not None:
            self.emit("ui.screen_guide.cancel", {"target": self.request_id})
        self.request_id = None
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
        self.next.setEnabled(False)

    def stop(self, restore: bool = True) -> None:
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
        self.paused = False
        self.focus_step = False
        self.next.show()
        self.seen = None
        self.dock.hide()
        if running:
            self.idle_timer.start()
        back, self.restore_prompt = self.restore_prompt, None
        if restore and back is not None:
            try:
                back()
            except Exception:
                log.warning("Could not show OpenWand again after the screen guide", exc_info=True)

    def close(self) -> None:
        self.stop(restore=False)
        self.idle_timer.stop()
        self.executor.submit(self.ocr.close)
        self.executor.shutdown(wait=False)

    def _show_status(self, status: str, box: QRectF | None = None) -> None:
        reference = self.surface.box if self.surface is not None else self.target.box() if self.target else None
        if reference is None:
            return
        anchor = box if box is not None else _logical_rect(reference)
        screen = _screen_for(anchor)
        if screen is None:
            return
        self.plan.setText(self._plan_text())
        self.plan.setVisible(bool(self.steps))
        self.status.setText(status)
        self.status.setVisible(bool(status))
        self.status.setAccessibleName(status)
        self.previous.setEnabled(self.step > 0)
        self.dock.adjustSize()
        self.dock.move(dock_position(self.dock.size(), screen.availableGeometry(), box))
        self.dock.show()
        self.dock.raise_()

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

    def _scan(self, *, after_input: bool = False) -> None:
        self._discard_capture()
        self.empty_tries = 0
        surface = self.target.surface()
        if surface is not None:
            self.surface = surface
        self.look_ahead = after_input and self.seen is not None and not self.returning
        self.capture_timer.start(75)
        self._show_status(t("Looking for the next step…"))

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
        # The compositor needs a frame without the dock before reading pixels.
        self.dock.hide()
        QTimer.singleShot(25, lambda: self._read_pixels(target, surface))

    def _read_pixels(self, target: WindowTarget, surface: Surface) -> None:
        if target is not self.target or self.surface != surface or self.capture_timer.isActive():
            return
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
            # Read only the app: other windows on top of it are blanked first.
            frame = grab(surface, target.covered_areas(surface))
        except Exception:
            log.warning("Screen guide could not capture the foreground window")
            if not self._try_again():
                self._show_status(t("OpenWand couldn’t read this window."))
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
        self._show_status(t("Looking for the next step…"))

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
            self._show_status(t("Windows couldn’t read text in this window."))
            return
        if not self.rows:
            # A blank picture: the app may be drawing, loading, minimizing or
            # simply dark or empty. Look again before giving up; it is not
            # "blocked" unless the app's display affinity says so.
            if not self._try_again():
                self._show_status(self._not_found())
            return
        self.empty_tries = 0
        texts = [row.text for row in self.rows]
        scan = {
            "token": token, "session": self.session, "steps": self.steps,
            "rows": texts, "step": self.step,
            "returning": self.returning, "dialog": self.surface.dialog,
        }
        self.allow_next_step = self.look_ahead
        if self.look_ahead:
            scan["previous"] = list(self.seen or [])
        self.seen = texts
        self.emit("ui.screen_guide.scan", scan)

    def track_request(self, token: str, request_id: Any) -> bool:
        if self.target is None or not token or token != self.token:
            return False
        self.request_id = request_id
        return True

    def begin_review(self, token: str) -> bool:
        if self.target is None or not token or token != self.token or self.target.surface() != self.surface:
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
            if cancelled:
                # The review's own answer tells the brain; ending needs no second cancel.
                self.request_id = None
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
        self._show_status(t("Looking for the next step…"))
        return True

    def result(self, token: str, result: dict) -> None:
        if self.target is None or not token or token != self.token:
            return
        self.request_id = None
        if self.target.surface() != self.surface:
            return
        if result.get("cancelled"):
            self.stop()
            return
        if result.get("privacy_blocked"):
            self._show_status(t("Privacy blocked sending this screen text."))
            return
        index = result.get("row")
        step = result.get("step")
        last = min(self.step + 1, len(self.steps) - 1) if self.allow_next_step else self.step
        if type(index) is not int or not 0 <= index < len(self.rows) or type(step) is not int or not 0 <= step <= last:
            self._show_status(self._not_found())
            return
        row = self.rows[index]
        self.rows = []
        surface = self.surface
        if surface is None:
            return
        left, top, right, bottom = row.box
        if not self.target.accepts_point(surface, (left + right) // 2, (top + bottom) // 2):
            self._show_status(t("The next control is covered."))
            return
        if step > self.step:
            self.returning = False
        self.step = step
        self.advance_step = result.get("advance") is True
        instruction = t("Click {label}").format(label=row.text)
        if self.advance_step:
            expected = {label_key(label) for label in self.steps[self.step]["labels"]}
            if label_key(row.text) in expected:
                instruction = self.steps[self.step]["instruction"]
        control = self.target.control_box(surface, row.box)
        self.box = control or (left - 5, top - 4, right + 5, bottom + 4)
        self.hit = click_area(row.box, control)
        box = _logical_rect(self.box)
        screen = _screen_for(box)
        if screen is None:
            self.box = None
            self.hit = None
            return
        self.shade.display(box, instruction, screen)
        self._show_status("", box)
        self.next.setEnabled(True)

    def _try_again(self) -> bool:
        """Capture again shortly, up to about 2 seconds after the last input. False when out of tries."""
        if self.empty_tries >= _EMPTY_RETRIES:
            self.empty_tries = 0
            return False
        self.empty_tries += 1
        self.capture_timer.start(_EMPTY_RETRY_MS)
        return True

    def _not_found(self) -> str:
        if self.capture_covered:
            # Covered parts were blanked, so a label under another window can't be read.
            return t("Couldn't find the next step. Another window may be covering it.")
        return t("Couldn’t find the next step.")

    def _advance(self) -> None:
        if self.target is None or self.box is None:
            return
        if self.advance_step:
            self.step += 1
            self.returning = False
        if self.step == len(self.steps):
            self.stop()
        else:
            self._scan()

    def _previous(self) -> None:
        if self.target is not None and self.step > 0:
            self.step -= 1
            self.returning = True
            self._scan()

    def _on_dock(self, point: tuple[int, int]) -> bool:
        return self.dock.isVisible() and _inside(native_window_rect(int(self.dock.winId())), point)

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
            elif not self.capture_timer.isActive():
                self._pause()
            return
        if self.paused:
            # The app is active again, or for the first time: carry on with the plan.
            self.paused = False
            self.focus_step = False
            self.next.show()
            self._scan()
            return
        keys = target.secondary_down() or any(target.key_down(code) for code in (_VK_TAB, _VK_RETURN, _VK_MENU, 0x1B))
        key_released = self.other_down and not keys
        self.other_down = keys
        if clicked or key_released or surface != self.surface:
            self._scan(after_input=True)
            return
        self._poll_ocr()
