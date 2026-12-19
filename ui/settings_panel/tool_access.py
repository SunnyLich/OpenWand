"""Per-caller "Allowed tools" dialog.

Each prompt method (caller hotkey, voice) chooses which model-callable tools
it exposes beyond the context controls. Off means never offer the schema. Auto
means offer the schema and let the model decide whether to call it.

  Off              — never offered to the model for this caller
  On               — always offered
  Let model decide — offered when the prompt matches the tool's keywords
                     (Settings → Tools); tools without keywords are always
                     offered, same as On

Context-fetch tools (open document/browser context, git/GitHub, memory
search, screenshot) are intentionally not listed here. They are controlled by
the context dropdowns: Off, attach now, or let the model fetch if needed.
"""
from __future__ import annotations

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from core.system.env_utils import (
    CONTEXT_GOVERNED_TOOL_NAMES,
    TOOL_OVERRIDE_MODES,
    mcp_server_id_from_tool,
    mcp_server_override_key,
)
from ui.i18n import t
from ui.shared.window_utils import enable_standard_window_controls

LOCAL_FILE_TOOL_ROWS: tuple[tuple[str, str], ...] = (
    ("list_files", "List configured file roots."),
    ("read_file", "Read files from configured file roots."),
    ("create_file", "Create new files in configured file roots."),
    ("edit_file", "Patch files in configured file roots."),
    ("write_file", "Create or overwrite files in configured file roots."),
)
LOCAL_FILE_TOOL_NAMES = {name for name, _note in LOCAL_FILE_TOOL_ROWS}
# Short notes for OpenWand's own tools. Their model-facing descriptions are long
# English instructions; add-on and MCP tools keep the description they ship.
BUILTIN_TOOL_NOTES: dict[str, str] = {
    "web_search": "Search the web and read the top results.",
    "retrieve_website": "Read a web page from its address.",
    "show_screen_guide": "Show step-by-step help in an app you have open.",
}

_ACCESS_MODE_LABELS = [("Off", "off"), ("Auto", "on")]
_INHERIT_MODE_LABELS = [("Follow server", ""), ("Off", "off"), ("Auto", "on")]


def _mode_tooltip() -> str:
    """Handle mode tooltip for UI settings panel tool access."""
    return (
        f"{t('Off')} - {t('never offered to the model for this hotkey.')}\n"
        f"{t('Auto')} - {t('offered to the model; the model decides whether to call it.')}"
    )


def _normalize_mode(mode: str, default: str = "off") -> str:
    """Normalize legacy mode names for display."""
    value = str(mode or default).strip().lower()
    if value == "model":
        return "on"
    return value if value in TOOL_OVERRIDE_MODES else default


def _tool_name(spec) -> str:
    """Return a tool name from a ToolSpec-like object or payload dict."""
    if isinstance(spec, dict):
        return str(spec.get("name") or "").strip()
    return str(getattr(spec, "name", "") or "").strip()


def _tool_description(spec) -> str:
    """Return a tool description from a ToolSpec-like object or payload dict."""
    if isinstance(spec, dict):
        return str(spec.get("description") or "")
    return str(getattr(spec, "description", "") or "")


def _mcp_server_id(spec) -> str | None:
    """Return the MCP server id for a bridge tool, when available."""
    return mcp_server_id_from_tool(_tool_name(spec), _tool_description(spec))


def _mcp_tool_display_name(name: str, server_id: str) -> str:
    """Shorten a bridge-generated tool name under its server group."""
    prefix = f"mcp_{server_id}_"
    if name.startswith(prefix):
        return name[len(prefix):]
    return name


def _normalize_extra_tool_payloads(raw_tools) -> list[dict[str, str]]:
    """Normalize externally discovered tool payloads."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_tools or []:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            description = str(item.get("description") or name)
        else:
            name = str(item or "").strip()
            description = name
        if not name or name in seen:
            continue
        seen.add(name)
        out.append({"name": name, "description": description})
    return out


def list_extra_tools(extra_tools: list[dict[str, str]] | None = None) -> list:
    """Discovered tools that are NOT governed by a context dropdown.

    Refreshes the registry first so script tools installed since launch appear.
    """
    from core.llm_clients.client import get_tool_registry

    registry = get_tool_registry()
    try:
        registry.refresh()
    except Exception:
        pass
    found = [
        s for s in registry.list_tools()
        if s.name not in CONTEXT_GOVERNED_TOOL_NAMES and s.name not in LOCAL_FILE_TOOL_NAMES
    ]
    present = {s.name for s in found}
    for spec in _normalize_extra_tool_payloads(extra_tools):
        name = spec["name"]
        if name in present or name in CONTEXT_GOVERNED_TOOL_NAMES or name in LOCAL_FILE_TOOL_NAMES:
            continue
        found.append(spec)
        present.add(name)
    return sorted(found, key=_tool_name)


def _file_tool_default(name: str, file_mode: str) -> str:
    """Tool exposure implied by the caller's Local files dropdown."""
    mode = str(file_mode or "off").strip().lower()
    if mode == "read":
        return "on" if name in {"list_files", "read_file"} else "off"
    if mode in {"ask", "auto"}:
        return "on"
    return "off"


class ToolAccessDialog(QDialog):
    """Pick per-tool access (off/on/model) for one prompt method."""

    def __init__(
        self,
        parent=None,
        *,
        method_label: str = "this hotkey",
        overrides: dict[str, str] | None = None,
        governed_modes: dict[str, str] | None = None,
        extra_tools: list[dict[str, str]] | None = None,
    ):
        """Initialize the tool access dialog instance."""
        super().__init__(parent)
        self.setWindowTitle(f"{t('Allowed tools')} — {t(method_label)}")
        self.setModal(True)
        self.setMinimumWidth(480)
        enable_standard_window_controls(self)
        # ~25% larger text than the rest of the settings dialog (10pt inputs,
        # ~9pt labels there). <small> notes scale down relative to this base.
        self.setStyleSheet(
            "QLabel { font-size: 11pt; } "
            "QComboBox { font-size: 12pt; } "
            "QPushButton { font-size: 12pt; }"
        )
        self._combos: dict[str, QComboBox] = {}
        # Per-tool default: what the selector means when the user has not
        # overridden it. selected_overrides() only stores deviations.
        self._defaults: dict[str, str] = {}
        overrides = overrides or {}
        governed_modes = governed_modes or {}

        root = QVBoxLayout(self)
        root.setSpacing(10)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(8)

        # ── Local file tools (default: follow Local files dropdown) ───────
        file_hdr = QLabel(t("LOCAL FILE TOOLS"))
        file_hdr.setObjectName("sectionHeader")
        layout.addWidget(file_hdr)
        file_mode = str(governed_modes.get("Files", "off") or "off").strip().lower()
        file_note = QLabel(
            f"<small>{t('These default to the Local files dropdown. Writes still follow the configured file roots and approval mode.')}</small>"
        )
        file_note.setWordWrap(True)
        layout.addWidget(file_note)
        for name, note in LOCAL_FILE_TOOL_ROWS:
            default = _file_tool_default(name, file_mode)
            self._add_tool_row(layout, name, t(note), overrides.get(name, default), default)

        layout.addWidget(_separator())

        # ── Installed + addon tools (default: off) ───────────────────────
        extra_hdr = QLabel(t("OTHER INSTALLED + ADD-ON TOOLS"))
        extra_hdr.setObjectName("sectionHeader")
        layout.addWidget(extra_hdr)
        web_note = QLabel(t("Public web search and URL retrieval are enabled by default. You can turn them off here without changing access to your open browser pages."))
        web_note.setWordWrap(True)
        layout.addWidget(web_note)

        extra = list_extra_tools(extra_tools)
        if not extra:
            empty = QLabel(
                f"<small>{t('No extra tools found. Enable addons that add model tools.')}</small>"
            )
            empty.setWordWrap(True)
            layout.addWidget(empty)

        mcp_groups: dict[str, list] = {}
        other_tools: list = []
        for spec in extra:
            server_id = _mcp_server_id(spec)
            if server_id:
                mcp_groups.setdefault(server_id, []).append(spec)
            else:
                other_tools.append(spec)

        if mcp_groups:
            mcp_note = QLabel(
                f"<small>{t('MCP tools are grouped by server. Tool rows can override their server.')}</small>"
            )
            mcp_note.setWordWrap(True)
            layout.addWidget(mcp_note)
        for server_id, specs in sorted(mcp_groups.items()):
            group_key = mcp_server_override_key(server_id)
            self._add_tool_row(
                layout,
                group_key,
                t("{count} tools from this MCP server.").format(count=len(specs)),
                _normalize_mode(overrides.get(group_key, "on"), "on"),
                "on",
                label=f"MCP: {server_id}",
            )
            for spec in sorted(specs, key=_tool_name):
                name = _tool_name(spec)
                desc = _tool_description(spec).strip()[:160]
                self._add_tool_row(
                    layout,
                    name,
                    desc,
                    _normalize_mode(overrides.get(name, ""), ""),
                    "",
                    label=f"- {_mcp_tool_display_name(name, server_id)}",
                    mode_labels=_INHERIT_MODE_LABELS,
                )

        if mcp_groups and other_tools:
            layout.addWidget(_separator())
        for spec in other_tools:
            name = _tool_name(spec)
            note = BUILTIN_TOOL_NOTES.get(name)
            desc = t(note) if note else _tool_description(spec).strip()[:160]
            self._add_tool_row(
                layout,
                name,
                desc,
                _normalize_mode(overrides.get(name, "on"), "on"),
                "on",
            )

        layout.addStretch()
        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton(t("Cancel"))
        ok_btn = QPushButton(t("OK"))
        ok_btn.setDefault(True)
        cancel_btn.clicked.connect(self.reject)
        ok_btn.clicked.connect(self.accept)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(ok_btn)
        root.addLayout(btn_row)
        self.resize(560, 540)

    def _add_tool_row(
        self,
        layout: QVBoxLayout,
        name: str,
        note: str,
        mode: str,
        default: str,
        *,
        label: str | None = None,
        mode_labels: list[tuple[str, str]] | None = None,
    ) -> None:
        """Add tool row."""
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        text_col = QWidget()
        tv = QVBoxLayout(text_col)
        tv.setContentsMargins(0, 0, 0, 0)
        tv.setSpacing(1)
        tv.addWidget(QLabel(f"<b>{t(label or name)}</b>"))
        if note:
            note_lbl = QLabel(f"<small>{note}</small>")
            note_lbl.setWordWrap(True)
            note_lbl.setStyleSheet("color: palette(placeholder-text);")
            tv.addWidget(note_lbl)
        combo = QComboBox()
        for mode_label, data in (mode_labels or _ACCESS_MODE_LABELS):
            combo.addItem(t(mode_label), data)
        mode = str(mode if mode != "" else default).strip().lower()
        if mode == "model":
            mode = "on"
        idx = combo.findData(mode if mode in TOOL_OVERRIDE_MODES or mode == "" else default)
        combo.setCurrentIndex(idx if idx >= 0 else 0)
        combo.setToolTip(_mode_tooltip())
        self._combos[name] = combo
        self._defaults[name] = default
        h.addWidget(text_col, 1)
        h.addWidget(combo)
        layout.addWidget(row)

    def selected_overrides(self) -> dict[str, str]:
        """Per-tool modes that deviate from each tool's default.

        Tools left matching their default store nothing. Context-fetch tools
        are absent from this dialog and remain governed by the context controls.
        Everything else round-trips via format_tool_modes().
        """
        result: dict[str, str] = {}
        for name, combo in self._combos.items():
            mode = str(combo.currentData() or "")
            default = self._defaults.get(name, "off")
            if mode in TOOL_OVERRIDE_MODES and mode != default:
                result[name] = mode
        return result


def _separator() -> QFrame:
    """Handle separator for UI settings panel tool access."""
    sep = QFrame()
    sep.setFrameShape(QFrame.Shape.HLine)
    sep.setStyleSheet("max-height: 1px; background: #55555f; margin: 4px 0;")
    return sep
