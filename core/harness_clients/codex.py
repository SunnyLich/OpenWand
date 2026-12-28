"""Codex app-server JSONL adapter."""
from __future__ import annotations

import atexit
import json
import os
import shutil
import subprocess
import threading
from collections import deque
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TextIO

from core.harness_clients.base import (
    ApprovalCallback,
    EventCallback,
    HarnessEvent,
    HarnessResult,
    approval_allowed,
    emit,
    normalized_cwd,
)
from runtime import VERSION


class CodexAppServerError(RuntimeError):
    """Raised when the local Codex app-server cannot complete a turn."""


_APPROVAL_POLICIES = ("on-request", "unlessTrusted")
_REASONING_SUMMARY = "detailed"
_PERSISTENT_CLIENT: _Client | None = None
_PERSISTENT_CLIENT_LOCK = threading.RLock()


def _installed_codex() -> str:
    """Return the Codex CLI where its own installer puts it, if it is there.

    A CLI installed while OpenWand is running is not on this process's PATH yet,
    and apps started from the macOS Finder never see the user's shell PATH.
    """
    if os.name == "nt":
        directory = os.getenv("CODEX_INSTALL_DIR", "").strip() or os.path.join(
            os.getenv("LOCALAPPDATA", ""), "Programs", "OpenAI", "Codex", "bin"
        )
        candidates = [Path(directory) / "codex.exe"]
    else:
        directory = os.getenv("CODEX_INSTALL_DIR", "").strip() or str(Path.home() / ".local" / "bin")
        candidates = [Path(directory) / "codex", Path("/opt/homebrew/bin/codex"), Path("/usr/local/bin/codex")]
    return next((str(path) for path in candidates if path.is_file()), "")


def _codex_executable() -> str:
    configured = os.getenv("OPENWAND_CODEX_CLI", "").strip()
    executable = configured or shutil.which("codex") or _installed_codex()
    if not executable:
        raise CodexAppServerError(
            "ChatGPT needs the Codex CLI, which is not installed. "
            "Open Settings > General and click Install Codex CLI."
        )
    return executable


def _configured_codex_home() -> Path | None:
    """Return an explicit OpenWand Codex profile override, if configured.

    With no override, OpenWand deliberately leaves ``CODEX_HOME`` untouched so
    app-server uses the same config, MCP servers, plugins, and skills as Codex
    CLI. Authentication remains whatever the user selected through Codex/OpenWand.
    """
    configured = os.getenv("OPENWAND_CODEX_HOME", "").strip()
    if not configured:
        return None
    home = Path(configured).expanduser()
    home = home.resolve()
    home.mkdir(parents=True, exist_ok=True)
    return home


def _codex_environment_overrides() -> dict[str, str]:
    """Return only an explicitly requested Codex profile override."""
    configured = _configured_codex_home()
    if configured is None:
        return {}
    home = str(configured)
    return {
        "CODEX_HOME": home,
        "CODEX_SQLITE_HOME": home,
    }


def _codex_environment() -> dict[str, str]:
    """Build a child environment without changing OpenWand or the user's shell."""
    environment = os.environ.copy()
    environment.update(_codex_environment_overrides())
    return environment


def _approval_request(params: dict[str, Any], method: str, item: dict[str, Any]) -> dict[str, Any]:
    reason = str(params.get("reason") or "ChatGPT needs permission to continue.")
    if method == "item/commandExecution/requestApproval":
        command = params.get("command") or item.get("command") or "command"
        return {
            "action": "run command",
            "path": str(params.get("cwd") or item.get("cwd") or ""),
            "details": {"command": command, "reason": reason},
            "diff": str(command),
        }
    changes = item.get("changes") if isinstance(item.get("changes"), list) else []
    paths = [str(change.get("path") or "") for change in changes if isinstance(change, dict)]
    diffs = [str(change.get("diff") or "") for change in changes if isinstance(change, dict)]
    return {
        "action": "apply ChatGPT file changes",
        "path": ", ".join(path for path in paths if path),
        "details": {"reason": reason},
        "diff": "\n".join(diff for diff in diffs if diff),
    }


class _Client:
    def __init__(
        self,
        cwd: Path,
        on_event: EventCallback | None,
        approval_callback: ApprovalCallback | None,
    ) -> None:
        self.cwd = cwd
        self.on_event = on_event
        self.approval_callback = approval_callback
        self._next_id = 1
        self._items: dict[str, dict[str, Any]] = {}
        self._reply_parts: list[str] = []
        self._attachments: list[dict[str, Any]] = []
        self._active_thread_id = ""
        self._model_thinking_announced = False
        self._stderr: deque[str] = deque(maxlen=30)
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        executable = _codex_executable()
        try:
            self.process = subprocess.Popen(
                [executable, "app-server", "--listen", "stdio://"],
                cwd=str(cwd),
                env=_codex_environment(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
            )
        except OSError as exc:
            raise CodexAppServerError(f"Could not start ChatGPT's local agent: {exc}") from exc
        assert self.process.stdin is not None
        assert self.process.stdout is not None
        self.stdin: TextIO = self.process.stdin
        self.stdout: TextIO = self.process.stdout
        self.backend = str(Path(executable).resolve())
        if self.process.stderr is not None:
            threading.Thread(target=self._drain_stderr, args=(self.process.stderr,), daemon=True).start()

    def _drain_stderr(self, stream: TextIO) -> None:
        for line in stream:
            value = line.strip()
            if value:
                self._stderr.append(value)

    def close(self) -> None:
        try:
            self.stdin.close()
        except OSError:
            pass
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()

    def send(self, message: dict[str, Any]) -> None:
        self.stdin.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
        self.stdin.flush()

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        request_id = self._next_id
        self._next_id += 1
        self.send({"method": method, "id": request_id, "params": params})
        while True:
            message = self.read()
            if message.get("id") == request_id:
                if message.get("error"):
                    error = message.get("error") or {}
                    raise CodexAppServerError(str(error.get("message") or error))
                result = message.get("result")
                return result if isinstance(result, dict) else {}
            self.handle(message)

    def read(self) -> dict[str, Any]:
        line = self.stdout.readline()
        if not line:
            detail = "; ".join(self._stderr)
            suffix = f": {detail}" if detail else ""
            raise CodexAppServerError(f"ChatGPT's local agent closed unexpectedly{suffix}")
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            return {}
        return value if isinstance(value, dict) else {}

    def handle(self, message: dict[str, Any]) -> str:
        method = str(message.get("method") or "")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if message.get("id") is not None and method:
            self._handle_server_request(message["id"], method, params)
            return ""
        if method == "item/started":
            item = params.get("item") if isinstance(params.get("item"), dict) else {}
            item_id = str(item.get("id") or "")
            if item_id:
                self._items[item_id] = item
            item_type = str(item.get("type") or "")
            self._emit_activity_item(params, item, phase="started")
            if item_type == "userMessage":
                self._model_thinking_announced = True
                emit(self.on_event, "status", "Model is thinking...")
            elif item_type == "commandExecution":
                emit(self.on_event, "progress", f"Running: {item.get('command') or 'command'}")
            elif item_type == "fileChange":
                recorder = getattr(self, "_workspace_change_recorder", None)
                if recorder is not None:
                    recorder.capture_changes(item.get("changes"))
                emit(self.on_event, "progress", "Preparing file changes…")
            elif item_type not in {"agentMessage", "reasoning", "plan", "userMessage"}:
                detail = (
                    item.get("query")
                    or item.get("name")
                    or item.get("tool")
                    or item.get("path")
                    or ""
                )
                suffix = f": {detail}" if detail else ""
                emit(self.on_event, "progress", f"ChatGPT started {item_type or 'action'}{suffix}")
        elif method == "item/completed":
            item = params.get("item") if isinstance(params.get("item"), dict) else {}
            item_type = str(item.get("type") or "")
            self._emit_activity_item(params, item, phase="completed")
            if item_type == "agentMessage" and not self._reply_parts:
                text = str(item.get("text") or "")
                if text:
                    self._reply_parts.append(text)
                    emit(self.on_event, "reply", text)
            elif item_type == "imageGeneration":
                saved_path = str(item.get("savedPath") or "").strip()
                result = str(item.get("result") or "").strip()
                if not saved_path and result and not result.startswith("data:"):
                    candidate = Path(result).expanduser()
                    if candidate.is_absolute():
                        saved_path = str(candidate)
                attachment: dict[str, Any] | None = None
                if saved_path:
                    attachment = {
                        "kind": "image",
                        "source": "codex_image_generation",
                        "path": saved_path,
                        "name": Path(saved_path).name or "generated-image.png",
                    }
                elif result.startswith("data:image/"):
                    attachment = {
                        "kind": "image",
                        "source": "codex_image_generation",
                        "data_url": result,
                        "name": "generated-image.png",
                    }
                if attachment is not None:
                    revised_prompt = str(item.get("revisedPrompt") or "").strip()
                    if revised_prompt:
                        attachment["revised_prompt"] = revised_prompt
                    self._attachments.append(attachment)
                    if self.on_event is not None:
                        self.on_event(
                            HarnessEvent(
                                kind="image",
                                text="Image generated.",
                                attachment=dict(attachment),
                            )
                        )
                else:
                    emit(self.on_event, "progress", "ChatGPT imageGeneration: completed")
            elif item_type in {"commandExecution", "fileChange"}:
                status = str(item.get("status") or "completed")
                emit(self.on_event, "progress", f"ChatGPT {item_type}: {status}")
            elif item_type not in {"agentMessage", "reasoning", "plan", "userMessage"}:
                status = str(item.get("status") or "completed")
                emit(self.on_event, "progress", f"ChatGPT {item_type or 'action'}: {status}")
        elif method == "item/agentMessage/delta":
            delta = str(params.get("delta") or "")
            if delta:
                self._reply_parts.append(delta)
                emit(self.on_event, "reply", delta)
        elif method in {
            "item/reasoning/summaryTextDelta",
            "item/reasoning/textDelta",
            "item/plan/delta",
        }:
            emit(self.on_event, "thought", params.get("delta"))
        elif method == "warning":
            emit(self.on_event, "progress", params.get("message"))
        elif method == "error":
            error = params.get("error") if isinstance(params.get("error"), dict) else params
            raise CodexAppServerError(str(error.get("message") if isinstance(error, dict) else error))
        elif method == "turn/completed":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            status = str(turn.get("status") or "completed")
            if status == "failed":
                error = turn.get("error") if isinstance(turn.get("error"), dict) else {}
                raise CodexAppServerError(str(error.get("message") or "ChatGPT turn failed"))
            return status
        return ""

    def _emit_activity_item(
        self,
        params: dict[str, Any],
        item: dict[str, Any],
        *,
        phase: str,
    ) -> None:
        """Expose Codex subagent lifecycle and child-thread work to the chat UI."""
        if self.on_event is None:
            return
        item_type = str(item.get("type") or "")
        event_thread_id = str(params.get("threadId") or "")
        payload: dict[str, Any] | None = None
        if item_type == "collabAgentToolCall":
            receiver_ids = [str(value) for value in item.get("receiverThreadIds") or [] if str(value)]
            payload = {
                "type": "subagent",
                "phase": phase,
                "item_id": str(item.get("id") or ""),
                "tool": str(item.get("tool") or ""),
                "status": str(item.get("status") or phase),
                "sender_thread_id": str(item.get("senderThreadId") or ""),
                "receiver_thread_ids": receiver_ids,
                "agent_id": receiver_ids[0] if receiver_ids else "",
                "prompt": str(item.get("prompt") or ""),
                "model": str(item.get("model") or ""),
                "reasoning_effort": str(item.get("reasoningEffort") or ""),
                "agent_states": dict(item.get("agentsStates") or {}),
            }
        elif item_type == "subAgentActivity":
            payload = {
                "type": "subagent",
                "phase": phase,
                "item_id": str(item.get("id") or ""),
                "status": str(item.get("kind") or phase),
                "agent_id": str(item.get("agentThreadId") or ""),
                "agent_path": str(item.get("agentPath") or ""),
            }
        elif (
            event_thread_id
            and getattr(self, "_active_thread_id", "")
            and event_thread_id != self._active_thread_id
        ):
            detail = (
                item.get("command")
                or item.get("tool")
                or item.get("query")
                or item.get("path")
                or item.get("text")
                or item_type
            )
            payload = {
                "type": "subagent",
                "phase": phase,
                "item_id": str(item.get("id") or ""),
                "status": str(item.get("status") or phase),
                "agent_id": event_thread_id,
                "activity_type": item_type,
                "detail": str(detail or ""),
            }
        if payload is not None:
            label = payload.get("prompt") or payload.get("detail") or payload.get("tool") or payload.get("status")
            self.on_event(HarnessEvent(kind="activity", text=str(label or "Subagent activity"), attachment=payload))

    def _handle_server_request(self, request_id: object, method: str, params: dict[str, Any]) -> None:
        if method == "item/tool/call":
            self._answer_dynamic_tool(request_id, params)
            return
        item_id = str(params.get("itemId") or "")
        item = self._items.get(item_id, {})
        if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            allowed = False
            if self.approval_callback is not None:
                allowed = approval_allowed(self.approval_callback(_approval_request(params, method, item)))
            self.send({"id": request_id, "result": {"decision": "accept" if allowed else "decline"}})
            return
        if method == "item/permissions/requestApproval":
            response: bool | dict[str, Any] = False
            if self.approval_callback is not None:
                response = self.approval_callback({
                    "kind": "permission",
                    "action": "grant ChatGPT permissions",
                    "path": str(params.get("cwd") or ""),
                    "details": {"reason": params.get("reason"), "permissions": params.get("permissions")},
                })
            allowed = approval_allowed(response)
            scope = str(response.get("scope") or "turn") if isinstance(response, dict) else "turn"
            result = {
                "permissions": (params.get("permissions") or {}) if allowed else {},
                "scope": scope if scope in {"turn", "session"} else "turn",
            }
            self.send({"id": request_id, "result": result})
            return
        if method == "item/tool/requestUserInput":
            response: dict[str, Any] = {}
            if self.approval_callback is not None:
                raw = self.approval_callback({
                    "kind": "user_input",
                    "action": "answer ChatGPT question",
                    "questions": list(params.get("questions") or []),
                    "details": {
                        "thread_id": params.get("threadId"),
                        "turn_id": params.get("turnId"),
                        "item_id": params.get("itemId"),
                        "auto_resolution_ms": params.get("autoResolutionMs"),
                    },
                })
                if isinstance(raw, dict):
                    response = raw
            answers = response.get("answers") if isinstance(response.get("answers"), dict) else {}
            self.send({"id": request_id, "result": {"answers": answers}})
            return
        if method == "mcpServer/elicitation/request":
            response: dict[str, Any] = {}
            if self.approval_callback is not None:
                raw = self.approval_callback({
                    "kind": "mcp_elicitation",
                    "action": "answer MCP server request",
                    "server_name": str(params.get("serverName") or ""),
                    "mode": str(params.get("mode") or "form"),
                    "message": str(params.get("message") or ""),
                    "url": str(params.get("url") or ""),
                    "requested_schema": params.get("requestedSchema") or {},
                    "details": {
                        "thread_id": params.get("threadId"),
                        "turn_id": params.get("turnId"),
                        "elicitation_id": params.get("elicitationId"),
                        "_meta": params.get("_meta"),
                    },
                })
                if isinstance(raw, dict):
                    response = raw
            action = str(response.get("action") or ("accept" if response.get("approved") else "decline"))
            if action not in {"accept", "decline", "cancel"}:
                action = "decline"
            self.send({
                "id": request_id,
                "result": {
                    "action": action,
                    "content": response.get("content") if action == "accept" else None,
                    "_meta": response.get("_meta"),
                },
            })
            return
        self.send({"id": request_id, "error": {"code": -32601, "message": f"Unsupported request: {method}"}})

    def _answer_dynamic_tool(self, request_id: object, params: dict[str, Any]) -> None:
        """Run OpenWand's screen guide for Codex and send the result back.

        The guide waits for the user's start decision, so the reply can say
        truthfully whether it is on screen. Any other tool name, or a turn where
        the guide isn't offered, gets a plain "not available" result.
        """
        from core import screen_guide

        arguments = params.get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = {}
        callback = getattr(self, "screen_guide_callback", None)
        success = False
        if str(params.get("tool") or "") != screen_guide.TOOL_NAME or callback is None:
            outcome: dict[str, Any] = {"status": "unavailable", "message": "This tool isn't available in this turn."}
        elif (request := screen_guide.guide_request(arguments if isinstance(arguments, dict) else {})) is None:
            outcome = screen_guide.invalid_plan(arguments if isinstance(arguments, dict) else {})
        else:
            emit(self.on_event, "progress", "ChatGPT asked for a screen guide")
            try:
                response = callback(request)
            except Exception:
                response = None
            outcome = screen_guide.tool_outcome(response)
            success = True
        self.send({
            "id": request_id,
            "result": {
                "contentItems": [{"type": "inputText", "text": json.dumps(outcome, ensure_ascii=False)}],
                "success": success,
            },
        })



def _screen_guide_dynamic_tools(apps: Sequence[str]) -> list[dict[str, Any]]:
    """OpenWand's screen guide as a Codex dynamic tool, with this turn's open programs as choices."""
    from core import screen_guide
    from core.llm_clients.client import screen_guide_tool_spec

    spec = screen_guide_tool_spec()
    description, schema = screen_guide.with_open_apps(spec.description, spec.input_schema, list(apps))
    schema = {**schema, "additionalProperties": False}
    return [{"name": screen_guide.TOOL_NAME, "description": description, "inputSchema": schema}]


def _client_alive(client: _Client | None) -> bool:
    """Return whether the cached app-server process can accept another turn."""
    if client is None:
        return False
    try:
        return client.process.poll() is None
    except Exception:
        return False


def _initialize_client(
    workdir: Path,
    on_event: EventCallback | None,
    approval_callback: ApprovalCallback | None,
) -> _Client:
    """Start and initialize one reusable Codex app-server."""
    client = _Client(workdir, on_event, approval_callback)
    try:
        client.request("initialize", {
            "clientInfo": {"name": "openwand", "title": "OpenWand", "version": VERSION},
            "capabilities": {
                "experimentalApi": True,
                # Current Codex releases retain this legacy alias for the
                # openai/form MCP extension, while older releases reject the
                # newer generic `extensions` field during initialization.
                "mcpServerOpenaiFormElicitation": True,
            },
        })
        client.send({"method": "initialized", "params": {}})
        return client
    except Exception:
        client.close()
        raise


def _persistent_client(
    workdir: Path,
    on_event: EventCallback | None,
    approval_callback: ApprovalCallback | None,
) -> tuple[_Client, bool]:
    """Return the OpenWand-lifetime app-server, creating it when necessary.

    The caller must hold ``_PERSISTENT_CLIENT_LOCK`` for the complete turn;
    ``_Client`` owns one JSONL stream and cannot safely interleave reads from
    concurrent requests.
    """
    global _PERSISTENT_CLIENT
    if _client_alive(_PERSISTENT_CLIENT):
        assert _PERSISTENT_CLIENT is not None
        _PERSISTENT_CLIENT.on_event = on_event
        _PERSISTENT_CLIENT.approval_callback = approval_callback
        return _PERSISTENT_CLIENT, False
    if _PERSISTENT_CLIENT is not None:
        _PERSISTENT_CLIENT.close()
    _PERSISTENT_CLIENT = _initialize_client(workdir, on_event, approval_callback)
    return _PERSISTENT_CLIENT, True


def close_persistent_codex() -> None:
    """Stop the reusable app-server during brain-worker shutdown or tests."""
    global _PERSISTENT_CLIENT
    with _PERSISTENT_CLIENT_LOCK:
        client, _PERSISTENT_CLIENT = _PERSISTENT_CLIENT, None
        if client is not None:
            client.close()


def prewarm_codex(cwd: str | Path | None = None) -> dict[str, Any]:
    """Start Codex's reusable app-server before the first user prompt."""
    workdir = normalized_cwd(cwd)
    with _PERSISTENT_CLIENT_LOCK:
        client, created = _persistent_client(workdir, None, None)
        return {
            "ready": True,
            "cached": not created,
            "backend": client.backend,
        }


atexit.register(close_persistent_codex)


def _approval_policy_rejected(exc: CodexAppServerError) -> bool:
    """Return whether app-server rejected a version-specific approval enum."""
    message = str(exc).lower()
    names_policy = any(value.lower() in message for value in _APPROVAL_POLICIES)
    describes_enum_error = any(
        marker in message
        for marker in ("approval", "unknown variant", "invalid value", "allowed set")
    )
    return names_policy and describes_enum_error


def _reasoning_options_rejected(exc: CodexAppServerError) -> bool:
    """Return whether an older app-server rejected reasoning controls."""
    message = str(exc).lower()
    return any(name in message for name in ("effort", "summary", "reasoning")) and any(
        marker in message
        for marker in ("unknown field", "unknown variant", "invalid params", "invalid value")
    )


def _image_input_items(images: Sequence[str]) -> list[dict[str, Any]]:
    """Return this turn's screenshot attachments as localImage input items."""
    return [
        {"type": "localImage", "path": str(value)}
        for value in images
        if str(value or "").strip()
    ]


def _configured_reasoning_effort() -> str:
    """Read OpenWand's live reasoning setting without coupling config import order."""
    try:
        import config

        value = getattr(config, "OPENWAND_CODEX_REASONING_EFFORT", "high")
    except (ImportError, AttributeError):
        value = os.getenv("CHAT_REASONING_EFFORT", "high")
    return str(value or "").strip().lower()


def _request_turn(client: _Client, params: dict[str, Any]) -> dict[str, Any]:
    """Retry without reasoning controls when an older app-server lacks them."""
    try:
        return client.request("turn/start", params)
    except CodexAppServerError as exc:
        if not _reasoning_options_rejected(exc):
            raise
        params.pop("effort", None)
        params.pop("summary", None)
        emit(client.on_event, "progress", "This ChatGPT version does not stream reasoning summaries.")
        return client.request("turn/start", params)


def _start_turn(
    client: _Client,
    thread_id: str,
    prompt: str,
    workdir: Path,
    *,
    reasoning_effort: str = "high",
    reasoning_summary: str = _REASONING_SUMMARY,
    model: str = "",
    fast_mode: bool = False,
    approval_mode: str = "ask",
    images: Sequence[str] = (),
) -> dict[str, Any]:
    """Start a turn with live summaries and cross-version approval support."""
    sandbox_policy: dict[str, Any]
    if approval_mode == "read_only":
        sandbox_policy = {"type": "readOnly"}
    elif approval_mode == "full_access":
        sandbox_policy = {"type": "dangerFullAccess"}
    else:
        sandbox_policy = {
            "type": "workspaceWrite",
            "writableRoots": [str(workdir)],
            "networkAccess": False,
        }
    params: dict[str, Any] = {
        "threadId": thread_id,
        "input": [{"type": "text", "text": str(prompt)}, *_image_input_items(images)],
        "cwd": str(workdir),
        "summary": str(reasoning_summary or _REASONING_SUMMARY),
        "approvalPolicy": (
            "never"
            if approval_mode in {"auto_edits", "full_access", "read_only"}
            else _APPROVAL_POLICIES[0]
        ),
        "sandboxPolicy": sandbox_policy,
    }
    if approval_mode == "ask":
        params["approvalsReviewer"] = "user"
    if str(reasoning_effort or "").strip():
        params["effort"] = str(reasoning_effort).strip().lower()
    if str(model or "").strip():
        params["model"] = str(model).strip()
    if fast_mode:
        params["serviceTier"] = "priority"
    try:
        return _request_turn(client, params)
    except CodexAppServerError as exc:
        if not _approval_policy_rejected(exc):
            raise
        params["approvalPolicy"] = _APPROVAL_POLICIES[1]
        emit(client.on_event, "progress", "Retrying with this ChatGPT version's approval policy…")
        return _request_turn(client, params)


def _capability_snapshot(client: _Client, thread_id: str, workdir: Path) -> None:
    """Publish Codex's native skills and MCP inventory without reimplementing it.

    These calls use app-server itself, so discovery and config precedence stay
    identical to the installed Codex CLI version.
    """
    callback = getattr(client, "on_event", None)
    if callback is None:
        return
    skills: list[dict[str, Any]] = []
    skill_errors: list[dict[str, Any]] = []
    mcp_servers: list[dict[str, Any]] = []
    try:
        response = client.request("skills/list", {"cwds": [str(workdir)]})
        for entry in response.get("data") or []:
            if not isinstance(entry, dict):
                continue
            skills.extend(item for item in entry.get("skills") or [] if isinstance(item, dict))
            skill_errors.extend(item for item in entry.get("errors") or [] if isinstance(item, dict))
    except Exception as exc:  # inventory must never prevent a normal turn
        skill_errors.append({"message": str(exc)})
    try:
        response = client.request(
            "mcpServerStatus/list",
            {"detail": "toolsAndAuthOnly", "threadId": thread_id},
        )
        mcp_servers = [item for item in response.get("data") or [] if isinstance(item, dict)]
    except Exception as exc:  # inventory must never prevent a normal turn
        mcp_servers = [{"name": "MCP", "error": str(exc), "authStatus": "error"}]
    payload = {
        "type": "capabilities",
        "skills": skills,
        "skill_errors": skill_errors,
        "mcp_servers": mcp_servers,
        "cwd": str(workdir),
    }
    callback(
        HarnessEvent(
            kind="activity",
            text=f"{len(skills)} skills · {len(mcp_servers)} MCP servers",
            attachment=payload,
        )
    )
def run_codex(
    prompt: str,
    *,
    model: str | None = None,
    session_id: str = "",
    cwd: str | Path | None = None,
    on_event: EventCallback | None = None,
    approval_callback: ApprovalCallback | None = None,
    images: Sequence[str] = (),
    screen_guide_callback: Callable[[dict], object] | None = None,
    screen_guide_apps: Sequence[str] = (),
) -> HarnessResult:
    """Run one prompt through a local Codex app-server process.

    With ``screen_guide_callback`` the thread gets OpenWand's screen guide as
    a dynamic tool (an experimental app-server API, already enabled at
    initialize).

    ``images`` are local files attached to this turn's input. Codex embeds
    their bytes into the thread when the turn starts, so callers may delete
    the files once this returns.
    """
    workdir = normalized_cwd(cwd)
    try:
        import config

        configured_model = str(getattr(config, "OPENWAND_CODEX_MODEL", "") or "")
        fast_mode = bool(getattr(config, "OPENWAND_CODEX_FAST_MODE", False))
        approval_mode = str(getattr(config, "OPENWAND_CODEX_APPROVAL_MODE", "ask") or "ask")
        reasoning_summary = str(
            getattr(config, "OPENWAND_CODEX_REASONING_SUMMARY", _REASONING_SUMMARY)
            or _REASONING_SUMMARY
        )
        system_prompt = str(getattr(config, "OPENWAND_CODEX_SYSTEM_PROMPT", "") or "")
    except (ImportError, AttributeError):
        configured_model = os.getenv("OPENWAND_CODEX_MODEL", "")
        fast_mode = os.getenv("OPENWAND_CODEX_FAST_MODE", "").lower() in {"1", "true", "yes", "on"}
        approval_mode = os.getenv("OPENWAND_CODEX_APPROVAL_MODE", "ask")
        reasoning_summary = os.getenv("OPENWAND_CODEX_REASONING_SUMMARY", _REASONING_SUMMARY)
        system_prompt = os.getenv("OPENWAND_CODEX_SYSTEM_PROMPT", "")
    model = str(configured_model if model is None else model).strip()
    with _PERSISTENT_CLIENT_LOCK:
        client: _Client | None = None
        try:
            client, _created = _persistent_client(workdir, on_event, approval_callback)
            client._items.clear()
            client._reply_parts.clear()
            if not hasattr(client, "_attachments"):
                client._attachments = []
            client._attachments.clear()
            from core.workspace_changes import WorkspaceChangeRecorder

            client._workspace_change_recorder = WorkspaceChangeRecorder(workdir)
            client._model_thinking_announced = False
            client._active_thread_id = ""
            client.screen_guide_callback = screen_guide_callback
            dynamic_tools = _screen_guide_dynamic_tools(screen_guide_apps) if screen_guide_callback else []
            emit(on_event, "status", "Opening conversation in ChatGPT...")
            thread_id = str(session_id or "").strip()
            if thread_id:
                resume_params: dict[str, Any] = {
                    "threadId": thread_id,
                    "developerInstructions": system_prompt,
                }
                try:
                    if dynamic_tools:
                        try:
                            # Replaces the thread's stored tools, so the guide's
                            # open-program choices are current for this turn.
                            resumed = client.request("thread/resume", {**resume_params, "dynamicTools": dynamic_tools})
                        except CodexAppServerError:
                            # A Codex release that can't take dynamicTools on resume.
                            resumed = client.request("thread/resume", resume_params)
                    else:
                        resumed = client.request("thread/resume", resume_params)
                    thread = resumed.get("thread") if isinstance(resumed.get("thread"), dict) else {}
                    thread_id = str(thread.get("id") or thread_id)
                except CodexAppServerError:
                    thread_id = ""
            if not thread_id:
                start_params: dict[str, Any] = {
                    "cwd": str(workdir),
                    "developerInstructions": system_prompt,
                }
                if dynamic_tools:
                    start_params["dynamicTools"] = dynamic_tools
                started = client.request("thread/start", start_params)
                thread = started.get("thread") if isinstance(started.get("thread"), dict) else {}
                thread_id = str(thread.get("id") or "")
            if not thread_id:
                raise CodexAppServerError("ChatGPT's local agent did not return a conversation id")
            client._active_thread_id = thread_id
            _capability_snapshot(client, thread_id, workdir)
            emit(on_event, "status", "Preparing ChatGPT turn...")
            _start_turn(
                client,
                thread_id,
                prompt,
                workdir,
                reasoning_effort=_configured_reasoning_effort(),
                reasoning_summary=reasoning_summary,
                model=model,
                fast_mode=fast_mode,
                approval_mode=approval_mode,
                images=images,
            )
            if not getattr(client, "_model_thinking_announced", False):
                emit(on_event, "status", "Model is thinking...")
            while True:
                status = client.handle(client.read())
                if status in {"completed", "interrupted"}:
                    break
            workspace_changes = client._workspace_change_recorder.finish()
            return HarnessResult(
                provider="codex",
                text="".join(client._reply_parts),
                session_id=thread_id,
                cwd=str(workdir),
                backend=client.backend,
                attachments=tuple(dict(item) for item in client._attachments),
                workspace_changes=workspace_changes or None,
            )
        except Exception:
            # A protocol or turn failure can leave unread JSONL messages behind.
            # Discard the process so the next turn gets a clean app-server.
            close_persistent_codex()
            raise
