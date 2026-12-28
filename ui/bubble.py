"""
ui/bubble.py — Live speech bubble next to the icon.

Shows the last 2 word-wrapped lines of streaming LLM text.
Positioned to the left of the icon, tail points right toward it.
Auto-hides a few seconds after the response finishes.
"""
from __future__ import annotations

import base64
import functools
import html
import logging
import re
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QElapsedTimer, QRect, Qt, QTimer
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLabel,
    QMenu,
    QPushButton,
    QTextBrowser,
    QTextEdit,
    QToolTip,
    QWidget,
)

import config
from ui.chat_rendering import _compact_markdown_tables
from ui.i18n import t
from ui.latex_rendering import iter_math_spans, latex_expression_to_plain, render_latex_image
from ui.shared.theme import show_tooltip_text
from ui.shared.window_utils import start_wayland_system_move
from ui.text_annotations import (
    TextAnnotation,
    annotations_for_subrange,
    compose_annotated_slices,
    normalize_range_annotations,
)

_DOTS_COLOR   = QColor(140, 140, 165)
_PAD          = 12
_LINE_GAP     = 5
_TAIL_W       = 12
_TAIL_H       = 14
_RADIUS       = 10
_DEFAULT_FONT_SIZE = 10
_ICON_W       = 80
_ICON_H       = 80
_ICON_MARGIN  = 20
_HIDE_DELAY    = 3_500   # fallback ms after finish() before hiding
_AUTO_HIDE_RESUME_MIN_MS = 1_500
_CLOSE_SIZE    = 18
_CLOSE_MARGIN  = 6
_FAST_FORWARD_W = _CLOSE_SIZE
_FAST_FORWARD_H = _CLOSE_SIZE
_FAST_FORWARD_MARGIN = _CLOSE_MARGIN
_EXPAND_SIZE = _CLOSE_SIZE
_EXPAND_MARGIN = _CLOSE_MARGIN
_CONTROL_GAP = 4
_CONTROL_GUTTER_W = _FAST_FORWARD_W + _CONTROL_GAP + _EXPAND_SIZE
_ACTION_H      = 26
_ACTION_GAP    = 8
_ACTION_ROW_H  = 36
_STATIC_TEXT_MAX_LINES = 8
_STATIC_TEXT_SCREEN_FRACTION = 0.45
_STATIC_TEXT_EXTRA_LINE_MS = 1_200
_STATIC_TEXT_EXTRA_CHARS_MS = 1_000
_STATIC_TEXT_TIMEOUT_MARGIN_MS = 2_500
_STATIC_TEXT_TIMEOUT_CAP_MS = 45_000
_IMAGE_MAX_HEIGHT = 300
_IMAGE_SCREEN_FRACTION = 0.36
_IMAGE_BASE64_CHAR_LIMIT = 16_000_000

_bubble_log = logging.getLogger(__name__)


def _color(value: str, fallback: QColor) -> QColor:
    """Handle color for UI bubble."""
    raw = (value or "").strip()
    if raw.startswith("#") and len(raw) == 9:
        try:
            return QColor(
                int(raw[1:3], 16),
                int(raw[3:5], 16),
                int(raw[5:7], 16),
                int(raw[7:9], 16),
            )
        except ValueError:
            return QColor(fallback)
    qcolor = QColor(raw)
    return qcolor if qcolor.isValid() else QColor(fallback)


def _active_bubble_colors() -> tuple[QColor, QColor, QColor, QColor]:
    """Resolve default bubble colours through the active app theme."""
    from ui.shared.theme import is_dark_mode, theme_colors

    bubble = _color(config.BUBBLE_COLOR, QColor(28, 28, 36, 220))
    text = _color(config.BUBBLE_TEXT_COLOR, QColor(230, 230, 230))
    read = _color(config.BUBBLE_READ_WORD_COLOR, QColor(216, 161, 69))
    if not is_dark_mode():
        colors = theme_colors(False)
        if str(config.BUBBLE_COLOR).strip().lower() in {"#16181bdc", "#1c1c24dc"}:
            bubble = QColor(colors["surface"])
            bubble.setAlpha(236)
        if str(config.BUBBLE_TEXT_COLOR).strip().lower() in {"#e9e6e0", "#e6e6e6"}:
            text = QColor(colors["text"])
        if str(config.BUBBLE_READ_WORD_COLOR).strip().lower() in {"#d8a145", "#a78bfa"}:
            read = QColor(colors["accent"])
    thought = QColor(theme_colors()["text_dim"])
    return bubble, text, read, thought


def _css_color(color: QColor) -> str:
    """Return a QSS-safe hex color for a QColor."""
    if color.alpha() < 255:
        return color.name(QColor.NameFormat.HexArgb)
    return color.name()


def _with_alpha(color: QColor, alpha: int) -> QColor:
    """Return a copy of color with a bounded alpha channel."""
    out = QColor(color)
    out.setAlpha(max(0, min(255, int(alpha))))
    return out


class _BubbleTextView(QTextBrowser):
    """Selectable text layer embedded inside the painted speech bubble."""

    def __init__(self, parent: SpeechBubble):
        """Initialize the selectable text surface."""
        super().__init__(parent)
        self._press_pos = None
        self._dragged = False
        self._tooltip_annotations: list[TextAnnotation] = []
        self.setReadOnly(True)
        self.setOpenLinks(False)
        self.setMouseTracking(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        self.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.document().setDocumentMargin(0)
        self.setStyleSheet("QTextBrowser { background: transparent; border: none; padding: 0; }")

    def set_annotation_tooltips(self, annotations: list[TextAnnotation]) -> None:
        """Store document-position tooltip annotations for hover handling."""
        self._tooltip_annotations = [item for item in annotations if item.tooltip]

    def mousePressEvent(self, event):  # noqa: N802
        """Track whether a text press becomes a selection drag."""
        parent = self.parent()
        if hasattr(parent, "_mark_user_engaged"):
            parent._mark_user_engaged()  # type: ignore[attr-defined]
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.position().toPoint()
            self._dragged = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):  # noqa: N802
        """Let drags select text without involving the bubble shell."""
        if self._press_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            if (event.position().toPoint() - self._press_pos).manhattanLength() > QApplication.startDragDistance():
                self._dragged = True
        if not event.buttons():
            tooltip = self._tooltip_at_position(self.cursorForPosition(event.position().toPoint()).position())
            if tooltip:
                show_tooltip_text(event.globalPosition().toPoint(), tooltip, self)
            else:
                QToolTip.hideText()
        super().mouseMoveEvent(event)

    def enterEvent(self, event):  # noqa: N802
        """Keep the parent bubble visible while text is being inspected."""
        parent = self.parent()
        if hasattr(parent, "_pause_auto_hide"):
            parent._pause_auto_hide()  # type: ignore[attr-defined]
        super().enterEvent(event)

    def leaveEvent(self, event):  # noqa: N802
        """Hide annotation tooltips when leaving bubble text."""
        QToolTip.hideText()
        parent = self.parent()
        if hasattr(parent, "_resume_auto_hide"):
            parent._resume_auto_hide()  # type: ignore[attr-defined]
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):  # noqa: N802
        """Preserve click-to-open-chat for simple clicks in the text area."""
        super().mouseReleaseEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            parent = self.parent()
            if (
                not self._dragged
                and not self.textCursor().hasSelection()
                and hasattr(parent, "_text_view_clicked")
            ):
                parent._text_view_clicked()  # type: ignore[attr-defined]
            self._press_pos = None
            self._dragged = False

    def wheelEvent(self, event):  # noqa: N802
        """Route wheel scrolling to the bubble's read-position scroller."""
        parent = self.parent()
        if hasattr(parent, "wheelEvent"):
            parent.wheelEvent(event)  # type: ignore[attr-defined]
        else:
            super().wheelEvent(event)

    def contextMenuEvent(self, event):  # noqa: N802
        """Offer document-like copy actions for selected or full bubble text."""
        parent = self.parent()
        selected = self.textCursor().selectedText().replace("\u2029", "\n").strip()
        full = str(getattr(parent, "_full_text", "") or "").strip()
        menu = QMenu(self)
        if selected:
            menu.addAction(t("Copy selected text"), lambda text=selected: QApplication.clipboard().setText(text))
            addon_actions = parent._text_context_actions(selected, full) if hasattr(parent, "_text_context_actions") else []
            if addon_actions:
                for item in addon_actions:
                    label = str(item.get("label") or "").strip()
                    action = str(item.get("action") or "").strip()
                    text = str(item.get("text") or "")
                    if label and action == "copy" and text:
                        menu.addAction(label, lambda value=text: QApplication.clipboard().setText(value))
                    elif label and action == "label_editor":
                        match = str(item.get("match") or selected)
                        menu.addAction(label, lambda value=match: parent._edit_ui_lab_label(value))
                    elif label and action == "delete_label":
                        match = str(item.get("match") or selected)
                        menu.addAction(label, lambda value=match: parent._delete_ui_lab_label(value))
            menu.addSeparator()
        if full:
            menu.addAction(t("Copy full bubble text"), lambda text=full: QApplication.clipboard().setText(text))
        if menu.actions():
            if hasattr(parent, "_pause_auto_hide"):
                parent._pause_auto_hide()  # type: ignore[attr-defined]
                menu.aboutToHide.connect(parent._resume_auto_hide)  # type: ignore[attr-defined]
            menu.popup(event.globalPos())

    def _tooltip_at_position(self, position: int) -> str:
        for annotation in self._tooltip_annotations:
            if annotation.start <= position < annotation.end:
                return annotation.tooltip
        return ""


def _after_question(show: Callable[..., Any]) -> Callable[..., Any]:
    """Hold a change of the bubble back while the bubble asks the user something."""

    @functools.wraps(show)
    def show_or_hold_back(self: SpeechBubble, *args: Any, **kwargs: Any) -> Any:
        if self._still_asks is None or not self._still_asks():
            return show(self, *args, **kwargs)
        self._held_back.append(functools.partial(show_or_hold_back, self, *args, **kwargs))
        return True

    return show_or_hold_back


class SpeechBubble(QWidget):
    """Compact always-on-top widget that streams LLM text next to the icon."""

    def __init__(self):
        """Initialize the speech bubble instance."""
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        # Reply/status bubbles appear as soon as the intent picker submits. They
        # are passive UI and must not become the active window when shown, or the
        # user's original app loses focus at the start of every request.
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setMouseTracking(True)

        self._font = QFont("Segoe UI", _DEFAULT_FONT_SIZE)
        self._bold_font = QFont("Segoe UI", _DEFAULT_FONT_SIZE)
        self._fm = QFontMetrics(self._font)
        self._bold_fm = QFontMetrics(self._bold_font)
        self._space_w = 0
        self._line_h = 0
        self._apply_font()
        (
            self._bubble_color,
            self._text_color,
            self._read_word_color,
            self._thought_color,
        ) = _active_bubble_colors()

        self._full_text = ""
        self._thought_text = ""
        self._display_segments: list[tuple[str, bool]] = []
        self._math_renders: dict[str, tuple[str, bool, str]] = {}
        self._lines: list[str] = []
        self._all_line_segments: list[list[tuple[str, bool, int | None, bool, bool]]] = []
        self._line_segments: list[list[tuple[str, bool, int | None, bool, bool]]] = []
        self._reply_annotations: list[TextAnnotation] = []
        self._text_view_tooltips: list[TextAnnotation] = []
        self._thinking = False
        self._transcript_preview = False
        self._dot_count = 1
        self._last_chunk_ended_with_space = True  # guards mid-word chunk merging
        self._manual_scroll_start: int | None = None
        self._visible_start_line = 0
        self._reply_chunk_count = 0
        self._listening = False

        # Read-position mode (syncs highlighting to audio playback speed)
        self._reveal_mode = False
        self._finishing = False   # True after finish() while WPM timer still draining words
        self._pending_words: list[str] = []
        self._revealed_count = 0
        self._highlight_index_offset = 0
        self._display_label_prefix = ""
        self._highlight_callback_text = ""
        self._timestamp_mode = False      # True = driven by Cartesia timestamps
        self._audio_started = False       # True after first PCM chunk reaches playback
        self._speech_tracking_pending = False  # True after TTS is queued but before audio starts
        self._audio_elapsed = QElapsedTimer()  # measures ms since audio start
        self._pre_audio_timestamps: list[tuple] = []  # batches that arrived before audio start
        self._speed_boosting = False
        self._highlight_generation = 0
        # Live voice captions (interleaved "You / OpenWand" lines, instant reveal)
        self._live_mode = False
        self._live_last_role = ""
        self._live_ready_shown = False
        self._auto_hide_holds = 0
        self._auto_hide_pending_ms: int | None = None
        self._user_engaged = False
        self._reply_held = False         # a screen guide is running: see hold_reply
        self._reply_hide_due = False
        self._hiding_reply = False       # the hide timer is for a reply, not for a timed notice
        self._hide_timer_elapsed = QElapsedTimer()
        self._static_text_top_anchor = False
        self._static_text_visible_lines: int | None = None
        self._notice_actions: list[tuple[str, Callable[[], None]]] = []
        self._action_rects: list[QRect] = []
        self._action_hover = -1
        self._action_pressed = -1

        # Derive size from config
        screen = QApplication.primaryScreen().availableGeometry()
        self._bubble_w = config.BUBBLE_WIDTH
        self._text_w = self._bubble_w - _PAD * 2 - _CONTROL_GUTTER_W
        self._bubble_h = _PAD * 2 + self._line_h * config.BUBBLE_LINES - _LINE_GAP
        self.setFixedSize(self._bubble_w + _TAIL_W, self._bubble_h)
        self._text_view = _BubbleTextView(self)
        self._text_view.hide()
        self._image_pixmap = QPixmap()
        self._image_label = QLabel(self)
        self._image_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._image_label.hide()
        self._image_pixmaps: list[QPixmap] = []
        self._image_index = 0
        self._image_previous = QPushButton("‹", self)
        self._image_next = QPushButton("›", self)
        self._image_counter = QLabel(self)
        self._image_counter.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._image_previous.setAccessibleName(t("Previous image"))
        self._image_next.setAccessibleName(t("Next image"))
        self._image_previous.clicked.connect(lambda: self._select_image(self._image_index - 1))
        self._image_next.clicked.connect(lambda: self._select_image(self._image_index + 1))
        for control in (self._image_previous, self._image_counter, self._image_next):
            control.hide()
        self._sync_text_view_geometry()

        # Position: left of icon, vertically centered with it
        icon_sz = config.ICON_SIZE
        icon_x = screen.x() + screen.width()  - icon_sz - _ICON_MARGIN
        icon_y = screen.y() + screen.height() - icon_sz - _ICON_MARGIN
        bx = icon_x - self._bubble_w - _TAIL_W - 6
        by = icon_y + (config.ICON_SIZE - self._bubble_h) // 2
        self.move(bx, by)

        # Dot animation (while thinking)
        self._dot_timer = QTimer(self)
        self._dot_timer.setInterval(450)
        self._dot_timer.timeout.connect(self._on_dot_timer)

        # Auto-hide after response finishes
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.setInterval(self._hide_delay_ms())
        self._hide_timer.timeout.connect(self._on_hide_timer)

        # Word-reveal timer
        self._reveal_timer = QTimer(self)
        self._apply_reveal_speed()
        self._reveal_timer.timeout.connect(self._on_reveal_timer)

        # Manual wheel scrolling while speech is active; snaps back to the
        # current highlight after a short configurable delay.
        self._scroll_snap_timer = QTimer(self)
        self._scroll_snap_timer.setSingleShot(True)
        self._scroll_snap_timer.timeout.connect(self._on_scroll_snap_timer)

        # Drag support
        self._drag_offset = None          # QPoint while dragging
        self._press_pos = None            # global press position (click vs drag)
        self._press_timer = QElapsedTimer()  # measures press duration (click vs hold)
        self._dragged = False             # True once the press moved past the click threshold
        self._system_move_active = False  # True while a Wayland compositor drag owns the pointer
        self._close_hover = False
        self._close_pressed = False
        self._fast_forward_hover = False
        self._fast_forward_pressed = False
        self._expand_hover = False
        self._expand_pressed = False
        self._companion_callback = None   # called with new QPoint after each drag move
        self._hide_callback = None        # called when this widget hides (for icon sync)
        self._speed_callback = None       # called with True while fast-forward is held
        self._click_callback = None       # called on a click (no drag) — opens the chat window
        self._highlight_callback = None   # called(reply_text, revealed_count, finished)
        self._stop_callback = None        # called when the user clicks the close/stop affordance
        self._anchor_callback = None      # called on show() to re-anchor next to the icon
        self._close_cancels = True        # False for informational notices that only dismiss UI
        self._still_asks = None           # says whether the question in the bubble waits for the user
        self._held_back: list[Callable[[], object]] = []  # what came in while it did

    # ------------------------------------------------------------------
    # Drag API
    # ------------------------------------------------------------------

    def set_companion_callback(self, fn):
        """Register a callback(new_bubble_pos: QPoint) called while dragging."""
        self._companion_callback = fn

    def set_hide_callback(self, fn):
        """Register a zero-argument callback called whenever this widget hides."""
        self._hide_callback = fn

    def set_speed_callback(self, fn):
        """Register callback(enabled: bool) for fast-forward hold state."""
        self._speed_callback = fn

    def set_click_callback(self, fn):
        """Register a zero-argument callback fired on a click (press+release without drag)."""
        self._click_callback = fn

    def set_highlight_callback(self, fn):
        """Register callback(reply_text, revealed_count, finished) reporting read-position.

        Fires whenever the TTS-synced highlight advances so other surfaces (e.g. the
        chat window) can mirror the same read position.
        """
        self._highlight_callback = fn

    def set_stop_callback(self, fn):
        """Register callback fired when the user stops the visible bubble reply."""
        self._stop_callback = fn

    def set_anchor_callback(self, fn):
        """Register a zero-argument callback that re-anchors this bubble on show.

        The runtime UI host calls show_listening/start_thinking/append_chunk/
        show_notice directly on this widget, so anchoring must happen here — the
        widget's own startup position is only a guess of where the icon sits.
        """
        self._anchor_callback = fn

    def _invoke_runtime_callback(self, label: str, callback, *args) -> None:
        """Run an external/timer callback without leaking into Qt's event loop."""
        if callback is None:
            return
        try:
            callback(*args)
        except Exception:  # noqa: BLE001 - UI must remain usable after callback failure
            _bubble_log.exception("Speech bubble %s callback failed", label)

    def _on_dot_timer(self) -> None:
        self._invoke_runtime_callback("dot timer", self._tick_dots)

    def _on_hide_timer(self) -> None:
        if self._reply_held and self._hiding_reply:
            self._reply_hide_due = True
            return
        self._invoke_runtime_callback("hide timer", self.hide)

    def hold_reply(self, held: bool) -> None:
        """Keep a finished reply up while a screen guide runs: the user reads it as they go.

        Timed notices still close on time, and so does a reply the user closes.
        """
        self._reply_held = held
        if not held and self._reply_hide_due:
            self._reply_hide_due = False
            self._start_hide_timer()

    def _on_reveal_timer(self) -> None:
        self._invoke_runtime_callback("reveal timer", self._reveal_next_word)

    def _on_scroll_snap_timer(self) -> None:
        self._invoke_runtime_callback("scroll snap timer", self._snap_scroll_to_highlight)

    def apply_config(self):
        """Apply live bubble size/line/speed settings after config.reload()."""
        self._apply_font()
        self._bubble_w = config.BUBBLE_WIDTH
        self._text_w = self._bubble_w - _PAD * 2 - _CONTROL_GUTTER_W
        self._bubble_h = _PAD * 2 + self._line_h * config.BUBBLE_LINES - _LINE_GAP
        self.setFixedSize(self._bubble_w + _TAIL_W, self._bubble_h)
        (
            self._bubble_color,
            self._text_color,
            self._read_word_color,
            self._thought_color,
        ) = _active_bubble_colors()
        self._hide_timer.setInterval(self._hide_delay_ms())
        self._apply_reveal_speed()
        if not self._bubble_scroll_enabled():
            self._manual_scroll_start = None
            self._scroll_snap_timer.stop()
        if self._full_text:
            self._rewrap()
        if not self._image_pixmap.isNull():
            self._layout_image()
        self._sync_text_view_geometry()
        self._sync_text_view()
        self.update()

    def _apply_font(self) -> None:
        """Refresh fonts and metrics from the current bubble text-size setting."""
        try:
            raw_size = int(getattr(config, "BUBBLE_FONT_SIZE", _DEFAULT_FONT_SIZE))
        except (TypeError, ValueError):
            raw_size = _DEFAULT_FONT_SIZE
        size = max(6, min(raw_size, 32))
        self._font = QFont("Segoe UI", size)
        self._bold_font = QFont("Segoe UI", size)
        self._bold_font.setBold(True)
        self._fm = QFontMetrics(self._font)
        self._bold_fm = QFontMetrics(self._bold_font)
        self._space_w = self._fm.horizontalAdvance(" ")
        self._line_h = self._fm.height() + _LINE_GAP

    def showEvent(self, event):  # noqa: N802
        """Re-anchor next to the icon before the bubble becomes visible."""
        if self._anchor_callback:
            self._invoke_runtime_callback("anchor", self._anchor_callback)
        super().showEvent(event)

    def hideEvent(self, event):  # noqa: N802
        """Hide event."""
        super().hideEvent(event)
        if self._hide_callback:
            self._invoke_runtime_callback("hide", self._hide_callback)

    def enterEvent(self, event):  # noqa: N802
        """Pause auto-hide while the user is inspecting the bubble."""
        self._pause_auto_hide()
        super().enterEvent(event)

    def icon_pos_for_bubble(self, bubble_pos, icon_size: int):
        """Given this bubble's top-left position, return where the icon should sit."""
        from PySide6.QtCore import QPoint
        icon_x = bubble_pos.x() + self._bubble_w + _TAIL_W + 6
        icon_y = bubble_pos.y() - (icon_size - self._bubble_h) // 2
        return QPoint(icon_x, icon_y)

    def mousePressEvent(self, event):
        """Handle mouse press event for speech bubble."""
        self._mark_user_engaged()
        if event.button() == Qt.MouseButton.LeftButton:
            action_idx = self._action_index_at(event.position().toPoint())
            if action_idx >= 0:
                self._action_pressed = action_idx
                event.accept()
                self.update()
                return
            if self._close_rect().contains(event.position().toPoint()):
                self._close_pressed = True
                event.accept()
                self.update()
                return
            if self._fast_forward_enabled() and self._fast_forward_rect().contains(event.position().toPoint()):
                self._fast_forward_pressed = True
                self._set_speed_boost(True)
                event.accept()
                self.update()
                return
            if self._expand_enabled() and self._expand_rect().contains(event.position().toPoint()):
                self._expand_pressed = True
                event.accept()
                self.update()
                return
            self._press_pos = event.globalPosition().toPoint()
            self._press_timer.restart()
            self._dragged = False
            self._drag_offset = self.pos() - self._press_pos
            self._system_move_active = start_wayland_system_move(self)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        """Handle mouse move event for speech bubble."""
        action_hover = self._action_index_at(event.position().toPoint())
        if action_hover != self._action_hover:
            self._action_hover = action_hover
            self.update()
        hovering_close = self._close_rect().contains(event.position().toPoint())
        if hovering_close != self._close_hover:
            self._close_hover = hovering_close
            self.update()
        hovering_fast_forward = (
            self._fast_forward_enabled()
            and self._fast_forward_rect().contains(event.position().toPoint())
        )
        if hovering_fast_forward != self._fast_forward_hover:
            self._fast_forward_hover = hovering_fast_forward
            self.update()
        hovering_expand = self._expand_enabled() and self._expand_rect().contains(event.position().toPoint())
        if hovering_expand != self._expand_hover:
            self._expand_hover = hovering_expand
            self.update()
        if self._close_pressed or self._fast_forward_pressed or self._expand_pressed:
            event.accept()
            return
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            point = event.globalPosition().toPoint()
            if (self._press_pos is not None
                    and (point - self._press_pos).manhattanLength() > 6):
                self._dragged = True
            if not self._system_move_active:
                new_pos = point + self._drag_offset
                self.move(new_pos)
                if self._companion_callback:
                    self._invoke_runtime_callback("companion", self._companion_callback, new_pos)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        """Handle mouse release event for speech bubble."""
        if event.button() == Qt.MouseButton.LeftButton:
            if self._action_pressed >= 0:
                action_idx = self._action_pressed
                should_trigger = action_idx == self._action_index_at(event.position().toPoint())
                self._action_pressed = -1
                if should_trigger and action_idx < len(self._notice_actions):
                    callback = self._notice_actions[action_idx][1]
                    self._still_asks = None
                    self.start_thinking()
                    self._invoke_runtime_callback("notice action", callback)
                    self.show_held_back()
                event.accept()
                self.update()
                return
            if self._close_pressed:
                should_stop = self._close_rect().contains(event.position().toPoint())
                self._close_pressed = False
                if should_stop:
                    if self._close_cancels and self._stop_callback:
                        self._invoke_runtime_callback("stop", self._stop_callback)
                    self._still_asks = None
                    self.clear()
                event.accept()
                self.update()
                return
            if self._fast_forward_pressed:
                self._fast_forward_pressed = False
                self._set_speed_boost(False)
                event.accept()
                self.update()
                return
            if self._expand_pressed:
                should_open = self._expand_enabled() and self._expand_rect().contains(event.position().toPoint())
                self._expand_pressed = False
                if should_open:
                    self._invoke_runtime_callback("expand", self._click_callback)
                event.accept()
                self.update()
                return
            # A click = pressed, didn't drag, and released quickly. A longer press
            # is an intentional hold and must not open the chat window.
            if (
                self._system_move_active
                and self._press_pos is not None
                and (event.globalPosition().toPoint() - self._press_pos).manhattanLength() > 6
            ):
                self._dragged = True
            was_click = (
                self._drag_offset is not None
                and not self._dragged
                and self._press_timer.elapsed() < 350
            )
            self._drag_offset = None
            self._press_pos = None
            self._system_move_active = False
            if was_click and self._click_callback and self._can_open_chat_from_click():
                self._invoke_runtime_callback("click", self._click_callback)
        super().mouseReleaseEvent(event)

    def moveEvent(self, event):  # noqa: N802
        """Keep the icon alongside a compositor-driven Wayland bubble drag."""
        super().moveEvent(event)
        if self._system_move_active and self._companion_callback:
            self._invoke_runtime_callback("companion", self._companion_callback, self.pos())

    def _can_open_chat_from_click(self) -> bool:
        """Only actual reply text should be a chat-open target."""
        return not self._image_pixmap.isNull() or (
            self._reply_chunk_count > 0
            and not self._thinking
            and not self._transcript_preview
            and bool((self._full_text or self._thought_text).strip())
        )

    def leaveEvent(self, event):  # noqa: N802
        """Clear hover state when the pointer leaves the bubble."""
        self._close_hover = False
        self._fast_forward_hover = False
        self._expand_hover = False
        self._action_hover = -1
        self.update()
        self._resume_auto_hide()
        super().leaveEvent(event)

    def wheelEvent(self, event):  # noqa: N802
        """Scroll the bubble text without requiring focus."""
        self._mark_user_engaged()
        if not self._bubble_scroll_enabled() or not self._all_line_segments:
            super().wheelEvent(event)
            return

        visible_lines = self._visible_line_count()
        max_start = max(0, len(self._all_line_segments) - visible_lines)
        if max_start <= 0:
            event.accept()
            return

        delta_y = event.angleDelta().y()
        if delta_y == 0:
            delta_y = event.pixelDelta().y()
        if delta_y == 0:
            event.accept()
            return

        steps = max(1, abs(delta_y) // 120) if abs(delta_y) >= 120 else 1
        current = self._manual_scroll_start
        if current is None:
            current = self._highlight_start_line(self._all_line_segments)
        if delta_y > 0:
            current -= steps
        else:
            current += steps
        self._manual_scroll_start = max(0, min(max_start, current))
        self._apply_visible_lines()
        self.update()
        self._schedule_scroll_snap()
        event.accept()

    @_after_question
    def show_listening(self, text: str | None = None):
        """Show a static status indicator while the app waits for user input."""
        self._reset_user_engagement()
        message = t(str(text or "Recording - release to send").strip())
        self._clear_image()
        self._restore_base_size()
        self._full_text = ""
        self._thought_text = ""
        self._display_segments = []
        self._highlight_generation += 1
        self._lines = [f"\u25cf {message}"]
        self._all_line_segments = []
        self._line_segments = [[(message, False, None, False, False)]]
        self._reply_annotations = []
        self._thinking = False
        self._listening = True
        self._transcript_preview = False
        self._reply_chunk_count = 0
        self._pending_words = []
        self._revealed_count = 0
        self._highlight_index_offset = 0
        self._display_label_prefix = ""
        self._highlight_callback_text = ""
        self._manual_scroll_start = None
        self._reveal_mode = False
        self._audio_started = False
        self._speech_tracking_pending = False
        self._pre_audio_timestamps = []
        self._close_cancels = True
        self._scroll_snap_timer.stop()
        self._reveal_timer.stop()
        self._dot_timer.stop()
        self._hide_timer.stop()
        self._sync_text_view()
        self.show()
        self.raise_()
        self.update()

    @_after_question
    def start_thinking(self):
        """Show animated dots while waiting for the first LLM token."""
        self._reset_user_engagement()
        self._clear_notice_actions()
        self._clear_image()
        self._restore_base_size()
        self._full_text = ""
        self._thought_text = ""
        self._display_segments = []
        self._highlight_generation += 1
        self._lines = []
        self._all_line_segments = []
        self._line_segments = []
        self._reply_annotations = []
        self._thinking = True
        self._listening = False
        self._transcript_preview = False
        self._reply_chunk_count = 0
        self._dot_count = 1
        self._last_chunk_ended_with_space = True
        self._pending_words = []
        self._revealed_count = 0
        self._manual_scroll_start = None
        self._finishing = False
        self._reveal_mode = False
        self._audio_started = False
        self._speech_tracking_pending = False
        self._pre_audio_timestamps = []
        self._close_cancels = True
        self._scroll_snap_timer.stop()
        self._reveal_timer.stop()
        self._hide_timer.stop()
        self._dot_timer.start()
        self._sync_text_view()
        self.show()
        self.raise_()
        self.update()

    @_after_question
    def start_word_reveal(self):
        """Start revealing buffered words at speech rate (called when audio begins)."""
        self._thinking = False
        self._dot_timer.stop()
        first_audio_start = not self._audio_started
        self._audio_started = True
        self._speech_tracking_pending = False
        self._highlight_generation += 1
        self._audio_elapsed.start()   # t=0 for timestamp scheduling
        if first_audio_start and not self._timestamp_mode:
            # The text may have streamed before audio was audible. Re-anchor the
            # fallback reveal to playback start so it does not run ahead of TTS.
            self._reveal_mode = True
            self._timestamp_mode = False
            self._revealed_count = 0
            self._sync_full_text_from_pending_words()
            self._lines = []
            self._all_line_segments = []
            self._line_segments = []
            self._reply_annotations = []
            self._apply_reveal_speed()
            self._reveal_timer.start()
        elif not self._reveal_mode:
            self._reveal_mode = True
            self._timestamp_mode = False
            self._apply_reveal_speed()
            self._reveal_timer.start()
        # Drain any timestamp batches that arrived before audio started
        for words, start_ms in self._pre_audio_timestamps:
            self.schedule_words(words, start_ms)
        self._pre_audio_timestamps = []
        self._rewrap()
        self.show()
        self.update()

    @_after_question
    def start_speech_tracking(self) -> None:
        """Anchor visible text to the upcoming spoken position before audio starts."""
        if self._thinking or self._transcript_preview:
            return
        self._speech_tracking_pending = True
        self._apply_visible_lines()
        self.update()

    @_after_question
    def schedule_words(self, words: list, start_ms: list):
        """
        Cartesia timestamp-driven reveal. Cancels the WPM fallback timer and
        schedules each word to appear at its exact spoken time.
        """
        if not self._audio_started:
            # Timestamps can arrive before the first PCM chunk is audible.
            # Buffer them so word styling is anchored to playback, not TTS generation.
            self._pre_audio_timestamps.append((words, start_ms))
            return
        if not self._timestamp_mode:
            # First timestamp batch: switch modes and cancel the fallback timer.
            self._reveal_timer.stop()
            self._timestamp_mode = True
            self._revealed_count = 0
            self._lines = []
        elapsed = self._audio_elapsed.elapsed()
        playback_rate = self._current_tts_rate()
        generation = self._highlight_generation
        schedule = list(zip(words, start_ms, strict=False))
        for i, (word, t_ms) in enumerate(schedule):
            units = self._reveal_units(str(word))
            if not units:
                continue
            base_delay = max(0, int(t_ms / playback_rate - elapsed))
            if i + 1 < len(schedule):
                next_delay = max(0, int(schedule[i + 1][1] / playback_rate - elapsed))
            else:
                next_delay = base_delay + max(220, 80 * len(units))
            step_ms = max(45, min(160, int((next_delay - base_delay) / max(1, len(units)))))
            for unit_idx, unit in enumerate(units):
                delay = base_delay + unit_idx * step_ms
                QTimer.singleShot(delay, lambda w=unit, g=generation: self._advance_highlight(w, g))

    def _advance_highlight(self, word: str | None = None, generation: int | None = None):
        """Handle advance highlight for speech bubble."""
        if generation is not None and generation != self._highlight_generation:
            return
        if word and self._revealed_count >= len(self._pending_words):
            self._pending_words.extend(self._reveal_units(word))
            self._sync_full_text_from_pending_words()
        if self._revealed_count < len(self._pending_words):
            self._revealed_count += 1
        self._rewrap()
        self.update()
        # If finish() is waiting on the reveal to drain (WPM or timestamp mode),
        # start the hide countdown only once the final word has been highlighted.
        if self._finishing and self._revealed_count >= len(self._pending_words):
            self._reveal_timer.stop()
            self._finishing = False
            self._reveal_mode = False
            self._timestamp_mode = False
            self._start_hide_timer()
            self._emit_highlight(finished=True)
        else:
            self._emit_highlight(finished=False)

    @_after_question
    def sync_response(self, response):
        """Project Chat's turn without parsing or maintaining another transcript."""
        previous = getattr(self, "_response_state", None)
        first = previous is not response
        previous_phase = getattr(self, "_response_phase", None)
        if first:
            self.clear()
        self._response_state = response
        self._response_phase = response.phase
        if response.response_error:
            self.show_notice(response.reply_text, timeout_ms=0, severity="error", literal=True)
            return
        if response.unanswered and self._image_pixmap.isNull():
            # Closing without a word would look like the question was lost.
            self.show_notice(response.unanswered_text, timeout_ms=0, severity="warning", literal=True)
            return
        self._literal_notice = False
        self._hide_timer.stop()
        self._dot_timer.stop()
        self._thinking = False
        self._listening = False
        self._transcript_preview = False
        self._close_cancels = not response.terminal
        self._clear_notice_actions()
        self._restore_base_size()
        self._display_segments = list(response.segments)
        if response.status:
            self._display_segments.append((response.status, True))
        self._thought_text = "".join(text for text, thought in self._display_segments if thought)
        self._full_text = response.reply_text
        self._pending_words = self._reveal_units(response.reply_text)
        self._revealed_count = min(self._revealed_count, len(self._pending_words))
        self._reply_chunk_count = int(bool(response.reply_text))
        self._set_reply_annotations(response.annotations, base_offset=0, text=response.reply_text)
        if self._pending_words and not self._reveal_mode and not self._timestamp_mode:
            self._reveal_mode = True
            self._apply_reveal_speed()
            self._reveal_timer.start()
        self._rewrap()
        if not self._image_pixmap.isNull():
            self._layout_image()
        if self._display_segments:
            self.show()
            self.raise_()
        elif response.terminal and self._image_pixmap.isNull():
            self.hide()
        self.update()
        if response.terminal and (first or previous_phase != response.phase):
            self.finish(flush_remaining=False)

    @_after_question
    def append_chunk(self, chunk: str, is_thought: bool = False, annotations: object = None):
        """Buffer incoming LLM chunk. Starts WPM reveal on first token if not already active."""
        if not isinstance(chunk, str) or not chunk:
            return
        self._literal_notice = False
        self._listening = False
        if is_thought and not self._thought_text:
            # Harness progress entries use leading newlines to separate them
            # from earlier activity.  There is nothing to separate on the first
            # thought, so keeping that newline wastes the bubble's first row.
            chunk = chunk.lstrip("\r\n")
            if not chunk:
                return
        if self._notice_actions or self._static_text_top_anchor or self._static_text_visible_lines is not None:
            self._clear_notice_actions()
            self._restore_base_size()
        if self._transcript_preview:
            self._transcript_preview = False
            self._pending_words = []
            self._full_text = ""
            self._display_segments = []
            self._highlight_index_offset = 0
            self._display_label_prefix = ""
            self._highlight_callback_text = ""
            self._revealed_count = 0
            self._manual_scroll_start = None
            self._reply_chunk_count = 0
            self._lines = []
            self._all_line_segments = []
            self._line_segments = []
            self._reply_annotations = []
        if self._thinking:
            self._thinking = False
            self._dot_timer.stop()
        self._close_cancels = True
        starts_new_display_block = bool(
            self._display_segments and self._display_segments[-1][1] != bool(is_thought)
        )
        self._append_display_segment(chunk, is_thought=is_thought)
        if is_thought:
            self._thought_text += chunk
            self._rewrap()
            self.show()
            self.raise_()
            self.update()
            return
        self._reply_chunk_count += 1
        self._highlight_index_offset = 0
        self._display_label_prefix = ""
        self._highlight_callback_text = ""
        reply_chunk = chunk
        if (
            starts_new_display_block
            and self._full_text
            and not self._full_text.endswith(("\r", "\n"))
            and not reply_chunk.startswith(("\r", "\n"))
        ):
            # A reply that resumes after thought/tool activity is a new visible
            # block, not a token continuation of the earlier reply.
            reply_chunk = f"\n{reply_chunk}"
        new_words = self._reveal_units(reply_chunk)
        if new_words:
            # If this chunk starts mid-word (no leading space) and the previous
            # chunk also ended mid-word (no trailing space), merge into last word.
            if (self._pending_words
                    and not reply_chunk[0].isspace()
                    and not self._last_chunk_ended_with_space
                    and not self._is_cjk(self._pending_words[-1][-1])
                    and not self._is_cjk(new_words[0][0])):
                self._pending_words[-1] += new_words[0]
                new_words = new_words[1:]
            self._pending_words.extend(new_words)
        chunk_start = len(self._full_text)
        annotation_start = chunk_start + len(reply_chunk) - len(chunk)
        self._full_text += reply_chunk
        if annotations is not None:
            self._set_reply_annotations(annotations, base_offset=annotation_start, text=chunk)
        self._last_chunk_ended_with_space = reply_chunk[-1].isspace()
        # Kick off WPM reveal on first token so words always appear gradually,
        # even when TTS=none.  start_word_reveal() / schedule_words() will take
        # over once audio actually starts.
        if not self._reveal_mode and not self._timestamp_mode:
            self._reveal_mode = True
            self._apply_reveal_speed()
            self._reveal_timer.start()
        self._rewrap()
        self.show()
        self.raise_()
        self.update()

    def reply_unspoken(self) -> bool:
        """A reply is showing and no speech has started for it."""
        return self._reply_chunk_count > 0 and not self._audio_started

    def _unread_ms(self) -> int:
        """Reading time for the reply words that are not highlighted yet."""
        if self._reply_chunk_count <= 0:
            return 0
        unread = max(0, len(self._pending_words) - self._revealed_count)
        return int(unread * 60_000 / self._current_reveal_wpm())

    @_after_question
    def finish(self, *, flush_remaining: bool = False):
        """Called when TTS playback finishes; reveals remaining words then hides."""
        self._dot_timer.stop()
        if flush_remaining:
            # Speech can stop partway. The words it never reached still need reading time.
            unread_ms = self._unread_ms()
            self._revealed_count = len(self._pending_words)
            self._rewrap()
            self.update()
            self._reveal_timer.stop()
            self._finishing = False
            self._reveal_mode = False
            self._timestamp_mode = False
            self._start_hide_timer(extra_ms=unread_ms)
            self._emit_highlight(finished=True)
            return
        if self._timestamp_mode:
            # Timestamp mode: words are highlighted by per-word QTimer.singleShot
            # callbacks that may still be pending when playback reports done. Hold
            # the bubble (and the icon, hidden in lockstep) until the last word has
            # actually been highlighted, then start the hide countdown — otherwise
            # a fixed countdown could fire mid-highlight and the icon would vanish
            # before the spoken text finished.
            self._reveal_timer.stop()
            if self._revealed_count < len(self._pending_words):
                self._finishing = True   # _advance_highlight starts the timer when drained
            else:
                self._reveal_mode = False
                self._timestamp_mode = False
                self._start_hide_timer()
                self._emit_highlight(finished=True)
        elif self._revealed_count < len(self._pending_words):
            # WPM timer still has words to show — let it finish naturally, then hide.
            self._finishing = True
            self._reveal_mode = False
            self._timestamp_mode = False
            if not self._reveal_timer.isActive():
                self._apply_reveal_speed()
                self._reveal_timer.start()
        else:
            # All words already revealed.
            self._reveal_timer.stop()
            self._reveal_mode = False
            self._timestamp_mode = False
            self._start_hide_timer()
            self._emit_highlight(finished=True)

    @_after_question
    def show_images(self, images: list[str]) -> bool:
        """Keep every image accessible in a bounded, navigable preview."""
        pixmaps = []
        for encoded in images:
            encoded = str(encoded or "").strip()
            if not encoded or len(encoded) > _IMAGE_BASE64_CHAR_LIMIT:
                continue
            if encoded.startswith("data:"):
                encoded = encoded.partition(",")[2]
            try:
                data = base64.b64decode(encoded, validate=True)
            except (TypeError, ValueError):
                continue
            pixmap = QPixmap()
            if pixmap.loadFromData(data) and not pixmap.isNull():
                pixmaps.append(pixmap)
        if not pixmaps:
            return False
        self._image_pixmaps = pixmaps
        self._image_index = 0
        return self._show_image_pixmap(pixmaps[0])

    def _select_image(self, index: int) -> None:
        if not self._image_pixmaps:
            return
        self._image_index = index % len(self._image_pixmaps)
        self._image_pixmap = self._image_pixmaps[self._image_index]
        self._layout_image()
        self.update()

    def show_image(self, image_base64: str) -> bool:
        return self.show_images([image_base64])

    def _show_image_pixmap(self, pixmap: QPixmap) -> bool:
        """Show a generated-image thumbnail scaled to the floating bubble."""
        if self._transcript_preview:
            # Replace transient statuses such as "Image generated." with the
            # actual result instead of reserving text rows above the thumbnail.
            self._transcript_preview = False
            self._full_text = ""
            self._thought_text = ""
            self._display_segments = []
            self._lines = []
            self._all_line_segments = []
            self._line_segments = []
            self._pending_words = []
            self._revealed_count = 0
            self._reply_annotations = []
            self._sync_text_view()

        self._thinking = False
        self._listening = False
        self._dot_timer.stop()
        self._hide_timer.stop()
        self._auto_hide_pending_ms = None
        self._image_pixmap = pixmap
        self._layout_image()
        if self._anchor_callback:
            self._invoke_runtime_callback("anchor", self._anchor_callback)
        self.show()
        self.raise_()
        self.update()
        return True

    @_after_question
    def clear(self):
        """Hard reset — hide immediately."""
        self._literal_notice = False
        self._user_engaged = False
        self._reply_hide_due = False
        self._hide_timer.stop()
        self._auto_hide_holds = 0
        self._auto_hide_pending_ms = None
        self._dot_timer.stop()
        self._reveal_timer.stop()
        self._scroll_snap_timer.stop()
        self._reveal_mode = False
        self._finishing = False
        self._timestamp_mode = False
        self._audio_started = False
        self._speech_tracking_pending = False
        self._last_chunk_ended_with_space = True
        self._reply_chunk_count = 0
        self._speed_boosting = False
        self._fast_forward_hover = False
        self._fast_forward_pressed = False
        self._expand_hover = False
        self._expand_pressed = False
        self._highlight_generation += 1
        self._pending_words = []
        self._revealed_count = 0
        self._highlight_index_offset = 0
        self._display_label_prefix = ""
        self._highlight_callback_text = ""
        self._manual_scroll_start = None
        self._pre_audio_timestamps = []
        self._thinking = False
        self._listening = False
        self._transcript_preview = False
        self._full_text = ""
        self._thought_text = ""
        self._display_segments = []
        self._lines = []
        self._all_line_segments = []
        self._line_segments = []
        self._reply_annotations = []
        self._clear_notice_actions()
        self._clear_image()
        self._restore_base_size()
        self._close_cancels = True
        self._sync_text_view()
        self.hide()

    @_after_question
    def set_live_mode(self, active: bool) -> None:
        """Enter/leave live voice caption mode.

        While active the bubble never auto-hides (the conversation is open-
        ended); on deactivate the remaining captions flush and the normal hide
        countdown takes over."""
        active = bool(active)
        if active == self._live_mode:
            return
        self._live_mode = active
        if active:
            self.clear()  # also resets _auto_hide_holds, so hold after clearing
            self._live_last_role = ""
            self._live_ready_shown = False
            self._pause_auto_hide()
            return
        self._live_last_role = ""
        self._resume_auto_hide()
        self.finish(flush_remaining=True)

    @_after_question
    def show_live_ready(self) -> None:
        """Show a one-time hint that the live conversation is connected.

        Fired on the session's first listening state — before it, speech goes
        nowhere, so the hint is what tells the user it is safe to start
        talking. Skipped if captions already arrived (the transcript itself
        proves the session is live)."""
        if not self._live_mode or self._live_ready_shown or self._full_text:
            return
        self._live_ready_shown = True
        self.append_live_transcript("", t("Live voice is ready - speak anytime."))

    @_after_question
    def append_live_transcript(self, role: str, text: str) -> None:
        """Append one live-caption fragment, labelling speaker changes.

        Fragments already arrive roughly speech-paced from the live session's
        transcription, so they reveal instantly — a reading-speed animation
        would only lag behind the actual voice."""
        if not text:
            return
        if role != self._live_last_role:
            label = t("You") if role == "user" else "OpenWand"
            newline = "\n" if self._full_text else ""
            text = f"{newline}{label} ▸ {text}"
            self._live_last_role = role
        self.append_chunk(text)
        self._reveal_timer.stop()
        self._reveal_mode = False
        self._revealed_count = len(self._pending_words)
        self._rewrap()
        self.update()

    @_after_question
    def show_notice(
        self,
        text: str,
        *,
        timeout_ms: int = 12000,
        actions: list[tuple[str, Callable[[], None]]] | None = None,
        severity: str = "",
        literal: bool = False,
        still_asks: Callable[[], bool] | None = None,
    ):
        """Show a compact non-streaming notice next to the icon.

        ``still_asks`` makes it a question that the running answer waits for, and says whether
        it does. Until then nothing takes its place, and closing the bubble stops that answer.
        """
        if still_asks is not None and not still_asks():
            return
        self._show_static_text(
            text,
            timeout_ms=timeout_ms,
            actions=actions,
            cancel_on_close=still_asks is not None,
            severity=severity,
            literal=literal,
        )
        self._still_asks = still_asks

    def show_held_back(self) -> None:
        """The user has decided: show what came in meanwhile, in its order."""
        held_back, self._held_back = self._held_back, []
        for show in held_back:  # after a further question, the rest is held back again
            show()

    @_after_question
    def show_transcript(self, text: str):
        """Show what push-to-talk transcription heard before the answer starts."""
        text = text.strip() if isinstance(text, str) else ""
        if not text:
            return
        self.show_labeled_text(t("Heard"), text, timeout_ms=0, cancel_on_close=False)
        self._transcript_preview = True

    def show_reading(self, text: str):
        """Show selected text being read aloud, with the normal stop affordance."""
        self.show_labeled_text(t("Reading"), text, timeout_ms=0, cancel_on_close=True)

    @_after_question
    def show_labeled_text(
        self,
        label: str,
        text: str,
        *,
        timeout_ms: int = 0,
        cancel_on_close: bool = True,
    ) -> None:
        """Show ``Label: text`` while excluding the label from reply/highlight counts."""
        body = text.strip() if isinstance(text, str) else ""
        if not body:
            return
        label_text = label.strip() if isinstance(label, str) else ""
        prefix = f"{label_text}: " if label_text else ""
        self._show_static_text(
            f"{prefix}{body}",
            timeout_ms=timeout_ms,
            cancel_on_close=cancel_on_close,
            label_prefix=prefix,
        )

    @_after_question
    def show_progress(self, text: str):
        """Show a transient progress status (e.g. "Using tools...").

        Marked as a preview so the first real reply token replaces it instead of
        appending after it — otherwise the bubble would read "Using tools... hi".
        """
        text = text.strip() if isinstance(text, str) else ""
        if not text:
            return
        self._show_static_text(text, timeout_ms=0, cancel_on_close=True)
        self._transcript_preview = True

    def _show_static_text(
        self,
        text: str,
        *,
        timeout_ms: int = 12000,
        actions: list[tuple[str, Callable[[], None]]] | None = None,
        cancel_on_close: bool = False,
        label_prefix: str = "",
        severity: str = "",
        literal: bool = False,
    ):
        """Show static text."""
        text = self._compact_static_text(text)
        if not text:
            return
        self._literal_notice = literal
        self._reset_user_engagement()
        self._clear_image()
        self._hide_timer.stop()
        self._auto_hide_pending_ms = None
        self._dot_timer.stop()
        self._reveal_timer.stop()
        self._scroll_snap_timer.stop()
        self._reveal_mode = False
        self._finishing = False
        self._timestamp_mode = False
        self._highlight_generation += 1  # words still being spoken belong to the text before
        self._audio_started = False
        self._speech_tracking_pending = False
        self._thinking = False
        self._listening = False
        self._transcript_preview = False
        self._manual_scroll_start = None
        self._reply_chunk_count = 0
        self._thought_text = ""
        self._display_segments = []
        self._close_cancels = bool(cancel_on_close)
        self._notice_actions = list(actions or [])
        self._action_hover = -1
        self._action_pressed = -1
        if self._notice_actions:
            self._set_notice_action_size()
        else:
            self._restore_base_size()
        prefix = str(label_prefix or "")
        body_text = text
        if prefix and text.startswith(prefix):
            body_text = text[len(prefix):]
        else:
            prefix = ""
        self._display_label_prefix = prefix
        self._highlight_index_offset = len(self._reveal_units(prefix))
        self._highlight_callback_text = body_text if prefix else ""
        self._pending_words = self._reveal_units(body_text)
        self._reply_annotations = []
        self._revealed_count = 0 if prefix else len(self._pending_words)
        self._full_text = text
        self._display_segments = [(text, False)]
        self._static_text_top_anchor = self._should_top_anchor_static_text(
            cancel_on_close=cancel_on_close,
            label_prefix=prefix,
            actions=self._notice_actions,
        )
        self._static_text_visible_lines = None
        self._layout_action_buttons()
        self._rewrap()
        self._fit_static_text_size()
        self.show()
        self.raise_()
        self.update()
        if timeout_ms > 0:
            effective_timeout_ms = self._static_text_timeout_ms(timeout_ms, severity=severity)
            if effective_timeout_ms > 0:
                self._start_hide_timer(effective_timeout_ms)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _compact_static_text(text: str) -> str:
        """Remove blank paragraph gaps from compact notice text."""
        lines = [line.strip() for line in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")]
        return "\n".join(line for line in lines if line).strip()

    def _tick_dots(self):
        """Handle tick dots for speech bubble."""
        self._dot_count = (self._dot_count % 3) + 1
        self.update()

    def _emit_highlight(self, finished: bool = False):
        """Emit highlight."""
        if self._highlight_callback:
            text = self._highlight_callback_text or self._full_text
            self._invoke_runtime_callback(
                "highlight",
                self._highlight_callback,
                text,
                self._revealed_count,
                finished,
            )

    def _sync_full_text_from_pending_words(self) -> None:
        """Rebuild visible text from reveal units without counting the display prefix."""
        body = self._join_reveal_units(self._pending_words)
        self._highlight_callback_text = body if self._display_label_prefix else ""
        self._full_text = f"{self._display_label_prefix}{body}" if self._display_label_prefix else body

    def _append_display_segment(self, text: str, *, is_thought: bool) -> None:
        """Record streamed content in arrival order while coalescing token deltas."""
        if self._display_segments and self._display_segments[-1][1] == bool(is_thought):
            previous, segment_kind = self._display_segments[-1]
            self._display_segments[-1] = (previous + text, segment_kind)
            return
        self._display_segments.append((text, bool(is_thought)))

    def _close_rect(self) -> QRect:
        """Return the top-right close/stop hit target inside the bubble body."""
        return QRect(
            self._bubble_w - _CLOSE_MARGIN - _CLOSE_SIZE,
            _CLOSE_MARGIN,
            _CLOSE_SIZE,
            _CLOSE_SIZE,
        )

    def _fast_forward_rect(self) -> QRect:
        """Return the bottom-right speed-boost hit target inside the bubble body."""
        return QRect(
            self._bubble_w - _FAST_FORWARD_MARGIN - _EXPAND_SIZE - _CONTROL_GAP - _FAST_FORWARD_W,
            self._bubble_h - _FAST_FORWARD_MARGIN - _FAST_FORWARD_H,
            _FAST_FORWARD_W,
            _FAST_FORWARD_H,
        )

    def _expand_rect(self) -> QRect:
        """Return the bottom-right full-chat hit target inside the bubble body."""
        return QRect(
            self._bubble_w - _EXPAND_MARGIN - _EXPAND_SIZE,
            self._bubble_h - _EXPAND_MARGIN - _EXPAND_SIZE,
            _EXPAND_SIZE,
            _EXPAND_SIZE,
        )

    def _expand_enabled(self) -> bool:
        """Show full-chat access throughout a pending or visible answer."""
        if self._click_callback is None or self._listening:
            return False
        return bool(
            self._thinking
            or self._reply_chunk_count > 0
            or not self._image_pixmap.isNull()
            or (self._close_cancels and self._transcript_preview)
        )

    def _fast_forward_enabled(self) -> bool:
        """Return whether the speed-boost control should be active."""
        if self._thinking or self._notice_actions or self._transcript_preview:
            return False
        if self._reply_chunk_count > 0:
            return True
        return bool(self._close_cancels and self._display_label_prefix and self._pending_words)

    def _fast_forward_colors(self, *, pressed: bool, hovered: bool) -> tuple[QColor, QColor, QColor]:
        """Return background, border, and text colors for the speed-boost control."""
        bg = QColor(self._bubble_color)
        if pressed:
            bg = bg.darker(112)
            bg.setAlpha(max(bg.alpha(), 235))
        elif hovered:
            bg = bg.lighter(116)
            bg.setAlpha(max(bg.alpha(), 220))
        else:
            bg.setAlpha(max(bg.alpha(), 190))
        return bg, _with_alpha(self._text_color, 70), _with_alpha(self._text_color, 235)

    def _action_index_at(self, point) -> int:
        """Return the notice action index under point, or -1."""
        for idx, rect in enumerate(self._action_rects):
            if rect.contains(point):
                return idx
        return -1

    def _clear_notice_actions(self) -> None:
        """Clear action buttons from a static notice."""
        self._notice_actions = []
        self._action_rects = []
        self._action_hover = -1
        self._action_pressed = -1

    def _base_bubble_h(self) -> int:
        """Return the configured bubble body height without notice actions."""
        return self._bubble_body_h_for_lines(config.BUBBLE_LINES)

    def _bubble_body_h_for_lines(self, lines: int) -> int:
        """Return the bubble body height for a given line count."""
        return _PAD * 2 + self._line_h * max(1, int(lines)) - _LINE_GAP

    def _restore_base_size(self) -> None:
        """Restore normal speech-bubble dimensions."""
        self._static_text_top_anchor = False
        self._static_text_visible_lines = None
        self._bubble_h = self._base_bubble_h()
        self.setFixedSize(self._bubble_w + _TAIL_W, self._bubble_h)
        self._sync_text_view_geometry()

    def _set_notice_action_size(self) -> None:
        """Make room for notice action buttons."""
        self._bubble_h = self._base_bubble_h() + _ACTION_ROW_H
        self.setFixedSize(self._bubble_w + _TAIL_W, self._bubble_h)
        self._sync_text_view_geometry()

    def _notice_action_extra_h(self) -> int:
        """Return extra height reserved for notice actions."""
        return _ACTION_ROW_H if self._notice_actions else 0

    def _fit_static_text_size(self) -> None:
        """Expand static notices so their first sentences are visible."""
        if not self._full_text or self._reply_chunk_count > 0:
            return
        total_lines = max(1, len(self._all_line_segments))
        configured_lines = self._configured_visible_lines()
        if total_lines <= configured_lines and self._static_text_visible_lines is None:
            self._layout_action_buttons()
            self._sync_text_view_geometry()
            return
        target_lines = min(total_lines, self._max_static_text_lines())
        target_lines = max(configured_lines, target_lines)
        self._static_text_visible_lines = target_lines
        self._bubble_h = self._bubble_body_h_for_lines(target_lines) + self._notice_action_extra_h()
        self.setFixedSize(self._bubble_w + _TAIL_W, self._bubble_h)
        self._layout_action_buttons()
        self._sync_text_view_geometry()
        self._apply_visible_lines()

    def _max_static_text_lines(self) -> int:
        """Cap expanded notice height to a reasonable part of the screen."""
        configured_lines = self._configured_visible_lines()
        try:
            screen = QApplication.primaryScreen().availableGeometry()
            max_body_h = max(
                self._bubble_body_h_for_lines(configured_lines),
                int(screen.height() * _STATIC_TEXT_SCREEN_FRACTION) - self._notice_action_extra_h(),
            )
            max_screen_lines = max(
                configured_lines,
                int((max_body_h - _PAD * 2 + _LINE_GAP) / max(1, self._line_h)),
            )
        except Exception:
            max_screen_lines = _STATIC_TEXT_MAX_LINES
        return max(configured_lines, min(_STATIC_TEXT_MAX_LINES, max_screen_lines))

    @staticmethod
    def _should_top_anchor_static_text(
        *,
        cancel_on_close: bool,
        label_prefix: str,
        actions: list[tuple[str, Callable[[], None]]],
    ) -> bool:
        """Return whether a static notice should start at its first line."""
        return bool(actions) or not cancel_on_close or bool(label_prefix)

    def _static_text_timeout_ms(self, base_ms: int, *, severity: str = "") -> int:
        """Scale notice lifetime by overflow so longer messages can be read."""
        severity_name = str(severity or "").strip().lower()
        if severity_name in {"warning", "error"} and base_ms == 12000:
            return 0
        if base_ms < 1000 or self._reply_chunk_count > 0:
            return base_ms
        total_lines = max(1, len(self._all_line_segments))
        visible_lines = self._visible_line_count()
        overflow_lines = max(0, total_lines - visible_lines)
        extra_chars = max(0, len(self._full_text) - 160)
        char_steps = (extra_chars + 79) // 80
        scaled = (
            base_ms
            + _STATIC_TEXT_TIMEOUT_MARGIN_MS
            + overflow_lines * _STATIC_TEXT_EXTRA_LINE_MS
            + char_steps * _STATIC_TEXT_EXTRA_CHARS_MS
        )
        if self._looks_warning_like_notice(self._full_text):
            scaled = max(scaled, 15_000)
        return min(_STATIC_TEXT_TIMEOUT_CAP_MS, scaled)

    @staticmethod
    def _looks_warning_like_notice(text: str) -> bool:
        """Best-effort classifier for untagged warning/error notices."""
        lowered = f" {str(text or '').strip().lower()} "
        markers = (
            " warning",
            " error",
            " failed",
            " failure",
            " denied",
            " cannot ",
            " could not ",
            " missing ",
            " unavailable",
            " permission",
        )
        return any(marker in lowered for marker in markers)

    def _layout_action_buttons(self) -> None:
        """Lay out static notice action buttons."""
        self._action_rects = []
        if not self._notice_actions:
            return
        labels = [label for label, _callback in self._notice_actions]
        widths = [max(70, self._fm.horizontalAdvance(label) + 24) for label in labels]
        total_w = sum(widths) + _ACTION_GAP * max(0, len(widths) - 1)
        x = max(_PAD, self._bubble_w - _PAD - total_w)
        y = self._bubble_h - _PAD - _ACTION_H
        for width in widths:
            self._action_rects.append(QRect(x, y, width, _ACTION_H))
            x += width + _ACTION_GAP

    def _current_reveal_wpm(self) -> int:
        """Handle current reveal wpm for speech bubble."""
        fallback = 480 if self._speed_boosting else 170
        setting = "BUBBLE_HOLD_REVEAL_WPM" if self._speed_boosting else "BUBBLE_REVEAL_WPM"
        try:
            return max(1, int(getattr(config, setting, fallback)))
        except (TypeError, ValueError, OverflowError):
            return fallback

    @staticmethod
    def _hide_delay_ms() -> int:
        """Hide delay ms."""
        return max(500, int(getattr(config, "BUBBLE_HIDE_DELAY_MS", _HIDE_DELAY)))

    @staticmethod
    def _bubble_scroll_enabled() -> bool:
        """Whether wheel scrolling inside the bubble is enabled."""
        return bool(getattr(config, "BUBBLE_SCROLL_ENABLED", True))

    @staticmethod
    def _bubble_scroll_snap_enabled() -> bool:
        """Whether manual bubble scroll snaps back to the live highlight."""
        return bool(getattr(config, "BUBBLE_SCROLL_SNAP_ENABLED", True))

    @staticmethod
    def _bubble_scroll_snap_delay_ms() -> int:
        """Delay before snapping manual scroll back to the current highlight."""
        return max(0, int(getattr(config, "BUBBLE_SCROLL_SNAP_DELAY_MS", 2500)))

    def _current_tts_rate(self) -> float:
        """Handle current TTS rate for speech bubble."""
        if self._speed_boosting:
            rate = getattr(config, "TTS_HOLD_PLAYBACK_RATE", 1.35)
        else:
            rate = getattr(config, "TTS_PLAYBACK_RATE", 1.0)
        return max(0.25, min(4.0, float(rate)))

    def _apply_reveal_speed(self):
        """Apply reveal speed."""
        self._reveal_timer.setInterval(max(1, int(60_000 / self._current_reveal_wpm())))

    def _start_hide_timer(self, delay_ms: int | None = None, *, extra_ms: int = 0) -> None:
        """Start hide timer."""
        self._hiding_reply = delay_ms is None
        interval = max(1, int(self._hide_delay_ms() if delay_ms is None else delay_ms) + int(extra_ms))
        self._hide_timer.setInterval(interval)
        if self._user_engaged:
            self._auto_hide_pending_ms = None
            self._hide_timer.stop()
            return
        if self._auto_hide_holds > 0:
            self._auto_hide_pending_ms = interval
            self._hide_timer.stop()
            return
        self._auto_hide_pending_ms = None
        self._hide_timer.start()
        self._hide_timer_elapsed.restart()

    def _pause_auto_hide(self) -> None:
        """Hold the auto-hide timer while the user is interacting with the bubble."""
        self._auto_hide_holds += 1
        if self._hide_timer.isActive():
            elapsed = self._hide_timer_elapsed.elapsed() if self._hide_timer_elapsed.isValid() else 0
            remaining = max(1, int(self._hide_timer.interval()) - int(elapsed))
            self._auto_hide_pending_ms = max(_AUTO_HIDE_RESUME_MIN_MS, remaining)
            self._hide_timer.stop()

    def _resume_auto_hide(self) -> None:
        """Resume a held auto-hide timer after interaction ends."""
        if self._auto_hide_holds <= 0:
            return
        self._auto_hide_holds -= 1
        if self._user_engaged:
            self._auto_hide_pending_ms = None
            self._hide_timer.stop()
            return
        if self._auto_hide_holds > 0 or self._auto_hide_pending_ms is None:
            return
        self._hide_timer.setInterval(max(1, int(self._auto_hide_pending_ms)))
        self._auto_hide_pending_ms = None
        self._hide_timer.start()
        self._hide_timer_elapsed.restart()

    def _mark_user_engaged(self) -> None:
        """Disable auto-hide after a deliberate click or wheel interaction."""
        self._user_engaged = True
        self._auto_hide_pending_ms = None
        self._hide_timer.stop()

    def _reset_user_engagement(self) -> None:
        """Allow auto-hide again when a new bubble session begins."""
        self._user_engaged = False

    def _set_speed_boost(self, enabled: bool):
        """Set speed boost."""
        if self._speed_boosting == enabled:
            return
        self._speed_boosting = enabled
        self._apply_reveal_speed()
        if self._speed_callback:
            self._invoke_runtime_callback("speed", self._speed_callback, enabled)

    def _clear_image(self) -> None:
        """Remove any generated-image thumbnail from the bubble."""
        if not hasattr(self, "_image_label"):
            return
        self._image_pixmap = QPixmap()
        self._image_pixmaps = []
        self._image_index = 0
        self._image_label.clear()
        self._image_label.hide()
        for control in (self._image_previous, self._image_counter, self._image_next):
            control.hide()

    def _layout_image(self) -> None:
        """Scale and place the image without allowing it to overflow the screen."""
        if not hasattr(self, "_image_label") or self._image_pixmap.isNull():
            return
        try:
            screen_h = QApplication.primaryScreen().availableGeometry().height()
            max_h = max(120, min(_IMAGE_MAX_HEIGHT, int(screen_h * _IMAGE_SCREEN_FRACTION)))
        except Exception:
            max_h = _IMAGE_MAX_HEIGHT
        max_w = max(1, self._text_w)
        thumbnail = self._image_pixmap.scaled(
            max_w,
            max_h,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        has_text = bool(self._thinking or self._all_line_segments or self._line_segments)
        text_body_h = self._base_bubble_h() if has_text else 0
        image_y = text_body_h if has_text else _PAD
        multiple = len(self._image_pixmaps) > 1
        color = _css_color(self._text_color)
        self._image_counter.setStyleSheet(f"color: {color}; background: transparent;")
        for button in (self._image_previous, self._image_next):
            button.setStyleSheet(
                f"QPushButton {{ color: {color}; background: transparent; border: none; font-size: 18px; }}"
                "QPushButton:hover { background: rgb(128, 128, 128); border-radius: 5px; }"
            )
        nav_h = 28 if multiple else 0
        self._bubble_h = image_y + thumbnail.height() + nav_h + _PAD
        self.setFixedSize(self._bubble_w + _TAIL_W, self._bubble_h)
        image_x = _PAD + max(0, (max_w - thumbnail.width()) // 2)
        self._image_label.setGeometry(image_x, image_y, thumbnail.width(), thumbnail.height())
        self._image_label.setPixmap(thumbnail)
        self._image_label.show()
        self._image_label.raise_()
        nav_y = image_y + thumbnail.height()
        self._image_previous.setGeometry(_PAD, nav_y, 32, 26)
        self._image_next.setGeometry(_PAD + max_w - 32, nav_y, 32, 26)
        self._image_counter.setGeometry(_PAD + 32, nav_y, max(1, max_w - 64), 26)
        self._image_counter.setText(f"{self._image_index + 1} / {len(self._image_pixmaps)}")
        for control in (self._image_previous, self._image_counter, self._image_next):
            control.setVisible(multiple)
            control.raise_()
        self._sync_text_view_geometry()

    def _sync_text_view_geometry(self) -> None:
        """Keep the selectable text view inside the bubble's content rectangle."""
        if not hasattr(self, "_text_view"):
            return
        body_h = max(1, self._bubble_h - self._notice_action_extra_h())
        # The body height intentionally omits the final inter-line gap.  The
        # QTextBrowser still needs a full line box for its last row, otherwise
        # its invisible viewport edge clips the bottom few pixels of glyphs.
        height = max(1, min(body_h - _PAD * 2 + _LINE_GAP, self._line_h * self._visible_line_count()))
        self._text_view.setGeometry(_PAD, _PAD, max(1, self._text_w), height)

    def _sync_text_view(self) -> None:
        """Refresh selectable text without giving it ownership of shell controls."""
        if not hasattr(self, "_text_view"):
            return
        self._sync_text_view_geometry()
        document_lines = self._all_line_segments or self._line_segments
        if self._thinking or not document_lines:
            self._text_view.clear()
            self._text_view.set_annotation_tooltips([])
            self._text_view.hide()
            return
        cursor = self._text_view.textCursor()
        had_selection = cursor.hasSelection()
        old_anchor = cursor.anchor()
        old_position = cursor.position()
        old_selected_text = cursor.selectedText().replace("\u2029", "\n")
        old_plain_text = self._text_view.toPlainText()
        old_scroll = self._text_view.verticalScrollBar().value()
        self._text_view.setStyleSheet(
            "QTextBrowser {"
            " background: transparent;"
            " border: none;"
            " padding: 0;"
            f" color: {_css_color(self._text_color)};"
            f" font-family: {html.escape(self._font.family(), quote=True)};"
            f" font-size: {self._font.pointSize()}pt;"
            "}"
            f"QTextBrowser::selection {{ background: {_css_color(self._read_word_color)}; color: white; }}"
        )
        self._text_view.setHtml(self._line_segments_html(document_lines))
        self._text_view.set_annotation_tooltips(self._text_view_tooltips)
        if had_selection:
            self._restore_text_selection(
                old_anchor,
                old_position,
                old_selected_text,
                old_plain_text,
                old_scroll,
            )
        else:
            self._scroll_text_view_to_visible_start()
        self._text_view.show()
        self._text_view.raise_()

    def _line_segments_html(self, lines: list[list[tuple[str, bool, int | None, bool, bool]]] | None = None) -> str:
        """Render line segments as safe HTML for the selectable text layer."""
        if lines is None:
            lines = self._all_line_segments or self._line_segments
        if not lines and self._lines:
            lines = [[(line, False, None, False, False)] for line in self._lines]
        html_lines: list[str] = []
        tooltip_annotations: list[TextAnnotation] = []
        reply_offset = 0
        doc_offset = 0
        highlight_end = self._visible_highlight_end(lines)
        for line_idx, line in enumerate(lines):
            parts: list[str] = []
            for idx, (word, bold, word_idx, is_thought, space_before) in enumerate(line):
                if idx and space_before:
                    parts.append(" ")
                    doc_offset += 1
                    if not is_thought:
                        reply_offset += 1
                is_read = (
                    not is_thought
                    and word_idx is not None
                    and word_idx >= self._highlight_index_offset
                    and word_idx < highlight_end
                )
                color = (
                    self._thought_color
                    if is_thought
                    else self._read_word_color
                    if self._listening or is_read
                    else self._text_color
                )
                styles = [f"color:{_css_color(color)}"]
                if bold and not is_thought:
                    styles.append("font-weight:700")
                math_render = self._math_renders.get(word)
                if math_render is not None:
                    expression, display, source_text = math_render
                    rendered = render_latex_image(
                        expression,
                        size=self._math_font_size(display),
                        color=_css_color(color),
                        inline=not display,
                    )
                    if rendered is not None:
                        parts.append(rendered.image_html(max_width=self._text_w))
                        doc_offset += 1
                        if not is_thought:
                            reply_offset += len(source_text)
                        continue
                if is_thought:
                    parts.append(self._styled_text_span(word, styles))
                    doc_offset += len(word)
                else:
                    start = reply_offset
                    end = start + len(word)
                    tooltip_annotations.extend(self._tooltip_annotations_for_word(start, end, doc_offset))
                    parts.append(self._styled_text_span(word, styles, start=start, end=end))
                    reply_offset = end
                    doc_offset += len(word)
            line_html = "".join(parts)
            if len(line) == 1:
                only_math = self._math_renders.get(line[0][0])
                if only_math is not None and only_math[1]:
                    line_html = f'<div align="center">{line_html}</div>'
            html_lines.append(line_html)
            if line_idx < len(lines) - 1:
                doc_offset += 1
        self._text_view_tooltips = tooltip_annotations
        return (
            "<html><body "
            f"style='margin:0; padding:0; background:transparent; white-space:pre; line-height:{self._line_h}px;'>"
            + "<br>".join(html_lines)
            + "</body></html>"
        )

    def _visible_highlight_end(
        self,
        lines: list[list[tuple[str, bool, int | None, bool, bool]]],
    ) -> int:
        """Map raw reveal progress onto the visible reply-word indexes.

        Bubble-only formatting can change the number of visible units without
        changing the streamed/TTS units.  Compact Markdown tables are the main
        example: decorative separators and split cells can create more visible
        units than the raw pipe-delimited source.  Scale only the presentation
        boundary so the final raw unit always reaches the final visible word;
        callbacks and timestamp accounting keep their original raw counts.
        """
        start = max(0, self._highlight_index_offset)
        revealed = max(0, self._revealed_count)
        pending_total = len(self._pending_words)
        if revealed <= 0 or pending_total <= 0:
            return start

        reply_indexes = [
            word_idx
            for line in lines
            for _word, _bold, word_idx, is_thought, _space_before in line
            if not is_thought and word_idx is not None and word_idx >= start
        ]
        if not reply_indexes:
            return start

        visible_total = max(reply_indexes) - start + 1
        if revealed >= pending_total:
            visible_revealed = visible_total
        else:
            # Keep the first tick at one visible unit, then distribute any
            # formatting-created units across the remaining raw progress.
            visible_revealed = 1 + (revealed - 1) * visible_total // pending_total
        return start + min(visible_total, visible_revealed)

    def _set_reply_annotations(self, annotations: object, *, base_offset: int, text: str) -> None:
        """Store sanitized addon annotations for rendered reply text."""
        normalized = normalize_range_annotations(annotations, text, surface="reply")
        if base_offset <= 0:
            self._reply_annotations = normalized
            return
        rebased: list[TextAnnotation] = list(self._reply_annotations)
        for item in normalized:
            rebased.append(
                TextAnnotation(
                    start=item.start + base_offset,
                    end=item.end + base_offset,
                    tag=item.tag,
                    style=item.style,
                    tooltip=item.tooltip,
                    source=item.source,
                    id=item.id,
                    surface=item.surface,
                    message_id=item.message_id,
                    conversation_id=item.conversation_id,
                    action=item.action,
                )
            )
        self._reply_annotations = rebased

    def _styled_text_span(
        self,
        text: str,
        styles: list[str],
        *,
        start: int | None = None,
        end: int | None = None,
    ) -> str:
        """Render one text unit with base bubble styles and optional addon annotation styles."""
        if start is None or end is None or not self._reply_annotations:
            style = html.escape("; ".join(styles), quote=True)
            return f'<span style="{style}">{html.escape(text)}</span>'
        clipped = annotations_for_subrange(self._reply_annotations, start, end)
        if not clipped:
            style = html.escape("; ".join(styles), quote=True)
            return f'<span style="{style}">{html.escape(text)}</span>'
        parts: list[str] = []
        for item in compose_annotated_slices(text, clipped):
            item_styles = list(styles)
            if item.annotation is not None:
                if item.annotation.style:
                    item_styles.append(item.annotation.style)
            style = html.escape("; ".join(s for s in item_styles if s), quote=True)
            tag = item.annotation.tag if item.annotation is not None else "span"
            parts.append(f'<{tag} style="{style}">{html.escape(item.text)}</{tag}>')
        return "".join(parts)

    def _tooltip_annotations_for_word(self, start: int, end: int, doc_start: int) -> list[TextAnnotation]:
        """Return tooltip annotations re-based to the selectable document text."""
        out: list[TextAnnotation] = []
        for item in annotations_for_subrange(self._reply_annotations, start, end):
            if not item.tooltip:
                continue
            out.append(
                TextAnnotation(
                    start=doc_start + item.start,
                    end=doc_start + item.end,
                    tag=item.tag,
                    style=item.style,
                    tooltip=item.tooltip,
                    source=item.source,
                    id=item.id,
                    surface=item.surface,
                    message_id=item.message_id,
                    conversation_id=item.conversation_id,
                    action=item.action,
                )
            )
        return out

    def _scroll_text_view_to_visible_start(self) -> None:
        """Align the document viewport with the bubble's current visible line."""
        if not hasattr(self, "_text_view"):
            return
        self._text_view.verticalScrollBar().setValue(max(0, self._visible_start_line * self._line_h))

    def _restore_text_selection(
        self,
        old_anchor: int,
        old_position: int,
        old_selected_text: str,
        old_plain_text: str,
        old_scroll: int,
    ) -> None:
        """Keep a user selection alive across style/highlight refreshes."""
        doc = self._text_view.document()
        new_plain_text = self._text_view.toPlainText()
        cursor = QTextCursor(doc)
        restored = False
        if old_plain_text == new_plain_text:
            max_pos = max(0, len(new_plain_text))
            cursor.setPosition(max(0, min(max_pos, old_anchor)))
            cursor.setPosition(max(0, min(max_pos, old_position)), QTextCursor.MoveMode.KeepAnchor)
            restored = True
        elif old_selected_text:
            start = new_plain_text.find(old_selected_text)
            if start >= 0:
                cursor.setPosition(start)
                cursor.setPosition(start + len(old_selected_text), QTextCursor.MoveMode.KeepAnchor)
                restored = True
        if restored:
            self._text_view.setTextCursor(cursor)
            self._text_view.verticalScrollBar().setValue(old_scroll)
        else:
            self._scroll_text_view_to_visible_start()

    def _visible_plain_text(self) -> str:
        """Return the plain text currently visible in the bubble."""
        return "\n".join(self._lines).strip()

    def _text_view_clicked(self) -> None:
        """Mirror the old bubble click behavior for simple text-area clicks."""
        if self._click_callback and self._can_open_chat_from_click():
            self._invoke_runtime_callback("click", self._click_callback)

    def _text_context_actions(self, selected_text: str, full_text: str) -> list[dict]:
        """Return addon-provided actions for selected bubble text."""
        if not selected_text.strip():
            return []
        try:
            from core.addon_manager import get_manager

            manager = get_manager()
            if not hasattr(manager, "get_text_context_actions"):
                return []
            return manager.get_text_context_actions(
                {
                    "selected_text": selected_text,
                    "text": full_text,
                    "surface": "reply",
                    "role": "assistant",
                }
            )
        except Exception:
            pass
        try:
            from addons.ui_lab import get_text_context_actions

            return list(
                get_text_context_actions(
                    {
                        "selected_text": selected_text,
                        "text": full_text,
                        "surface": "reply",
                        "role": "assistant",
                    }
                )
                or []
            )
        except Exception:
            return []

    def _edit_ui_lab_label(self, selected_text: str) -> None:
        """Open the UI Lab label editor for selected bubble text."""
        try:
            from ui.ui_lab_label_editor import edit_label

            if edit_label(selected_text, self):
                self._refresh_ui_lab_annotations()
        except Exception:
            return

    def _delete_ui_lab_label(self, selected_text: str) -> None:
        """Delete a UI Lab label rule for selected bubble text."""
        try:
            from ui.ui_lab_label_editor import delete_label

            if delete_label(selected_text, self):
                self._refresh_ui_lab_annotations()
        except Exception:
            return

    def _refresh_ui_lab_annotations(self) -> None:
        """Refresh bubble annotations from saved UI Lab labels."""
        try:
            from addons.ui_lab import labels

            self._set_reply_annotations(
                labels.annotations_for_text(self._full_text, surface="reply"),
                base_offset=0,
                text=self._full_text,
            )
            self._sync_text_view()
            self.update()
        except Exception:
            return

    def _reveal_next_word(self):
        # WPM fallback tick. _advance_highlight() also starts the hide countdown
        # once the reveal drains while _finishing, so we don't duplicate it here.
        """Handle reveal next word for speech bubble."""
        if self._revealed_count < len(self._pending_words):
            self._advance_highlight()
        # Timer keeps running until finish() is called (which sets _finishing)

    def _math_font_size(self, display: bool) -> float:
        """Return an SVG math size matched to the configured bubble font."""
        scale = 1.45 if display else 1.30
        return max(12.0, self._font.pointSizeF() * scale)

    def _math_display_size(self, token: str) -> tuple[int, int]:
        """Return a math image's width and height after bubble-width scaling."""
        expression, display, _source_text = self._math_renders[token]
        rendered = render_latex_image(
            expression,
            size=self._math_font_size(display),
            color=_css_color(self._text_color),
            inline=not display,
        )
        if rendered is None:
            return self._fm.horizontalAdvance(latex_expression_to_plain(expression)), self._fm.height()
        scale = min(1.0, self._text_w / max(1.0, rendered.width))
        return max(1, round(rendered.width * scale)), max(1, round(rendered.height * scale))

    def _rewrap(self):
        """Word-wrap _full_text and update the visible window."""
        # Expand each whitespace word into breakable units. CJK text has no
        # spaces, so each CJK character is its own unit (Latin runs stay whole),
        # letting the wrap break mid-"word". space_before marks the first unit of
        # a source word so spacing and the read-highlight index stay correct.
        words: list[tuple[str, bool, int | None, bool, bool]] = []
        self._math_renders = {}
        reply_idx = 0
        display_segments = list(self._display_segments)
        if not display_segments:
            if self._thought_text:
                display_segments.append((self._thought_text, True))
            if self._full_text:
                display_segments.append((self._full_text, False))
        previous_kind: bool | None = None
        for text, is_thought in display_segments:
            if getattr(self, "_literal_notice", False):
                segment_words = [
                    (match.group(2), False, bool(match.group(1)))
                    for match in re.finditer(r"([^\S\n]*)(\n|[^\s]+)", text)
                ]
            else:
                segment_words = self._markdown_words(text)
            if previous_kind is None:
                while segment_words and segment_words[0][0] == "\n":
                    segment_words.pop(0)
            elif previous_kind != is_thought:
                # A type transition is one visual line break. Collapse protocol
                # padding around the boundary so it never creates blank rows.
                while words and words[-1][0] == "\n":
                    words.pop()
                while segment_words and segment_words[0][0] == "\n":
                    segment_words.pop(0)
            if not segment_words:
                continue
            for word, bold, source_space_before in segment_words:
                if word == "\n":
                    words.append((word, bold, None, is_thought, False))
                    continue
                if word in self._math_renders:
                    words.append((word, bold, None if is_thought else reply_idx, is_thought, source_space_before))
                    if not is_thought:
                        reply_idx += 1
                    continue
                if is_thought:
                    for u_i, unit in enumerate(self._wrap_units(word)):
                        words.append((unit, bold, None, True, source_space_before and u_i == 0))
                    continue
                reveal_units = self._reveal_units(word) or [word]
                for reveal_i, reveal_unit in enumerate(reveal_units):
                    for u_i, unit in enumerate(self._wrap_units(reveal_unit)):
                        words.append(
                            (
                                unit,
                                bold,
                                reply_idx,
                                False,
                                source_space_before and reveal_i == 0 and u_i == 0,
                            )
                        )
                    reply_idx += 1
            previous_kind = is_thought

        base_line_h = self._fm.height() + _LINE_GAP
        math_heights = [self._math_display_size(word)[1] for word, _bold, _idx, _thought, _space in words
                        if word in self._math_renders]
        desired_line_h = max([base_line_h, *(height + _LINE_GAP for height in math_heights)])
        if desired_line_h != self._line_h:
            self._line_h = desired_line_h
            visible_lines = self._visible_line_count()
            self._bubble_h = self._bubble_body_h_for_lines(visible_lines) + self._notice_action_extra_h()
            self.setFixedSize(self._bubble_w + _TAIL_W, self._bubble_h)
            self._sync_text_view_geometry()
        lines: list[list[tuple[str, bool, int | None, bool, bool]]] = []
        current: list[tuple[str, bool, int | None, bool, bool]] = []
        current_w = 0
        prev_is_thought: bool | None = None
        for word, bold, reply_idx, is_thought, space_before in words:
            if word == "\n":
                lines.append(current)
                current = []
                current_w = 0
                prev_is_thought = is_thought
                continue
            fm = self._bold_fm if bold else self._fm
            word_w = self._math_display_size(word)[0] if word in self._math_renders else fm.horizontalAdvance(word)
            # Keep thought/tool activity in arrival order, separated from reply
            # blocks on either side instead of hoisting all gray text to the top.
            force_break = (
                bool(current)
                and prev_is_thought is not None
                and prev_is_thought != is_thought
            )
            extra_space = self._space_w if (current and space_before) else 0
            display_math = bool(word in self._math_renders and self._math_renders[word][1])
            if display_math and current:
                lines.append(current)
                current = []
                current_w = 0
                extra_space = 0
                force_break = False
            if force_break or (current and current_w + extra_space + word_w > self._text_w):
                lines.append(current)
                current = [(word, bold, reply_idx, is_thought, space_before)]
                current_w = word_w
            else:
                current.append((word, bold, reply_idx, is_thought, space_before))
                current_w += extra_space + word_w
            if display_math:
                lines.append(current)
                current = []
                current_w = 0
            prev_is_thought = is_thought
        if current:
            lines.append(current)
        self._all_line_segments = lines
        self._apply_visible_lines()

    def _visible_line_count(self) -> int:
        """Return the configured number of visible bubble lines."""
        if self._static_text_visible_lines is not None:
            return max(1, int(self._static_text_visible_lines))
        return self._configured_visible_lines()

    @staticmethod
    def _configured_visible_lines() -> int:
        """Return the normal configured bubble line count."""
        return max(1, int(getattr(config, "BUBBLE_LINES", 1)))

    def _highlight_start_line(self, lines: list[list[tuple[str, bool, int | None, bool, bool]]]) -> int:
        """Center the last highlighted word in the visible line window."""
        visible_lines = self._visible_line_count()
        if not lines:
            return 0
        if self._revealed_count <= 0:
            return 0

        reply_indexes = [
            reply_idx
            for line in lines
            for _word, _bold, reply_idx, is_thought, _sb in line
            if not is_thought and reply_idx is not None
        ]
        if not reply_indexes:
            return max(0, len(lines) - visible_lines)

        target_idx = min(self._visible_highlight_end(lines) - 1, max(reply_indexes))
        target_line = 0
        for line_idx, line in enumerate(lines):
            if any(reply_idx == target_idx for _word, _bold, reply_idx, _is_thought, _sb in line):
                target_line = line_idx
                break
        max_start = max(0, len(lines) - visible_lines)
        return max(0, min(max_start, target_line - visible_lines // 2))

    def _apply_visible_lines(self) -> None:
        """Apply either manual scroll or highlight-follow to visible lines."""
        visible_lines = self._visible_line_count()
        lines = self._all_line_segments
        if not lines:
            visible: list[list[tuple[str, bool, int | None, bool, bool]]] = []
            start_line = 0
        else:
            max_start = max(0, len(lines) - visible_lines)
            if self._manual_scroll_start is None or not self._bubble_scroll_enabled():
                if not self._bubble_scroll_enabled():
                    self._manual_scroll_start = None
                if self._static_text_top_anchor:
                    start_line = 0
                elif self._should_follow_latest_stream_text(lines):
                    start_line = max_start
                else:
                    start_line = self._highlight_start_line(lines)
            else:
                start_line = max(0, min(max_start, self._manual_scroll_start))
                self._manual_scroll_start = start_line
            visible = lines[start_line:start_line + visible_lines]
        self._visible_start_line = start_line
        self._line_segments = visible
        self._lines = [self._join_units(line) for line in visible]
        self._sync_text_view()

    def _should_follow_latest_stream_text(self, lines: list) -> bool:
        """Follow streamed text only until a read-position highlight exists."""
        if (
            self._audio_started
            or self._speech_tracking_pending
            or self._timestamp_mode
            or self._revealed_count > 0
            or self._manual_scroll_start is not None
        ):
            return False
        if self._reply_chunk_count <= 1:
            return False
        return len(lines) > self._visible_line_count()

    def _schedule_scroll_snap(self) -> None:
        """Schedule snap-back after manual wheel scrolling."""
        self._scroll_snap_timer.stop()
        if not self._bubble_scroll_snap_enabled() or not self._is_speaking():
            return
        delay_ms = self._bubble_scroll_snap_delay_ms()
        if delay_ms <= 0:
            self._snap_scroll_to_highlight()
        else:
            self._scroll_snap_timer.start(delay_ms)

    def _snap_scroll_to_highlight(self) -> None:
        """Return the visible window to the current highlighted word."""
        if not self._is_speaking():
            return
        self._manual_scroll_start = None
        self._apply_visible_lines()
        self.update()

    def _is_speaking(self) -> bool:
        """True while the bubble is still advancing spoken/read highlights."""
        if self._thinking or self._transcript_preview:
            return False
        if self._revealed_count < len(self._pending_words):
            return True
        return self._finishing or self._reveal_mode or self._timestamp_mode

    @staticmethod
    def _is_cjk(ch: str) -> bool:
        """True for characters that aren't separated by spaces (CJK / kana /
        fullwidth), so the wrapper can break between them."""
        if not ch:
            return False
        o = ord(ch[0])
        return (
            0x3000 <= o <= 0x303F   # CJK symbols & punctuation
            or 0x3040 <= o <= 0x30FF  # hiragana / katakana
            or 0x3400 <= o <= 0x4DBF  # CJK ext. A
            or 0x4E00 <= o <= 0x9FFF  # CJK unified ideographs
            or 0xF900 <= o <= 0xFAFF  # CJK compat ideographs
            or 0xFF00 <= o <= 0xFFEF  # fullwidth / halfwidth forms
        )

    @classmethod
    def _wrap_units(cls, word: str) -> list[str]:
        """Split a whitespace-delimited word into breakable units: each CJK
        character on its own, maximal Latin runs kept whole."""
        units: list[str] = []
        run = ""
        for ch in word:
            if cls._is_cjk(ch):
                if run:
                    units.extend(cls._latin_wrap_units(run))
                    run = ""
                units.append(ch)
            elif ch in "\\/":
                run += ch
                units.extend(cls._latin_wrap_units(run))
                run = ""
            else:
                run += ch
        if run:
            units.extend(cls._latin_wrap_units(run))
        return units or [word]

    @classmethod
    def _reveal_units(cls, text: str) -> list[str]:
        """Split stream text into units that should advance one highlight tick."""
        units: list[str] = []
        run = ""
        for ch in text:
            if ch.isspace():
                if run:
                    units.append(run)
                    run = ""
                continue
            if cls._is_cjk(ch):
                if run:
                    units.append(run)
                    run = ""
                units.append(ch)
            else:
                run += ch
        if run:
            units.append(run)
        return units

    @classmethod
    def _join_reveal_units(cls, units: list[str]) -> str:
        """Join reveal units without adding spaces inside CJK text."""
        out = ""
        prev = ""
        for unit in units:
            if not unit:
                continue
            if out and cls._space_between_reveal_units(prev, unit):
                out += " "
            out += unit
            prev = unit
        return out

    @classmethod
    def _space_between_reveal_units(cls, left: str, right: str) -> bool:
        if not left or not right:
            return False
        return not cls._is_cjk(left[-1]) and not cls._is_cjk(right[0])

    @staticmethod
    def _latin_wrap_units(text: str) -> list[str]:
        """Keep ordinary words intact, but make long paths breakable."""
        if len(text) <= 28:
            return [text]
        return [text[i:i + 28] for i in range(0, len(text), 28)]

    def _join_units(self, line) -> str:
        """Render a wrapped line back to text, inserting a space only where a
        source-word boundary was (never between CJK characters)."""
        out = ""
        for i, (word, _bold, _idx, _is_thought, space_before) in enumerate(line):
            if i and space_before:
                out += " "
            math_render = self._math_renders.get(word)
            out += latex_expression_to_plain(math_render[0]) if math_render else word
        return out

    def _markdown_words(self, text: str) -> list[tuple[str, bool, bool]]:
        """Tokenize bubble Markdown while preserving typeset math objects."""
        text = _compact_markdown_tables(text)
        math_by_start = {span.start: span for span in iter_math_spans(text)}
        words: list[tuple[str, bool, bool]] = []
        bold = False
        buf = ""
        pending_space = False
        buf_space_before = False

        def flush_buffer() -> None:
            nonlocal buf, buf_space_before
            if buf:
                words.append((buf, bold, buf_space_before))
            buf = ""
            buf_space_before = False

        i = 0
        while i < len(text):
            if text.startswith("**", i) or text.startswith("__", i):
                flush_buffer()
                bold = not bold
                i += 2
                continue
            math_span = math_by_start.get(i)
            if math_span is not None:
                flush_buffer()
                token_index = len(self._math_renders)
                token = chr(0xE000 + token_index) if token_index < 0x1900 else "￼"
                source_text = text[math_span.start:math_span.end]
                self._math_renders[token] = (math_span.expression, math_span.display, source_text)
                words.append((token, bold, pending_space))
                pending_space = False
                i = math_span.end
                continue
            ch = text[i]
            if ch in "\r\n":
                flush_buffer()
                if ch == "\r" and i + 1 < len(text) and text[i + 1] == "\n":
                    i += 1
                words.append(("\n", bold, False))
                pending_space = False
            elif ch.isspace():
                flush_buffer()
                pending_space = True
            else:
                if not buf:
                    buf_space_before = pending_space
                    pending_space = False
                buf += ch
            i += 1
        flush_buffer()
        return words

    # ------------------------------------------------------------------
    # Paint
    # ------------------------------------------------------------------

    def paintEvent(self, _event):
        """Paint event."""
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Build path: rounded rect body + tail triangle on the right
        path = QPainterPath()
        path.addRoundedRect(0, 0, self._bubble_w, self._bubble_h, _RADIUS, _RADIUS)
        mid_y = self._bubble_h // 2
        path.moveTo(self._bubble_w,            mid_y - _TAIL_H // 2)
        path.lineTo(self._bubble_w + _TAIL_W,  mid_y)
        path.lineTo(self._bubble_w,            mid_y + _TAIL_H // 2)
        path.closeSubpath()

        p.setBrush(QBrush(self._bubble_color))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawPath(path)

        close_rect = self._close_rect()
        if self._close_hover or self._close_pressed:
            hover_color = QColor(255, 255, 255, 24 if not self._close_pressed else 40)
            p.setBrush(QBrush(hover_color))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(close_rect, 6, 6)
        close_pen = QColor(205, 205, 220, 220 if self._close_hover else 150)
        p.setPen(QPen(close_pen, 1.7))
        pad = 5
        p.drawLine(
            close_rect.left() + pad,
            close_rect.top() + pad,
            close_rect.right() - pad,
            close_rect.bottom() - pad,
        )
        p.drawLine(
            close_rect.right() - pad,
            close_rect.top() + pad,
            close_rect.left() + pad,
            close_rect.bottom() - pad,
        )

        if self._fast_forward_enabled():
            rect = self._fast_forward_rect()
            pressed = self._fast_forward_pressed
            hovered = self._fast_forward_hover
            bg, border, text = self._fast_forward_colors(pressed=pressed, hovered=hovered)
            p.setBrush(QBrush(bg))
            p.setPen(QPen(border, 1))
            p.drawRoundedRect(rect, 6, 6)
            p.setFont(self._bold_font)
            p.setPen(QPen(text))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, ">>")

        if self._expand_enabled():
            rect = self._expand_rect()
            bg, border, icon = self._fast_forward_colors(
                pressed=self._expand_pressed,
                hovered=self._expand_hover,
            )
            p.setBrush(QBrush(bg))
            p.setPen(QPen(border, 1))
            p.drawRoundedRect(rect, 6, 6)
            p.setPen(QPen(icon, 1.5))
            inset = 4
            arm = 4
            left, top = rect.left() + inset, rect.top() + inset
            right, bottom = rect.right() - inset, rect.bottom() - inset
            p.drawLine(left, top + arm, left, top)
            p.drawLine(left, top, left + arm, top)
            p.drawLine(right - arm, top, right, top)
            p.drawLine(right, top, right, top + arm)
            p.drawLine(left, bottom - arm, left, bottom)
            p.drawLine(left, bottom, left + arm, bottom)
            p.drawLine(right - arm, bottom, right, bottom)
            p.drawLine(right, bottom - arm, right, bottom)

        # Content
        p.setFont(self._font)
        if self._thinking:
            dots = "●" * self._dot_count + "○" * (3 - self._dot_count)
            p.setPen(QPen(_DOTS_COLOR))
            p.drawText(0, 0, self._bubble_w, self._bubble_h,
                       Qt.AlignmentFlag.AlignCenter, dots)
        if self._notice_actions:
            p.setFont(self._font)
            for idx, (label, _callback) in enumerate(self._notice_actions):
                if idx >= len(self._action_rects):
                    continue
                rect = self._action_rects[idx]
                pressed = idx == self._action_pressed
                hovered = idx == self._action_hover
                bg = QColor(77, 163, 255, 230 if not pressed else 255)
                if hovered and not pressed:
                    bg = QColor(99, 179, 255, 240)
                p.setBrush(QBrush(bg))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawRoundedRect(rect, 6, 6)
                p.setPen(QPen(QColor(255, 255, 255)))
                p.drawText(
                    rect,
                    Qt.AlignmentFlag.AlignCenter,
                    label,
                )

        p.end()
