"""A click-through spotlight and a small control dock for Windows guidance."""
from __future__ import annotations

import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QCursor, QGuiApplication, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from core.platform.windows_screen_guide import Label, Rect, Surface, WindowsOcr, WindowTarget, grab
from core.screen_guide import GuideStep, label_key, read_plan
from core.system.paths import ASSETS_DIR
from ui.i18n import t
from ui.rewrite_annotation import _native_screen_rect_to_qt

log = logging.getLogger(__name__)

_FLOATING = (
    Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
    | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus
)
_WAITING = "Looking for the next step…"


def _inside(box: Rect | None, point: tuple[int, int]) -> bool:
    return box is not None and box[0] <= point[0] < box[2] and box[1] <= point[1] < box[3]


def _logical_rect(box: Rect) -> QRectF:
    left, top, right, bottom = box
    coords = _native_screen_rect_to_qt({
        "left": left, "top": top, "width": right - left, "height": bottom - top,
        "endpoint_x": (left + right) / 2, "endpoint_y": (top + bottom) / 2,
    })
    return QRectF(coords["left"], coords["top"], coords["width"], coords["height"])


class _Spotlight(QWidget):
    def __init__(self) -> None:
        super().__init__(None, _FLOATING | Qt.WindowType.WindowTransparentForInput)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.hole = QRectF()
        self.instruction = ""

    def display(self, box: QRectF, instruction: str, screen) -> None:
        self.setGeometry(screen.geometry())
        self.hole = box.translated(-self.x(), -self.y())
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
        width = metrics.horizontalAdvance(text) + 24
        height = metrics.height() + 16
        left = max(8, min(self.hole.left(), self.width() - width - 8))
        top = self.hole.bottom() + 9
        if top + height > self.height() - 8:
            top = max(8, self.hole.top() - height - 9)
        caption = QRectF(left, top, width, height)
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
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="Screen guide OCR")
        self.timer = QTimer(self, interval=16)
        self.timer.timeout.connect(self._tick)
        self.capture_timer = QTimer(self, singleShot=True)
        self.capture_timer.timeout.connect(self._capture)
        self.shade = _Spotlight()
        self.dock = QFrame(None, _FLOATING)
        self.dock.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.dock.setObjectName("screenGuide")
        self.dock.setWindowTitle(t("OpenWand screen guide"))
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
        cancel.clicked.connect(self.stop)
        controls.addWidget(cancel)
        for button in (self.previous, self.next, cancel):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout.addLayout(controls)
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
        self.surface: Surface | None = None
        self.rows: list[Label] = []
        self.session = ""
        self.token = ""
        self.request_id: Any = None
        self.pending = None
        self.down = False
        self.other_down = False
        self.pressed_box: Rect | None = None
        self.pressed_dock = False
        self.reviewing = False
        self._prewarm = None

    def prepare(self) -> None:
        if self._prewarm is None or self._prewarm.done():
            self._prewarm = self.executor.submit(self.ocr.prewarm)

    def start(self, hwnd: int, plan: object, hide_prompt) -> bool:
        steps = read_plan(plan)
        if not steps:
            return False
        try:
            target = WindowTarget(hwnd)
        except ValueError:
            return False
        if target.surface() is None and not target.own_foreground():
            return False
        self.stop()
        target.restore()
        hide_prompt()
        self.target = target
        self.steps = steps
        self.step = 0
        self.returning = False
        self.session = f"screen-guide:{uuid.uuid4().hex}"
        self.down, _ = target.mouse()
        self.timer.start()
        self._scan()
        return True

    def _discard_capture(self) -> None:
        self.capture_timer.stop()
        if self.request_id is not None:
            self.emit("ui.screen_guide.cancel", {"target": self.request_id})
        self.request_id = None
        self.token = ""
        self.rows = []
        self.box = None
        if self.pending is not None:
            _, future = self.pending
            future.cancel()
        self.pending = None
        self.shade.hide()
        self.next.setEnabled(False)

    def stop(self) -> None:
        self.timer.stop()
        self._discard_capture()
        self.target = None
        self.surface = None
        self.pressed_box = None
        self.pressed_dock = False
        self.other_down = False
        self.reviewing = False
        self.dock.hide()

    def close(self) -> None:
        self.stop()
        self.executor.submit(self.ocr.close)
        self.executor.shutdown(wait=False)

    def _show_status(self, status: str, box: QRectF | None = None) -> None:
        if self.surface is None:
            return
        anchor = box if box is not None else _logical_rect(self.surface.box)
        screen = QGuiApplication.screenAt(anchor.center().toPoint()) or QGuiApplication.primaryScreen()
        if screen is None:
            return
        self.status.setText(t(status))
        self.status.setVisible(bool(status))
        self.previous.setEnabled(self.step > 0)
        self.dock.adjustSize()
        area = screen.availableGeometry()
        x = area.center().x() - self.dock.width() // 2
        bottom = area.bottom() - self.dock.height() - 15
        top = area.top() + 15
        near_target = box is not None and box.bottom() + 45 >= bottom
        self.dock.move(x, top if near_target else bottom)
        self.dock.show()
        self.dock.raise_()

    def _scan(self) -> None:
        self._discard_capture()
        self.surface = self.target.surface()
        self.capture_timer.start(75)
        self._show_status(_WAITING)

    def _capture(self) -> None:
        target = self.target
        if target is None or self.reviewing:
            return
        surface = target.surface()
        if surface is None:
            self.stop()
            return
        self.surface = surface
        # The compositor needs a frame without the dock before reading pixels.
        self.dock.hide()
        QTimer.singleShot(25, lambda: self._read_pixels(target, surface))

    def _read_pixels(self, target: WindowTarget, surface: Surface) -> None:
        if target is not self.target or self.surface != surface or self.capture_timer.isActive():
            return
        if target.surface() != surface:
            self._scan()
            return
        try:
            frame = grab(surface)
        except Exception:
            log.warning("Screen guide could not capture the foreground window")
            self._show_status("OpenWand couldn’t read this window.")
            return
        if target.surface() != surface:
            self._scan()
            return
        self.token = uuid.uuid4().hex
        # Match the planner's labels when the app uses English on a localized desktop.
        english = all(
            char.isascii()
            for label in self.steps[self.step]["labels"]
            for char in label if char.isalpha()
        )
        self.pending = (self.token, self.executor.submit(self.ocr.recognize, frame, english=english))
        self._show_status(_WAITING)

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
            self._show_status("Windows couldn’t read text in this window.")
            return
        self.emit("ui.screen_guide.scan", {
            "token": token, "session": self.session, "steps": self.steps,
            "rows": [row.text for row in self.rows], "step": self.step,
            "returning": self.returning, "dialog": self.surface.dialog,
        })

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

    def end_review(self) -> bool:
        self.reviewing = False
        if self.target is None:
            return False
        self.target.restore()
        current = self.target.surface()
        if current is None:
            self.stop()
            return False
        self.down, _ = self.target.mouse()
        if current != self.surface:
            self._scan()
            return False
        self._show_status(_WAITING)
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
            self._show_status("Privacy blocked sending this screen text.")
            return
        index = result.get("row")
        step = result.get("step")
        if type(index) is not int or not 0 <= index < len(self.rows) or type(step) is not int or not 0 <= step <= self.step:
            self._show_status("Couldn’t find the next step.")
            return
        row = self.rows[index]
        self.rows = []
        left, top, right, bottom = row.box
        if not self.target.accepts_point(self.surface, (left + right) // 2, (top + bottom) // 2):
            self._show_status("The next control is covered.")
            return
        self.step = step
        self.advance_step = result.get("advance") is True
        instruction = t("Click {label}").format(label=row.text)
        if self.advance_step:
            expected = {label_key(label) for label in self.steps[self.step]["labels"]}
            if label_key(row.text) in expected:
                instruction = self.steps[self.step]["instruction"]
        self.box = (left - 5, top - 4, right + 5, bottom + 4)
        box = _logical_rect(self.box)
        screen = QGuiApplication.screenAt(box.center().toPoint())
        if screen is None:
            self.box = None
            return
        self.shade.display(box, instruction, screen)
        self._show_status("", box)
        self.next.setEnabled(True)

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

    def _tick(self) -> None:
        target = self.target
        if target is None or self.reviewing:
            return
        down, point = target.mouse()
        if down and not self.down:
            self.pressed_dock = self.dock.isVisible() and self.dock.geometry().contains(QCursor.pos())
            self.pressed_box = self.box if not self.pressed_dock and _inside(self.box, point) else None
        clicked = self.down and not down and not self.pressed_dock
        self.down = down
        if clicked and _inside(self.pressed_box, point) and self.pressed_box == self.box:
            self.pressed_box = None
            self._advance()
            return
        if down:
            return
        surface = target.surface()
        if surface is None:
            if not self.capture_timer.isActive():
                self.stop()
            return
        keys = any(target.key_down(code) for code in (0x02, 0x09, 0x0D, 0x12, 0x1B))
        key_released = self.other_down and not keys
        self.other_down = keys
        if clicked or key_released or surface != self.surface:
            self._scan()
            return
        self._poll_ocr()
