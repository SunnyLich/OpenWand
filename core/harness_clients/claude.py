"""Claude Agent SDK adapter."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import platform
import shutil
import threading
from collections.abc import AsyncIterator, Callable, Sequence
from concurrent.futures import Future, InvalidStateError
from contextlib import suppress
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from core.harness_clients.base import EventCallback, HarnessEvent, HarnessResult, emit, normalized_cwd
from core.harness_clients.converter import HarnessAnswer, HarnessRequest, HarnessTurn
from core.llm_clients.image_output import extract_images, materialize_images, merge_images

log = logging.getLogger("openwand.harness.claude")

# How long a Claude Code started beforehand waits for a question before it closes.
_WARM_SECONDS = 300.0
# How long Claude Code gets to end an answer the user stopped, before it is closed instead.
_STOP_SECONDS = 5.0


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


def _request_from_claude(tool: str, given: dict[str, Any], cwd: Path) -> HarnessRequest:
    """What Claude asks, in OpenWand's words."""
    asker = "Claude"
    if tool == "AskUserQuestion":
        # Claude knows its questions by their text, and expects that the user may answer in their own words.
        questions = [
            {**question, "id": str(question.get("question") or ""), "isOther": True}
            for question in given.get("questions") or [] if isinstance(question, dict)
        ]
        return HarnessRequest("user_input", asker, "answer Claude question", questions=questions)
    if tool in {"Bash", "PowerShell"}:
        command = str(given.get("command") or "")
        return HarnessRequest(
            "command", asker, "run command", path=str(cwd), preview=command,
            details={"command": command, "reason": str(given.get("description") or "")},
        )
    path = str(given.get("file_path") or given.get("notebook_path") or given.get("path") or "")
    if tool in {"Edit", "Write", "NotebookEdit"}:
        return HarnessRequest("file_change", asker, f"{tool.lower()} file", path=path, preview=_change(given, path))
    if tool == "ExitPlanMode":
        return HarnessRequest("plan", asker, "carry out its plan", preview=str(given.get("plan") or ""))
    return HarnessRequest("tool", asker, tool, path=path, preview=json.dumps(given, ensure_ascii=False, indent=2))


def _change(given: dict[str, Any], path: str) -> str:
    """What Claude wants to change, as a diff."""
    from core.tools.local_files import unified_text_diff

    before = given.get("old_string")
    after = given.get("new_string") or given.get("new_source")  # the latter for a cell of a notebook
    if "content" in given:  # the whole file
        after = given["content"]
        with suppress(OSError, ValueError):
            before = Path(path).read_text(encoding="utf-8")
    return unified_text_diff(str(before or ""), str(after or ""), Path(path).name)


def _answer_for_claude(given: dict[str, Any], answer: HarnessAnswer) -> Any:
    """The user's answer, in Claude's words."""
    from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny

    if not answer.approved:
        return PermissionResultDeny(message=answer.refusal, interrupt=answer.stopped)
    if answer.answers:
        given = {**given, "answers": {question: ", ".join(values) for question, values in answer.answers.items()}}
    return PermissionResultAllow(updated_input=given)


def _question(prompt: str, images: Sequence[str]) -> str | AsyncIterator[dict[str, Any]]:
    """The user's words, with the pictures that belong to them."""
    if not images:
        return prompt
    kinds = {".jpg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for image in map(Path, images):
        content.append({"type": "image", "source": {
            "type": "base64",
            "media_type": kinds.get(image.suffix.lower(), "image/png"),
            "data": base64.b64encode(image.read_bytes()).decode("ascii"),
        }})

    async def message() -> AsyncIterator[dict[str, Any]]:
        yield {"type": "user", "message": {"role": "user", "content": content}, "parent_tool_use_id": None}

    return message()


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
    settings: dict[str, Any], turn: Callable[[], HarnessTurn], *, session_id: str, cwd: Path, offer_guide: bool,
    apps: Any,
) -> Any:
    """Build the SDK options. ``turn`` is called when Claude asks, as Claude Code may start before the question."""
    from claude_agent_sdk import ClaudeAgentOptions

    read_only = settings["approval_mode"] == "read_only"

    async def can_use_tool(tool: str, given: dict[str, Any], _context: Any) -> Any:
        request = _request_from_claude(tool, given, cwd)
        # Not on this thread: Claude Code must be heard while the user thinks.
        answer = await asyncio.to_thread(turn().ask, request, read_only=read_only)
        return _answer_for_claude(given, answer)

    def show_guide(request: dict) -> object:
        guide = turn().screen_guide
        return guide(request) if guide is not None else None

    options_kwargs: dict[str, Any] = {
        "cwd": cwd,
        "include_partial_messages": True,
        "include_hook_events": True,
        "permission_mode": _permission_mode(settings["approval_mode"]),
        "allowed_tools": ["Read", "Glob", "Grep"],
        "can_use_tool": can_use_tool,
        # While it plans, Claude Code would otherwise let harmless-looking commands through without
        # asking, even ones that make files.
        "settings": json.dumps({"fastMode": settings["fast_mode"], "useAutoModeDuringPlan": False}),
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


class _ClaudeCode:
    """A running Claude Code. It takes one question, as each is a conversation of its own for Claude Code.

    It runs in a thread of its own and may be started before there is a
    question, so that starting it costs the user no waiting. With no question
    it closes after ``_WARM_SECONDS``: it uses about 280 MB while it waits.
    When this process ends, even by force, Claude Code's input closes and it
    exits.
    """

    def __init__(
        self, settings: dict[str, Any], cwd: Path, offer_guide: bool, apps: Any, *, session_id: str = "",
        key: tuple = (),
    ) -> None:
        self.key = key
        self._cwd = cwd
        self._session_id = session_id
        self._turn = HarnessTurn()
        try:
            self._options = _turn_options(
                settings, lambda: self._turn, session_id=session_id, cwd=cwd, offer_guide=offer_guide, apps=apps,
            )
        except ImportError as exc:
            raise ClaudeHarnessError(
                "Claude harness is unavailable. Install the claude-agent-sdk package and configure ANTHROPIC_API_KEY."
            ) from exc
        self._question: Future[str | None] = Future()  # None to close without one
        self._answer: Future[HarnessResult] = Future()
        self._thread = threading.Thread(target=self._run, name="claude-code", daemon=True)
        self._thread.start()

    def usable(self) -> bool:
        return self._thread.is_alive() and not self._question.done() and not self._answer.done()

    def close(self) -> None:
        with suppress(InvalidStateError):
            self._question.set_result(None)

    def ask(self, prompt: str, turn: HarnessTurn) -> HarnessResult:
        self._turn = turn
        try:
            self._question.set_result(prompt)
        except InvalidStateError as exc:
            raise _NotAskedError("closed") from exc
        return self._answer.result()

    def _run(self) -> None:
        try:
            asyncio.run(self._serve())
        except BaseException as exc:  # noqa: BLE001 - the one waiting for the answer gets it
            self._fail(exc)
        self._fail(_NotAskedError("closed"))

    def _fail(self, exc: BaseException) -> None:
        with suppress(InvalidStateError):
            self._answer.set_exception(exc if isinstance(exc, ClaudeHarnessError) else _NotAskedError(str(exc)))

    async def _serve(self) -> None:
        from claude_agent_sdk import ClaudeSDKClient

        client = ClaudeSDKClient(self._options)
        await client.connect()
        try:
            try:
                prompt = await asyncio.wait_for(asyncio.wrap_future(self._question), _WARM_SECONDS)
            except TimeoutError:
                # A question that came in at the last moment still counts.
                if self._question.cancelled() or not self._question.done():
                    return
                prompt = self._question.result()
            if prompt is None or self._turn.stop.stopped:
                return
            try:
                self._answer.set_result(await self._reply(client, prompt))
            except BaseException as exc:  # noqa: BLE001 - told before closing, which can take a while
                self._fail(exc)
        finally:
            await client.disconnect()

    async def _reply(self, client: Any, prompt: str) -> HarnessResult:
        await client.query(_question(prompt, self._turn.images))
        heard = False

        async def messages() -> AsyncIterator[Any]:
            nonlocal heard
            async for message in client.receive_response():
                heard = True
                yield message

        reading = asyncio.ensure_future(_read_reply(
            messages(), session_id=self._session_id, cwd=self._cwd, on_event=self._turn.on_event,
        ))

        async def stop() -> None:
            # Asked to stop, Claude Code also ends what its tools are doing.
            with suppress(Exception):
                await asyncio.wait_for(client.interrupt(), _STOP_SECONDS)
            await asyncio.wait([reading], timeout=_STOP_SECONDS)
            reading.cancel()

        loop = asyncio.get_running_loop()
        release = self._turn.stop.on_stop(lambda: asyncio.run_coroutine_threadsafe(stop(), loop))
        try:
            return await reading
        except ClaudeHarnessError as exc:
            if heard:
                raise
            raise _NotAskedError(str(exc)) from exc
        finally:
            release()


_WARM: _ClaudeCode | None = None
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
        _WARM = _ClaudeCode(settings, workdir, offer_guide, apps, key=key)
    return {"ready": True, "cached": False}


def close_warm_claude() -> None:
    """Close the Claude Code that waits for a question, if there is one."""
    global _WARM
    with _WARM_LOCK:
        warm, _WARM = _WARM, None
    if warm is not None:
        warm.close()


def _take_warm(key: tuple) -> _ClaudeCode | None:
    """The waiting Claude Code, when it was started with exactly what this question needs."""
    global _WARM
    with _WARM_LOCK:
        if _WARM is None or _WARM.key != key or not _WARM.usable():
            return None
        warm, _WARM = _WARM, None
        return warm


def run_claude(
    prompt: str,
    turn: HarnessTurn,
    *,
    model: str | None = None,
    session_id: str = "",
    cwd: str | Path | None = None,
) -> HarnessResult:
    """Run one prompt through the Claude Agent SDK."""
    workdir = normalized_cwd(cwd)
    settings = _turn_settings(model)
    offer_guide = turn.screen_guide is not None
    if not session_id:
        warm = _take_warm(_warm_key(settings, workdir, offer_guide, turn.screen_guide_apps))
        if warm is not None:
            try:
                return warm.ask(str(prompt), turn)
            except _NotAskedError as exc:
                turn.stop.raise_if_stopped()
                log.info("The Claude Code started beforehand could not be used; starting another: %s", exc)
    claude = _ClaudeCode(settings, workdir, offer_guide, turn.screen_guide_apps, session_id=session_id)
    try:
        return claude.ask(str(prompt), turn)
    except _NotAskedError as exc:
        raise ClaudeHarnessError(f"Claude Agent SDK failed: {exc}") from exc
