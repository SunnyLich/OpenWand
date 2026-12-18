"""
ui/agent_task_mockup.py - Mockup for starting a scoped agent task.

This module is intentionally self-contained.  It defines the tray-menu action
and a dialog for collecting everything an autonomous agent runner would need,
without wiring it into the current app runtime yet.

Future tray integration in ui/overlay.py would look like:

    from ui.agent.task_window import make_agent_task_action
    menu.addAction(make_agent_task_action(self, parent=self))

The important design point is that ``scope_folder`` is validated and resolved
before a task spec is emitted.  A real runner should use this resolved path as
its filesystem sandbox root, not merely include it in the prompt.
"""
from __future__ import annotations

import html
import json
import math
import os
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from PySide6.QtCore import QPointF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QBrush, QColor, QDesktopServices, QFont, QPainterPath, QPen, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGraphicsEllipseItem,
    QGraphicsItemGroup,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsTextItem,
    QGraphicsView,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.agent.task_spec import (
    AgentCommunicationSpec,
    AgentRoleSpec,
    AgentTaskSpec,
    agent_task_spec_from_dict,
    continue_spec_from_run,
    default_agent_specs,
    default_communication_specs,
    default_generic_agent_name,
    is_role_template,
    localize_agent_spec_if_default,
    localize_communication_spec_if_default,
    resolve_scope_folder,
    retry_spec_from_run,
    role_label,
    role_responsibility,
)
from core.system.paths import AGENT_RUNS_DIR, DOLL_ASSETS_DIR
from ui.agent.activity_i18n import (
    translate_agent_activity_text,
    translate_agent_health_badge,
    translate_agent_health_detail,
    translate_agent_log_line,
    translate_agent_name,
    translate_agent_role,
    translate_agent_status,
)
from ui.agent.combo_helpers import (
    AGENT_PROVIDER_OPTIONS as _AGENT_PROVIDER_OPTIONS,
)
from ui.agent.combo_helpers import (
    AGENT_ROLE_OPTIONS as _AGENT_ROLE_OPTIONS,
)
from ui.agent.combo_helpers import (
    COMMUNICATION_PHASE_OPTIONS as _COMMUNICATION_PHASE_OPTIONS,
)
from ui.agent.combo_helpers import (
    MAP_AGENT_PROVIDER_OPTIONS as _MAP_AGENT_PROVIDER_OPTIONS,
)
from ui.agent.combo_helpers import (
    PERMISSION_OPTIONS as _PERMISSION_OPTIONS,
)
from ui.agent.combo_helpers import (
    REASONING_OPTIONS as _REASONING_OPTIONS,
)
from ui.agent.combo_helpers import (
    REPORT_OPTIONS as _REPORT_OPTIONS,
)
from ui.agent.combo_helpers import (
    SANDBOX_OPTIONS as _SANDBOX_OPTIONS,
)
from ui.agent.combo_helpers import (
    add_translated_combo_items as _add_translated_combo_items,
)
from ui.agent.combo_helpers import (
    combo_value as _combo_value,
)
from ui.agent.combo_helpers import (
    display_agent_name as _display_agent_name,
)
from ui.agent.combo_helpers import (
    display_phase as _display_phase,
)
from ui.agent.combo_helpers import (
    display_role as _display_role,
)
from ui.agent.combo_helpers import (
    set_combo_value as _set_combo_value,
)
from ui.agent.log_parser import parse_live_log_event
from ui.i18n import localize_widget_tree, t
from ui.openwand_icon import SpeakingRippleGraphicsItem
from ui.settings_panel.dialog import (
    _PROVIDER_LABELS,
    _PROVIDER_MODELS,
    _model_hint,
    _refresh_model_combo,
)
from ui.settings_panel.helpers import NoScrollCombo as _NoScrollCombo
from ui.settings_panel.helpers import parse_fallback_rows
from ui.shared.theme import is_dark_mode, theme_colors
from ui.shared.window_utils import enable_standard_window_controls, fit_window_to_screen

TaskSubmitCallback = Callable[["AgentTaskSpec"], None]
ApprovalNoticeCallback = Callable[[str, bool], None]
_agent_run_windows: list[AgentRunWindow] = []
_agent_task_dialogs: list[AgentTaskDialog] = []
_agent_history_windows: list[AgentRunHistoryWindow] = []
_diff_windows: list[DiffViewer] = []

_AGENT_APP_CONTEXT_MAX_CHARS = 12_000
_AGENT_APP_CONTEXT_TRUNCATED = "\n[Current application context truncated at 12,000 characters]"


def _capture_current_app_context() -> str:
    """Return bounded, redacted context from the topmost non-OpenWand application."""
    from core import context_fetcher
    from core.llm_clients.client import read_active_document_for_context_with_debug
    from core.privacy_redaction import redact_text

    window = context_fetcher.get_active_window_info(exclude_pids={os.getpid()})
    if not (window.title or window.process_name or window.url or window.hwnd):
        return ""

    active_window = asdict(window)
    document_text, _debug = read_active_document_for_context_with_debug(
        active_window=active_window,
    )
    if not document_text and (window.url or window.hwnd):
        document_text = context_fetcher.fetch_browser_content_for_window(
            url=window.url,
            hwnd=int(window.hwnd or 0),
        )

    lines = ["Current application:"]
    if window.title:
        lines.append(f"Title: {window.title}")
    if window.process_name:
        lines.append(f"Application: {window.process_name}")
    if window.url:
        lines.append(f"URL: {window.url}")
    if document_text:
        lines.extend(("", "Relevant content:", document_text))
    value = redact_text("\n".join(lines).strip())
    if len(value) <= _AGENT_APP_CONTEXT_MAX_CHARS:
        return value
    keep = max(0, _AGENT_APP_CONTEXT_MAX_CHARS - len(_AGENT_APP_CONTEXT_TRUNCATED))
    return value[:keep].rstrip() + _AGENT_APP_CONTEXT_TRUNCATED


def _configured_agent_provider_options() -> list[tuple[str, str]]:
    """Return providers that have a usable local connection configuration."""
    import config
    from core.auth import chatgpt as chatgpt_auth
    from core.auth import copilot_auth
    from core.custom_connections import route_id as custom_route_id
    from core.llm_clients.routes import api_key_for
    from core.ollama_manager import find_ollama_executable

    options: dict[str, str] = {}
    for provider in _PROVIDER_MODELS:
        if provider in {"chatgpt", "copilot", "ollama", "custom"}:
            continue
        try:
            configured = bool(api_key_for(provider))
        except Exception:
            configured = False
        if configured:
            alias = os.getenv(f"OPENWAND_CONNECTION_ALIAS_{provider.upper()}", "").strip()
            label = t(_PROVIDER_LABELS.get(provider, provider))
            options[provider] = f"{label} ({alias})" if alias else label

    try:
        if chatgpt_auth.get_tokens():
            options["chatgpt"] = t(_PROVIDER_LABELS["chatgpt"])
    except Exception:
        pass
    try:
        if copilot_auth.has_effective_token():
            options["copilot"] = t(_PROVIDER_LABELS["copilot"])
    except Exception:
        pass

    configured_routes = {
        str(getattr(config, "LLM_PROVIDER", "") or "").strip(),
        str(getattr(config, "VISION_LLM_PROVIDER", "") or "").strip(),
        str(getattr(config, "MEMORY_LLM_PROVIDER", "") or "").strip(),
    }
    for raw in (
        getattr(config, "LLM_FALLBACKS", ""),
        getattr(config, "VISION_LLM_FALLBACKS", ""),
        getattr(config, "MEMORY_LLM_FALLBACKS", ""),
    ):
        configured_routes.update(provider for provider, _model in parse_fallback_rows(str(raw or "")))

    try:
        ollama_ready = bool(
            "ollama" in configured_routes
            or os.getenv("OLLAMA_HOST", "").strip()
            or find_ollama_executable()
        )
    except Exception:
        ollama_ready = "ollama" in configured_routes
    if ollama_ready:
        options["ollama"] = t(_PROVIDER_LABELS["ollama"])

    for connection in list(getattr(config, "CUSTOM_CONNECTIONS", []) or []):
        connection_id = str(connection.get("id") or "").strip()
        base_url = str(connection.get("base_url") or "").strip()
        if not connection_id or not base_url:
            continue
        provider = custom_route_id(connection_id)
        alias = str(connection.get("alias") or "").strip()
        label = t(_PROVIDER_LABELS["custom"])
        options[provider] = f"{label} ({alias or base_url})"

    preferred = [
        str(getattr(config, "LLM_PROVIDER", "") or "").strip(),
        *(provider for provider, _model in parse_fallback_rows(str(getattr(config, "LLM_FALLBACKS", "") or ""))),
    ]
    ordered: list[tuple[str, str]] = []
    for provider in [*preferred, *options]:
        if provider in options and not any(item_provider == provider for _label, item_provider in ordered):
            ordered.append((options[provider], provider))
    return ordered


def _configured_models_for_provider(provider: str) -> list[str]:
    """Return model ids already selected in Settings for one provider."""
    import config

    provider = str(provider or "").strip()
    routes: list[tuple[str, str]] = []
    for provider_key, model_key, fallback_key in (
        ("LLM_PROVIDER", "LLM_MODEL", "LLM_FALLBACKS"),
        ("VISION_LLM_PROVIDER", "VISION_LLM_MODEL", "VISION_LLM_FALLBACKS"),
        ("MEMORY_LLM_PROVIDER", "MEMORY_LLM_MODEL", "MEMORY_LLM_FALLBACKS"),
    ):
        routes.append((
            str(getattr(config, provider_key, "") or "").strip(),
            str(getattr(config, model_key, "") or "").strip(),
        ))
        routes.extend(parse_fallback_rows(str(getattr(config, fallback_key, "") or "")))
    return list(dict.fromkeys(model for route_provider, model in routes if route_provider == provider and model))


def make_agent_task_action(
    owner: QWidget,
    parent: QWidget | None = None,
    on_submit: TaskSubmitCallback | None = None,
) -> QAction:
    """
    Create the tray QAction for "Start agent task...".

    ``owner`` should normally be the overlay object so the QAction lifetime is
    tied to the app.  ``on_submit`` is where a future runner would be invoked.
    """
    action = QAction(t("Start Agent Team..."), owner)
    notice_callback = _approval_notice_callback_for(owner)
    # Defer to the next event-loop turn: opening a window synchronously from a
    # QMenu action segfaults on macOS while the menu's Cocoa tracking loop unwinds.
    action.triggered.connect(
        lambda: QTimer.singleShot(0, lambda: open_agent_task_dialog(None, on_submit, notice_callback))
    )
    return action


def make_agent_history_action(owner: QWidget, parent: QWidget | None = None) -> QAction:
    """Create the tray QAction for browsing previous agent runs."""
    action = QAction(t("Agent Team Activity..."), owner)
    notice_callback = _approval_notice_callback_for(owner)
    # Deferred for the same reason as the agent-task action above.
    action.triggered.connect(
        lambda: QTimer.singleShot(0, lambda: open_agent_history(None, notice_callback))
    )
    return action


def open_agent_history(
    parent: QWidget | None = None,
    approval_notice_callback: ApprovalNoticeCallback | None = None,
) -> None:
    """Open agent history."""
    window = AgentRunHistoryWindow(parent=parent, approval_notice_callback=approval_notice_callback)
    _agent_history_windows.append(window)
    window.destroyed.connect(
        lambda _obj=None, w=window: _agent_history_windows.remove(w)
        if w in _agent_history_windows else None
    )
    window.show()


def launch_agent_run_window(
    spec: AgentTaskSpec,
    parent: QWidget | None = None,
    approval_notice_callback: ApprovalNoticeCallback | None = None,
) -> AgentRunWindow:
    """Handle launch agent run window for UI agent task window."""
    window = AgentRunWindow(spec, parent=parent, approval_notice_callback=approval_notice_callback)
    _agent_run_windows.append(window)
    window.destroyed.connect(
        lambda _obj=None, w=window: _agent_run_windows.remove(w)
        if w in _agent_run_windows else None
    )
    window.show()
    window.raise_()
    window.activateWindow()
    return window


def open_agent_task_dialog(
    parent: QWidget | None = None,
    on_submit: TaskSubmitCallback | None = None,
    approval_notice_callback: ApprovalNoticeCallback | None = None,
    initial_spec: AgentTaskSpec | None = None,
) -> AgentTaskSpec | None:
    """
    Show the mock dialog and return the accepted task spec.

    If ``on_submit`` is supplied, it is called after validation.  Without a real
    agent runner, the dialog shows a confirmation containing the resolved spec.
    """
    dialog = AgentTaskDialog(
        parent=parent,
        on_submit=on_submit,
        approval_notice_callback=approval_notice_callback,
        initial_spec=initial_spec,
    )
    _agent_task_dialogs.append(dialog)
    dialog.destroyed.connect(
        lambda _obj=None, w=dialog: _agent_task_dialogs.remove(w)
        if w in _agent_task_dialogs else None
    )
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    return None


def _approval_notice_callback_for(owner: object) -> ApprovalNoticeCallback | None:
    """Handle approval notice callback for for UI agent task window."""
    callback = getattr(owner, "notify_agent_approval", None)
    if not callable(callback):
        return None

    def notify(text: str, resolved: bool) -> None:
        """Handle notify for UI agent task window."""
        callback(text, resolved=resolved)

    return notify


def _expanding_form_layout(parent: QWidget | None = None) -> QFormLayout:
    """Handle expanding form layout for UI agent task window."""
    form = QFormLayout(parent)
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    return form


class _CompactTextEdit(QTextEdit):
    """A multiline editor whose default height is a small number of rows."""

    def __init__(self, rows: int = 3, parent: QWidget | None = None):
        super().__init__(parent)
        self._visible_rows = max(1, rows)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def _rows_height(self) -> int:
        document_padding = math.ceil(self.document().documentMargin() * 2)
        frame = self.frameWidth() * 2
        return self.fontMetrics().lineSpacing() * self._visible_rows + document_padding + frame

    def sizeHint(self) -> QSize:  # noqa: N802
        hint = super().sizeHint()
        return QSize(hint.width(), self._rows_height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        hint = super().minimumSizeHint()
        return QSize(hint.width(), self._rows_height())


def _reveal_local_folder(parent: QWidget, title: str, raw_path: str | Path) -> bool:
    """Open a local folder while keeping OS/backend failures inside the UI."""
    try:
        path = Path(raw_path).expanduser()
        if not path.exists():
            raise FileNotFoundError(f"Folder no longer exists: {path}")
        opened = QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        if not opened:
            raise OSError(f"This platform could not reveal the folder: {path}")
    except (OSError, RuntimeError, ValueError) as exc:
        QMessageBox.warning(parent, title, str(exc))
        return False
    return True


class AgentTaskDialog(QDialog):
    """Qt dialog for agent task dialog."""
    _last_task_spec: AgentTaskSpec | None = None  # Class variable to store last submitted task
    """Mock GUI for collecting a complete, sandboxed agent task request."""

    def __init__(
        self,
        parent: QWidget | None = None,
        on_submit: TaskSubmitCallback | None = None,
        approval_notice_callback: ApprovalNoticeCallback | None = None,
        initial_spec: AgentTaskSpec | None = None,
    ):
        """Initialize the agent task dialog instance."""
        super().__init__(parent)
        self._on_submit = on_submit
        self._approval_notice_callback = approval_notice_callback
        self.task_spec: AgentTaskSpec | None = None
        self._agent_specs: list[dict[str, str]] = []
        self._communication_specs: list[dict[str, str]] = []
        self._fallback_rows: list[dict] = []
        self._current_agent_row = -1
        self._loading_agent = False
        self._communication_window: AgentCommunicationMapWindow | None = None
        self._advanced_groups: list[QGroupBox] = []
        self._advanced_visible = False
        self._provider_options = _configured_agent_provider_options()
        self._usable_provider_ids = {
            "same as app",
            *(provider for _label, provider in self._provider_options),
        }

        self.setWindowTitle(t("Start Agent Team"))
        self.setMinimumSize(680, 520)
        enable_standard_window_controls(self)

        self._build_ui()
        self._load_defaults()
        if initial_spec is not None:
            self._load_from_spec(initial_spec)
        localize_widget_tree(self)
        self._fit_to_screen()

    # ------------------------------------------------------------------ UI

    def _build_ui(self) -> None:
        """Build ui."""
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(12)

        intro = QLabel(
            t(
                "Create a scoped Agent Team that keeps working in the background. You can close "
                "the activity window and keep using OpenWand while the team works. The selected "
                "folder is its filesystem boundary."
            )
        )
        intro.setWordWrap(True)
        intro.setStyleSheet("color: #777;")
        root.addWidget(intro)

        # Add Copy from Last Task button
        copy_btn = QPushButton("Copy from Last Task")
        copy_btn.setToolTip("Prefill all fields from the last started task.")
        copy_btn.clicked.connect(self._copy_from_last_task)
        root.addWidget(copy_btn)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(10)
        content_layout.addWidget(self._task_group())
        content_layout.addWidget(self._agents_group())
        content_layout.addWidget(self._scope_group())
        content_layout.addWidget(self._output_group())
        advanced_btn = QPushButton("Advanced Settings")
        advanced_btn.clicked.connect(self._toggle_advanced_settings)
        content_layout.addWidget(advanced_btn)
        self.advanced_panel = QWidget()
        advanced_layout = QVBoxLayout(self.advanced_panel)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.setSpacing(10)
        for group in (
            self._scope_filters_group(),
            self._permissions_group(),
            self._runtime_group(),
            self._prompt_limits_group(),
        ):
            self._advanced_groups.append(group)
            advanced_layout.addWidget(group)
        self.advanced_panel.hide()
        content_layout.addWidget(self.advanced_panel)
        content_layout.addStretch()
        scroll.setWidget(content)
        root.addWidget(scroll, stretch=1)
        root.addWidget(self._buttons())

    def _copy_from_last_task(self):
        """Copy from last task."""
        spec = AgentTaskDialog._last_task_spec or self._load_last_task_spec()
        if spec:
            AgentTaskDialog._last_task_spec = spec
            self._load_from_spec(spec)
            QMessageBox.information(self, t("Copied"), t("Fields have been filled from the last task."))
        else:
            QMessageBox.information(self, t("No Previous Task"), t("No previous task found to copy."))

    def _load_from_spec(self, spec: AgentTaskSpec):
        # Fill all fields from the given AgentTaskSpec
        """Load from spec."""
        self.title_edit.setText(spec.title)
        self.objective_edit.setPlainText(spec.objective)
        self.scope_edit.setText(spec.scope_folder)
        _set_combo_value(self.sandbox_combo, spec.sandbox_mode)
        provider_index = self.provider_combo.findData(getattr(spec, "provider", ""))
        self.provider_combo.setCurrentIndex(provider_index)
        self._refresh_task_model_combo()
        if _combo_value(self.provider_combo) != "same as app":
            self.model_edit.setCurrentText(spec.model)
        self._set_fallback_rows(getattr(spec, "model_fallbacks", "") or "")
        _set_combo_value(self.reasoning_combo, spec.reasoning_effort)
        self.runtime_minutes.setValue(spec.max_runtime_minutes)
        self.max_turns.setValue(spec.max_turns)
        _set_combo_value(self.allow_shell, getattr(spec, "shell_permission_mode", self._permission_mode_from_bool(spec.allow_shell)))
        _set_combo_value(self.allow_network, getattr(spec, "network_permission_mode", self._permission_mode_from_bool(spec.allow_network)))
        _set_combo_value(self.allow_git, getattr(spec, "git_permission_mode", self._permission_mode_from_bool(spec.allow_git)))
        _set_combo_value(self.allow_create, getattr(spec, "file_create_permission_mode", self._permission_mode_from_bool(spec.allow_file_create)))
        _set_combo_value(self.allow_edit, getattr(spec, "file_edit_permission_mode", self._permission_mode_from_bool(spec.allow_file_edit)))
        _set_combo_value(self.allow_delete, getattr(spec, "file_delete_permission_mode", self._permission_mode_from_bool(spec.allow_file_delete)))
        self.allowed_globs_edit.setText(", ".join(spec.allowed_file_globs))
        self.blocked_globs_edit.setText(", ".join(spec.blocked_file_globs))
        self.full_turn_tokens.setValue(getattr(spec, "full_turn_max_tokens", 8192))
        self.delta_turn_tokens.setValue(getattr(spec, "delta_turn_max_tokens", 6144))
        self.read_only_tokens.setValue(getattr(spec, "read_only_max_tokens", 3072))
        self.agent_temperature.setValue(float(getattr(spec, "agent_temperature", 0.0)))
        self.tool_text_limit.setValue(getattr(spec, "tool_result_text_limit", 6000))
        self.tool_command_limit.setValue(getattr(spec, "tool_result_command_limit", 8000))
        self.tool_value_limit.setValue(getattr(spec, "tool_result_value_limit", 3000))
        self.tool_list_limit.setValue(getattr(spec, "tool_result_list_limit", 120))
        self.visible_files_full_limit.setValue(getattr(spec, "visible_files_full_limit", 200))
        self.visible_files_delta_limit.setValue(getattr(spec, "visible_files_delta_limit", 80))
        self.required_context_edit.setPlainText(spec.required_context)
        self.completion_edit.setPlainText(spec.completion_criteria)
        _set_combo_value(self.report_combo, spec.report_format)
        self.parallel_briefing.setChecked(bool(getattr(spec, "parallel_read_only_briefing", True)))
        self.parallel_execution.setChecked(bool(getattr(spec, "parallel_execution", False)))
        self.max_parallel_agents.setValue(int(getattr(spec, "max_parallel_agents", 4) or 4))
        # Agents and communications
        self._agent_specs = [
            localize_agent_spec_if_default(idx, {
                "name": a.name,
                "role": a.role,
                "provider": getattr(a, "provider", "same as task"),
                "model": a.model,
                "responsibility": a.responsibility,
            }, self._assistant_language())
            for idx, a in enumerate(spec.agents)
        ]
        agent_names = [
            (agent.get("name") or default_generic_agent_name(idx + 1, self._assistant_language())).strip()
            for idx, agent in enumerate(self._agent_specs)
        ]
        self._communication_specs = [
            localize_communication_spec_if_default(idx, {
                "from_agent": c.from_agent,
                "to_agent": c.to_agent,
                "phase": c.phase,
                "trigger": c.trigger,
                "message": c.message,
            }, self._assistant_language(), agent_names)
            for idx, c in enumerate(spec.communications)
        ]
        self._refresh_agent_list()
        self._refresh_communication_list()
        if self.agent_list.count():
            self.agent_list.setCurrentRow(0)

    def _task_group(self) -> QGroupBox:
        """Handle task group for agent task dialog."""
        box = QGroupBox("Task")
        form = _expanding_form_layout(box)
        form.setSpacing(10)

        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("Example: Add tray launch action mockup")

        self.objective_edit = _CompactTextEdit(rows=3)
        self.objective_edit.setPlaceholderText(
            "Describe the task, expected behavior, constraints, and what the "
            "agent should produce."
        )

        self.required_context_edit = _CompactTextEdit(rows=3)
        self.required_context_edit.setPlaceholderText(
            "Relevant files, APIs, user preferences, credentials policy, or "
            "anything the agent should know before it starts."
        )

        form.addRow("Title", self.title_edit)
        model_row = QHBoxLayout()
        model_row.setContentsMargins(0, 0, 0, 0)
        model_row.setSpacing(8)
        self.provider_combo = _NoScrollCombo()
        self.provider_combo.setEditable(False)
        self._populate_provider_combo(self.provider_combo, include_openwand_chat=True)
        self.model_edit = self._model_combo()
        self.provider_combo.currentIndexChanged.connect(lambda _: self._refresh_task_model_combo())
        self.provider_combo.currentTextChanged.connect(lambda _: self._refresh_task_model_combo())
        copy_app_btn = QPushButton(t("Copy from app"))
        copy_app_btn.setToolTip(
            "Fill the provider, model, and fallback models from the app's current LLM settings."
        )
        copy_app_btn.setFixedWidth(self._row_button_width())
        copy_app_btn.clicked.connect(self._copy_model_from_app)
        model_row.addWidget(self.provider_combo, stretch=1)
        model_row.addWidget(self.model_edit, stretch=2)
        model_row.addWidget(copy_app_btn)
        model_widget = QWidget()
        model_widget.setLayout(model_row)
        form.addRow(t("Primary model"), model_widget)
        form.addRow(t("Fallback models"), self._fallback_section())
        form.addRow("Objective", self.objective_edit)
        context_wrapper = QWidget()
        context_layout = QVBoxLayout(context_wrapper)
        context_layout.setContentsMargins(0, 0, 0, 0)
        context_layout.setSpacing(6)
        context_layout.addWidget(self.required_context_edit)
        context_button_row = QHBoxLayout()
        self.copy_context_btn = QPushButton(t("Copy current app context"))
        self.copy_context_btn.setToolTip(
            t("Append readable text and window details from the application behind OpenWand.")
        )
        self.copy_context_btn.clicked.connect(self._copy_context_from_app)
        context_button_row.addWidget(self.copy_context_btn)
        context_button_row.addStretch()
        context_layout.addLayout(context_button_row)
        form.addRow("Context", context_wrapper)
        return box

    # Shared width for the trailing button so the Model and Fallback Model rows
    # line up column-for-column ("Copy from app" / "Remove").
    _ROW_BTN_WIDTH = 110

    def _row_button_width(self) -> int:
        """At least 110 px, wider when a translation of either button needs it."""
        widths = [QPushButton(t(text)).sizeHint().width() for text in ("Copy from app", "Remove")]
        return max(self._ROW_BTN_WIDTH, *widths)

    def _fallback_section(self) -> QWidget:
        """Ordered fallback models tried when the primary model fails.

        Mirrors the per-model fallback rows in Settings: a provider + model pair
        per row, serialised as ``provider:model`` lines into the task spec.
        """
        wrapper = QWidget()
        v = QVBoxLayout(wrapper)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)

        self.fallback_rows_layout = QVBoxLayout()
        self.fallback_rows_layout.setContentsMargins(0, 0, 0, 0)
        self.fallback_rows_layout.setSpacing(6)
        v.addLayout(self.fallback_rows_layout)

        add_btn = QPushButton("+ Add fallback model")
        add_btn.clicked.connect(lambda: self._add_fallback_row())
        add_row = QHBoxLayout()
        add_row.setContentsMargins(0, 0, 0, 0)
        add_row.addWidget(add_btn)
        add_row.addStretch()
        v.addLayout(add_row)

        note = QLabel("Tried in order if the primary model fails or is unavailable.")
        note.setWordWrap(True)
        note.setStyleSheet("color: #777; font-size: 9pt;")
        v.addWidget(note)
        return wrapper

    def _add_fallback_row(self, provider: str = "", model: str = "") -> None:
        """Add fallback row."""
        row_w = QWidget()
        h = QHBoxLayout(row_w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)

        provider_combo = _NoScrollCombo()
        provider_combo.setEditable(False)
        self._populate_provider_combo(provider_combo)
        if provider:
            _set_combo_value(provider_combo, provider)
        else:
            provider_combo.setCurrentIndex(0)

        model_edit = self._model_combo(_combo_value(provider_combo))
        if model:
            model_edit.setCurrentText(model)
        provider_combo.currentIndexChanged.connect(
            lambda _, pc=provider_combo, mc=model_edit: self._refresh_model_combo_for_provider(mc, _combo_value(pc))
        )
        provider_combo.currentTextChanged.connect(
            lambda _, pc=provider_combo, mc=model_edit: self._refresh_model_combo_for_provider(mc, _combo_value(pc))
        )

        remove_btn = QPushButton(t("Remove"))
        remove_btn.setFixedWidth(self._row_button_width())
        h.addWidget(provider_combo, 1)
        h.addWidget(model_edit, 2)
        h.addWidget(remove_btn)

        row_info = {"widget": row_w, "provider": provider_combo, "model": model_edit}
        remove_btn.clicked.connect(lambda: self._remove_fallback_row(row_info))
        self.fallback_rows_layout.addWidget(row_w)
        self._fallback_rows.append(row_info)

    def _populate_provider_combo(
        self,
        combo: QComboBox,
        *,
        include_openwand_chat: bool = False,
    ) -> None:
        """Populate an agent provider combo with configured, usable connections."""
        combo.clear()
        if include_openwand_chat:
            combo.addItem(t("Same as OpenWand chat"), "same as app")
        for label, provider in self._provider_options:
            combo.addItem(label, provider)
        combo.setPlaceholderText(t("Choose a provider"))

    def _populate_agent_override_provider_combo(self, combo: QComboBox) -> None:
        """Populate per-agent overrides from the same usable provider set."""
        combo.clear()
        combo.addItem(t("same as task"), "same as task")
        for label, provider in self._provider_options:
            combo.addItem(label, provider)

    @staticmethod
    def _model_combo(provider: str = "") -> QComboBox:
        """Create an editable provider-aware model combo matching Settings model rows."""
        combo = _NoScrollCombo()
        combo.setEditable(True)
        combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        AgentTaskDialog._refresh_model_combo_for_provider(combo, provider)
        return combo

    @staticmethod
    def _refresh_model_combo_for_provider(combo: QComboBox, provider: str) -> None:
        """Refresh models, prioritizing routes the user already configured."""
        previous_provider = str(combo.property("openwandAgentProvider") or "")
        current = combo.currentText().strip() if previous_provider == provider else ""
        _refresh_model_combo(combo, provider)
        configured = _configured_models_for_provider(provider)
        existing = [combo.itemText(index) for index in range(combo.count())]
        models = list(dict.fromkeys([*configured, *existing]))
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(models)
        if current:
            combo.setCurrentText(current)
        elif configured:
            combo.setCurrentText(configured[0])
        elif models:
            combo.setCurrentIndex(0)
        else:
            combo.setCurrentIndex(-1)
        combo.setProperty("openwandAgentProvider", provider)
        combo.blockSignals(False)
        if combo.lineEdit() is not None:
            combo.lineEdit().setPlaceholderText(_model_hint(provider) if provider else t("model name"))

    def _refresh_task_model_combo(self) -> None:
        """Refresh the primary model combo for the selected primary provider."""
        provider = _combo_value(self.provider_combo)
        if provider == "same as app":
            import config

            self.model_edit.blockSignals(True)
            self.model_edit.setEnabled(True)
            self.model_edit.clear()
            self.model_edit.addItem(
                str(getattr(config, "LLM_MODEL", "") or t("Same as OpenWand chat")),
                "same as app",
            )
            self.model_edit.setCurrentIndex(0)
            self.model_edit.setEnabled(False)
            self.model_edit.blockSignals(False)
            return
        self.model_edit.setEnabled(True)
        self._refresh_model_combo_for_provider(self.model_edit, provider)

    def _remove_fallback_row(self, row_info: dict) -> None:
        """Remove fallback row."""
        if row_info in self._fallback_rows:
            self._fallback_rows.remove(row_info)
        row_info["widget"].deleteLater()

    def _clear_fallback_rows(self) -> None:
        """Clear fallback rows."""
        for row in list(self._fallback_rows):
            self._remove_fallback_row(row)

    def _set_fallback_rows(self, raw: str) -> None:
        """Set fallback rows."""
        self._clear_fallback_rows()
        for provider, model in parse_fallback_rows(raw):
            if provider in self._usable_provider_ids:
                self._add_fallback_row(provider, model)

    def _collect_fallbacks(self) -> str:
        """Handle collect fallbacks for agent task dialog."""
        parts: list[str] = []
        for row in self._fallback_rows:
            provider = _combo_value(row["provider"]).strip()
            model = row["model"].currentText().strip()
            if provider and model:
                parts.append(f"{provider}:{model}")
        return "\n".join(parts)

    def _copy_model_from_app(self) -> None:
        """Fill provider, model, and fallback models from the app's LLM settings."""
        import config
        provider = (getattr(config, "LLM_PROVIDER", "") or "").strip()
        model = (getattr(config, "LLM_MODEL", "") or "").strip()
        provider_index = self.provider_combo.findData(provider) if provider else -1
        if provider_index >= 0:
            self.provider_combo.setCurrentIndex(provider_index)
        elif self.provider_combo.count() and self.provider_combo.currentIndex() < 0:
            self.provider_combo.setCurrentIndex(0)
        self._refresh_task_model_combo()
        if model and _combo_value(self.provider_combo) == provider:
            self.model_edit.setCurrentText(model)
        self._set_fallback_rows(getattr(config, "LLM_FALLBACKS", "") or "")

    def _copy_context_from_app(self) -> None:
        """Append a bounded snapshot from the current non-OpenWand application."""
        try:
            context = _capture_current_app_context().strip()
        except Exception as exc:  # noqa: BLE001 - desktop context is optional
            QMessageBox.warning(
                self,
                t("Copy App Context"),
                f"{t('Could not read the current application.')}\n{type(exc).__name__}: {exc}",
            )
            return
        if not context:
            QMessageBox.information(
                self,
                t("Copy App Context"),
                t("No readable current-application context was found."),
            )
            return
        existing = self.required_context_edit.toPlainText().strip()
        self.required_context_edit.setPlainText(
            f"{existing}\n\n{context}" if existing else context
        )

    def _agents_group(self) -> QGroupBox:
        """Handle agents group for agent task dialog."""
        box = QGroupBox("Agents & Communication")
        root = QVBoxLayout(box)
        root.setSpacing(10)

        self.agent_list = QListWidget()
        self.agent_list.hide()
        self.communication_list = QListWidget()
        self.communication_list.hide()

        self.agent_name_edit = QLineEdit()
        self.agent_name_edit.hide()
        self.agent_name_edit.textChanged.connect(self._save_current_agent)
        self.agent_role_combo = _NoScrollCombo()
        self.agent_role_combo.hide()
        self.agent_role_combo.setEditable(True)
        _add_translated_combo_items(self.agent_role_combo, _AGENT_ROLE_OPTIONS)
        self.agent_role_combo.currentTextChanged.connect(self._agent_role_changed)
        self.agent_provider_combo = _NoScrollCombo()
        self.agent_provider_combo.hide()
        self.agent_provider_combo.setEditable(False)
        self._populate_agent_override_provider_combo(self.agent_provider_combo)
        self.agent_provider_combo.currentTextChanged.connect(self._save_current_agent)
        self.agent_model_edit = QLineEdit()
        self.agent_model_edit.hide()
        self.agent_model_edit.setPlaceholderText("same as task")
        self.agent_model_edit.textChanged.connect(self._save_current_agent)
        self.agent_responsibility_edit = QTextEdit()
        self.agent_responsibility_edit.hide()
        self.agent_responsibility_edit.textChanged.connect(self._save_current_agent)

        row = QHBoxLayout()
        open_btn = QPushButton("Open Agents Communication Window")
        open_btn.clicked.connect(self._open_communication_window)
        row.addWidget(open_btn)
        row.addStretch()
        root.addLayout(row)

        note = QLabel(
            "Define agents and their exchange rules in the separate communication window."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #777; font-size: 9pt;")
        root.addWidget(note)
        return box

    def _scope_group(self) -> QGroupBox:
        """Handle scope group for agent task dialog."""
        box = QGroupBox("Filesystem Scope")
        layout = QVBoxLayout(box)
        layout.setSpacing(10)

        row = QHBoxLayout()
        self.scope_edit = QLineEdit()
        self.scope_edit.setPlaceholderText("Folder the agent is allowed to manipulate")
        browse = QPushButton("Browse...")
        browse.clicked.connect(self._choose_scope)
        row.addWidget(self.scope_edit, stretch=1)
        row.addWidget(browse)
        layout.addLayout(row)
        return box

    def _scope_filters_group(self) -> QGroupBox:
        """Handle scope filters group for agent task dialog."""
        box = QGroupBox("Scope Filters")
        layout = QVBoxLayout(box)
        layout.setSpacing(10)
        form = _expanding_form_layout()
        self.sandbox_combo = _NoScrollCombo()
        _add_translated_combo_items(self.sandbox_combo, _SANDBOX_OPTIONS)

        self.allowed_globs_edit = QLineEdit()
        self.allowed_globs_edit.setPlaceholderText("Optional, comma-separated: *.py, ui/*.py")
        self.blocked_globs_edit = QLineEdit()
        self.blocked_globs_edit.setPlaceholderText("Optional, comma-separated: .env, private/*")

        form.addRow("Sandbox", self.sandbox_combo)
        form.addRow("Allow globs", self.allowed_globs_edit)
        form.addRow("Block globs", self.blocked_globs_edit)
        layout.addLayout(form)

        note = QLabel(
            "Runner contract: resolve the scope folder first, then reject any "
            "file operation whose resolved path is outside that folder."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #777; font-size: 9pt;")
        layout.addWidget(note)
        return box

    def _toggle_advanced_settings(self) -> None:
        """Handle toggle advanced settings for agent task dialog."""
        self._advanced_visible = not self._advanced_visible
        self.advanced_panel.setVisible(self._advanced_visible)
        self._fit_to_screen()

    def _permissions_group(self) -> QGroupBox:
        """Handle permissions group for agent task dialog."""
        box = QGroupBox("Permission Modes")
        form = _expanding_form_layout(box)
        form.setSpacing(8)

        self.allow_shell = self._permission_combo("auto")
        self.allow_network = self._permission_combo("never")
        self.allow_git = self._permission_combo("auto")
        self.allow_create = self._permission_combo("auto")
        self.allow_edit = self._permission_combo("auto")
        self.allow_delete = self._permission_combo("never")

        form.addRow("Shell", self.allow_shell)
        form.addRow("Network", self.allow_network)
        form.addRow("Git", self.allow_git)
        form.addRow("Create files", self.allow_create)
        form.addRow("Edit files", self.allow_edit)
        form.addRow("Delete files", self.allow_delete)
        return box

    @staticmethod
    def _permission_combo(default: str) -> QComboBox:
        """Handle permission combo for agent task dialog."""
        combo = _NoScrollCombo()
        _add_translated_combo_items(combo, _PERMISSION_OPTIONS)
        _set_combo_value(combo, default)
        return combo

    @staticmethod
    def _permission_enabled(combo: QComboBox) -> bool:
        """Handle permission enabled for agent task dialog."""
        return _combo_value(combo) != "never permit"

    @staticmethod
    def _permission_mode_from_bool(enabled: bool) -> str:
        """Handle permission mode from bool for agent task dialog."""
        return "auto" if enabled else "never permit"

    def _runtime_group(self) -> QGroupBox:
        """Handle runtime group for agent task dialog."""
        box = QGroupBox("Runtime")
        form = _expanding_form_layout(box)
        form.setSpacing(10)

        self.reasoning_combo = _NoScrollCombo()
        _add_translated_combo_items(self.reasoning_combo, _REASONING_OPTIONS)

        self.runtime_minutes = QSpinBox()
        self.runtime_minutes.setRange(1, 480)
        self.runtime_minutes.setSuffix(" " + t("minutes"))

        self.max_turns = QSpinBox()
        self.max_turns.setRange(1, 200)
        self.parallel_briefing = QCheckBox("Start with parallel read-only briefing")
        self.parallel_briefing.setChecked(True)
        self.parallel_execution = QCheckBox("Run implementer agents in parallel (file leases prevent write conflicts)")
        self.parallel_execution.setChecked(False)
        self.max_parallel_agents = QSpinBox()
        self.max_parallel_agents.setRange(1, 20)
        self.max_parallel_agents.setValue(4)
        self.agent_temperature = QDoubleSpinBox()
        self.agent_temperature.setRange(0.0, 2.0)
        self.agent_temperature.setSingleStep(0.1)
        self.agent_temperature.setDecimals(1)
        self.agent_temperature.setValue(0.0)

        form.addRow("Reasoning", self.reasoning_combo)
        form.addRow("Time limit", self.runtime_minutes)
        form.addRow("Turn limit", self.max_turns)
        form.addRow("Briefing", self.parallel_briefing)
        form.addRow("Parallel work", self.parallel_execution)
        form.addRow("Max parallel agents", self.max_parallel_agents)
        form.addRow("Agent temperature", self.agent_temperature)
        return box

    def _prompt_limits_group(self) -> QGroupBox:
        """Handle prompt limits group for agent task dialog."""
        box = QGroupBox("Prompt & Token Limits")
        form = _expanding_form_layout(box)
        form.setSpacing(10)

        self.full_turn_tokens = self._number_spin(0, 16000, 8192, "No limit (model max)")
        self.delta_turn_tokens = self._number_spin(0, 16000, 6144, "No limit (model max)")
        self.read_only_tokens = self._number_spin(0, 8000, 3072, "No limit (model max)")
        self.tool_text_limit = self._number_spin(500, 50000, 6000)
        self.tool_command_limit = self._number_spin(500, 50000, 8000)
        self.tool_value_limit = self._number_spin(200, 30000, 3000)
        self.tool_list_limit = self._number_spin(10, 1000, 120)
        self.visible_files_full_limit = self._number_spin(10, 1000, 200)
        self.visible_files_delta_limit = self._number_spin(10, 1000, 80)

        form.addRow("Full turn max tokens", self.full_turn_tokens)
        form.addRow("Delta turn max tokens", self.delta_turn_tokens)
        form.addRow("Read-only max tokens", self.read_only_tokens)
        form.addRow("Tool text chars", self.tool_text_limit)
        form.addRow("Command output chars", self.tool_command_limit)
        form.addRow("Nested value chars", self.tool_value_limit)
        form.addRow("Tool list items", self.tool_list_limit)
        form.addRow("Full visible files", self.visible_files_full_limit)
        form.addRow("Delta visible files", self.visible_files_delta_limit)
        return box

    @staticmethod
    def _number_spin(minimum: int, maximum: int, value: int, special_value_text: str = "") -> QSpinBox:
        """Handle number spin for agent task dialog."""
        spin = QSpinBox()
        spin.setRange(minimum, maximum)
        # Shown when the spin sits at its minimum (e.g. 0 -> "No limit").
        if special_value_text:
            spin.setSpecialValueText(special_value_text)
        spin.setValue(value)
        return spin

    def _output_group(self) -> QGroupBox:
        """Handle output group for agent task dialog."""
        box = QGroupBox("Completion")
        form = _expanding_form_layout(box)

        self.completion_edit = _CompactTextEdit(rows=3)
        self.completion_edit.setPlaceholderText(
            "How the agent knows it is done: tests pass, files changed, PR opened, "
            "summary produced, etc."
        )

        self.report_combo = _NoScrollCombo()
        _add_translated_combo_items(self.report_combo, _REPORT_OPTIONS)

        form.addRow("Done when", self.completion_edit)
        form.addRow("Report", self.report_combo)
        return box

    def _buttons(self) -> QWidget:
        """Handle buttons for agent task dialog."""
        frame = QFrame()
        row = QHBoxLayout(frame)
        row.setContentsMargins(0, 0, 0, 0)

        self.preview_btn = QPushButton("Preview Spec")
        self.preview_btn.clicked.connect(self._preview_spec)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        start = QPushButton("Start Task")
        start.setDefault(True)
        start.clicked.connect(self._accept)

        row.addWidget(self.preview_btn)
        row.addStretch()
        row.addWidget(cancel)
        row.addWidget(start)
        return frame

    def _load_defaults(self) -> None:
        """Load defaults."""
        self.scope_edit.setText(str(Path.cwd()))
        # Inherit the live OpenWand chat route by default. Unlike copying its
        # current values, this follows later model changes made before the run.
        self.provider_combo.setCurrentIndex(self.provider_combo.findData("same as app"))
        self._refresh_task_model_combo()
        _set_combo_value(self.allow_shell, "auto")
        _set_combo_value(self.allow_network, "never permit")
        _set_combo_value(self.allow_git, "auto")
        _set_combo_value(self.allow_create, "auto")
        _set_combo_value(self.allow_edit, "auto")
        _set_combo_value(self.allow_delete, "never permit")
        self.runtime_minutes.setValue(60)
        self.max_turns.setValue(30)
        self.blocked_globs_edit.setText(".env, private/*, .git/*")
        self.full_turn_tokens.setValue(8192)
        self.delta_turn_tokens.setValue(6144)
        self.read_only_tokens.setValue(3072)
        self.tool_text_limit.setValue(6000)
        self.tool_command_limit.setValue(8000)
        self.tool_value_limit.setValue(3000)
        self.tool_list_limit.setValue(120)
        self.visible_files_full_limit.setValue(200)
        self.visible_files_delta_limit.setValue(80)
        self.reset_agents_to_default()

    @staticmethod
    def _assistant_language() -> str:
        """Return the configured assistant/model language for model-facing presets."""
        try:
            import config

            return str(getattr(config, "ASSISTANT_LANGUAGE", "") or "")
        except Exception:
            return ""

    @staticmethod
    def _default_agent_specs() -> list[dict[str, str]]:
        """Handle default agent specs for agent task dialog."""
        return default_agent_specs(AgentTaskDialog._assistant_language())

    @staticmethod
    def _default_communication_specs() -> list[dict[str, str]]:
        """Handle default communication specs for agent task dialog."""
        return default_communication_specs(AgentTaskDialog._assistant_language())

    def reset_agents_to_default(self) -> None:
        """Restore the default agents and communications, then refresh the lists."""
        self._agent_specs = self._default_agent_specs()
        self._communication_specs = self._default_communication_specs()
        self._current_agent_row = -1
        self._refresh_agent_list()
        self._refresh_communication_list()
        if self.agent_list.count():
            self.agent_list.setCurrentRow(0)

    def _fit_to_screen(self) -> None:
        """Handle fit to screen for agent task dialog."""
        screen = QApplication.primaryScreen()
        available_h = screen.availableGeometry().height() if screen is not None else 680
        fit_window_to_screen(
            self,
            preferred_width=780,
            preferred_height=min(700, max(560, available_h - 80)),
        )

    def showEvent(self, event):  # noqa: N802
        """Show event."""
        super().showEvent(event)
        self._fit_to_screen()

    # ------------------------------------------------------------------ Actions

    def _choose_scope(self) -> None:
        """Handle choose scope for agent task dialog."""
        folder = QFileDialog.getExistingDirectory(
            self,
            t("Choose Agent Scope Folder"),
            self.scope_edit.text() or str(Path.cwd()),
        )
        if folder:
            self.scope_edit.setText(folder)

    def _add_agent(self) -> None:
        """Add agent."""
        self._save_current_agent()
        number = len(self._agent_specs) + 1
        language = self._assistant_language()
        self._agent_specs.append({
            "name": default_generic_agent_name(number, language),
            "role": role_label("Implementer", language),
            "provider": "same as task",
            "model": "same as task",
            "responsibility": role_responsibility("Implementer", language),
        })
        self._refresh_agent_list()
        self.agent_list.setCurrentRow(len(self._agent_specs) - 1)

    def _remove_agent(self) -> None:
        """Remove agent."""
        row = self.agent_list.currentRow()
        if row < 0 or row >= len(self._agent_specs):
            return
        removed = self._agent_specs[row]["name"]
        del self._agent_specs[row]
        self._communication_specs = [
            spec for spec in self._communication_specs
            if spec.get("from_agent") != removed and spec.get("to_agent") != removed
        ]
        self._current_agent_row = -1
        self._refresh_agent_list()
        self._refresh_communication_list()
        if self.agent_list.count():
            self.agent_list.setCurrentRow(min(row, self.agent_list.count() - 1))

    def _load_selected_agent(self, current: QListWidgetItem | None, _previous: QListWidgetItem | None) -> None:
        """Load selected agent."""
        if self._loading_agent:
            return
        self._save_current_agent()
        row = self.agent_list.row(current) if current else -1
        self._current_agent_row = row
        self._loading_agent = True
        try:
            if row < 0 or row >= len(self._agent_specs):
                self.agent_name_edit.clear()
                self.agent_role_combo.setCurrentText("")
                _set_combo_value(self.agent_provider_combo, "same as task")
                self.agent_model_edit.clear()
                self.agent_responsibility_edit.clear()
                return
            agent = self._agent_specs[row]
            self.agent_name_edit.setText(agent.get("name", ""))
            _set_combo_value(self.agent_role_combo, agent.get("role", "Implementer"))
            _set_combo_value(self.agent_provider_combo, agent.get("provider", "same as task"))
            self.agent_model_edit.setText("" if agent.get("model", "same as task") == "same as task" else agent.get("model", ""))
            self.agent_responsibility_edit.setPlainText(agent.get("responsibility", ""))
        finally:
            self._loading_agent = False

    def _agent_role_changed(self, _role: str) -> None:
        """Handle agent role changed for agent task dialog."""
        if self._loading_agent:
            return
        role = _combo_value(self.agent_role_combo, "Implementer")
        current = self.agent_responsibility_edit.toPlainText().strip()
        template = role_responsibility(role, self._assistant_language())
        if template and (not current or is_role_template(current)):
            self.agent_responsibility_edit.setPlainText(template)
        self._save_current_agent()

    def _save_current_agent(self) -> None:
        """Save current agent."""
        if self._loading_agent:
            return
        row = self._current_agent_row
        if row < 0 or row >= len(self._agent_specs):
            return
        old_name = self._agent_specs[row].get("name", "")
        new_name = self.agent_name_edit.text().strip() or f"Agent {row + 1}"
        self._agent_specs[row] = {
            "name": new_name,
            "role": _combo_value(self.agent_role_combo, "Implementer"),
            "provider": _combo_value(self.agent_provider_combo, "same as task"),
            "model": self.agent_model_edit.text().strip() or "same as task",
            "responsibility": self.agent_responsibility_edit.toPlainText().strip(),
        }
        if old_name and old_name != new_name:
            for comm in self._communication_specs:
                if comm.get("from_agent") == old_name:
                    comm["from_agent"] = new_name
                if comm.get("to_agent") == old_name:
                    comm["to_agent"] = new_name
            self._refresh_communication_list()
        item = self.agent_list.item(row)
        if item:
            item.setText(self._agent_label(self._agent_specs[row]))

    def _add_communication(self) -> None:
        """Add communication."""
        self._save_current_agent()
        agents = self._agent_names()
        if len(agents) < 2:
            QMessageBox.information(self, t("Communication"), t("Add at least two agents first."))
            return
        dialog = AgentCommunicationDialog(agents, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.communication:
            self._communication_specs.append(dialog.communication)
            self._refresh_communication_list()

    def _edit_communication(self) -> None:
        """Handle edit communication for agent task dialog."""
        self._save_current_agent()
        row = self.communication_list.currentRow()
        if row < 0 or row >= len(self._communication_specs):
            return
        dialog = AgentCommunicationDialog(
            self._agent_names(),
            self._communication_specs[row],
            parent=self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.communication:
            self._communication_specs[row] = dialog.communication
            self._refresh_communication_list()
            self.communication_list.setCurrentRow(row)

    def _remove_communication(self) -> None:
        """Remove communication."""
        row = self.communication_list.currentRow()
        if row < 0 or row >= len(self._communication_specs):
            return
        del self._communication_specs[row]
        self._refresh_communication_list()

    def _create_pair_communications(self) -> None:
        """Create pair communications."""
        self._save_current_agent()
        agents = self._agent_names()
        if len(agents) < 2:
            QMessageBox.information(self, t("Communication"), t("Add at least two agents first."))
            return
        existing = {
            (spec.get("from_agent"), spec.get("to_agent"), spec.get("phase"))
            for spec in self._communication_specs
        }
        for source in agents:
            for target in agents:
                if source == target or (source, target, "Status update") in existing:
                    continue
                self._communication_specs.append({
                    "from_agent": source,
                    "to_agent": target,
                    "phase": "Status update",
                    "trigger": "When this agent has findings, changes, or blockers that affect the other agent",
                    "message": "Share current findings, decisions needed, changed files, and next requested action.",
                })
        self._refresh_communication_list()
        self._refresh_communication_window()

    def _open_communication_window(self) -> None:
        """Open communication window."""
        self._save_current_agent()
        if self._communication_window is None:
            self._communication_window = AgentCommunicationMapWindow(self, parent=None)
            self._communication_window.destroyed.connect(lambda _obj=None: setattr(self, "_communication_window", None))
        self._communication_window.refresh()
        self._communication_window.show()
        self._communication_window.raise_()
        self._communication_window.activateWindow()

    def _refresh_communication_window(self) -> None:
        """Refresh communication window."""
        if self._communication_window is not None:
            self._communication_window.refresh()

    def _refresh_agent_list(self) -> None:
        """Refresh agent list."""
        self._loading_agent = True
        try:
            self.agent_list.clear()
            for agent in self._agent_specs:
                self.agent_list.addItem(QListWidgetItem(self._agent_label(agent)))
        finally:
            self._loading_agent = False
        self._refresh_communication_window()

    def _refresh_communication_list(self) -> None:
        """Refresh communication list."""
        self.communication_list.clear()
        for spec in self._communication_specs:
            self.communication_list.addItem(QListWidgetItem(self._communication_label(spec)))
        self._refresh_communication_window()

    @staticmethod
    def _agent_label(agent: dict[str, str]) -> str:
        """Handle agent label for agent task dialog."""
        role = agent.get("role") or "Agent"
        name = agent.get("name") or role
        return f"{_display_agent_name(name)}  -  {_display_role(role)}"

    @staticmethod
    def _communication_label(spec: dict[str, str]) -> str:
        """Handle communication label for agent task dialog."""
        return (
            f"{_display_agent_name(spec.get('from_agent', '?'))} -> "
            f"{_display_agent_name(spec.get('to_agent', '?'))}  "
            f"[{_display_phase(spec.get('phase', 'Any time'))}]"
        )

    def _agent_names(self) -> list[str]:
        """Handle agent names for agent task dialog."""
        return [
            (agent.get("name") or f"Agent {idx + 1}").strip()
            for idx, agent in enumerate(self._agent_specs)
        ]

    def _preview_spec(self) -> None:
        """Handle preview spec for agent task dialog."""
        try:
            spec = self._collect_spec()
        except ValueError as exc:
            QMessageBox.warning(self, t("Invalid Agent Team"), str(exc))
            return
        self._show_spec_preview(self._format_spec(spec))

    def _show_spec_preview(self, text: str) -> None:
        """Show the task spec in a resizable, scrollable preview dialog."""
        dialog = QDialog(self)
        dialog.setWindowTitle(t("Agent Team Spec"))
        dialog.setMinimumSize(720, 520)
        enable_standard_window_controls(dialog)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        viewer = QTextEdit()
        viewer.setReadOnly(True)
        viewer.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        viewer.setPlainText(text)
        layout.addWidget(viewer, stretch=1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        fit_window_to_screen(dialog, preferred_width=860, preferred_height=680)
        dialog.exec()

    def _accept(self) -> None:
        """Handle accept for agent task dialog."""
        try:
            spec = self._collect_spec()
        except ValueError as exc:
            QMessageBox.warning(self, t("Invalid Agent Team"), str(exc))
            return

        self.task_spec = spec
        # Save as last task spec for future dialogs
        AgentTaskDialog._last_task_spec = spec
        self._save_last_task_spec(spec)
        if self._on_submit is not None:
            self._on_submit(spec)
        else:
            launch_agent_run_window(
                spec,
                parent=None,
                approval_notice_callback=self._approval_notice_callback,
            )
        self.accept()

    # ------------------------------------------------------------------ Spec

    def _collect_spec(self) -> AgentTaskSpec:
        """Handle collect spec for agent task dialog."""
        self._save_current_agent()
        title = self.title_edit.text().strip()
        objective = self.objective_edit.toPlainText().strip()
        if not title:
            raise ValueError(t("Add a task title."))
        if not objective:
            raise ValueError(t("Describe the task objective."))
        provider = _combo_value(self.provider_combo).strip()
        model = (
            "same as app"
            if provider == "same as app"
            else self.model_edit.currentText().strip()
        )
        if not provider:
            raise ValueError(t("Choose a model provider."))
        if provider not in self._usable_provider_ids:
            raise ValueError(t("Choose a model provider."))
        if not model:
            raise ValueError(t("Add a model name."))
        language = self._assistant_language()
        agents = [
            AgentRoleSpec(
                name=(localized.get("name") or default_generic_agent_name(idx + 1, language)).strip(),
                role=(localized.get("role") or role_label("Implementer", language)).strip(),
                provider=(localized.get("provider") or "same as task").strip(),
                model=(localized.get("model") or "same as task").strip(),
                responsibility=localized.get("responsibility", "").strip(),
            )
            for idx, agent in enumerate(self._agent_specs)
            for localized in [localize_agent_spec_if_default(idx, agent, language)]
        ]
        if not agents:
            raise ValueError(t("Add at least one agent."))
        if len({agent.name.lower() for agent in agents}) != len(agents):
            raise ValueError(t("Agent names must be unique."))
        agent_names = {agent.name for agent in agents}
        communications = [
            AgentCommunicationSpec(
                from_agent=localized.get("from_agent", "").strip(),
                to_agent=localized.get("to_agent", "").strip(),
                phase=localized.get("phase", "").strip(),
                trigger=localized.get("trigger", "").strip(),
                message=localized.get("message", "").strip(),
            )
            for idx, spec in enumerate(self._communication_specs)
            for localized in [localize_communication_spec_if_default(
                idx,
                spec,
                language,
                [agent.name for agent in agents],
            )]
            if localized.get("from_agent") and localized.get("to_agent")
        ]
        for comm in communications:
            if comm.from_agent not in agent_names or comm.to_agent not in agent_names:
                raise ValueError(t("Every communication must reference existing agents."))

        scope = resolve_scope_folder(self.scope_edit.text().strip())
        return AgentTaskSpec(
            title=title,
            objective=objective,
            scope_folder=str(scope),
            sandbox_mode=_combo_value(self.sandbox_combo),
            approval_policy="per-tool permissions",
            provider=provider,
            model=model,
            model_fallbacks=self._collect_fallbacks(),
            reasoning_effort=_combo_value(self.reasoning_combo),
            max_runtime_minutes=self.runtime_minutes.value(),
            max_turns=self.max_turns.value(),
            allow_shell=self._permission_enabled(self.allow_shell),
            allow_network=self._permission_enabled(self.allow_network),
            allow_git=self._permission_enabled(self.allow_git),
            allow_file_create=self._permission_enabled(self.allow_create),
            allow_file_edit=self._permission_enabled(self.allow_edit),
            allow_file_delete=self._permission_enabled(self.allow_delete),
            shell_permission_mode=_combo_value(self.allow_shell),
            network_permission_mode=_combo_value(self.allow_network),
            git_permission_mode=_combo_value(self.allow_git),
            file_create_permission_mode=_combo_value(self.allow_create),
            file_edit_permission_mode=_combo_value(self.allow_edit),
            file_delete_permission_mode=_combo_value(self.allow_delete),
            allowed_file_globs=self._split_globs(self.allowed_globs_edit.text()),
            blocked_file_globs=self._split_globs(self.blocked_globs_edit.text()),
            required_context=self.required_context_edit.toPlainText().strip(),
            completion_criteria=self.completion_edit.toPlainText().strip(),
            report_format=_combo_value(self.report_combo),
            agents=agents,
            communications=communications,
            parallel_read_only_briefing=self.parallel_briefing.isChecked(),
            parallel_execution=self.parallel_execution.isChecked(),
            max_parallel_agents=self.max_parallel_agents.value(),
            full_turn_max_tokens=self.full_turn_tokens.value(),
            delta_turn_max_tokens=self.delta_turn_tokens.value(),
            read_only_max_tokens=self.read_only_tokens.value(),
            agent_temperature=self.agent_temperature.value(),
            tool_result_text_limit=self.tool_text_limit.value(),
            tool_result_command_limit=self.tool_command_limit.value(),
            tool_result_value_limit=self.tool_value_limit.value(),
            tool_result_list_limit=self.tool_list_limit.value(),
            visible_files_full_limit=self.visible_files_full_limit.value(),
            visible_files_delta_limit=self.visible_files_delta_limit.value(),
        )

    @staticmethod
    def _split_globs(raw: str) -> list[str]:
        """Split globs."""
        return [part.strip() for part in raw.split(",") if part.strip()]

    @staticmethod
    def _format_spec(spec: AgentTaskSpec) -> str:
        """Format spec."""
        labels = {
            "title": "Title",
            "objective": "Objective",
            "scope_folder": "Filesystem Scope",
            "sandbox_mode": "Sandbox",
            "provider": "Provider",
            "model": "Model",
            "reasoning_effort": "Reasoning",
            "max_runtime_minutes": "Time limit",
            "max_turns": "Turn limit",
            "allow_shell": "Shell",
            "allow_network": "Network",
            "allow_git": "Git",
            "allow_file_create": "Create files",
            "allow_file_edit": "Edit files",
            "allow_file_delete": "Delete files",
            "shell_permission_mode": "Shell",
            "network_permission_mode": "Network",
            "git_permission_mode": "Git",
            "file_create_permission_mode": "Create files",
            "file_edit_permission_mode": "Edit files",
            "file_delete_permission_mode": "Delete files",
            "allowed_file_globs": "Allow globs",
            "blocked_file_globs": "Block globs",
            "required_context": "Context",
            "completion_criteria": "Done when",
            "report_format": "Report",
            "model_fallbacks": "Fallback Model",
            "agents": "Agents",
            "communications": "Communications",
            "parallel_read_only_briefing": "Briefing",
            "parallel_execution": "Parallel work",
            "max_parallel_agents": "Max parallel agents",
            "full_turn_max_tokens": "Full turn max tokens",
            "delta_turn_max_tokens": "Delta turn max tokens",
            "read_only_max_tokens": "Read-only max tokens",
            "agent_temperature": "Agent temperature",
            "tool_result_text_limit": "Tool text chars",
            "tool_result_command_limit": "Command output chars",
            "tool_result_value_limit": "Nested value chars",
            "tool_result_list_limit": "Tool list items",
            "visible_files_full_limit": "Full visible files",
            "visible_files_delta_limit": "Delta visible files",
        }
        lines: list[str] = []
        for key, value in asdict(spec).items():
            if key == "approval_policy":
                continue
            label = t(labels.get(key, key.replace("_", " ").title()))
            lines.append(f"{label}: {AgentTaskDialog._format_spec_value(key, value)}")
        return "\n".join(lines)

    @staticmethod
    def _format_spec_value(key: str, value) -> str:  # noqa: ANN001
        """Format one task-spec value for a localized human preview."""
        if isinstance(value, bool):
            return t("On") if value else t("Off")
        if isinstance(value, list):
            if not value:
                return t("None")
            if key == "agents":
                return "\n" + "\n".join(AgentTaskDialog._format_agent_preview(agent) for agent in value)
            if key == "communications":
                return "\n" + "\n".join(AgentTaskDialog._format_communication_preview(comm) for comm in value)
            return json.dumps(value, indent=2, ensure_ascii=False)
        if isinstance(value, str):
            if not value:
                return t("None")
            legacy_values = {
                "never": "never permit",
            }
            value = legacy_values.get(value, value)
            option_groups = (
                _SANDBOX_OPTIONS,
                _AGENT_PROVIDER_OPTIONS,
                _MAP_AGENT_PROVIDER_OPTIONS,
                _PERMISSION_OPTIONS,
                _REASONING_OPTIONS,
                _REPORT_OPTIONS,
            )
            if any(value in options for options in option_groups):
                return t(value)
        return str(value)

    @staticmethod
    def _format_agent_preview(agent: dict) -> str:
        """Format an agent row for the preview dialog."""
        fields = (
            ("name", "Name", _display_agent_name),
            ("role", "Role", _display_role),
            ("provider", "Provider", AgentTaskDialog._format_spec_value),
            ("model", "Model", AgentTaskDialog._format_spec_value),
            ("responsibility", "Responsibility", None),
        )
        parts: list[str] = []
        for key, label, formatter in fields:
            raw = str(agent.get(key) or "")
            if formatter is None:
                value = raw or t("None")
            elif formatter is AgentTaskDialog._format_spec_value:
                value = formatter(key, raw)
            else:
                value = formatter(raw)
            parts.append(f"  {t(label)}: {value}")
        return "- " + "\n".join(parts).lstrip()

    @staticmethod
    def _format_communication_preview(comm: dict) -> str:
        """Format a communication row for the preview dialog."""
        fields = (
            ("from_agent", "From", _display_agent_name),
            ("to_agent", "To", _display_agent_name),
            ("phase", "Phase", _display_phase),
            ("trigger", "Trigger", None),
            ("message", "Message", None),
        )
        parts: list[str] = []
        for key, label, formatter in fields:
            raw = str(comm.get(key) or "")
            value = formatter(raw) if formatter is not None else (raw or t("None"))
            parts.append(f"  {t(label)}: {value}")
        return "- " + "\n".join(parts).lstrip()

    @classmethod
    def _task_history_root(cls) -> Path:
        """Handle task history root for agent task dialog."""
        return AGENT_RUNS_DIR

    @classmethod
    def _last_task_path(cls) -> Path:
        """Handle last task path for agent task dialog."""
        return cls._task_history_root() / "last_task.json"

    @classmethod
    def _save_last_task_spec(cls, spec: AgentTaskSpec) -> None:
        """Save last task spec."""
        path = cls._last_task_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(asdict(spec), indent=2), encoding="utf-8")
        except OSError:
            pass

    @classmethod
    def _load_last_task_spec(cls) -> AgentTaskSpec | None:
        """Load last task spec."""
        candidates = [cls._last_task_path()]
        root = cls._task_history_root()
        if root.exists():
            run_task_files = sorted(
                (path / "task.json" for path in root.iterdir() if path.is_dir() and (path / "task.json").exists()),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
            candidates.extend(run_task_files)
        for path in candidates:
            if not path.exists():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return agent_task_spec_from_dict(data)
            except Exception:
                continue
        return None


class _RelationshipItem(QGraphicsRectItem):
    """Model relationship item."""
    def __init__(self, index: int, click_callback: Callable[[int], None], *args):
        """Initialize the relationship item instance."""
        super().__init__(*args)
        self._index = index
        self._click_callback = click_callback
        self.setAcceptHoverEvents(True)
        self.setBrush(QBrush(QColor(216, 161, 69, 1)))
        self.setPen(QPen(Qt.PenStyle.NoPen))
        self.setZValue(5)

    def hoverEnterEvent(self, event):  # noqa: N802
        """Handle hover enter event for relationship item."""
        self.setBrush(QBrush(QColor(216, 161, 69, 32)))
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):  # noqa: N802
        """Handle hover leave event for relationship item."""
        self.setBrush(QBrush(QColor(216, 161, 69, 1)))
        super().hoverLeaveEvent(event)

    def mousePressEvent(self, event):  # noqa: N802
        """Handle mouse press event for relationship item."""
        self._click_callback(self._index)
        event.accept()


class _RelationshipAgentItem(QGraphicsItemGroup):
    """Model relationship agent item."""
    def __init__(
        self,
        index: int,
        click_callback: Callable[[int], None],
        move_callback: Callable[[int, float, float], None],
        release_callback: Callable[[], None],
        x: float,
        y: float,
        name: str,
        role: str,
    ):
        """Initialize the relationship agent item instance."""
        super().__init__()
        self._index = index
        self._click_callback = click_callback
        self._move_callback = move_callback
        self._release_callback = release_callback
        self._alive = True
        self.setAcceptHoverEvents(True)
        self.setFlag(QGraphicsItemGroup.GraphicsItemFlag.ItemIsMovable, True)
        self.setFlag(QGraphicsItemGroup.GraphicsItemFlag.ItemSendsGeometryChanges, True)
        self.setZValue(3)
        colors = theme_colors()
        shadow = QGraphicsEllipseItem(4, 5, 144, 72)
        shadow.setBrush(QBrush(QColor(0, 0, 0, 72)))
        shadow.setPen(QPen(Qt.PenStyle.NoPen))
        self.addToGroup(shadow)
        self._node = QGraphicsRectItem(0, 0, 144, 72)
        self._node.setBrush(QBrush(QColor(colors["surface"])))
        self._node.setPen(QPen(QColor(colors["accent"]), 1.5))
        self.addToGroup(self._node)
        name_item = QGraphicsTextItem(name)
        name_item.setDefaultTextColor(QColor(colors["text"]))
        name_item.setFont(QFont("Segoe UI", 9, QFont.Weight.DemiBold))
        name_item.setTextWidth(126)
        name_item.setPos(12, 12)
        name_item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.addToGroup(name_item)
        role_item = QGraphicsTextItem(role)
        role_item.setDefaultTextColor(QColor(colors["text_dim"]))
        role_item.setFont(QFont("Segoe UI", 8))
        role_item.setTextWidth(126)
        role_item.setPos(12, 36)
        role_item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.addToGroup(role_item)
        self.setPos(x, y)

    def hoverEnterEvent(self, event):  # noqa: N802
        """Handle hover enter event for relationship agent item."""
        self._node.setBrush(QBrush(QColor(theme_colors()["raised"])))
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):  # noqa: N802
        """Handle hover leave event for relationship agent item."""
        self._node.setBrush(QBrush(QColor(theme_colors()["surface"])))
        super().hoverLeaveEvent(event)

    def mousePressEvent(self, event):  # noqa: N802
        """Handle mouse press event for relationship agent item."""
        self._click_callback(self._index)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):  # noqa: N802
        """Handle mouse release event for relationship agent item."""
        super().mouseReleaseEvent(event)
        self._move_callback(self._index, self.pos().x(), self.pos().y())
        self._release_callback()

    def itemChange(self, change, value):  # noqa: N802
        """Handle item change for relationship agent item."""
        if self._alive and change == QGraphicsItemGroup.GraphicsItemChange.ItemPositionHasChanged:
            pos = self.pos()
            self._move_callback(self._index, pos.x(), pos.y())
        return super().itemChange(change, value)

    def mark_dead(self) -> None:
        """Handle mark dead for relationship agent item."""
        self._alive = False


class _LiveAgentItem(QGraphicsItemGroup):
    """Model live agent item."""
    WIDTH = 220
    HEIGHT = 150
    TEXT_WIDTH = 196
    ACTIVITY_VFX_SIZE = 250
    GRIP = 16          # bottom-right resize handle, in item-local coords
    MIN_SCALE = 0.6
    MAX_SCALE = 2.2
    _CLICK_SLOP = 5    # scene px of movement below which a press counts as a click

    def __init__(
        self,
        index: int,
        click_callback: Callable[[int], None],
        x: float,
        y: float,
        name: str,
        role: str,
        status: str,
        objective: str,
        health: str,
        active: bool,
        selected: bool,
        scale: float = 1.0,
        on_geometry_change: Callable[[int, float, float, float], None] | None = None,
    ):
        """Initialize the live agent item instance."""
        super().__init__()
        self._index = index
        self._click_callback = click_callback
        self._on_geometry_change = on_geometry_change
        self._scale_factor = scale
        self._resizing = False
        self._press_scene = QPointF()
        self.setAcceptHoverEvents(True)
        self.setFlag(QGraphicsItemGroup.GraphicsItemFlag.ItemIsMovable, True)
        self.setFlag(QGraphicsItemGroup.GraphicsItemFlag.ItemSendsGeometryChanges, True)
        self.setZValue(5 if active or selected else 3)

        colors = theme_colors()
        border = colors["accent"] if active else colors["border"]
        fill = colors["accent_soft"] if active else colors["surface"]
        if selected:
            border = colors["accent_fill"]
            fill = colors["accent_strong"]

        self.activity_vfx: SpeakingRippleGraphicsItem | None = None
        if active:
            # The old stacked amber ellipses looked like a selection glow.
            # Play the floating logo's speaking ripple behind the active card.
            self.activity_vfx = SpeakingRippleGraphicsItem(self.ACTIVITY_VFX_SIZE)
            self.activity_vfx.set_vfx_sources(str(DOLL_ASSETS_DIR / "vfx"))
            self.activity_vfx.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            self.activity_vfx.setPos(
                (self.WIDTH - self.ACTIVITY_VFX_SIZE) / 2,
                (self.HEIGHT - self.ACTIVITY_VFX_SIZE) / 2,
            )
            self.activity_vfx.setZValue(-2)
            self.activity_vfx.start()
            self.addToGroup(self.activity_vfx)

        shadow = QGraphicsEllipseItem(4, 6, self.WIDTH, self.HEIGHT)
        shadow.setBrush(QBrush(QColor(0, 0, 0, 64)))
        shadow.setPen(QPen(Qt.PenStyle.NoPen))
        shadow.setZValue(-1)
        self.addToGroup(shadow)

        node = QGraphicsRectItem(0, 0, self.WIDTH, self.HEIGHT)
        node.setBrush(QBrush(QColor(fill)))
        node.setPen(QPen(QColor(border), 2.2 if active or selected else 1.3))
        self.addToGroup(node)

        name_item = QGraphicsTextItem(name)
        name_item.setDefaultTextColor(QColor(colors["text"]))
        name_item.setFont(QFont("Segoe UI", 9, QFont.Weight.DemiBold))
        name_item.setTextWidth(self.TEXT_WIDTH)
        name_item.setPos(12, 10)
        name_item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.addToGroup(name_item)

        role_item = QGraphicsTextItem(role)
        role_item.setDefaultTextColor(QColor(colors["text_dim"]))
        role_item.setFont(QFont("Segoe UI", 8))
        role_item.setTextWidth(self.TEXT_WIDTH)
        role_item.setPos(12, 32)
        role_item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.addToGroup(role_item)

        status_item = QGraphicsTextItem(status or "Waiting")
        status_item.setDefaultTextColor(QColor(colors["accent"] if active else colors["label"]))
        status_item.setFont(QFont("Segoe UI", 8, QFont.Weight.DemiBold if active else QFont.Weight.Normal))
        status_item.setTextWidth(self.TEXT_WIDTH)
        status_item.setPos(12, 54)
        status_item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.addToGroup(status_item)

        objective_item = QGraphicsTextItem(objective or "No current objective")
        objective_item.setDefaultTextColor(QColor(colors["label"]))
        objective_item.setFont(QFont("Segoe UI", 7))
        objective_item.setTextWidth(self.TEXT_WIDTH)
        objective_item.setPos(12, 78)
        objective_item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.addToGroup(objective_item)

        health_item = QGraphicsTextItem(health)
        health_item.setDefaultTextColor(QColor(colors["text_dim"]))
        health_item.setFont(QFont("Segoe UI", 7))
        health_item.setTextWidth(self.TEXT_WIDTH)
        health_item.setPos(12, 122)
        health_item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.addToGroup(health_item)

        grip = QGraphicsRectItem(self.WIDTH - self.GRIP, self.HEIGHT - self.GRIP, self.GRIP, self.GRIP)
        grip.setBrush(QBrush(QColor(border)))
        grip.setPen(QPen(QColor(colors["on_accent"]), 1))
        grip.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.addToGroup(grip)

        self.setScale(scale)
        self.setPos(x, y)

    def hoverEnterEvent(self, event):  # noqa: N802
        """Handle hover enter event for live agent item."""
        self.setOpacity(0.88)
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):  # noqa: N802
        """Handle hover leave event for live agent item."""
        self.setOpacity(1.0)
        super().hoverLeaveEvent(event)

    def _in_grip(self, event) -> bool:
        """Handle in grip for live agent item."""
        pos = event.pos()  # item-local coords (independent of the group's scale)
        return pos.x() >= self.WIDTH - self.GRIP and pos.y() >= self.HEIGHT - self.GRIP

    def _emit_geometry(self) -> None:
        """Emit geometry."""
        if self._on_geometry_change is not None:
            p = self.pos()
            self._on_geometry_change(self._index, p.x(), p.y(), self._scale_factor)

    def mousePressEvent(self, event):  # noqa: N802
        """Handle mouse press event for live agent item."""
        self._press_scene = event.scenePos()
        if self._in_grip(event):
            self._resizing = True
            event.accept()
            return
        self._resizing = False
        super().mousePressEvent(event)  # arms the group's built-in drag-move

    def mouseMoveEvent(self, event):  # noqa: N802
        """Handle mouse move event for live agent item."""
        if self._resizing:
            origin = self.scenePos()  # top-left; unaffected by setScale
            dx = event.scenePos().x() - origin.x()
            dy = event.scenePos().y() - origin.y()
            raw = max(dx / self.WIDTH, dy / self.HEIGHT)
            self._scale_factor = max(self.MIN_SCALE, min(self.MAX_SCALE, raw))
            self.setScale(self._scale_factor)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):  # noqa: N802
        """Handle mouse release event for live agent item."""
        if self._resizing:
            self._resizing = False
            event.accept()
            self._emit_geometry()
            return
        super().mouseReleaseEvent(event)
        moved = (event.scenePos() - self._press_scene).manhattanLength() >= self._CLICK_SLOP
        event.accept()
        if moved:
            self._emit_geometry()
        else:
            # A click (not a drag): selection redraws the scene and deletes this
            # item, so it must be the very last thing we touch on self.
            self._click_callback(self._index)


def _fit_list_to_rows(lw: QListWidget, rows: int) -> None:
    """Pin a list to exactly *rows* visible rows so two lists stay the same height.

    Uses font metrics (deterministic and identical across empty/populated lists)
    rather than the row size hint, and fixes the height so the list does not steal
    vertical space from the editing fields below it when the window grows.
    """
    row_h = lw.fontMetrics().height() + 6
    height = row_h * rows + 2 * lw.frameWidth() + 4
    lw.setFixedHeight(height)


class AgentCommunicationMapWindow(QDialog):
    """Visual mockup for multi-agent communication setup."""

    def __init__(self, task_dialog: AgentTaskDialog, parent: QWidget | None = None):
        """Initialize the agent communication map window instance."""
        super().__init__(parent)
        self._task_dialog = task_dialog
        self._agent_map_positions: dict[str, tuple[float, float]] = {}
        self._relationship_nodes: list[_RelationshipAgentItem] = []
        self._dragging_map = False
        self.setWindowTitle(t("Agent Communication Map"))
        self.setMinimumSize(1040, 620)
        enable_standard_window_controls(self)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll_content = QWidget()
        content_root = QVBoxLayout(scroll_content)
        content_root.setContentsMargins(0, 0, 0, 0)
        content_root.setSpacing(10)
        scroll.setWidget(scroll_content)
        root.addWidget(scroll, stretch=1)

        toolbar = QHBoxLayout()
        add_agent_btn = QPushButton("Add Agent")
        remove_agent_btn = QPushButton("Remove Agent")
        add_comm_btn = QPushButton("Add Communication")
        remove_comm_btn = QPushButton("Remove Communication")
        pair_btn = QPushButton("Create Pair Exchanges")
        reset_btn = QPushButton("Reset to Default")
        reset_btn.setToolTip("Discard the current agents and communications and restore the defaults")
        reset_btn.setStyleSheet(
            "QPushButton { border: 1px solid #c0392b; color: #c0392b; }"
            "QPushButton:hover { background: #3a2020; }"
        )
        refresh_btn = QPushButton("Refresh")
        add_agent_btn.clicked.connect(self._add_agent)
        remove_agent_btn.clicked.connect(self._remove_agent)
        add_comm_btn.clicked.connect(self._add_communication)
        remove_comm_btn.clicked.connect(self._remove_selected_exchange)
        pair_btn.clicked.connect(self._create_pairs)
        reset_btn.clicked.connect(self._reset_to_default)
        refresh_btn.clicked.connect(self.refresh)
        toolbar.addWidget(add_agent_btn)
        toolbar.addWidget(remove_agent_btn)
        toolbar.addWidget(add_comm_btn)
        toolbar.addWidget(remove_comm_btn)
        toolbar.addWidget(pair_btn)
        toolbar.addStretch()
        toolbar.addWidget(reset_btn)
        toolbar.addWidget(refresh_btn)
        content_root.addLayout(toolbar)

        vertical_splitter = QSplitter(Qt.Orientation.Vertical)
        vertical_splitter.setChildrenCollapsible(False)
        vertical_splitter.setHandleWidth(10)
        colors = theme_colors()
        vertical_splitter.setStyleSheet(
            f"QSplitter::handle:vertical {{ background: {colors['border']}; margin: 3px 0px; }}"
            f"QSplitter::handle:vertical:hover {{ background: {colors['accent_fill']}; }}"
        )
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)

        agent_panel = QWidget()
        agent_layout = QVBoxLayout(agent_panel)
        agent_layout.setContentsMargins(0, 0, 8, 0)
        agent_layout.setSpacing(8)
        agent_layout.addWidget(QLabel("Agents"))
        self.window_agent_list = QListWidget()
        self.window_agent_list.currentRowChanged.connect(self._load_agent_row)
        _fit_list_to_rows(self.window_agent_list, 5)
        agent_layout.addWidget(self.window_agent_list)
        agent_form = _expanding_form_layout()
        agent_form.setSpacing(8)
        self.map_agent_name = QLineEdit()
        self.map_agent_role = _NoScrollCombo()
        self.map_agent_role.setEditable(True)
        _add_translated_combo_items(self.map_agent_role, _AGENT_ROLE_OPTIONS)
        self.map_agent_provider = _NoScrollCombo()
        self.map_agent_provider.setEditable(False)
        self._task_dialog._populate_agent_override_provider_combo(self.map_agent_provider)
        self.map_agent_model = QLineEdit()
        self.map_agent_model.setPlaceholderText("same as task")
        self.map_agent_responsibility = QTextEdit()
        self.map_agent_responsibility.setMinimumHeight(80)
        self.map_agent_responsibility.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.map_agent_name.textChanged.connect(self._save_agent_form)
        self.map_agent_role.currentTextChanged.connect(self._map_agent_role_changed)
        self.map_agent_provider.currentTextChanged.connect(self._save_agent_form)
        self.map_agent_model.textChanged.connect(self._save_agent_form)
        self.map_agent_responsibility.textChanged.connect(self._save_agent_form)
        agent_form.addRow("Name", self.map_agent_name)
        agent_form.addRow("Role", self.map_agent_role)
        agent_form.addRow("Provider", self.map_agent_provider)
        agent_form.addRow("Model", self.map_agent_model)
        agent_form.addRow("Responsibility", self.map_agent_responsibility)
        agent_layout.addLayout(agent_form, stretch=1)
        splitter.addWidget(agent_panel)

        comm_panel = QWidget()
        comm_layout = QVBoxLayout(comm_panel)
        comm_layout.setContentsMargins(8, 0, 0, 0)
        comm_layout.setSpacing(8)
        comm_layout.addWidget(QLabel("Communications"))
        self.exchange_list = QListWidget()
        self.exchange_list.currentRowChanged.connect(self._load_exchange_row)
        _fit_list_to_rows(self.exchange_list, 5)
        comm_layout.addWidget(self.exchange_list)
        comm_form = _expanding_form_layout()
        comm_form.setSpacing(8)
        self.map_comm_from = _NoScrollCombo()
        self.map_comm_to = _NoScrollCombo()
        self.map_comm_phase = _NoScrollCombo()
        self.map_comm_phase.setEditable(True)
        _add_translated_combo_items(self.map_comm_phase, _COMMUNICATION_PHASE_OPTIONS)
        self.map_comm_trigger = QLineEdit()
        self.map_comm_trigger.setPlaceholderText("When should this exchange happen?")
        self.map_comm_message = QTextEdit()
        self.map_comm_message.setMinimumHeight(80)
        self.map_comm_message.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.map_comm_message.setPlaceholderText("What should be exchanged: findings, files, decisions, blockers, tests, or final notes.")
        self.map_comm_from.currentTextChanged.connect(self._save_exchange_form)
        self.map_comm_to.currentTextChanged.connect(self._save_exchange_form)
        self.map_comm_phase.currentTextChanged.connect(self._save_exchange_form)
        self.map_comm_trigger.textChanged.connect(self._save_exchange_form)
        self.map_comm_message.textChanged.connect(self._save_exchange_form)
        comm_form.addRow("From", self.map_comm_from)
        comm_form.addRow("To", self.map_comm_to)
        comm_form.addRow("Phase", self.map_comm_phase)
        comm_form.addRow("Trigger", self.map_comm_trigger)
        comm_form.addRow("Message", self.map_comm_message)
        comm_layout.addLayout(comm_form, stretch=1)
        splitter.addWidget(comm_panel)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        vertical_splitter.addWidget(splitter)

        relationship_panel = QWidget()
        relationship_layout = QVBoxLayout(relationship_panel)
        relationship_layout.setContentsMargins(0, 10, 0, 0)
        relationship_layout.setSpacing(6)
        relationship_layout.addWidget(QLabel("Relationship / Exchange Map"))
        self.relationship_scene = QGraphicsScene(self)
        self.relationship_view = QGraphicsView(self.relationship_scene)
        self.relationship_view.setMinimumHeight(190)
        self.relationship_view.setStyleSheet(
            f"QGraphicsView {{ background: {colors['bg']}; border: 1px solid {colors['border']}; }}"
        )
        relationship_layout.addWidget(self.relationship_view, stretch=1)
        vertical_splitter.addWidget(relationship_panel)
        vertical_splitter.setStretchFactor(0, 2)
        vertical_splitter.setStretchFactor(1, 3)
        vertical_splitter.setSizes([330, 260])
        content_root.addWidget(vertical_splitter, stretch=1)

        self._loading = False
        footer = QLabel("Select an agent or communication, or click an exchange in the bottom relationship map to edit it above.")
        footer.setStyleSheet("color: #777;")
        content_root.addWidget(footer)
        localize_widget_tree(self)
        fit_window_to_screen(self, preferred_width=1100, preferred_height=700)

    def _reset_to_default(self) -> None:
        """Confirm, then restore the default agents and communications."""
        confirm = QMessageBox(self)
        confirm.setIcon(QMessageBox.Icon.Warning)
        confirm.setWindowTitle(t("Reset to default?"))
        confirm.setText(t("Replace the current agents and communications with the defaults?"))
        confirm.setInformativeText(
            t("This discards every agent and communication you have configured here "
              "and restores the default Coordinator / Builder / Reviewer setup. "
              "This cannot be undone.")
        )
        confirm.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        confirm.setDefaultButton(QMessageBox.StandardButton.No)
        if confirm.exec() != QMessageBox.StandardButton.Yes:
            return
        self._task_dialog.reset_agents_to_default()
        self._agent_map_positions.clear()  # reset the relationship-map layout too
        self.refresh()

    def refresh(self) -> None:
        """Refresh the agent communication map window workflow."""
        current_agent = self.window_agent_list.currentRow() if hasattr(self, "window_agent_list") else 0
        current_exchange = self.exchange_list.currentRow() if hasattr(self, "exchange_list") else 0
        self._loading = True
        self.window_agent_list.clear()
        self.exchange_list.clear()
        agents = self._task_dialog._agent_specs
        communications = self._task_dialog._communication_specs
        for agent in agents:
            self.window_agent_list.addItem(QListWidgetItem(self._task_dialog._agent_label(agent)))
        for idx, comm in enumerate(communications):
            item = QListWidgetItem(self._communication_label(comm))
            item.setData(Qt.ItemDataRole.UserRole, idx)
            self.exchange_list.addItem(item)
        names = self._task_dialog._agent_names()
        self.map_comm_from.clear()
        self.map_comm_to.clear()
        for name in names:
            self.map_comm_from.addItem(_display_agent_name(name), name)
            self.map_comm_to.addItem(_display_agent_name(name), name)
        self._loading = False
        if self.window_agent_list.count():
            self.window_agent_list.setCurrentRow(max(0, min(current_agent, self.window_agent_list.count() - 1)))
        if self.exchange_list.count():
            self.exchange_list.setCurrentRow(max(0, min(current_exchange, self.exchange_list.count() - 1)))
        self._load_agent_row(self.window_agent_list.currentRow())
        self._load_exchange_row(self.exchange_list.currentRow())
        self._draw_relationship_map()

    def _draw_relationship_map(self) -> None:
        """Handle draw relationship map for agent communication map window."""
        colors = theme_colors()
        for node in self._relationship_nodes:
            node.mark_dead()
        self._relationship_nodes.clear()
        self.relationship_scene.clear()
        self.relationship_scene.setSceneRect(0, 0, 860, 260)
        bg = QPainterPath()
        bg.addRoundedRect(8, 8, 844, 244, 14, 14)
        self.relationship_scene.addPath(
            bg,
            QPen(QColor(colors["border"]), 1),
            QBrush(QColor(colors["bg"])),
        )
        grid = QColor(colors["border"])
        grid.setAlpha(90)
        for x in range(40, 840, 40):
            self.relationship_scene.addLine(x, 22, x, 246, QPen(grid, 0.8))
        for y in range(40, 240, 40):
            self.relationship_scene.addLine(22, y, 838, y, QPen(grid, 0.8))
        agents = self._task_dialog._agent_specs
        communications = self._task_dialog._communication_specs
        default_positions = self._relationship_positions(len(agents))
        centers: dict[str, tuple[float, float]] = {}

        for idx, agent in enumerate(agents):
            name = agent.get("name") or f"Agent {idx + 1}"
            role = agent.get("role") or "Agent"
            x, y = self._agent_map_positions.get(name, default_positions[idx])
            centers[name] = (x + 72, y + 36)
            node = _RelationshipAgentItem(
                idx,
                self._select_agent_from_map,
                self._move_agent_on_map,
                self._draw_relationship_map,
                x,
                y,
                _display_agent_name(name),
                _display_role(role),
            )
            self._relationship_nodes.append(node)
            self.relationship_scene.addItem(node)

        for idx, comm in enumerate(communications):
            source = comm.get("from_agent", "")
            target = comm.get("to_agent", "")
            if source not in centers or target not in centers:
                continue
            sx, sy = centers[source]
            tx, ty = centers[target]
            sx_edge, sy_edge, tx_edge, ty_edge = self._edge_points(sx, sy, tx, ty)
            bidirectional = any(
                other is not comm
                and other.get("from_agent", "") == target
                and other.get("to_agent", "") == source
                for other in communications
            )
            self._draw_directed_arrow(
                sx_edge,
                sy_edge,
                tx_edge,
                ty_edge,
                bidirectional=bidirectional,
            )
            mx = (sx + tx) / 2
            my = (sy + ty) / 2
            item = _RelationshipItem(idx, self._select_exchange_from_map, mx - 82, my - 18, 164, 36)
            self.relationship_scene.addItem(item)
            text = QGraphicsTextItem(_display_phase(comm.get("phase") or "Exchange"))
            text.setDefaultTextColor(QColor(colors["text"]))
            text.setFont(QFont("Segoe UI", 8, QFont.Weight.DemiBold))
            text.setTextWidth(150)
            text.setPos(mx - 74, my - 14)
            text.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            text.setZValue(6)
            self.relationship_scene.addItem(text)

    def _edge_points(self, sx: float, sy: float, tx: float, ty: float) -> tuple[float, float, float, float]:
        """Handle edge points for agent communication map window."""
        dx, dy = tx - sx, ty - sy
        length = max(1.0, math.hypot(dx, dy))
        ux, uy = dx / length, dy / length
        half_w, half_h = 72.0, 36.0
        border_offset = min(
            half_w / max(abs(ux), 0.001),
            half_h / max(abs(uy), 0.001),
        )
        gap = 8.0
        start_offset = border_offset + gap
        end_offset = border_offset + gap
        return (
            sx + ux * start_offset,
            sy + uy * start_offset,
            tx - ux * end_offset,
            ty - uy * end_offset,
        )

    def _draw_directed_arrow(
        self,
        sx: float,
        sy: float,
        tx: float,
        ty: float,
        *,
        bidirectional: bool = False,
    ) -> None:
        """Draw a directed exchange; add a reverse head only for paired routes."""
        accent = QColor(theme_colors()["accent_fill"])
        pen = QPen(accent, 2.0)
        self.relationship_scene.addLine(sx, sy, tx, ty, pen)
        dx, dy = tx - sx, ty - sy
        length = max(1.0, math.hypot(dx, dy))
        ux, uy = dx / length, dy / length
        px, py = -uy, ux
        size = 10
        arrowheads = [(tx, ty, 1)]
        if bidirectional:
            arrowheads.append((sx, sy, -1))
        for ax, ay, tip_dir in arrowheads:
            bx = ax - tip_dir * ux * size
            by = ay - tip_dir * uy * size
            left = (bx + px * size * 0.55, by + py * size * 0.55)
            right = (bx - px * size * 0.55, by - py * size * 0.55)
            path = QPainterPath()
            path.moveTo(ax, ay)
            path.lineTo(left[0], left[1])
            path.lineTo(right[0], right[1])
            path.closeSubpath()
            self.relationship_scene.addPath(path, QPen(accent), QBrush(accent))

    def _relationship_positions(self, count: int) -> list[tuple[float, float]]:
        """Handle relationship positions for agent communication map window."""
        if count <= 0:
            return []
        cx, cy = 430, 130
        rx, ry = 300, 74
        return [
            (
                cx + math.cos(-math.pi / 2 + 2 * math.pi * idx / count) * rx - 72,
                cy + math.sin(-math.pi / 2 + 2 * math.pi * idx / count) * ry - 36,
            )
            for idx in range(count)
        ]

    def _select_exchange_from_map(self, index: int) -> None:
        """Handle select exchange from map for agent communication map window."""
        if 0 <= index < self.exchange_list.count():
            self.exchange_list.setCurrentRow(index)
            self._load_exchange_row(index)

    def _select_agent_from_map(self, index: int) -> None:
        """Handle select agent from map for agent communication map window."""
        if 0 <= index < self.window_agent_list.count():
            self.window_agent_list.setCurrentRow(index)
            self._load_agent_row(index)

    def _move_agent_on_map(self, index: int, x: float, y: float) -> None:
        """Handle move agent on map for agent communication map window."""
        if index < 0 or index >= len(self._task_dialog._agent_specs):
            return
        agent = self._task_dialog._agent_specs[index]
        name = agent.get("name") or f"Agent {index + 1}"
        self._agent_map_positions[name] = (x, y)

    def _add_agent(self) -> None:
        """Add agent."""
        self._task_dialog._add_agent()
        self.refresh()

    def _remove_agent(self) -> None:
        """Remove agent."""
        row = self.window_agent_list.currentRow()
        if row < 0:
            return
        self._task_dialog.agent_list.setCurrentRow(row)
        self._task_dialog._remove_agent()
        self.refresh()

    def _add_communication(self) -> None:
        """Add communication."""
        agents = self._task_dialog._agent_names()
        if len(agents) < 2:
            QMessageBox.information(self, t("Communication"), t("Add at least two agents first."))
            return
        self._task_dialog._communication_specs.append({
            "from_agent": agents[0],
            "to_agent": agents[1],
            "phase": "Planning",
            "trigger": "",
            "message": "",
        })
        self._task_dialog._refresh_communication_list()
        self.refresh()
        self.exchange_list.setCurrentRow(self.exchange_list.count() - 1)

    def _create_pairs(self) -> None:
        """Create pairs."""
        self._task_dialog._create_pair_communications()
        self.refresh()

    def _remove_selected_exchange(self) -> None:
        """Remove selected exchange."""
        item = self.exchange_list.currentItem()
        if item is None:
            return
        index = int(item.data(Qt.ItemDataRole.UserRole))
        if 0 <= index < len(self._task_dialog._communication_specs):
            del self._task_dialog._communication_specs[index]
            self._task_dialog._refresh_communication_list()
            self.refresh()

    def _load_agent_row(self, row: int) -> None:
        """Load agent row."""
        if self._loading:
            return
        self._loading = True
        try:
            if row < 0 or row >= len(self._task_dialog._agent_specs):
                self.map_agent_name.clear()
                self.map_agent_role.setCurrentText("")
                _set_combo_value(self.map_agent_provider, "same as task")
                self.map_agent_model.clear()
                self.map_agent_responsibility.clear()
                return
            agent = self._task_dialog._agent_specs[row]
            self.map_agent_name.setText(agent.get("name", ""))
            _set_combo_value(self.map_agent_role, agent.get("role", "Implementer"))
            _set_combo_value(self.map_agent_provider, agent.get("provider", "same as task"))
            self.map_agent_model.setText("" if agent.get("model", "same as task") == "same as task" else agent.get("model", ""))
            self.map_agent_responsibility.setPlainText(agent.get("responsibility", ""))
        finally:
            self._loading = False

    def _map_agent_role_changed(self, _role: str) -> None:
        """Handle map agent role changed for agent communication map window."""
        if self._loading:
            return
        role = _combo_value(self.map_agent_role, "Implementer")
        current = self.map_agent_responsibility.toPlainText().strip()
        template = role_responsibility(role, self._task_dialog._assistant_language())
        if template and (not current or is_role_template(current)):
            self.map_agent_responsibility.setPlainText(template)
        self._save_agent_form()

    def _save_agent_form(self) -> None:
        """Save agent form."""
        if self._loading:
            return
        row = self.window_agent_list.currentRow()
        if row < 0 or row >= len(self._task_dialog._agent_specs):
            return
        old_name = self._task_dialog._agent_specs[row].get("name", "")
        new_name = self.map_agent_name.text().strip() or default_generic_agent_name(
            row + 1,
            self._task_dialog._assistant_language(),
        )
        self._task_dialog._agent_specs[row] = {
            "name": new_name,
            "role": _combo_value(self.map_agent_role, "Implementer"),
            "provider": _combo_value(self.map_agent_provider, "same as task"),
            "model": self.map_agent_model.text().strip() or "same as task",
            "responsibility": self.map_agent_responsibility.toPlainText().strip(),
        }
        if old_name and old_name != new_name:
            for comm in self._task_dialog._communication_specs:
                if comm.get("from_agent") == old_name:
                    comm["from_agent"] = new_name
                if comm.get("to_agent") == old_name:
                    comm["to_agent"] = new_name
        self._task_dialog._refresh_agent_list()
        self._task_dialog._refresh_communication_list()
        self.refresh()

    def _load_exchange_row(self, row: int) -> None:
        """Load exchange row."""
        if self._loading:
            return
        self._loading = True
        try:
            if row < 0 or row >= len(self._task_dialog._communication_specs):
                self.map_comm_from.setCurrentText("")
                self.map_comm_to.setCurrentText("")
                self.map_comm_phase.setCurrentText("")
                self.map_comm_trigger.clear()
                self.map_comm_message.clear()
                return
            comm = self._task_dialog._communication_specs[row]
            _set_combo_value(self.map_comm_from, comm.get("from_agent", ""))
            _set_combo_value(self.map_comm_to, comm.get("to_agent", ""))
            _set_combo_value(self.map_comm_phase, comm.get("phase", "Status update"))
            self.map_comm_trigger.setText(comm.get("trigger", ""))
            self.map_comm_message.setPlainText(comm.get("message", ""))
        finally:
            self._loading = False

    def _save_exchange_form(self) -> None:
        """Save exchange form."""
        if self._loading:
            return
        row = self.exchange_list.currentRow()
        if row < 0 or row >= len(self._task_dialog._communication_specs):
            return
        source = _combo_value(self.map_comm_from)
        target = _combo_value(self.map_comm_to)
        self._task_dialog._communication_specs[row] = {
            "from_agent": source,
            "to_agent": target,
            "phase": _combo_value(self.map_comm_phase, "Status update"),
            "trigger": self.map_comm_trigger.text().strip(),
            "message": self.map_comm_message.toPlainText().strip(),
        }
        self._task_dialog._refresh_communication_list()
        item = self.exchange_list.item(row)
        if item:
            item.setText(self._communication_label(self._task_dialog._communication_specs[row]))

    @staticmethod
    def _communication_label(spec: dict[str, str]) -> str:
        """Handle communication label for agent communication map window."""
        return (
            f"{_display_agent_name(spec.get('from_agent', '?'))} -> "
            f"{_display_agent_name(spec.get('to_agent', '?'))} "
            f"[{_display_phase(spec.get('phase', 'Exchange'))}]"
        )


class AgentCommunicationDialog(QDialog):
    """Small editor for one planned agent-to-agent exchange."""

    def __init__(
        self,
        agents: list[str],
        communication: dict[str, str] | None = None,
        parent: QWidget | None = None,
    ):
        """Initialize the agent communication dialog instance."""
        super().__init__(parent)
        self.communication: dict[str, str] | None = None
        self.setWindowTitle(t("Communication Exchange"))
        self.setMinimumWidth(520)
        enable_standard_window_controls(self)
        data = communication or {}

        root = QVBoxLayout(self)
        form = _expanding_form_layout()
        form.setSpacing(10)

        self.from_combo = _NoScrollCombo()
        self.to_combo = _NoScrollCombo()
        for agent in agents:
            self.from_combo.addItem(_display_agent_name(agent), agent)
            self.to_combo.addItem(_display_agent_name(agent), agent)
        self.phase_combo = _NoScrollCombo()
        self.phase_combo.setEditable(True)
        _add_translated_combo_items(self.phase_combo, _COMMUNICATION_PHASE_OPTIONS)
        self.trigger_edit = QLineEdit()
        self.trigger_edit.setPlaceholderText("When should this exchange happen?")
        self.message_edit = QTextEdit()
        self.message_edit.setMinimumHeight(110)
        self.message_edit.setPlaceholderText(
            "What should be exchanged: findings, files, decisions, blockers, tests, or final notes."
        )

        if data.get("from_agent") in agents:
            _set_combo_value(self.from_combo, data["from_agent"])
        if data.get("to_agent") in agents:
            _set_combo_value(self.to_combo, data["to_agent"])
        if data.get("phase"):
            _set_combo_value(self.phase_combo, data["phase"])
        self.trigger_edit.setText(data.get("trigger", ""))
        self.message_edit.setPlainText(data.get("message", ""))

        form.addRow("From", self.from_combo)
        form.addRow("To", self.to_combo)
        form.addRow("Phase", self.phase_combo)
        form.addRow("Trigger", self.trigger_edit)
        form.addRow("Message", self.message_edit)
        root.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok
        )
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        localize_widget_tree(self)

    def _accept(self) -> None:
        """Handle accept for agent communication dialog."""
        source = _combo_value(self.from_combo)
        target = _combo_value(self.to_combo)
        if not source or not target:
            QMessageBox.warning(self, t("Communication"), t("Choose both agents."))
            return
        if source == target:
            QMessageBox.warning(self, t("Communication"), t("Choose two different agents."))
            return
        self.communication = {
            "from_agent": source,
            "to_agent": target,
            "phase": _combo_value(self.phase_combo, "Status update"),
            "trigger": self.trigger_edit.text().strip(),
            "message": self.message_edit.toPlainText().strip(),
        }
        self.accept()


class AgentNudgeDialog(QDialog):
    """Single-window prompt for injecting a manual message into a live run."""

    def __init__(self, targets: list[str], parent: QWidget | None = None):
        """Initialize the agent nudge dialog instance."""
        super().__init__(parent)
        self.nudge: dict[str, str] | None = None
        self.setWindowTitle(t("Nudge Agent"))
        self.setMinimumWidth(460)
        enable_standard_window_controls(self)

        root = QVBoxLayout(self)
        form = _expanding_form_layout()
        form.setSpacing(10)

        self.target_combo = _NoScrollCombo()
        for target in targets:
            self.target_combo.addItem(_display_agent_name(target), target)
        self.message_edit = QTextEdit()
        self.message_edit.setMinimumHeight(130)
        self.message_edit.setPlaceholderText("Add a short instruction, correction, or context update.")

        form.addRow("To", self.target_combo)
        form.addRow("Message", self.message_edit)
        root.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok
        )
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        localize_widget_tree(self)

    def _accept(self) -> None:
        """Handle accept for agent nudge dialog."""
        target = _combo_value(self.target_combo)
        message = self.message_edit.toPlainText().strip()
        if not target:
            QMessageBox.warning(self, t("Nudge Agent"), t("Choose a target."))
            return
        if not message:
            QMessageBox.warning(self, t("Nudge Agent"), t("Add a message."))
            return
        self.nudge = {"to": target, "message": message}
        self.accept()


class _FitGraphicsView(QGraphicsView):
    """A graphics view that always scales its whole scene to fit the viewport,
    so the meeting diagram shrinks/grows with the panel instead of forcing a
    large minimum size or showing scrollbars."""

    def __init__(self, scene):
        """Initialize the fit graphics view instance."""
        super().__init__(scene)
        self._zoom_factor = 1.0
        self._min_zoom = 0.45
        self._max_zoom = 3.0
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)

    def fit_scene(self) -> None:
        """Handle fit scene for fit graphics view."""
        rect = self.scene().sceneRect() if self.scene() else None
        if rect is not None and not rect.isEmpty():
            self.resetTransform()
            self.fitInView(rect, Qt.AspectRatioMode.KeepAspectRatio)
            if self._zoom_factor != 1.0:
                self.scale(self._zoom_factor, self._zoom_factor)

    def wheelEvent(self, event):  # noqa: N802
        """Zoom the meeting room with the mouse wheel."""
        delta = event.angleDelta().y()
        if delta == 0:
            super().wheelEvent(event)
            return
        step = 1.15 if delta > 0 else 1 / 1.15
        self._zoom_factor = max(self._min_zoom, min(self._max_zoom, self._zoom_factor * step))
        self.fit_scene()
        event.accept()

    def resizeEvent(self, event):  # noqa: N802
        """Resize event."""
        super().resizeEvent(event)
        self.fit_scene()

    def showEvent(self, event):  # noqa: N802
        """Show event."""
        super().showEvent(event)
        self.fit_scene()


class AgentRunWindow(QDialog):
    """Small live log window for a background agent run."""

    log_line = Signal(str)
    trace_entry = Signal(str)
    finished = Signal(str)
    approval_requested = Signal(dict, object)

    def __init__(
        self,
        spec: AgentTaskSpec,
        parent: QWidget | None = None,
        approval_notice_callback: ApprovalNoticeCallback | None = None,
    ):
        """Initialize the agent run window instance."""
        super().__init__(parent)
        self._spec = spec
        self._approval_notice_callback = approval_notice_callback
        self._thread = None
        self._control = None
        self._run_dir: str | None = None
        self._agent_roles = {agent.name: agent.role for agent in spec.agents}
        self._agent_names = [agent.name for agent in spec.agents] or ["Solo"]
        self._active_agent = self._agent_names[0]
        self._selected_agent = self._active_agent
        self._meeting_messages: list[dict[str, str]] = []
        # User drag/resize overrides per agent: name -> {"x","y","scale"}. Persisted
        # here so they survive the full scene rebuild in _draw_live_meeting().
        self._agent_layout: dict[str, dict[str, float]] = {}
        self._pending_trace_entries: list[str] = []
        self._agent_states = {
            name: {
                "role": self._agent_roles.get(name, "Agent"),
                "status": "Waiting",
                "thought": "",
                "objective": "",
                "tool": "",
                "health": {"calls": 0, "total_latency": 0.0, "invalid_json": 0, "repairs": 0, "fallbacks": 0},
                "history": [],
            }
            for name in self._agent_names
        }
        self.setWindowTitle(f"{t('Agent Team')} - {spec.title}")
        self.setMinimumSize(960, 620)
        enable_standard_window_controls(self)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        title = QLabel(f"<b>{spec.title}</b>")
        title.setTextFormat(Qt.TextFormat.RichText)
        root.addWidget(title)

        self.completion_banner = QFrame()
        self.completion_banner.setObjectName("agentCompletionBanner")
        banner_layout = QVBoxLayout(self.completion_banner)
        banner_layout.setContentsMargins(14, 10, 14, 10)
        banner_layout.setSpacing(2)
        self.completion_banner_title = QLabel(t("Agent Team Running"))
        self.completion_banner_title.setObjectName("agentCompletionBannerTitle")
        self.completion_banner_detail = QLabel(t("The run is still working."))
        self.completion_banner_detail.setWordWrap(True)
        banner_layout.addWidget(self.completion_banner_title)
        banner_layout.addWidget(self.completion_banner_detail)
        self.completion_banner.hide()
        root.addWidget(self.completion_banner)

        colors = theme_colors()
        self.approval_panel = QFrame()
        self._approval_style_dark = (
            f"QFrame {{ background: {colors['surface']}; border: 1px solid {colors['border']}; border-radius: 6px; }}"
            f"QLabel {{ color: {colors['text']}; background: transparent; }}"
        )
        self._approval_style_alert = (
            f"QFrame {{ background: {colors['accent_soft']}; border: 2px solid {colors['accent']}; border-radius: 6px; }}"
            f"QLabel {{ color: {colors['text']}; background: transparent; font-weight: 600; }}"
        )
        self.approval_panel.setStyleSheet(self._approval_style_dark)
        approval_layout = QHBoxLayout(self.approval_panel)
        approval_layout.setContentsMargins(10, 8, 10, 8)
        self.approval_label = QLabel()
        self.approval_label.setWordWrap(True)
        approve_btn = QPushButton(t("Approve"))
        deny_btn = QPushButton(t("Decline"))
        approve_btn.clicked.connect(lambda: self._finish_approval(True))
        deny_btn.clicked.connect(lambda: self._finish_approval(False))
        approval_layout.addWidget(self.approval_label, stretch=1)
        approval_layout.addWidget(approve_btn)
        approval_layout.addWidget(deny_btn)
        self.approval_panel.hide()
        self._pending_approval = None
        root.addWidget(self.approval_panel)

        self.tabs = QTabWidget()
        self.meeting_scene = QGraphicsScene(self)
        self.meeting_view = _FitGraphicsView(self.meeting_scene)
        # Small minimum so the panel can shrink and the splitter can redistribute;
        # the view scales its scene to fit, so nothing is clipped.
        self.meeting_view.setMinimumSize(280, 220)
        self.meeting_view.setStyleSheet(
            f"QGraphicsView {{ background: {colors['bg']}; border: 1px solid {colors['border']}; }}"
        )
        agent_detail_panel = QWidget()
        agent_detail_layout = QVBoxLayout(agent_detail_panel)
        agent_detail_layout.setContentsMargins(0, 0, 0, 0)
        agent_detail_layout.setSpacing(8)
        self.agent_summary_view = QTextEdit()
        self.agent_summary_view.setReadOnly(True)
        self.agent_summary_view.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.agent_summary_view.setMaximumHeight(250)
        self.agent_summary_view.setMinimumWidth(240)
        self.agent_activity_view = QTextEdit()
        self.agent_activity_view.setReadOnly(True)
        self.agent_activity_view.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        agent_detail_layout.addWidget(QLabel(t("Agent Detail")))
        agent_detail_layout.addWidget(self.agent_summary_view)
        agent_detail_layout.addWidget(QLabel(t("Recent Activity")))
        agent_detail_layout.addWidget(self.agent_activity_view, stretch=1)
        board_panel = QWidget()
        board_layout = QVBoxLayout(board_panel)
        board_layout.setContentsMargins(0, 0, 0, 0)
        board_layout.setSpacing(8)
        board_layout.addWidget(QLabel(t("Shared Board")))
        self.shared_board_view = QTextEdit()
        self.shared_board_view.setReadOnly(True)
        self.shared_board_view.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.shared_board_view.setMinimumWidth(200)
        board_layout.addWidget(self.shared_board_view, stretch=1)
        meeting_panel = QWidget()
        meeting_panel_layout = QVBoxLayout(meeting_panel)
        meeting_panel_layout.setContentsMargins(0, 0, 0, 0)
        meeting_panel_layout.setSpacing(6)
        meeting_header = QHBoxLayout()
        meeting_header.addWidget(QLabel(t("Meeting")))
        meeting_header.addStretch()
        self.reset_layout_btn = QPushButton(t("Reset Layout"))
        self.reset_layout_btn.setToolTip(t("Restore every agent card to its default position and size"))
        self.reset_layout_btn.clicked.connect(self._reset_agent_layout)
        meeting_header.addWidget(self.reset_layout_btn)
        meeting_panel_layout.addLayout(meeting_header)
        meeting_panel_layout.addWidget(self.meeting_view, stretch=1)
        meeting_splitter = QSplitter(Qt.Orientation.Horizontal)
        meeting_splitter.setChildrenCollapsible(False)
        meeting_splitter.addWidget(meeting_panel)
        meeting_splitter.addWidget(board_panel)
        meeting_splitter.addWidget(agent_detail_panel)
        # Give the right-hand "Agent Detail / Recent Activity" panel more room.
        meeting_splitter.setStretchFactor(0, 4)
        meeting_splitter.setStretchFactor(1, 2)
        meeting_splitter.setStretchFactor(2, 4)
        meeting_splitter.setSizes([460, 240, 460])
        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.trace_view = QTextEdit()
        self.trace_view.setReadOnly(True)
        self.trace_view.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.trace_view.setPlaceholderText(t("Model prompts, responses, parsed JSON, and tool payloads appear here while the task runs."))
        self.final_view = QTextEdit()
        self.final_view.setReadOnly(True)
        self.final_view.setPlaceholderText(t("Final report appears here when the task finishes."))
        self.tabs.addTab(meeting_splitter, t("Meeting"))
        self.tabs.addTab(self.log_view, t("Live Log"))
        self.tabs.addTab(self.trace_view, t("Model Trace"))
        self.tabs.addTab(self.final_view, t("Final Report"))
        self.tabs.currentChanged.connect(self._flush_trace_if_visible)
        root.addWidget(self.tabs, stretch=1)
        self._refresh_shared_board()
        self._draw_live_meeting()

        row = QHBoxLayout()
        self.status_lbl = QLabel(t("Starting..."))
        self.diff_btn = QPushButton(t("View Diff"))
        self.diff_btn.setEnabled(False)
        self.diff_btn.clicked.connect(self._open_diff)
        self.open_result_btn = QPushButton(t("Open Memory Folder"))
        self.open_result_btn.setEnabled(False)
        self.open_result_btn.clicked.connect(self._open_result_folder)
        self.open_scope_btn = QPushButton(t("Open Scope Folder"))
        self.open_scope_btn.clicked.connect(self._open_scope_folder)
        self.retry_btn = QPushButton(t("Retry"))
        self.retry_btn.setEnabled(False)
        self.retry_btn.clicked.connect(self._retry_run)
        self.continue_btn = QPushButton(t("Continue"))
        self.continue_btn.setEnabled(False)
        self.continue_btn.clicked.connect(self._continue_run)
        self.nudge_btn = QPushButton(t("Nudge Agent"))
        self.nudge_btn.clicked.connect(self._send_manual_nudge)
        self.pause_btn = QPushButton(t("Pause After Turn"))
        self.pause_btn.clicked.connect(self._toggle_pause)
        self.cancel_btn = QPushButton(t("Cancel"))
        self.cancel_btn.clicked.connect(self._cancel_run)
        close_btn = QPushButton(t("Close"))
        close_btn.clicked.connect(self.close)
        row.addWidget(self.status_lbl)
        row.addStretch()
        row.addWidget(self.diff_btn)
        row.addWidget(self.open_result_btn)
        row.addWidget(self.open_scope_btn)
        row.addWidget(self.retry_btn)
        row.addWidget(self.continue_btn)
        row.addWidget(self.nudge_btn)
        row.addWidget(self.pause_btn)
        row.addWidget(self.cancel_btn)
        row.addWidget(close_btn)
        root.addLayout(row)

        self.log_line.connect(self._append_log)
        self.trace_entry.connect(self._append_trace)
        self.finished.connect(self._on_finished)
        self.approval_requested.connect(self._show_approval)
        localize_widget_tree(self)
        fit_window_to_screen(self, preferred_width=1240, preferred_height=760)

    def showEvent(self, event):  # noqa: N802
        """Show event."""
        super().showEvent(event)
        if self._thread is None:
            self._start_runner()

    def _start_runner(self) -> None:
        """Start runner."""
        from core.agent.runner import AgentRunControl, AgentTaskRunner

        self._control = AgentRunControl()
        runner = AgentTaskRunner(
            approval_callback=self._request_approval,
            control=self._control,
        )

        def run_and_finish():
            """Run and finish."""
            run_dir = runner.run(self._spec, self.log_line.emit, self.trace_entry.emit)
            self.finished.emit(str(run_dir))

        import threading

        self._thread = threading.Thread(target=run_and_finish, daemon=True)
        self._thread.start()

    def _request_approval(self, request: dict) -> bool:
        """Handle request approval for agent run window."""
        import threading

        event = threading.Event()
        state = {"event": event, "approved": False}
        self.approval_requested.emit(request, state)
        event.wait()
        return bool(state["approved"])

    @staticmethod
    def _scroll_snapshot(view: QTextEdit) -> tuple[int, bool]:
        """Handle scroll snapshot for agent run window."""
        bar = view.verticalScrollBar()
        value = bar.value()
        return value, value >= bar.maximum() - 4

    @staticmethod
    def _restore_scroll(view: QTextEdit, old_value: int, was_at_bottom: bool) -> None:
        """Handle restore scroll for agent run window."""
        bar = view.verticalScrollBar()
        if was_at_bottom:
            bar.setValue(bar.maximum())
        else:
            bar.setValue(min(old_value, bar.maximum()))

    @classmethod
    def _set_plain_text_preserving_scroll(cls, view: QTextEdit, text: str) -> None:
        """Set plain text preserving scroll."""
        old_value, was_at_bottom = cls._scroll_snapshot(view)
        view.setPlainText(text)
        cls._restore_scroll(view, old_value, was_at_bottom)

    @classmethod
    def _set_html_preserving_scroll(cls, view: QTextEdit, text: str) -> None:
        """Set html preserving scroll."""
        old_value, was_at_bottom = cls._scroll_snapshot(view)
        view.setHtml(text)
        cls._restore_scroll(view, old_value, was_at_bottom)

    @classmethod
    def _append_html_preserving_scroll(cls, view: QTextEdit, text: str) -> None:
        """Append html preserving scroll."""
        old_value, was_at_bottom = cls._scroll_snapshot(view)
        view.append(text)
        cls._restore_scroll(view, old_value, was_at_bottom)

    @classmethod
    def _append_plain_text_preserving_scroll(cls, view: QTextEdit, text: str) -> None:
        """Append plain text preserving scroll."""
        old_value, was_at_bottom = cls._scroll_snapshot(view)
        cursor = view.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(text)
        cls._restore_scroll(view, old_value, was_at_bottom)

    def _append_log(self, line: str) -> None:
        """Append log."""
        self._update_live_meeting(line)
        if self._is_hidden_live_log_line(line):
            return
        self._append_html_preserving_scroll(self.log_view, self._format_live_log_line(line))
        self._draw_live_meeting()

    def _append_trace(self, entry: str) -> None:
        """Append trace."""
        if self.tabs.currentWidget() is not self.trace_view:
            self._pending_trace_entries.append(entry)
            return
        self._append_trace_text(entry)

    def _flush_trace_if_visible(self, _index: int | None = None) -> None:
        """Handle flush trace if visible for agent run window."""
        if self.tabs.currentWidget() is not self.trace_view or not self._pending_trace_entries:
            return
        entry = "".join(self._pending_trace_entries)
        self._pending_trace_entries.clear()
        self._append_trace_text(entry)

    def _append_trace_text(self, entry: str) -> None:
        """Append trace text."""
        self._append_plain_text_preserving_scroll(self.trace_view, entry)

    def _update_live_meeting(self, line: str) -> None:
        """Update live meeting."""
        event = parse_live_log_event(line)
        body = event.body
        if event.kind == "agent_turn":
            name = event.agent
            self._ensure_agent_state(name)
            self._active_agent = name
            self._selected_agent = name if self._selected_agent not in self._agent_states else self._selected_agent
            self._set_agent_status(name, "Thinking", body)
            return
        if event.kind == "agent_read_only_turn":
            name = event.agent
            self._ensure_agent_state(name)
            self._active_agent = name
            self._selected_agent = name if self._selected_agent not in self._agent_states else self._selected_agent
            self._set_agent_status(name, "Read-only briefing", body)
            return
        if body.startswith("parallel read-only briefing started"):
            for name in self._agent_names:
                self._set_agent_status(name, "Joining briefing", body)
            return
        if body.startswith("parallel read-only briefing finished"):
            for name in self._agent_names:
                if self._agent_states[name].get("status") in {"Joining briefing", "Read-only briefing", "Calling model"}:
                    self._set_agent_status(name, "Briefed", body)
            return
        if body.startswith("requesting LLM tool response"):
            self._set_agent_status(self._active_agent, "Calling model", body)
            return
        if body.startswith("model call still waiting after "):
            elapsed = body.split(" after ", 1)[1].split(" via ", 1)[0]
            self._set_agent_status(self._active_agent, f"Waiting {elapsed}", body)
            return
        if body.startswith("model first token after "):
            elapsed = body.split(" after ", 1)[1].split(" via ", 1)[0]
            self._set_agent_status(self._active_agent, f"Receiving response ({elapsed})", body)
            return
        if body.startswith("model streaming response: "):
            self._set_agent_status(self._active_agent, "Receiving response", body)
            return
        if body.startswith("model response still streaming after "):
            self._set_agent_status(self._active_agent, "Still receiving response", body)
            return
        if body.startswith("LLM call failed: "):
            self._set_agent_status(self._active_agent, "Model error; retrying", body)
            self._agent_health(self._active_agent)["fallbacks"] += 1
            return
        if body.startswith("routing by latest directed message: "):
            route = body[len("routing by latest directed message: "):].strip()
            target = route.split(" -> ", 1)[1] if " -> " in route else route
            self._set_agent_status(self._active_agent, f"Handing off to {target}", body)
            return
        if body.startswith("routing by explicit next_agent: "):
            route = body[len("routing by explicit next_agent: "):].split(" (", 1)[0].strip()
            target = route.split(" -> ", 1)[1] if " -> " in route else route
            self._set_agent_status(self._active_agent, f"Explicit handoff to {target}", body)
            return
        if body.startswith("prompt prepared for "):
            summary = body
            if ": " in body:
                summary = body.split(": ", 1)[1]
            self._set_agent_status(self._active_agent, f"Prompt {summary}", body)
            return
        if body.startswith("model response received") or body.startswith("model callback response received"):
            self._record_model_latency(self._active_agent, body)
            self._set_agent_status(self._active_agent, "Parsing response", body)
            return
        if body.startswith("file payload in JSON response"):
            self._append_agent_history(self._active_agent, body)
            return
        if body.startswith("agent response parse failed"):
            self._agent_health(self._active_agent)["invalid_json"] += 1
            self._set_agent_status(self._active_agent, "Repairing response", body)
            return
        if body.startswith("requesting JSON repair"):
            self._set_agent_status(self._active_agent, "Repairing JSON", body)
            return
        if body.startswith("repaired invalid JSON locally") or body.startswith("JSON repair response received"):
            self._agent_health(self._active_agent)["repairs"] += 1
            self._set_agent_status(self._active_agent, "Parsing repaired JSON", body)
            return
        if body.startswith("using local fallback"):
            self._agent_health(self._active_agent)["fallbacks"] += 1
            self._set_agent_status(self._active_agent, "Retrying", body)
            return
        if body.startswith("agent run paused"):
            self.status_lbl.setText(t("Paused after current turn"))
            return
        if body.startswith("agent run resumed"):
            self.status_lbl.setText(t("Running..."))
            return
        if body.startswith("agent reached turn limit"):
            self._set_agent_status(self._active_agent, "Turn limit reached", body)
            return
        if body.startswith("message: ") and " -> " in body and ": " in body[9:]:
            self._record_meeting_message(body)
            return
        for name in list(self._agent_states):
            thought_prefix = f"{name} thought: "
            tool_prefix = f"{name} tool call: "
            final_prefix = f"{name} returned final response"
            if body.startswith(thought_prefix):
                thought = body[len(thought_prefix):].strip()
                self._agent_states[name]["thought"] = thought
                self._agent_states[name]["objective"] = self._objective_from_thought(thought)
                self._set_agent_status(name, "Thinking", "Thought: " + thought)
                return
            if body.startswith(tool_prefix):
                tool = body[len(tool_prefix):].strip()
                self._agent_states[name]["tool"] = tool
                self._set_agent_status(name, f"Using {tool}", body)
                return
            if body.startswith(final_prefix):
                self._set_agent_status(name, "Done", body)
                return
        if body.startswith("tool "):
            self._append_agent_history(self._active_agent, body)

    def _record_meeting_message(self, body: str) -> None:
        """Record meeting message."""
        payload = body[len("message: "):]
        route, message = payload.split(": ", 1)
        source, target = route.split(" -> ", 1)
        item = {
            "from": source.strip(),
            "to": target.strip(),
            "message": message.strip(),
        }
        if any(
            existing.get("from") == item["from"]
            and existing.get("to") == item["to"]
            and existing.get("message") == item["message"]
            for existing in self._meeting_messages[-6:]
        ):
            return
        self._meeting_messages.append(item)
        del self._meeting_messages[:-8]
        if item["from"] in self._agent_states:
            self._append_agent_history(item["from"], f"Told {item['to']}: {item['message']}")
        if item["to"] in self._agent_states:
            self._append_agent_history(item["to"], f"Heard from {item['from']}: {item['message']}")
        self._refresh_shared_board()

    def _ensure_agent_state(self, name: str) -> None:
        """Ensure agent state."""
        if name in self._agent_states:
            return
        self._agent_names.append(name)
        self._agent_states[name] = {
            "role": self._agent_roles.get(name, "Agent"),
            "status": "Waiting",
            "thought": "",
            "objective": "",
            "tool": "",
            "health": {"calls": 0, "total_latency": 0.0, "invalid_json": 0, "repairs": 0, "fallbacks": 0},
            "history": [],
        }

    def _set_agent_status(self, name: str, status: str, event: str) -> None:
        """Set agent status."""
        self._ensure_agent_state(name)
        self._agent_states[name]["status"] = status
        self._append_agent_history(name, event)

    def _agent_health(self, name: str) -> dict:
        """Handle agent health for agent run window."""
        self._ensure_agent_state(name)
        return self._agent_states[name].setdefault(
            "health",
            {"calls": 0, "total_latency": 0.0, "invalid_json": 0, "repairs": 0, "fallbacks": 0},
        )

    def _record_model_latency(self, name: str, body: str) -> None:
        """Record model latency."""
        health = self._agent_health(name)
        marker = " received in "
        if marker not in body:
            return
        try:
            seconds = float(body.split(marker, 1)[1].split("s", 1)[0])
        except ValueError:
            return
        health["calls"] = int(health.get("calls", 0)) + 1
        health["total_latency"] = float(health.get("total_latency", 0.0)) + seconds

    @staticmethod
    def _objective_from_thought(thought: str) -> str:
        """Handle objective from thought for agent run window."""
        clean = " ".join(thought.split())
        for prefix in ("I need to ", "I will ", "I'll ", "Need to "):
            if clean.startswith(prefix):
                return AgentRunWindow._shorten(clean, 120)
        return AgentRunWindow._shorten(clean, 120)

    def _append_agent_history(self, name: str, event: str) -> None:
        """Append agent history."""
        self._ensure_agent_state(name)
        history = self._agent_states[name]["history"]
        history.append(event)
        del history[:-40]

    def _draw_live_meeting(self) -> None:
        """Handle draw live meeting for agent run window."""
        colors = theme_colors()
        self.meeting_scene.clear()
        self.meeting_scene.setSceneRect(0, 0, 1080, 560)
        bg = QPainterPath()
        bg.addRoundedRect(10, 10, 1060, 540, 16, 16)
        self.meeting_scene.addPath(
            bg,
            QPen(QColor(colors["border"]), 1),
            QBrush(QColor(colors["bg"])),
        )

        table = QPainterPath()
        table.addRoundedRect(445, 230, 190, 100, 24, 24)
        self.meeting_scene.addPath(
            table,
            QPen(QColor(colors["accent"]), 1.5),
            QBrush(QColor(colors["raised"])),
        )
        title = QGraphicsTextItem(t("Agent Meeting"))
        title.setDefaultTextColor(QColor(colors["accent"]))
        title.setFont(QFont("Segoe UI", 11, QFont.Weight.DemiBold))
        title.setTextWidth(150)
        title.setPos(465, 267)
        title.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.meeting_scene.addItem(title)

        positions = self._live_agent_positions(len(self._agent_names))
        centers: dict[str, tuple[float, float]] = {}
        for idx, name in enumerate(self._agent_names):
            state = self._agent_states.get(name, {})
            x, y = positions[idx]
            override = self._agent_layout.get(name) or {}
            x = float(override.get("x", x))
            y = float(override.get("y", y))
            scale = float(override.get("scale", 1.0))
            centers[name] = (
                x + _LiveAgentItem.WIDTH * scale / 2,
                y + _LiveAgentItem.HEIGHT * scale / 2,
            )
            item = _LiveAgentItem(
                idx,
                self._select_live_agent,
                x,
                y,
                translate_agent_name(name),
                translate_agent_role(str(state.get("role") or "Agent")),
                translate_agent_status(str(state.get("status") or "Waiting")),
                self._shorten(str(state.get("objective") or ""), 96),
                self._health_badge(name),
                name == self._active_agent,
                name == self._selected_agent,
                scale=scale,
                on_geometry_change=self._on_agent_geometry_change,
            )
            self.meeting_scene.addItem(item)
        self._draw_last_message_arrow(centers)
        self.meeting_view.fit_scene()
        self._refresh_agent_detail()

    def _draw_last_message_arrow(self, centers: dict[str, tuple[float, float]]) -> None:
        """Handle draw last message arrow for agent run window."""
        if not self._meeting_messages:
            return
        item = self._meeting_messages[-1]
        source = item.get("from", "")
        target = item.get("to", "")
        if source not in centers:
            return
        if target.upper() == "ALL":
            for name in self._agent_names:
                if name != source and name in centers:
                    self._draw_live_arrow(centers[source], centers[name])
            return
        if target not in centers:
            return
        self._draw_live_arrow(centers[source], centers[target])

    def _draw_live_arrow(self, source: tuple[float, float], target: tuple[float, float]) -> None:
        """Handle draw live arrow for agent run window."""
        sx, sy = source
        tx, ty = target
        sx_edge, sy_edge, tx_edge, ty_edge = self._live_edge_points(sx, sy, tx, ty)
        accent = QColor(theme_colors()["accent_fill"])
        pen = QPen(accent, 2.3)
        self.meeting_scene.addLine(sx_edge, sy_edge, tx_edge, ty_edge, pen)
        dx, dy = tx_edge - sx_edge, ty_edge - sy_edge
        length = max(1.0, math.hypot(dx, dy))
        ux, uy = dx / length, dy / length
        px, py = -uy, ux
        size = 11
        bx = tx_edge - ux * size
        by = ty_edge - uy * size
        path = QPainterPath()
        path.moveTo(tx_edge, ty_edge)
        path.lineTo(bx + px * size * 0.55, by + py * size * 0.55)
        path.lineTo(bx - px * size * 0.55, by - py * size * 0.55)
        path.closeSubpath()
        self.meeting_scene.addPath(path, QPen(accent), QBrush(accent))

    @staticmethod
    def _live_edge_points(sx: float, sy: float, tx: float, ty: float) -> tuple[float, float, float, float]:
        """Handle live edge points for agent run window."""
        dx, dy = tx - sx, ty - sy
        length = max(1.0, math.hypot(dx, dy))
        ux, uy = dx / length, dy / length
        half_w, half_h = _LiveAgentItem.WIDTH / 2, _LiveAgentItem.HEIGHT / 2
        border_offset = min(
            half_w / max(abs(ux), 0.001),
            half_h / max(abs(uy), 0.001),
        )
        gap = 10.0
        return (
            sx + ux * (border_offset + gap),
            sy + uy * (border_offset + gap),
            tx - ux * (border_offset + gap),
            ty - uy * (border_offset + gap),
        )

    @staticmethod
    def _shorten(text: str, max_chars: int) -> str:
        """Handle shorten for agent run window."""
        clean = " ".join(text.split())
        if len(clean) <= max_chars:
            return clean
        return clean[: max(0, max_chars - 1)].rstrip() + "..."

    @staticmethod
    def _live_agent_positions(count: int) -> list[tuple[float, float]]:
        """Handle live agent positions for agent run window."""
        if count <= 0:
            return []
        cx, cy = 540, 280
        rx, ry = 390, 200
        return [
            (
                cx + math.cos(-math.pi / 2 + 2 * math.pi * idx / count) * rx - _LiveAgentItem.WIDTH / 2,
                cy + math.sin(-math.pi / 2 + 2 * math.pi * idx / count) * ry - _LiveAgentItem.HEIGHT / 2,
            )
            for idx in range(count)
        ]

    def _select_live_agent(self, index: int) -> None:
        """Handle select live agent for agent run window."""
        if 0 <= index < len(self._agent_names):
            self._selected_agent = self._agent_names[index]
            self._draw_live_meeting()

    def _on_agent_geometry_change(self, index: int, x: float, y: float, scale: float) -> None:
        """Persist a user drag/resize so it survives the next scene rebuild.

        Fires only when the gesture finishes (mouse release), so the arrow is
        held steady during the drag/resize and snaps to the card's new position
        and size as soon as the user lets go. The redraw is deferred to the next
        event-loop tick because rebuilding the scene deletes the very item whose
        event handler is calling us.
        """
        if not (0 <= index < len(self._agent_names)):
            return
        rect = self.meeting_scene.sceneRect()
        w = _LiveAgentItem.WIDTH * scale
        h = _LiveAgentItem.HEIGHT * scale
        x = max(rect.left(), min(x, rect.right() - w))
        y = max(rect.top(), min(y, rect.bottom() - h))
        self._agent_layout[self._agent_names[index]] = {"x": x, "y": y, "scale": scale}
        QTimer.singleShot(0, self._draw_live_meeting)

    def _reset_agent_layout(self) -> None:
        """Discard all user drag/resize overrides and redraw at the default layout."""
        if not self._agent_layout:
            return
        self._agent_layout.clear()
        self._draw_live_meeting()

    def _refresh_agent_detail(self) -> None:
        """Refresh agent detail."""
        name = self._selected_agent
        state = self._agent_states.get(name)
        if not state:
            self.agent_summary_view.clear()
            self.agent_activity_view.clear()
            return
        history = "\n".join(f"- {translate_agent_activity_text(item)}" for item in state.get("history", []))
        health = self._health_detail(name)
        display_name = translate_agent_name(name)
        display_role = translate_agent_role(str(state.get("role") or "Agent"))
        summary = (
            f"<h3>{html.escape(display_name)}</h3>"
            f"<p><b>{t('Role:')}</b> {html.escape(display_role)}<br>"
            f"<b>{t('Status:')}</b> {html.escape(translate_agent_status(str(state.get('status') or 'Waiting')))}<br>"
            f"<b>{t('Last tool:')}</b> {html.escape(str(state.get('tool') or t('None')))}</p>"
            f"<p><b>{t('Current objective')}</b><br>{html.escape(str(state.get('objective') or t('No current objective.')))}</p>"
            f"<p><b>{t('Model health')}</b><br>{html.escape(health)}</p>"
            f"<p><b>{t('Latest thought')}</b><br>{html.escape(str(state.get('thought') or t('No thought yet.')))}</p>"
        )
        self._set_html_preserving_scroll(self.agent_summary_view, summary)
        self._set_plain_text_preserving_scroll(self.agent_activity_view, history or f"- {t('No activity yet.')}")

    def _health_badge(self, name: str) -> str:
        """Handle health badge for agent run window."""
        health = self._agent_health(name)
        return translate_agent_health_badge(health)

    def _health_detail(self, name: str) -> str:
        """Handle health detail for agent run window."""
        return translate_agent_health_detail(self._agent_health(name))

    def _refresh_shared_board(self) -> None:
        """Refresh shared board."""
        if not hasattr(self, "shared_board_view"):
            return
        if not self._meeting_messages:
            self._set_plain_text_preserving_scroll(self.shared_board_view, t("No messages yet."))
        else:
            lines = []
            for item in self._meeting_messages:
                lines.append(f"{translate_agent_name(item['from'])} -> {translate_agent_name(item['to'])}")
                lines.append(translate_agent_activity_text(item["message"]))
                lines.append("")
            self._set_plain_text_preserving_scroll(self.shared_board_view, "\n".join(lines).strip())

    @staticmethod
    def _is_hidden_live_log_line(line: str) -> bool:
        """Return whether hidden live log line is true."""
        return "] next agent:" in line

    def _format_live_log_line(self, line: str) -> str:
        """Format live log line."""
        stamp = ""
        body = line
        if line.startswith("[") and "] " in line:
            stamp, body = line.split("] ", 1)
            stamp += "] "

        for name, role in self._agent_roles.items():
            prefix = f"{name} "
            if body.startswith(prefix):
                label = self._agent_label(name, role)
                suffix = translate_agent_activity_text(body[len(prefix):])
                return f'<span style="color:#8f8f9e;">{html.escape(stamp)}</span>{label} {html.escape(suffix)}'
            turn_marker = f": {name}"
            if body.startswith("agent turn ") and body.endswith(turn_marker):
                return f'<span style="color:#8f8f9e;">{html.escape(stamp)}</span>{html.escape(translate_agent_activity_text(body))}'

        return html.escape(translate_agent_log_line(line))

    @staticmethod
    def _agent_label(name: str, role: str) -> str:
        """Handle agent label for agent run window."""
        safe_name = html.escape(translate_agent_name(name))
        safe_role = html.escape(translate_agent_role(role))
        if safe_role and safe_role.lower() != safe_name.lower():
            return f'<b>{safe_name}</b> <span style="color:#8f8f9e;">({safe_role})</span>'
        return f"<b>{safe_name}</b>"

    def _on_finished(self, run_dir: str) -> None:
        """Handle finished events."""
        self._run_dir = run_dir
        self.status_lbl.setText(f"{t('Finished. Log:')} {run_dir}")
        self._show_completion_banner(
            t("Agent Team Finished"),
            f"{t('Final report is ready. Log:')} {run_dir}",
            "success",
        )
        self.cancel_btn.setEnabled(False)
        self.pause_btn.setEnabled(False)
        self.nudge_btn.setEnabled(False)
        self.open_result_btn.setEnabled(True)
        self.diff_btn.setEnabled((Path(run_dir) / "diff.patch").exists())
        self.retry_btn.setEnabled(True)
        self.continue_btn.setEnabled(True)
        self._load_finished_artifacts(Path(run_dir))
        self.tabs.setCurrentWidget(self.final_view)
        if self._approval_notice_callback:
            self._approval_notice_callback(f"{t('Agent Team Finished')}\n{run_dir}", True)
        self.raise_()
        self.activateWindow()
        QApplication.alert(self, 0)

    def _load_finished_artifacts(self, run_dir: Path) -> None:
        """Load finished artifacts."""
        trace_path = run_dir / "verbose.log"
        final_path = run_dir / "final.md"
        if trace_path.exists():
            self._set_plain_text_preserving_scroll(self.trace_view, trace_path.read_text(encoding="utf-8", errors="replace"))
        if final_path.exists():
            final_text = final_path.read_text(encoding="utf-8", errors="replace")
            if final_text == "Agent Team was cancelled by the user.":
                final_text = t(final_text)
            self._set_plain_text_preserving_scroll(self.final_view, final_text)

    def _show_completion_banner(self, title: str, detail: str, kind: str) -> None:
        """Show a prominent completion banner at the top of the run window."""
        dark_styles = {
            "success": (
                "#173124",
                "#42b883",
                "#bce8cf",
            ),
            "failed": (
                "#351d1b",
                "#c4553d",
                "#f0c0b6",
            ),
            "cancelled": (
                "#22262b",
                "#5f574f",
                "#b8b4ac",
            ),
        }
        light_styles = {
            "success": ("#e3ecdf", "#557a4c", "#31472d"),
            "failed": ("#f0ddd5", "#a3391c", "#6e2816"),
            "cancelled": ("#e7e2d5", "#d1c9b7", "#6c6659"),
        }
        styles = dark_styles if is_dark_mode() else light_styles
        bg, border, text = styles.get(kind, styles["success"])
        self.completion_banner.setStyleSheet(
            f"QFrame#agentCompletionBanner {{ background: {bg}; border: 3px solid {border}; border-radius: 8px; }}"
            f"QLabel {{ color: {text}; background: transparent; }}"
            "QLabel#agentCompletionBannerTitle { font-size: 22px; font-weight: 800; }"
        )
        self.completion_banner_title.setText(title)
        self.completion_banner_detail.setText(detail)
        self.completion_banner.show()

    def _show_approval(self, request: dict, state: object) -> None:
        """Show approval."""
        details = request.get("details", {})
        detail_text = ", ".join(f"{k}={v}" for k, v in details.items())
        self._pending_approval = state
        self.approval_label.setText(f"{t('Permission needed:')} {request.get('action')}\n{detail_text}")
        self.approval_panel.setStyleSheet(self._approval_style_alert)
        self.approval_panel.show()
        self.status_lbl.setText(t("Permission needed"))
        if self._approval_notice_callback:
            notice = f"{t('Permission needed:')} {request.get('action')}"
            if detail_text:
                notice += f"\n{detail_text}"
            self._approval_notice_callback(notice, False)
        self.raise_()
        QApplication.alert(self, 0)

    def _finish_approval(self, approved: bool) -> None:
        """Handle finish approval for agent run window."""
        if not self._pending_approval:
            return
        self._pending_approval["approved"] = approved
        self._pending_approval["event"].set()
        self._pending_approval = None
        self.approval_panel.setStyleSheet(self._approval_style_dark)
        self.approval_panel.hide()

    def _toggle_pause(self) -> None:
        """Handle toggle pause for agent run window."""
        if self._control is None:
            return
        if self._control.is_pause_requested():
            self._control.resume()
            self.pause_btn.setText(t("Pause After Turn"))
            self.status_lbl.setText(t("Running..."))
        else:
            self._control.pause_after_turn()
            self.pause_btn.setText(t("Resume"))
            self.status_lbl.setText(t("Will pause after current turn"))

    def _send_manual_nudge(self) -> None:
        """Send manual nudge."""
        if self._control is None:
            return
        dialog = AgentNudgeDialog(self._agent_names + ["ALL"], parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.nudge:
            return
        target = dialog.nudge["to"]
        message = dialog.nudge["message"]
        self._control.add_nudge(target, message)
        self.status_lbl.setText(f"{t('Nudge queued for')} {target}")
        self._record_meeting_message(f"message: User -> {target}: {message.replace(chr(10), ' ')}")
        self._draw_live_meeting()

    def _cancel_run(self) -> None:
        """Cancel run."""
        if self._control is not None:
            self._control.cancel()
        self.status_lbl.setText(t("Cancelling..."))
        self.cancel_btn.setEnabled(False)
        self.pause_btn.setEnabled(False)
        self.nudge_btn.setEnabled(False)

    def _open_result_folder(self) -> None:
        """Open result folder."""
        if self._run_dir:
            _reveal_local_folder(self, t("Open Memory Folder"), self._run_dir)

    def _open_scope_folder(self) -> None:
        """Open scope folder."""
        _reveal_local_folder(self, t("Open Scope Folder"), self._spec.scope_folder)

    def _retry_run(self) -> None:
        """Handle retry run for agent run window."""
        launch_agent_run_window(
            self._spec,
            parent=None,
            approval_notice_callback=self._approval_notice_callback,
        )

    def _continue_run(self) -> None:
        """Handle continue run for agent run window."""
        if not self._run_dir:
            return
        try:
            spec = continue_spec_from_run(Path(self._run_dir))
        except Exception as exc:
            QMessageBox.warning(self, t("Continue Run"), str(exc))
            return
        launch_agent_run_window(
            spec,
            parent=None,
            approval_notice_callback=self._approval_notice_callback,
        )

    def _open_diff(self) -> None:
        """Open diff."""
        if not self._run_dir:
            return
        path = Path(self._run_dir) / "diff.patch"
        if path.exists():
            viewer = DiffViewer(path, parent=None)
            _diff_windows.append(viewer)
            viewer.destroyed.connect(lambda _obj=None, w=viewer: _diff_windows.remove(w) if w in _diff_windows else None)
            viewer.show()


class DiffViewer(QDialog):
    """Model diff viewer."""
    def __init__(self, diff_path: Path, parent: QWidget | None = None):
        """Initialize the diff viewer instance."""
        super().__init__(parent)
        self.setWindowTitle(t("Agent Diff"))
        self.setMinimumSize(880, 580)
        enable_standard_window_controls(self)
        layout = QVBoxLayout(self)
        viewer = QTextEdit()
        viewer.setReadOnly(True)
        viewer.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        viewer.setPlainText(diff_path.read_text(encoding="utf-8", errors="replace"))
        layout.addWidget(viewer)
        localize_widget_tree(self)
        fit_window_to_screen(self, preferred_width=960, preferred_height=680)


class AgentRunHistoryWindow(QDialog):
    """Browse previous agent task runs without starting a new task."""

    def __init__(
        self,
        parent: QWidget | None = None,
        approval_notice_callback: ApprovalNoticeCallback | None = None,
    ):
        """Initialize the agent run history window instance."""
        super().__init__(parent)
        self._approval_notice_callback = approval_notice_callback
        self._runs_root = AGENT_RUNS_DIR
        self._current_run: Path | None = None
        self.setWindowTitle(t("Agent Team History"))
        self.setMinimumSize(940, 580)
        enable_standard_window_controls(self)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.run_list = QListWidget()
        self.run_list.currentItemChanged.connect(self._load_selected_run)
        splitter.addWidget(self.run_list)

        self.tabs = QTabWidget()
        self.summary_view = QTextEdit()
        self.log_view = QTextEdit()
        self.trace_view = QTextEdit()
        self.diff_view = QTextEdit()
        for view in (self.summary_view, self.log_view, self.trace_view, self.diff_view):
            view.setReadOnly(True)
        self.log_view.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.trace_view.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        self.diff_view.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        self.tabs.addTab(self.summary_view, t("Summary"))
        self.tabs.addTab(self.log_view, t("Run Log"))
        self.tabs.addTab(self.trace_view, t("Model Trace"))
        self.tabs.addTab(self.diff_view, t("Diff"))
        splitter.addWidget(self.tabs)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        root.addWidget(splitter, stretch=1)

        row = QHBoxLayout()
        refresh_btn = QPushButton(t("Refresh"))
        refresh_btn.clicked.connect(self._load_runs)
        open_result_btn = QPushButton(t("Open Memory Folder"))
        open_result_btn.clicked.connect(self._open_current_run)
        retry_btn = QPushButton(t("Retry"))
        retry_btn.clicked.connect(self._retry_current_run)
        continue_btn = QPushButton(t("Continue"))
        continue_btn.clicked.connect(self._continue_current_run)
        close_btn = QPushButton(t("Close"))
        close_btn.clicked.connect(self.close)
        row.addStretch()
        row.addWidget(refresh_btn)
        row.addWidget(open_result_btn)
        row.addWidget(retry_btn)
        row.addWidget(continue_btn)
        row.addWidget(close_btn)
        root.addLayout(row)

        self._load_runs()
        localize_widget_tree(self)
        fit_window_to_screen(self, preferred_width=1020, preferred_height=680)

    def _load_runs(self) -> None:
        """Load runs."""
        self.run_list.clear()
        self._runs_root.mkdir(parents=True, exist_ok=True)
        runs = sorted(
            (path for path in self._runs_root.iterdir() if path.is_dir()),
            key=lambda path: path.name,
            reverse=True,
        )
        for run_dir in runs:
            item = QListWidgetItem(self._display_name(run_dir))
            item.setData(Qt.ItemDataRole.UserRole, str(run_dir))
            self.run_list.addItem(item)
        if self.run_list.count():
            self.run_list.setCurrentRow(0)
        else:
            self._clear_views(t("No Agent Team runs yet."))

    def _load_selected_run(self, current: QListWidgetItem | None, _previous: QListWidgetItem | None) -> None:
        """Load selected run."""
        if current is None:
            return
        run_dir = Path(current.data(Qt.ItemDataRole.UserRole))
        self._current_run = run_dir
        self.summary_view.setPlainText(self._summary_text(run_dir))
        self.log_view.setPlainText(self._read_text(run_dir / "run.log"))
        self.trace_view.setPlainText(self._read_text(run_dir / "verbose.log"))
        self.diff_view.setPlainText(self._read_text(run_dir / "diff.patch") or "(no diff artifact)")

    def _open_current_run(self) -> None:
        """Open current run."""
        if self._current_run:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._current_run)))

    def _retry_current_run(self) -> None:
        """Handle retry current run for agent run history window."""
        if not self._current_run:
            return
        try:
            spec = retry_spec_from_run(self._current_run)
        except Exception as exc:
            QMessageBox.warning(self, t("Retry Run"), str(exc))
            return
        launch_agent_run_window(
            spec,
            parent=None,
            approval_notice_callback=self._approval_notice_callback,
        )

    def _continue_current_run(self) -> None:
        """Handle continue current run for agent run history window."""
        if not self._current_run:
            return
        try:
            spec = continue_spec_from_run(self._current_run)
        except Exception as exc:
            QMessageBox.warning(self, t("Continue Run"), str(exc))
            return
        launch_agent_run_window(
            spec,
            parent=None,
            approval_notice_callback=self._approval_notice_callback,
        )

    def _clear_views(self, text: str) -> None:
        """Clear views."""
        for view in (self.summary_view, self.log_view, self.trace_view, self.diff_view):
            view.setPlainText(text)

    def _summary_text(self, run_dir: Path) -> str:
        """Handle summary text for agent run history window."""
        task = self._read_text(run_dir / "task.json")
        final = self._read_text(run_dir / "final.md") or "(no final report)"
        return f"Run folder:\n{run_dir}\n\nFinal report:\n{final}\n\nTask spec:\n{task or '(missing task.json)'}"

    @staticmethod
    def _read_text(path: Path) -> str:
        """Read text."""
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8", errors="replace")

    @staticmethod
    def _display_name(run_dir: Path) -> str:
        """Handle display name for agent run history window."""
        task_path = run_dir / "task.json"
        if task_path.exists():
            try:
                task = json.loads(task_path.read_text(encoding="utf-8"))
                title = str(task.get("title") or "").strip()
                if title:
                    return f"{run_dir.name[:15]}  {title}"
            except Exception:
                pass
        return run_dir.name
