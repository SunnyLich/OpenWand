"""Provider-neutral entry point for live agent harnesses."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from core.harness_clients.converter import AskUser, HarnessTurn

HarnessEventKind = Literal["reply", "thought", "progress", "status", "image", "activity"]
EventCallback = Callable[["HarnessEvent"], None]


@dataclass(frozen=True)
class HarnessEvent:
    """One normalized live event emitted by an external harness."""

    kind: HarnessEventKind
    text: str
    attachment: dict[str, Any] | None = None


@dataclass(frozen=True)
class HarnessResult:
    """Completed harness turn and its resumable provider session."""

    provider: str
    text: str
    session_id: str
    cwd: str
    backend: str = ""
    attachments: tuple[dict[str, Any], ...] = ()
    workspace_changes: dict[str, Any] | None = None


def normalized_cwd(value: str | Path | None) -> Path:
    """Return an existing working directory without asking the user to choose one."""
    candidate = Path(value).expanduser() if value else Path.cwd()
    if candidate.is_file():
        candidate = candidate.parent
    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = Path.cwd().resolve()
    return resolved if resolved.is_dir() else Path.cwd().resolve()


def emit(callback: EventCallback | None, kind: HarnessEventKind, text: object) -> None:
    """Emit a non-empty normalized event."""
    value = str(text or "")
    if value and callback is not None:
        callback(HarnessEvent(kind=kind, text=value))


def run_harness(
    provider: str,
    prompt: str,
    *,
    model: str | None = None,
    session_id: str = "",
    cwd: str | Path | None = None,
    on_event: EventCallback | None = None,
    approval_callback: AskUser | None = None,
    images: Sequence[str] = (),
    screen_guide_callback: Callable[[dict], object] | None = None,
    screen_guide_apps: Sequence[str] = (),
) -> HarnessResult:
    """Run one turn through the selected local agent harness.

    ``images`` are local files attached to the turn's input; callers own their
    cleanup. When the user stops the question, the agent is stopped too and this
    raises ``StoppedByUser``.
    """
    turn = HarnessTurn(
        on_event=on_event,
        ask_user=approval_callback,
        images=images,
        screen_guide=screen_guide_callback,
        screen_guide_apps=screen_guide_apps,
    )
    selected = str(provider or "").strip().lower()
    if selected == "codex":
        from core.harness_clients.codex import run_codex as run
    elif selected == "claude":
        from core.harness_clients.claude import run_claude as run
    else:
        raise ValueError(f"unsupported harness provider: {provider!r}")
    try:
        result = run(prompt, turn, model=model, session_id=session_id, cwd=cwd)
    except Exception:
        turn.stop.raise_if_stopped()  # an agent that is cut short may call that an error
        raise
    turn.stop.raise_if_stopped()
    return result
