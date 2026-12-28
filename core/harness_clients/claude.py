"""Claude Agent SDK adapter."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import shutil
import threading
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Future, InvalidStateError
from contextlib import suppress
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from core.harness_clients.base import (
    ApprovalCallback,
    EventCallback,
    HarnessEvent,
    HarnessResult,
    approval_allowed,
    emit,
    normalized_cwd,
)
from core.llm_clients.image_output import extract_images, materialize_images, merge_images

log = logging.getLogger("openwand.harness.claude")

# How long a Claude Code started beforehand waits for a question before it closes.
_WARM_SECONDS = 300.0

class ClaudeHarnessError(RuntimeError):
    """Raised when the Claude Agent SDK cannot complete a turn."""


def _permission_mode(approval_mode: str) -> str:
    return {
        "auto_edits": "acceptEdits",
        "full_access": "bypassPermissions",
        "read_only": "plan",
    }.get(str(approval_mode or "ask"), "default")


def _claude_executable(*, required: bool = True) -> str:
    """Return the same Claude Code CLI executable used by the Agent SDK."""
    configured = os.getenv("OPENWAND_CLAUDE_CLI", "").strip()
    if configured:
        return configured
    try:
        import claude_agent_sdk

        cli_name = "claude.exe" if platform.system() == "Windows" else "claude"
        bundled = Path(claude_agent_sdk.__file__).resolve().parent / "_bundled" / cli_name
        if bundled.is_file():
            return str(bundled)
    except (AttributeError, ImportError, OSError, TypeError):
        pass
    executable = shutil.which("claude") or ""
    if executable:
        return executable
    # Claude Code's own installer puts it here, which may not be on PATH yet.
    installed = Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
    if installed.is_file():
        return str(installed)
    if not required:
        return ""
    raise ClaudeHarnessError(
        "Claude Agent needs Claude Code, which is not installed. "
        "Open Settings > General and click Install Claude Code."
    )


def _tool_request(tool_name: str, input_data: dict[str, Any]) -> dict[str, Any]:
    path = str(input_data.get("file_path") or input_data.get("path") or "")
    command = str(input_data.get("command") or "")
    return {
        "action": f"Claude tool: {tool_name}",
        "path": path,
        "details": dict(input_data),
        "diff": command,
    }


# The screen guide runs as an in-process MCP tool; the SDK names it
# mcp__<server>__<tool>.
_OPENWAND_MCP_SERVER = "openwand"


def _screen_guide_server(callback: Callable[[dict], object], apps: Any = ()) -> tuple[Any, str]:
    """Return the in-process MCP server offering OpenWand's screen guide, and its tool name.

    The tool waits for the user's start decision (via OpenWand's UI, which
    shows its own permission prompt), so the reply can say truthfully whether
    the guide is on screen.
    """
    from claude_agent_sdk import create_sdk_mcp_server, tool

    from core import screen_guide
    from core.llm_clients.client import screen_guide_tool_spec

    spec = screen_guide_tool_spec()
    description, input_schema = screen_guide.with_open_apps(spec.description, spec.input_schema, list(apps))

    @tool(screen_guide.TOOL_NAME, description, input_schema)
    async def show_screen_guide(args: dict[str, Any]) -> dict[str, Any]:
        request = screen_guide.guide_request(args or {})
        if request is None:
            text = json.dumps(screen_guide.invalid_plan(args or {}))
            return {"content": [{"type": "text", "text": text}], "is_error": True}
        try:
            response = await asyncio.to_thread(callback, request)
        except Exception:
            response = None
        text = json.dumps(screen_guide.tool_outcome(response), ensure_ascii=False)
        return {"content": [{"type": "text", "text": text}]}

    server = create_sdk_mcp_server(name=_OPENWAND_MCP_SERVER, tools=[show_screen_guide])
    return server, f"mcp__{_OPENWAND_MCP_SERVER}__{screen_guide.TOOL_NAME}"


@dataclass
class _Turn:
    """Who answers for the question being asked. A Claude Code started beforehand gets it later."""

    approval_callback: ApprovalCallback | None = None
    screen_guide_callback: Callable[[dict], object] | None = None


def _turn_settings(model: str | None) -> dict[str, Any]:
    """The user's Claude settings for one question."""
    try:
        import config

        configured_model = str(getattr(config, "OPENWAND_CLAUDE_MODEL", "") or "").strip()
        fast_mode = bool(getattr(config, "OPENWAND_CLAUDE_FAST_MODE", False))
        approval_mode = str(getattr(config, "OPENWAND_CLAUDE_APPROVAL_MODE", "ask") or "ask")
        effort = str(getattr(config, "OPENWAND_CLAUDE_REASONING_EFFORT", "high") or "").strip()
        reasoning_summary = str(
            getattr(config, "OPENWAND_CLAUDE_REASONING_SUMMARY", "summarized") or "summarized"
        )
        system_prompt = str(getattr(config, "OPENWAND_CLAUDE_SYSTEM_PROMPT", "") or "")
    except (ImportError, AttributeError):
        configured_model = ""
        fast_mode = False
        approval_mode = "ask"
        effort = "high"
        reasoning_summary = "summarized"
        system_prompt = ""
    return {
        "model": str(configured_model if model is None else model).strip(),
        "fast_mode": fast_mode,
        "approval_mode": approval_mode,
        "effort": effort,
        "reasoning_summary": reasoning_summary,
        "system_prompt": system_prompt,
        "cli_path": _claude_executable(required=False),
    }


def _turn_options(
    settings: dict[str, Any], turn: _Turn, *, session_id: str, cwd: Path, offer_guide: bool, apps: Any,
) -> Any:
    """Build the SDK options. ``turn`` is read when Claude asks, not when Claude Code starts."""
    from claude_agent_sdk import ClaudeAgentOptions
    from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny

    async def can_use_tool(tool_name: str, input_data: dict[str, Any], _context: Any) -> Any:
        if turn.approval_callback is None:
            return PermissionResultDeny(message="OpenWand approval UI is unavailable", interrupt=False)
        allowed = approval_allowed(turn.approval_callback(_tool_request(tool_name, input_data)))
        if allowed:
            return PermissionResultAllow(updated_input=input_data)
        return PermissionResultDeny(message="Declined in OpenWand", interrupt=False)

    def show_guide(request: dict) -> object:
        return turn.screen_guide_callback(request) if turn.screen_guide_callback is not None else None

    options_kwargs: dict[str, Any] = {
        "cwd": cwd,
        "include_partial_messages": True,
        "include_hook_events": True,
        "permission_mode": _permission_mode(settings["approval_mode"]),
        "allowed_tools": ["Read", "Glob", "Grep"],
        "can_use_tool": can_use_tool,
        "settings": json.dumps({"fastMode": settings["fast_mode"]}),
    }
    if offer_guide:
        server, tool_name = _screen_guide_server(show_guide, apps)
        # Claude Code hides tools like this one until the model searches for them, which costs
        # a whole extra model call before every guide. Show it from the start.
        options_kwargs["mcp_servers"] = {_OPENWAND_MCP_SERVER: {**server, "alwaysLoad": True}}
        # OpenWand asks before the guide reads a window, so the SDK needn't ask too.
        options_kwargs["allowed_tools"] = [*options_kwargs["allowed_tools"], tool_name]
    for name in ("cli_path", "model", "system_prompt", "effort"):
        if settings[name]:
            options_kwargs[name] = settings[name]
    options_kwargs["thinking"] = (
        {"type": "disabled"}
        if settings["reasoning_summary"] == "none"
        else {"type": "adaptive", "display": "summarized"}
    )
    if session_id:
        options_kwargs["resume"] = session_id
    return ClaudeAgentOptions(**options_kwargs)


async def _run_async(
    prompt: str,
    *,
    model: str | None = None,
    session_id: str,
    cwd: Path,
    on_event: EventCallback | None,
    approval_callback: ApprovalCallback | None,
    screen_guide_callback: Callable[[dict], object] | None = None,
    screen_guide_apps: Any = (),
) -> HarnessResult:
    try:
        from claude_agent_sdk import query

        options = _turn_options(
            _turn_settings(model),
            _Turn(approval_callback, screen_guide_callback),
            session_id=session_id,
            cwd=cwd,
            offer_guide=screen_guide_callback is not None,
            apps=screen_guide_apps,
        )
    except ImportError as exc:
        raise ClaudeHarnessError(
            "Claude harness is unavailable. Install the claude-agent-sdk package and configure ANTHROPIC_API_KEY."
        ) from exc

    async def prompt_stream():
        """Use SDK streaming input so its permission control channel is active."""
        yield {
            "type": "user",
            "message": {"role": "user", "content": str(prompt)},
            "parent_tool_use_id": None,
        }

    return await _read_reply(
        query(prompt=prompt_stream(), options=options), session_id=session_id, cwd=cwd, on_event=on_event,
    )


async def _read_reply(
    messages: AsyncIterator[Any], *, session_id: str, cwd: Path, on_event: EventCallback | None,
) -> HarnessResult:
    """Pass one answer's messages on to OpenWand as they arrive, and return the whole reply."""
    try:
        backend = f"claude-agent-sdk/{version('claude-agent-sdk')}"
    except PackageNotFoundError:
        backend = "claude-agent-sdk"

    reply_parts: list[str] = []
    attachments: list[dict] = []
    final_text = ""
    active_session = session_id
    streamed = False
    streamed_thinking = False
    announced_tools: set[str] = set()
    try:
        async for message in messages:
            class_name = type(message).__name__
            message_session = str(getattr(message, "session_id", "") or "")
            if message_session:
                active_session = message_session
            if class_name == "SystemMessage":
                data = getattr(message, "data", {})
                if isinstance(data, dict) and getattr(message, "subtype", "") == "init":
                    active_session = str(data.get("session_id") or active_session)
                continue
            if class_name == "StreamEvent":
                event = getattr(message, "event", {})
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "content_block_start":
                    block = event.get("content_block") if isinstance(event.get("content_block"), dict) else {}
                    previous = len(attachments)
                    merge_images(attachments, materialize_images(extract_images(block, source="claude")))
                    if on_event:
                        for attachment in attachments[previous:]:
                            on_event(HarnessEvent(kind="image", text="Image generated.", attachment=attachment))
                    if block.get("type") == "tool_use":
                        tool_id = str(block.get("id") or "")
                        if tool_id:
                            announced_tools.add(tool_id)
                        emit(on_event, "progress", f"Claude started {block.get('name') or 'tool'}")
                    continue
                if event.get("type") != "content_block_delta":
                    continue
                delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
                delta_type = str(delta.get("type") or "")
                text = str(delta.get("text") or delta.get("thinking") or "")
                if delta_type == "text_delta" and text:
                    streamed = True
                    reply_parts.append(text)
                    emit(on_event, "reply", text)
                elif delta_type == "thinking_delta" and text:
                    streamed_thinking = True
                    emit(on_event, "thought", text)
                continue
            if class_name == "AssistantMessage":
                previous = len(attachments)
                merge_images(attachments, materialize_images(extract_images(message, source="claude")))
                if on_event:
                    for attachment in attachments[previous:]:
                        on_event(HarnessEvent(kind="image", text="Image generated.", attachment=attachment))
                for block in getattr(message, "content", []) or []:
                    block_name = type(block).__name__
                    if block_name == "ToolUseBlock":
                        tool_id = str(getattr(block, "id", "") or "")
                        if tool_id not in announced_tools:
                            emit(on_event, "progress", f"Claude started {getattr(block, 'name', 'tool')}")
                        details = getattr(block, "input", {})
                        if isinstance(details, dict):
                            target = details.get("file_path") or details.get("path") or details.get("command")
                            if target:
                                emit(on_event, "progress", f"Claude action: {target}")
                    elif block_name == "ThinkingBlock" and not streamed_thinking:
                        emit(on_event, "thought", getattr(block, "thinking", ""))
                    elif block_name == "TextBlock" and not streamed:
                        text = str(getattr(block, "text", "") or "")
                        if text:
                            reply_parts.append(text)
                            emit(on_event, "reply", text)
                continue
            if class_name in {"TaskStartedMessage", "TaskProgressMessage", "TaskNotificationMessage"}:
                emit(on_event, "progress", getattr(message, "description", "") or getattr(message, "summary", ""))
                continue
            if class_name == "HookEventMessage":
                emit(on_event, "progress", f"Claude event: {getattr(message, 'hook_event_name', 'hook')}")
                continue
            if class_name == "ResultMessage":
                if bool(getattr(message, "is_error", False)):
                    raise ClaudeHarnessError(str(getattr(message, "result", "") or "Claude agent turn failed"))
                final_text = str(getattr(message, "result", "") or "")
                active_session = str(getattr(message, "session_id", "") or active_session)
    except ClaudeHarnessError:
        raise
    except Exception as exc:  # noqa: BLE001 - normalize third-party SDK errors for the UI
        raise ClaudeHarnessError(f"Claude Agent SDK failed: {exc}") from exc

    text = final_text or "".join(reply_parts)
    if not streamed and final_text and final_text != "".join(reply_parts):
        emit(on_event, "reply", final_text)
    if not active_session:
        raise ClaudeHarnessError("Claude Agent SDK did not return a session id")
    return HarnessResult(
        provider="claude",
        text=text,
        session_id=active_session,
        cwd=str(cwd),
        backend=backend,
        attachments=tuple(attachments),
    )


class _NotAskedError(Exception):
    """The Claude Code started beforehand can't take the question. Claude has not seen it yet."""


class _WarmClaude:
    """A Claude Code started before the question, so that starting it costs the user no waiting.

    It runs in a thread of its own and takes one question, as each question is
    a conversation of its own for Claude Code. With no question it closes
    after ``_WARM_SECONDS``: it uses about 280 MB while it waits. When this
    process ends, even by force, Claude Code's input closes and it exits.
    """

    def __init__(self, key: tuple, settings: dict[str, Any], cwd: Path, offer_guide: bool, apps: Any) -> None:
        self.key = key
        self._cwd = cwd
        self._turn = _Turn()
        self._options = _turn_options(
            settings, self._turn, session_id="", cwd=cwd, offer_guide=offer_guide, apps=apps,
        )
        # The question with who hears its events, or None to close without one.
        self._question: Future[tuple[str, EventCallback | None] | None] = Future()
        self._answer: Future[HarnessResult] = Future()
        self._thread = threading.Thread(target=self._run, name="claude-started-beforehand", daemon=True)
        self._thread.start()

    def usable(self) -> bool:
        return self._thread.is_alive() and not self._question.done() and not self._answer.done()

    def close(self) -> None:
        with suppress(InvalidStateError):
            self._question.set_result(None)

    def ask(self, prompt: str, on_event: EventCallback | None, turn: _Turn) -> HarnessResult:
        self._turn.approval_callback = turn.approval_callback
        self._turn.screen_guide_callback = turn.screen_guide_callback
        try:
            self._question.set_result((prompt, on_event))
        except InvalidStateError as exc:
            raise _NotAskedError from exc
        return self._answer.result()

    def _run(self) -> None:
        try:
            asyncio.run(self._serve())
        except BaseException as exc:  # noqa: BLE001 - the one waiting for the answer gets it
            error: BaseException = exc if isinstance(exc, ClaudeHarnessError) else _NotAskedError(str(exc))
            with suppress(InvalidStateError):
                self._answer.set_exception(error)
        finally:
            with suppress(InvalidStateError):
                self._answer.set_exception(_NotAskedError("closed"))

    async def _serve(self) -> None:
        from claude_agent_sdk import ClaudeSDKClient

        client = ClaudeSDKClient(self._options)
        await client.connect()
        try:
            try:
                question = await asyncio.wait_for(asyncio.wrap_future(self._question), _WARM_SECONDS)
            except TimeoutError:
                # A question that came in at the last moment still counts.
                if self._question.cancelled() or not self._question.done():
                    return
                question = self._question.result()
            if question is None:
                return
            prompt, on_event = question
            await client.query(prompt)
            heard = False

            async def messages() -> AsyncIterator[Any]:
                nonlocal heard
                async for message in client.receive_response():
                    heard = True
                    yield message

            try:
                result = await _read_reply(messages(), session_id="", cwd=self._cwd, on_event=on_event)
            except ClaudeHarnessError as exc:
                if heard:
                    raise
                raise _NotAskedError(str(exc)) from exc
            self._answer.set_result(result)
        finally:
            await client.disconnect()


_WARM: _WarmClaude | None = None
_WARM_LOCK = threading.Lock()


def _login_mark() -> tuple[int, int]:
    """Changes when the user signs in or out, so a Claude Code with the old login isn't used. Never read."""
    folder = os.getenv("CLAUDE_CONFIG_DIR", "").strip()
    try:
        found = ((Path(folder) if folder else Path.home() / ".claude") / ".credentials.json").stat()
    except (OSError, RuntimeError):
        return 0, 0
    return found.st_mtime_ns, found.st_size


def _warm_key(settings: dict[str, Any], cwd: Path, offer_guide: bool, apps: Any) -> tuple:
    """Everything fixed when Claude Code starts. Another question needs a new one."""
    return (*sorted(settings.items()), str(cwd), offer_guide, tuple(sorted(apps)) if offer_guide else (), _login_mark())


def prewarm_claude(
    cwd: str | Path | None = None, *, offer_guide: bool = False, apps: Any = (),
) -> dict[str, Any]:
    """Start Claude Code for a question the user is about to ask."""
    global _WARM
    workdir = normalized_cwd(cwd)
    settings = _turn_settings(None)
    key = _warm_key(settings, workdir, offer_guide, apps)
    with _WARM_LOCK:
        if _WARM is not None and _WARM.usable() and _WARM.key == key:
            return {"ready": True, "cached": True}
        if _WARM is not None:
            _WARM.close()
        _WARM = _WarmClaude(key, settings, workdir, offer_guide, apps)
    return {"ready": True, "cached": False}


def close_warm_claude() -> None:
    """Close the Claude Code that waits for a question, if there is one."""
    global _WARM
    with _WARM_LOCK:
        warm, _WARM = _WARM, None
    if warm is not None:
        warm.close()


def _take_warm(key: tuple) -> _WarmClaude | None:
    """The waiting Claude Code, when it was started with exactly what this question needs."""
    global _WARM
    with _WARM_LOCK:
        if _WARM is None or _WARM.key != key or not _WARM.usable():
            return None
        warm, _WARM = _WARM, None
        return warm


def run_claude(
    prompt: str,
    *,
    model: str | None = None,
    session_id: str = "",
    cwd: str | Path | None = None,
    on_event: EventCallback | None = None,
    approval_callback: ApprovalCallback | None = None,
    screen_guide_callback: Callable[[dict], object] | None = None,
    screen_guide_apps: Any = (),
) -> HarnessResult:
    """Run one prompt through the Claude Agent SDK."""
    workdir = normalized_cwd(cwd)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise ClaudeHarnessError("Claude harness cannot start inside an existing asyncio event loop")
    offer_guide = screen_guide_callback is not None
    if not session_id:
        warm = _take_warm(_warm_key(_turn_settings(model), workdir, offer_guide, screen_guide_apps))
        if warm is not None:
            try:
                return warm.ask(str(prompt), on_event, _Turn(approval_callback, screen_guide_callback))
            except _NotAskedError as exc:
                log.info("The Claude Code started beforehand could not be used; starting another: %s", exc)
    return asyncio.run(_run_async(
        prompt,
        model=model,
        session_id=session_id,
        cwd=workdir,
        on_event=on_event,
        approval_callback=approval_callback,
        screen_guide_callback=screen_guide_callback,
        screen_guide_apps=screen_guide_apps,
    ))
