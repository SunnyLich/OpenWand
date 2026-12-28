"""Contract tests for OpenWand's live Codex and Claude harness bridge."""
from __future__ import annotations

import io
import os
import sys
import types
from copy import deepcopy
from pathlib import Path

import pytest

from core.conversation_store.store import _clean_conversation
from core.harness_clients import claude, codex
from core.harness_clients.base import HarnessEvent, HarnessResult, normalized_cwd
from core.harness_clients.codex import CodexAppServerError, _Client, _start_turn
from core.harness_clients.converter import HarnessTurn
from core.workspace_changes import WorkspaceChangeRecorder, restore_workspace_changes


def _fake_claude_sdk(monkeypatch: pytest.MonkeyPatch, replies, **extra) -> types.SimpleNamespace:
    """Stand in for the Claude Agent SDK. ``replies`` are the messages Claude answers with."""
    seen = types.SimpleNamespace(options=[], prompts=[])

    class ClaudeSDKClient:
        def __init__(self, options) -> None:
            seen.options.append(options)

        async def connect(self) -> None:
            pass

        async def query(self, prompt) -> None:
            seen.prompts.append(prompt if isinstance(prompt, str) else [item async for item in prompt])

        async def receive_response(self):
            for reply in replies:
                yield reply

        async def disconnect(self) -> None:
            pass

    monkeypatch.setitem(sys.modules, "claude_agent_sdk", types.SimpleNamespace(
        ClaudeAgentOptions=lambda **kwargs: types.SimpleNamespace(**kwargs), ClaudeSDKClient=ClaudeSDKClient, **extra,
    ))
    return seen


def _message(class_name: str, **attrs):
    return type(class_name, (), attrs)()


def _bare_codex_client(events: list[HarnessEvent], approval=True) -> _Client:
    client = object.__new__(_Client)
    client.turn = HarnessTurn(on_event=events.append, ask_user=lambda _request: approval)
    client.read_only = False
    client._items = {}
    client._reply_parts = []
    client._attachments = []
    client._model_thinking_announced = False
    client._active_thread_id = "root-thread"
    client.sent = []
    client.send = client.sent.append
    return client


def test_normalized_cwd_uses_parent_for_file(tmp_path: Path) -> None:
    file_path = tmp_path / "context.txt"
    file_path.write_text("context", encoding="utf-8")

    assert normalized_cwd(file_path) == tmp_path.resolve()


def test_codex_client_unavailable_is_reported_before_process_start(monkeypatch):
    monkeypatch.delenv("OPENWAND_CODEX_CLI", raising=False)
    monkeypatch.setattr(codex.shutil, "which", lambda _name: None)
    monkeypatch.setattr(codex, "_installed_codex", lambda: "")

    with pytest.raises(CodexAppServerError, match="click Install Codex CLI"):
        codex._codex_executable()


def test_codex_installed_while_openwand_runs_is_found_off_path(tmp_path, monkeypatch):
    """The installer updates PATH for new programs only, not for OpenWand itself."""
    monkeypatch.delenv("OPENWAND_CODEX_CLI", raising=False)
    monkeypatch.setattr(codex.shutil, "which", lambda _name: None)
    monkeypatch.setenv("CODEX_INSTALL_DIR", str(tmp_path))
    installed = tmp_path / ("codex.exe" if codex.os.name == "nt" else "codex")
    installed.write_bytes(b"")

    assert codex._codex_executable() == str(installed)


def test_claude_installed_while_openwand_runs_is_found_off_path(tmp_path, monkeypatch):
    """A build without the bundled Claude Code uses the one its installer adds."""
    import sys

    from core.harness_clients import claude

    monkeypatch.delenv("OPENWAND_CLAUDE_CLI", raising=False)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", None)
    monkeypatch.setattr(claude.shutil, "which", lambda _name: None)
    monkeypatch.setattr(claude.Path, "home", lambda: tmp_path)
    with pytest.raises(claude.ClaudeHarnessError, match="click Install Claude Code"):
        claude._claude_executable()

    installed = tmp_path / ".local" / "bin" / ("claude.exe" if claude.os.name == "nt" else "claude")
    installed.parent.mkdir(parents=True)
    installed.write_bytes(b"")

    assert claude._claude_executable() == str(installed)


@pytest.mark.parametrize(
    ("failure_phase", "message"),
    [
        ("missing_session", "did not return a conversation id"),
        ("authentication", "external authentication is invalid"),
        ("provider_rejection", "provider rejects the operation"),
    ],
)
def test_codex_session_auth_and_provider_rejections_are_controlled(
    tmp_path, monkeypatch, failure_phase, message
):
    class Client:
        backend = "fake-codex"
        turn = HarnessTurn()
        on_event = None
        _items = {}
        _reply_parts = []
        _attachments = []
        _model_thinking_announced = False

        def request(self, method, _params):
            if failure_phase == "authentication":
                raise CodexAppServerError(message)
            if method == "thread/start":
                if failure_phase == "missing_session":
                    return {"thread": {}}
                return {"thread": {"id": "thread-1"}}
            return {"thread": {"id": "thread-1"}}

    client = Client()
    monkeypatch.setattr(codex, "_persistent_client", lambda *_args: (client, True))
    monkeypatch.setattr(codex, "close_persistent_codex", lambda: None)
    if failure_phase == "provider_rejection":
        monkeypatch.setattr(
            codex,
            "_start_turn",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                CodexAppServerError(message)
            ),
        )

    with pytest.raises(CodexAppServerError, match=message):
        codex.run_codex("hello", HarnessTurn(), cwd=tmp_path)


def test_codex_environment_uses_native_cli_profile_by_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    personal_home = tmp_path / "personal-codex"
    monkeypatch.setenv("CODEX_HOME", str(personal_home))
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(personal_home / "sqlite"))
    monkeypatch.delenv("OPENWAND_CODEX_HOME", raising=False)

    environment = codex._codex_environment()

    assert environment["CODEX_HOME"] == str(personal_home)
    assert environment["CODEX_SQLITE_HOME"] == str(personal_home / "sqlite")
    assert os.environ["CODEX_HOME"] == str(personal_home)
    assert os.environ["CODEX_SQLITE_HOME"] == str(personal_home / "sqlite")


def test_codex_environment_honors_explicit_profile_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    openwand_home = tmp_path / "openwand-codex"
    monkeypatch.setenv("OPENWAND_CODEX_HOME", str(openwand_home))

    environment = codex._codex_environment()

    assert environment["CODEX_HOME"] == str(openwand_home.resolve())
    assert environment["CODEX_SQLITE_HOME"] == str(openwand_home.resolve())
    assert openwand_home.is_dir()
    assert not (openwand_home / "config.toml").exists()


def test_codex_app_server_receives_isolated_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    launched: dict[str, object] = {}

    class Process:
        stdin = io.StringIO()
        stdout = io.StringIO()
        stderr = None

        def poll(self):
            return 0

    monkeypatch.setattr(codex, "_codex_executable", lambda: "codex-test")
    monkeypatch.setattr(codex, "_codex_environment", lambda: {"CODEX_HOME": "openwand-codex"})
    monkeypatch.setattr(
        codex.subprocess,
        "Popen",
        lambda command, **kwargs: launched.update(command=command, **kwargs) or Process(),
    )

    client = _Client(tmp_path, HarnessTurn())
    client.close()

    assert launched["command"] == ["codex-test", "app-server", "--listen", "stdio://"]
    assert launched["env"] == {"CODEX_HOME": "openwand-codex"}


def test_codex_streams_reasoning_and_reply_separately() -> None:
    events: list[HarnessEvent] = []
    client = _bare_codex_client(events)

    client.handle({"method": "item/reasoning/summaryTextDelta", "params": {"delta": "Checking files"}})
    client.handle({"method": "item/agentMessage/delta", "params": {"delta": "Fixed it."}})

    assert events == [
        HarnessEvent(kind="thought", text="Checking files"),
        HarnessEvent(kind="reply", text="Fixed it."),
    ]
    assert client._reply_parts == ["Fixed it."]


def test_codex_file_change_event_records_and_restores_the_real_file(tmp_path: Path) -> None:
    target = tmp_path / "module.py"
    target.write_text("before\n", encoding="utf-8")
    client = _bare_codex_client([])
    client._workspace_change_recorder = WorkspaceChangeRecorder(
        tmp_path,
        tmp_path / "backups",
    )

    client.handle({
        "method": "item/started",
        "params": {
            "item": {
                "id": "change-1",
                "type": "fileChange",
                "changes": [{
                    "path": "module.py",
                    "diff": "--- a/module.py\n+++ b/module.py\n@@\n-before\n+after",
                }],
            }
        },
    })
    target.write_text("after\n", encoding="utf-8")

    change_set = client._workspace_change_recorder.finish()
    assert change_set["source"] == "harness_file_events"
    assert change_set["files"][0]["path"] == "module.py"
    assert change_set["files"][0]["added"] == 1
    assert change_set["files"][0]["deleted"] == 1

    result = restore_workspace_changes(change_set)
    assert result == {"ok": True, "restored": 1}
    assert target.read_text(encoding="utf-8") == "before\n"


def test_codex_announces_model_thinking_when_the_user_message_starts() -> None:
    events: list[HarnessEvent] = []
    client = _bare_codex_client(events)

    client.handle({
        "method": "item/started",
        "params": {"item": {"id": "user-1", "type": "userMessage"}},
    })

    assert events == [HarnessEvent(kind="status", text="Model is thinking...")]
    assert client._model_thinking_announced is True


@pytest.mark.parametrize(("approved", "decision"), [(True, "accept"), (False, "decline")])
def test_codex_forwards_command_approval(approved: bool, decision: str) -> None:
    client = _bare_codex_client([], approval=approved)
    client._items["cmd-1"] = {"id": "cmd-1", "type": "commandExecution", "command": "pytest", "cwd": "/repo"}

    client.handle({
        "id": 17,
        "method": "item/commandExecution/requestApproval",
        "params": {"itemId": "cmd-1", "reason": "Run tests"},
    })

    assert client.sent == [{"id": 17, "result": {"decision": decision}}]


def test_codex_forwards_request_user_input_answers() -> None:
    events: list[HarnessEvent] = []
    client = _bare_codex_client(events)
    client.turn.ask_user = lambda request: {
        "approved": True,
        "answers": {"scope": {"answers": ["Project only"]}},
    }

    client.handle({
        "id": 18,
        "method": "item/tool/requestUserInput",
        "params": {
            "threadId": "root-thread",
            "turnId": "turn-1",
            "itemId": "question-1",
            "questions": [{
                "id": "scope",
                "header": "Scope",
                "question": "Where should this apply?",
                "isOther": True,
                "isSecret": False,
                "options": [{"label": "Project only", "description": "Current project"}],
            }],
            "autoResolutionMs": None,
        },
    })

    assert client.sent == [{
        "id": 18,
        "result": {"answers": {"scope": {"answers": ["Project only"]}}},
    }]


def test_codex_forwards_mcp_form_elicitation() -> None:
    client = _bare_codex_client([])
    seen = []
    client.turn.ask_user = lambda request: seen.append(request) or {
        "approved": True,
        "action": "accept",
        "content": {"workspace": "alpha"},
        "_meta": {"source": "test"},
    }

    client.handle({
        "id": 19,
        "method": "mcpServer/elicitation/request",
        "params": {
            "threadId": "root-thread",
            "turnId": "turn-1",
            "serverName": "example",
            "mode": "form",
            "message": "Choose a workspace",
            "requestedSchema": {"type": "object", "properties": {"workspace": {"type": "string"}}},
            "_meta": None,
        },
    })

    assert seen[0]["kind"] == "mcp_elicitation"
    assert seen[0]["requested_schema"]["properties"]["workspace"]["type"] == "string"
    assert client.sent == [{
        "id": 19,
        "result": {
            "action": "accept",
            "content": {"workspace": "alpha"},
            "_meta": {"source": "test"},
        },
    }]


def test_codex_permission_approval_includes_required_scope() -> None:
    client = _bare_codex_client([])
    client.turn.ask_user = lambda _request: {"approved": True, "scope": "session"}

    client.handle({
        "id": 20,
        "method": "item/permissions/requestApproval",
        "params": {"cwd": "/repo", "permissions": {"network": {"enabled": True}}},
    })

    assert client.sent == [{
        "id": 20,
        "result": {"permissions": {"network": {"enabled": True}}, "scope": "session"},
    }]


def test_codex_emits_subagent_prompt_and_child_activity() -> None:
    events: list[HarnessEvent] = []
    client = _bare_codex_client(events)

    client.handle({
        "method": "item/started",
        "params": {
            "threadId": "root-thread",
            "item": {
                "id": "spawn-1",
                "type": "collabAgentToolCall",
                "tool": "spawnAgent",
                "status": "inProgress",
                "senderThreadId": "root-thread",
                "receiverThreadIds": ["child-thread"],
                "prompt": "Inspect the test suite",
                "agentsStates": {"child-thread": {"status": "running", "message": None}},
            },
        },
    })
    client.handle({
        "method": "item/started",
        "params": {
            "threadId": "child-thread",
            "item": {
                "id": "child-command",
                "type": "commandExecution",
                "command": "pytest -q",
                "status": "inProgress",
            },
        },
    })

    activity = [event for event in events if event.kind == "activity"]
    assert activity[0].attachment["prompt"] == "Inspect the test suite"
    assert activity[0].attachment["agent_id"] == "child-thread"
    assert activity[1].attachment["activity_type"] == "commandExecution"
    assert activity[1].attachment["detail"] == "pytest -q"


def test_codex_capability_snapshot_uses_native_app_server_inventory(tmp_path: Path) -> None:
    events: list[HarnessEvent] = []
    calls = []

    class Client:
        on_event = events.append

        def request(self, method, params):
            calls.append((method, deepcopy(params)))
            if method == "skills/list":
                return {
                    "data": [{
                        "cwd": str(tmp_path),
                        "skills": [{"name": "openai-docs", "path": "/skills/openai-docs", "scope": "system"}],
                        "errors": [],
                    }]
                }
            if method == "mcpServerStatus/list":
                return {"data": [{"name": "github", "tools": {"get_file": {}}}], "nextCursor": None}
            raise AssertionError(method)

    codex._capability_snapshot(Client(), "thread-1", tmp_path)

    assert calls == [
        ("skills/list", {"cwds": [str(tmp_path)]}),
        ("mcpServerStatus/list", {"detail": "toolsAndAuthOnly", "threadId": "thread-1"}),
    ]
    assert events == [
        HarnessEvent(
            kind="activity",
            text="1 skills · 1 MCP servers",
            attachment={
                "type": "capabilities",
                "skills": [{"name": "openai-docs", "path": "/skills/openai-docs", "scope": "system"}],
                "skill_errors": [],
                "mcp_servers": [{"name": "github", "tools": {"get_file": {}}}],
                "cwd": str(tmp_path),
            },
        )
    ]


def test_codex_uses_completed_agent_message_when_no_delta_arrived() -> None:
    events: list[HarnessEvent] = []
    client = _bare_codex_client(events)

    client.handle({
        "method": "item/completed",
        "params": {"item": {"id": "answer", "type": "agentMessage", "text": "Complete answer"}},
    })

    assert client._reply_parts == ["Complete answer"]
    assert events == [HarnessEvent(kind="reply", text="Complete answer")]


def test_codex_preserves_completed_image_generation_as_an_attachment(tmp_path: Path) -> None:
    """An image-only Codex turn must not disappear when it has no agent text."""
    events: list[HarnessEvent] = []
    client = _bare_codex_client(events)
    image_path = tmp_path / "generated.png"
    image_path.write_bytes(b"generated-image")

    client.handle({
        "method": "item/completed",
        "params": {
            "item": {
                "id": "image-1",
                "type": "imageGeneration",
                "status": "completed",
                "result": "data:image/png;base64,ignored-when-saved-path-exists",
                "savedPath": str(image_path),
                "revisedPrompt": "A small test image",
            }
        },
    })

    expected = {
        "kind": "image",
        "source": "codex_image_generation",
        "path": str(image_path),
        "name": "generated.png",
        "revised_prompt": "A small test image",
    }
    assert client._attachments == [expected]
    assert events == [
        HarnessEvent(kind="image", text="Image generated.", attachment=expected)
    ]
    assert client._reply_parts == []


def test_codex_preserves_inline_image_when_saved_path_is_unavailable() -> None:
    """The protocol's optional savedPath does not make inline image output vanish."""
    events: list[HarnessEvent] = []
    client = _bare_codex_client(events)
    data_url = "data:image/png;base64,aW1hZ2U="

    client.handle({
        "method": "item/completed",
        "params": {
            "item": {
                "id": "image-inline",
                "type": "imageGeneration",
                "status": "completed",
                "result": data_url,
                "savedPath": None,
            }
        },
    })

    expected = {
        "kind": "image",
        "source": "codex_image_generation",
        "data_url": data_url,
        "name": "generated-image.png",
    }
    assert client._attachments == [expected]
    assert events == [
        HarnessEvent(kind="image", text="Image generated.", attachment=expected)
    ]


def test_codex_turn_uses_installed_release_approval_policy(tmp_path: Path) -> None:
    """Released Codex builds accept on-request rather than unlessTrusted."""
    calls = []

    class Client:
        on_event = None

        def request(self, method, params):
            calls.append((method, deepcopy(params)))
            return {"turn": {"id": "turn-1"}}

    result = _start_turn(Client(), "thread-1", "hello", tmp_path)

    assert result == {"turn": {"id": "turn-1"}}
    assert calls[0][0] == "turn/start"
    assert calls[0][1]["approvalPolicy"] == "on-request"
    assert calls[0][1]["approvalsReviewer"] == "user"
    assert calls[0][1]["effort"] == "high"
    assert calls[0][1]["summary"] == "detailed"


def test_codex_turn_falls_back_for_newer_approval_enum(tmp_path: Path) -> None:
    """Future builds using unlessTrusted still work without breaking released builds."""
    calls = []
    events: list[HarnessEvent] = []

    class Client:
        on_event = events.append

        def request(self, method, params):
            calls.append((method, deepcopy(params)))
            if len(calls) == 1:
                raise CodexAppServerError(
                    "Invalid params: unknown variant 'on-request'; expected 'unlessTrusted'"
                )
            return {"turn": {"id": "turn-2"}}

    result = _start_turn(Client(), "thread-1", "hello", tmp_path)

    assert result == {"turn": {"id": "turn-2"}}
    assert [params["approvalPolicy"] for _method, params in calls] == [
        "on-request",
        "unlessTrusted",
    ]
    assert events == [
        HarnessEvent(kind="progress", text="Retrying with this ChatGPT version's approval policy…")
    ]


def test_codex_turn_falls_back_when_reasoning_controls_are_unsupported(tmp_path: Path) -> None:
    calls = []
    events: list[HarnessEvent] = []

    class Client:
        on_event = events.append

        def request(self, method, params):
            calls.append((method, deepcopy(params)))
            if len(calls) == 1:
                raise CodexAppServerError("Invalid params: unknown field `summary`")
            return {"turn": {"id": "turn-3"}}

    result = _start_turn(Client(), "thread-1", "hello", tmp_path)

    assert result == {"turn": {"id": "turn-3"}}
    assert calls[0][1]["summary"] == "detailed"
    assert "summary" not in calls[1][1]
    assert "effort" not in calls[1][1]
    assert events == [
        HarnessEvent(
            kind="progress",
            text="This ChatGPT version does not stream reasoning summaries.",
        )
    ]


def test_codex_turn_preserves_provider_default_effort(tmp_path: Path) -> None:
    calls = []

    class Client:
        on_event = None

        def request(self, method, params):
            calls.append((method, deepcopy(params)))
            return {"turn": {"id": "turn-default"}}

    _start_turn(Client(), "thread-1", "hello", tmp_path, reasoning_effort="")

    assert "effort" not in calls[0][1]
    assert calls[0][1]["summary"] == "detailed"


def test_codex_turn_applies_model_fast_and_read_only_controls(tmp_path: Path) -> None:
    calls = []

    class Client:
        on_event = None

        def request(self, method, params):
            calls.append((method, deepcopy(params)))
            return {"turn": {"id": "controlled-turn"}}

    _start_turn(
        Client(),
        "thread-1",
        "hello",
        tmp_path,
        model="gpt-5.6-sol",
        fast_mode=True,
        approval_mode="read_only",
    )

    params = calls[0][1]
    assert params["model"] == "gpt-5.6-sol"
    assert params["serviceTier"] == "priority"
    assert params["approvalPolicy"] == "never"
    assert params["sandboxPolicy"] == {"type": "readOnly"}
    assert "approvalsReviewer" not in params


def test_codex_turn_applies_full_access_controls(tmp_path: Path) -> None:
    calls = []

    class Client:
        on_event = None

        def request(self, method, params):
            calls.append((method, deepcopy(params)))
            return {"turn": {"id": "full-access-turn"}}

    _start_turn(
        Client(),
        "thread-1",
        "hello",
        tmp_path,
        approval_mode="full_access",
    )

    params = calls[0][1]
    assert params["approvalPolicy"] == "never"
    assert params["sandboxPolicy"] == {"type": "dangerFullAccess"}
    assert "approvalsReviewer" not in params


def test_codex_turn_attaches_local_images(tmp_path: Path) -> None:
    """This turn's screenshots ride along as localImage input items."""
    calls = []

    class Client:
        on_event = None

        def request(self, method, params):
            calls.append((method, deepcopy(params)))
            return {"turn": {"id": "turn-image"}}

    image = tmp_path / "snip.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"pixels")

    _start_turn(Client(), "thread-1", "what is on screen?", tmp_path, images=[str(image)])

    assert calls[0][1]["input"] == [
        {"type": "text", "text": "what is on screen?"},
        {"type": "localImage", "path": str(image)},
    ]


def test_run_codex_forwards_turn_images(monkeypatch, tmp_path: Path) -> None:
    """run_codex threads this turn's image files into turn/start input."""
    instances = []

    class Process:
        closed = False

        def poll(self):
            return 0 if self.closed else None

    class Client:
        def __init__(self, cwd, turn):
            self.cwd = cwd
            self.turn = turn
            self.process = Process()
            self.backend = "codex-test"
            self._items = {}
            self._reply_parts = []
            self.requests = []
            instances.append(self)

        @property
        def on_event(self):
            return self.turn.on_event

        def request(self, method, params):
            self.requests.append((method, deepcopy(params)))
            if method == "initialize":
                return {}
            if method == "thread/start":
                return {"thread": {"id": "thread-image"}}
            if method == "turn/start":
                return {"turn": {"id": "turn"}}
            raise AssertionError(method)

        def send(self, message):
            pass

        def read(self):
            return {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}

        def handle(self, _message):
            return "completed"

        def close(self):
            self.process.closed = True

    monkeypatch.setattr(codex, "_Client", Client)
    monkeypatch.setattr(codex, "_PERSISTENT_CLIENT", None)
    image = tmp_path / "snip.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\npixels")

    codex.run_codex("look at this", HarnessTurn(images=[str(image)]), cwd=tmp_path)

    turn_params = next(
        params for method, params in instances[0].requests if method == "turn/start"
    )
    assert turn_params["input"] == [
        {"type": "text", "text": "look at this"},
        {"type": "localImage", "path": str(image)},
    ]
    codex.close_persistent_codex()


def test_claude_permission_modes_match_provider_controls() -> None:
    from core.harness_clients.claude import _permission_mode

    assert _permission_mode("ask") == "default"
    assert _permission_mode("auto_edits") == "acceptEdits"
    assert _permission_mode("full_access") == "bypassPermissions"
    assert _permission_mode("read_only") == "plan"


def test_codex_prewarm_and_repeated_turns_reuse_one_app_server(monkeypatch, tmp_path: Path) -> None:
    instances = []

    class Process:
        closed = False

        def poll(self):
            return 0 if self.closed else None

    class Client:
        def __init__(self, cwd, turn):
            self.cwd = cwd
            self.turn = turn
            self.process = Process()
            self.backend = "codex-test"
            self._items = {}
            self._reply_parts = []
            self.requests = []
            self.sent = []
            instances.append(self)

        @property
        def on_event(self):
            return self.turn.on_event

        def request(self, method, params):
            self.requests.append((method, deepcopy(params)))
            if method == "initialize":
                return {}
            if method == "thread/start":
                return {"thread": {"id": f"thread-{len(self.requests)}"}}
            if method == "thread/resume":
                return {"thread": {"id": params["threadId"]}}
            if method == "turn/start":
                return {"turn": {"id": "turn"}}
            raise AssertionError(method)

        def send(self, message):
            self.sent.append(message)

        def read(self):
            return {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}

        def handle(self, _message):
            return "completed"

        def close(self):
            self.process.closed = True

    monkeypatch.setattr(codex, "_Client", Client)
    monkeypatch.setattr(codex, "_PERSISTENT_CLIENT", None)
    monkeypatch.setattr("config.OPENWAND_CODEX_SYSTEM_PROMPT", "ChatGPT-only rules.", raising=False)

    assert codex.prewarm_codex(tmp_path) == {
        "ready": True,
        "cached": False,
        "backend": "codex-test",
    }
    first_events: list[HarnessEvent] = []
    second_events: list[HarnessEvent] = []
    first = codex.run_codex("first", HarnessTurn(on_event=first_events.append), cwd=tmp_path)
    codex.run_codex(
        "second",
        HarnessTurn(on_event=second_events.append),
        session_id=first.session_id,
        cwd=tmp_path,
    )

    assert len(instances) == 1
    methods = [method for method, _params in instances[0].requests]
    assert methods.count("initialize") == 1
    assert methods.count("thread/start") == 1
    assert methods.count("thread/resume") == 1
    assert methods.count("turn/start") == 2
    initialize_params = next(params for method, params in instances[0].requests if method == "initialize")
    assert initialize_params["capabilities"] == {
        "experimentalApi": True,
        "mcpServerOpenaiFormElicitation": True,
    }
    expected_statuses = [
        HarnessEvent("status", "Opening conversation in ChatGPT..."),
        HarnessEvent("status", "Preparing ChatGPT turn..."),
        HarnessEvent("status", "Model is thinking..."),
    ]
    assert [event for event in first_events if event.kind == "status"] == expected_statuses
    assert [event for event in second_events if event.kind == "status"] == expected_statuses
    assert any(
        event.kind == "activity"
        and isinstance(event.attachment, dict)
        and event.attachment.get("type") == "capabilities"
        for event in first_events
    )
    starts = [params for method, params in instances[0].requests if method == "thread/start"]
    assert starts == [{"cwd": str(tmp_path), "developerInstructions": "ChatGPT-only rules."}]
    resumes = [params for method, params in instances[0].requests if method == "thread/resume"]
    assert resumes == [{
        "threadId": first.session_id,
        "developerInstructions": "ChatGPT-only rules.",
    }]
    assert instances[0].process.closed is False

    codex.close_persistent_codex()
    assert instances[0].process.closed is True


def test_harness_result_keeps_provider_session_and_workspace(tmp_path: Path) -> None:
    result = HarnessResult(provider="claude", text="done", session_id="session-1", cwd=str(tmp_path))

    assert result.session_id == "session-1"
    assert result.provider == "claude"


def test_claude_streams_thinking_and_reply_without_repeating_final_blocks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seen = _fake_claude_sdk(monkeypatch, [
        _message("SystemMessage", subtype="init", data={"session_id": "claude-session"}),
        _message(
            "StreamEvent",
            event={
                "type": "content_block_start",
                "content_block": {"type": "tool_use", "id": "tool-1", "name": "Read"},
            },
        ),
        _message(
            "StreamEvent",
            event={"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "Inspecting"}},
        ),
        _message(
            "StreamEvent",
            event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Finished"}},
        ),
        _message(
            "AssistantMessage",
            content=[
                _message("ToolUseBlock", id="tool-1", name="Read", input={"file_path": "notes.txt"}),
                _message("ThinkingBlock", thinking="Inspecting"),
                _message("TextBlock", text="Finished"),
            ],
        ),
        _message("ResultMessage", is_error=False, result="Finished", session_id="claude-session"),
    ])
    monkeypatch.setattr("config.OPENWAND_CLAUDE_MODEL", "claude-sonnet-5", raising=False)
    monkeypatch.setattr("config.OPENWAND_CLAUDE_SYSTEM_PROMPT", "Claude-only rules.", raising=False)
    monkeypatch.setattr("config.OPENWAND_CLAUDE_APPROVAL_MODE", "ask", raising=False)

    events: list[HarnessEvent] = []
    result = claude.run_claude("hello", HarnessTurn(on_event=events.append), cwd=tmp_path)

    assert events == [
        HarnessEvent(kind="progress", text="Claude started Read"),
        HarnessEvent(kind="thought", text="Inspecting"),
        HarnessEvent(kind="reply", text="Finished"),
        HarnessEvent(kind="progress", text="Claude action: notes.txt"),
    ]
    assert result.text == "Finished"
    assert result.session_id == "claude-session"
    assert result.backend.startswith("claude-agent-sdk")
    assert seen.prompts == ["hello"]
    options = seen.options[0]
    assert options.include_hook_events is True
    assert options.thinking == {"type": "adaptive", "display": "summarized"}
    assert options.permission_mode == "default"
    assert options.model == "claude-sonnet-5"
    assert options.system_prompt == "Claude-only rules."


def test_conversation_persists_independent_harness_sessions(tmp_path: Path) -> None:
    cleaned = _clean_conversation({
        "messages": [{"role": "user", "content": "hello"}],
        "harness_sessions": {
            "codex": {"session_id": "thread-1", "cwd": str(tmp_path)},
            "claude": {"session_id": "session-2", "cwd": str(tmp_path)},
            "unknown": {"session_id": "ignored"},
        },
    })

    assert set(cleaned["harness_sessions"]) == {"codex", "claude"}
    assert cleaned["harness_sessions"]["codex"]["provider"] == "codex"


def test_claude_harness_preserves_multiple_image_blocks(monkeypatch, tmp_path):
    images = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}
              for data in ["b25l", "dHdv"]]
    _fake_claude_sdk(monkeypatch, [
        _message("AssistantMessage", content=images),
        _message("ResultMessage", is_error=False, result="", session_id="test-session"),
    ])
    events = []
    result = claude.run_claude("Draw two", HarnessTurn(on_event=events.append), cwd=tmp_path)
    assert len(result.attachments) == 2
    assert [event.attachment for event in events if event.kind == "image"] == list(result.attachments)


def test_claude_harness_offers_the_screen_guide_as_an_in_process_tool(monkeypatch, tmp_path):
    """Claude Agent gets OpenWand's screen guide and waits for the user's start decision."""
    import asyncio
    import json

    from core import screen_guide

    tools: dict = {}

    def tool(name, description, schema):
        def wrap(handler):
            tools[name] = (description, schema, handler)
            return name
        return wrap

    seen = _fake_claude_sdk(
        monkeypatch, [_message("ResultMessage", is_error=False, result="Done.", session_id="guide-session")],
        tool=tool, create_sdk_mcp_server=lambda name, tools: {"name": name, "tools": list(tools)},
    )
    requests: list[dict] = []

    def answer(request):
        requests.append(request)
        return {"status": screen_guide.STARTED}

    claude.run_claude("Show me where to click", HarnessTurn(screen_guide=answer), cwd=tmp_path)

    options = seen.options[0]
    # Shown from the start: otherwise Claude Code spends a whole model call looking for the tool first.
    assert options.mcp_servers == {
        "openwand": {"name": "openwand", "tools": [screen_guide.TOOL_NAME], "alwaysLoad": True},
    }
    assert "mcp__openwand__show_screen_guide" in options.allowed_tools

    _description, schema, handler = tools[screen_guide.TOOL_NAME]
    assert schema["required"] == ["steps"]
    steps = [{"instruction": "Click File", "labels": ["File"]}]
    reply = asyncio.run(handler({"steps": steps}))
    assert requests == [{"action": screen_guide.TOOL_NAME, "steps": steps}]
    assert json.loads(reply["content"][0]["text"])["status"] == screen_guide.STARTED

    invalid = asyncio.run(handler({"steps": []}))
    assert invalid["is_error"] is True
    assert len(requests) == 1


def test_claude_harness_without_a_guide_target_has_no_openwand_tools(monkeypatch, tmp_path):
    seen = _fake_claude_sdk(
        monkeypatch, [_message("ResultMessage", is_error=False, result="Done.", session_id="plain-session")],
    )
    claude.run_claude("Hi", HarnessTurn(), cwd=tmp_path)

    assert not hasattr(seen.options[0], "mcp_servers")
    assert seen.options[0].allowed_tools == ["Read", "Glob", "Grep"]


def test_codex_runs_the_screen_guide_as_a_dynamic_tool():
    import json

    from core import screen_guide

    events: list[HarnessEvent] = []
    client = _bare_codex_client(events)
    requests: list[dict] = []
    client.turn.screen_guide = lambda request: requests.append(request) or {"status": screen_guide.STARTED}
    steps = [{"instruction": "Click File", "labels": ["檔案", "File"]}]

    client._handle_server_request("call-1", "item/tool/call", {
        "tool": screen_guide.TOOL_NAME, "arguments": json.dumps({"app": "paintdotnet", "steps": steps}),
    })

    assert requests == [{"action": screen_guide.TOOL_NAME, "steps": steps, "app": "paintdotnet"}]
    reply = client.sent[-1]
    assert reply["id"] == "call-1" and reply["result"]["success"] is True
    assert json.loads(reply["result"]["contentItems"][0]["text"])["status"] == screen_guide.STARTED


def test_codex_dynamic_tool_without_a_guide_this_turn_is_declined():
    import json

    events: list[HarnessEvent] = []
    client = _bare_codex_client(events)

    client._handle_server_request("call-2", "item/tool/call", {"tool": "show_screen_guide", "arguments": {}})

    reply = client.sent[-1]["result"]
    assert reply["success"] is False
    assert json.loads(reply["contentItems"][0]["text"])["status"] == "unavailable"


def test_codex_dynamic_tool_spec_lists_the_open_programs():
    spec = codex._screen_guide_dynamic_tools(["paintdotnet", "Discord"])[0]

    assert spec["name"] == "show_screen_guide"
    assert spec["inputSchema"]["additionalProperties"] is False
    # Sorted by name, so the tool text stays the same when the user switches windows.
    assert spec["inputSchema"]["properties"]["app"]["enum"] == ["Discord", "paintdotnet"]
