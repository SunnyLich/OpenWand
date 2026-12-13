"""Unit tests for the ``brain.chat`` handler."""
from __future__ import annotations

import sys
import threading
import types

import pytest
from openwand_brain import handlers


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """Verify offline behavior."""
    monkeypatch.setenv("OPENWAND_BRAIN_FAKE_LLM", "1")


def _chunks(events):
    """Verify chunks behavior."""
    return [data["text"] for event, data in events if event == "reply.chunk"]


@pytest.mark.parametrize("method", ["brain.chat", "brain.query"])
def test_live_model_text_reaches_ui_before_provider_completion(method, record_ctx, monkeypatch):
    """The synchronous tool adapter must publish an early preview, then one final answer."""
    import config
    from core.llm_clients import client as llm

    monkeypatch.delenv("OPENWAND_BRAIN_FAKE_LLM", raising=False)
    monkeypatch.setattr(config, "TRUST_PRIVACY_MODE", False)
    monkeypatch.setattr(handlers, "_can_stream_addon_response", lambda: True)
    monkeypatch.setattr(handlers, "_apply_addon_before_query", lambda built: built)
    events, ctx = record_ctx()

    def stream(*_args, **_kwargs):
        llm._emit_live_progress(llm.StreamTextChunk("hel", kind="preview"))
        assert ("reply.preview", {"text": "hel"}) in events
        llm._emit_live_progress(llm.StreamTextChunk("hello", kind="preview"))
        yield "hello"

    monkeypatch.setattr(llm, "stream_response", stream)
    monkeypatch.setattr(llm, "stream_response_with_history", stream)
    params = {"messages": [{"role": "user", "content": "hello"}]} if method == "brain.chat" else {"intent_prompt": "hello"}
    result = handlers.HANDLERS[method](ctx, memory_enabled=False, **params)
    assert result["text"] == "hello"
    assert _chunks(events) == ["hello"]
    count = len(events)
    llm._emit_live_progress("late activity")
    assert len(events) == count


def test_chat_is_registered_as_streaming():
    """Verify chat is registered as streaming behavior."""
    assert "brain.chat" in handlers.HANDLERS
    assert "brain.chat" in handlers.STREAMING


def test_chat_streams_and_reassembles_last_user_turn(record_ctx):
    """Verify chat streams and reassembles last user turn behavior."""
    events, ctx = record_ctx(req_id=11)
    result = handlers.HANDLERS["brain.chat"](
        ctx,
        messages=[
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "continue please"},
        ],
        memory_context="(none)",
    )

    assert result["text"].startswith("[fake-chat]")
    assert "continue please" in result["text"]
    assert "".join(_chunks(events)) == result["text"]
    done = [data for event, data in events if event == "reply.done"]
    assert done == [{"text": result["text"]}]


def test_chat_requires_a_user_turn(record_ctx):
    """Verify chat requires a user turn behavior."""
    _events, ctx = record_ctx()
    with pytest.raises(ValueError, match="at least one user"):
        handlers.HANDLERS["brain.chat"](ctx, messages=[], memory_context="(none)")


def test_chat_normalizes_messages_and_forwards_memory_context(record_ctx, monkeypatch):
    """Verify chat normalizes messages and forwards memory context behavior."""
    captured = {}

    def fake_stream(
        messages,
        memory_context,
        *,
        use_tools=False,
        allowed_tools=None,
        pinned_tools=None,
        ctx=None,
        file_access_mode="",
        file_context=None,
        **_kwargs,
    ):
        """Verify fake stream behavior."""
        captured["messages"] = messages
        captured["memory_context"] = memory_context
        captured["use_tools"] = use_tools
        captured["allowed_tools"] = allowed_tools
        captured["pinned_tools"] = pinned_tools
        captured["ctx"] = ctx
        captured["file_access_mode"] = file_access_mode
        captured["file_context"] = file_context
        yield "ok"

    monkeypatch.setattr(handlers, "_stream_chat_reply", fake_stream)
    events, ctx = record_ctx()
    result = handlers.HANDLERS["brain.chat"](
        ctx,
        messages=[
            {"role": "system", "content": "Be brief."},
            {"role": "ignored", "content": "drop me"},
            {"role": "user", "content": "  tell me more  "},
            {"role": "assistant", "content": ""},
        ],
        memory_context="[Memory]\n- one fact",
        use_tools=True,
        allowed_tools=["read_file"],
        pinned_tools=["read_file"],
        file_access_mode="read",
    )

    assert result["text"] == "ok"
    assert "".join(_chunks(events)) == "ok"
    assert captured == {
        "messages": [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "tell me more"},
        ],
        "memory_context": "[Memory]\n- one fact",
        "use_tools": True,
        "allowed_tools": ["read_file"],
        "pinned_tools": ["read_file"],
        "ctx": ctx,
        "file_access_mode": "read",
        "file_context": [],
    }


def test_chat_normalizes_user_context_and_file_attachments(record_ctx, monkeypatch):
    """Verify user-turn context keeps attached files clearly separated."""
    from core.conversation_store import store as conversation_store

    captured = {}

    monkeypatch.setattr(conversation_store, "normalize_attachments", lambda refs: list(refs or []))
    monkeypatch.setattr(
        conversation_store,
        "attachment_context_text",
        lambda ref: f"Path: {ref['path']}\n\n{ref['text']}",
    )
    monkeypatch.setattr(conversation_store, "first_image_base64_from_message", lambda _msg: "")

    def fake_stream(messages, memory_context, **kwargs):
        captured["messages"] = messages
        yield "ok"

    monkeypatch.setattr(handlers, "_stream_chat_reply", fake_stream)
    _events, ctx = record_ctx()

    handlers.HANDLERS["brain.chat"](
        ctx,
        messages=[
            {
                "role": "user",
                "content": "compare these",
                "context": "Selection from editor",
                "attachments": [
                    {"name": "alpha.txt", "path": "/tmp/alpha.txt", "text": "alpha content"},
                    {"name": "beta.txt", "path": "/tmp/beta.txt", "text": "beta content"},
                ],
            }
        ],
        memory_context="(none)",
    )

    content = captured["messages"][0]["content"]
    assert content.startswith("compare these\n\n[Attached context for this message]")
    assert "--- BEGIN MESSAGE CONTEXT ---" in content
    assert "Selection from editor" in content
    assert "--- BEGIN ATTACHED FILE: alpha.txt ---" in content
    assert "Path: /tmp/alpha.txt" in content
    assert "alpha content" in content
    assert "--- END ATTACHED FILE: alpha.txt ---" in content
    assert "--- BEGIN ATTACHED FILE: beta.txt ---" in content
    assert "Path: /tmp/beta.txt" in content
    assert "beta content" in content
    assert "--- END ATTACHED FILE: beta.txt ---" in content


def test_chat_emits_progress_chunks_without_saving_them(record_ctx, monkeypatch):
    """Verify chat progress narration streams live but is excluded from final text."""
    class ProgressChunk(str):
        """String-like progress chunk."""
        kind = "progress"

    def fake_stream(*_args, **_kwargs):
        """Emit progress then final answer."""
        yield ProgressChunk("Checking the file first.")
        yield "Done."

    monkeypatch.setattr(handlers, "_stream_chat_reply", fake_stream)
    events, ctx = record_ctx()

    result = handlers.HANDLERS["brain.chat"](
        ctx,
        messages=[{"role": "user", "content": "edit file"}],
        memory_context="(none)",
    )

    assert result["text"] == "Done."
    assert _chunks(events) == ["Checking the file first.", "Done."]
    progress = [data for event, data in events if event == "reply.chunk" and data.get("is_progress")]
    assert progress == [{"text": "Checking the file first.", "is_progress": True, "is_thought": False}]
    assert [data for event, data in events if event == "reply.done"] == [{"text": "Done."}]


def test_chat_reports_tool_progress_before_execution_and_excludes_it_from_answer(record_ctx, monkeypatch):
    """Drive the real progress callback through brain.chat before a tool returns."""
    import config
    from core.llm_clients import client as llm

    monkeypatch.delenv("OPENWAND_BRAIN_FAKE_LLM", raising=False)
    monkeypatch.setattr(config, "TRUST_PRIVACY_MODE", False)
    events, ctx = record_ctx()

    def execute(name, inputs):
        assert name == "web_search"
        assert _chunks(events) == ["Checking sources.", "Searching the web..."]
        # The request's observer must not leak into another request thread.
        other = threading.Thread(target=lambda: llm._emit_live_progress("Other request"))
        other.start()
        other.join(timeout=2)
        assert not other.is_alive()
        assert _chunks(events)[-1] == "Searching the web..."
        return "search evidence"

    def stream(*_args, **_kwargs):
        llm._emit_live_progress("Checking sources.")
        llm._execute_model_tool("web_search", {"query": "synthetic"}, allowed_tools=["web_search"])
        assert _chunks(events)[-1] == "Reading tool results..."
        yield "Done."

    monkeypatch.setattr(llm._TOOL_REGISTRY, "execute", execute)
    monkeypatch.setattr(llm, "stream_response_with_history", stream)
    result = handlers.brain_chat(
        ctx, messages=[{"role": "user", "content": "search"}],
        memory_enabled=False, use_tools=True, allowed_tools=["web_search"],
    )

    assert result["text"] == "Done."
    assert _chunks(events) == ["Checking sources.", "Searching the web...", "Reading tool results...", "Done."]
    assert all(data["is_progress"] for event, data in events if event == "reply.chunk" and data["text"] != "Done.")
    llm._emit_live_progress("After completion")
    assert _chunks(events)[-1] == "Done."


def test_chat_clears_live_progress_callback_when_provider_raises(record_ctx, monkeypatch):
    """Failed requests must not send future activity to their old chat window."""
    from core.llm_clients import client as llm

    monkeypatch.delenv("OPENWAND_BRAIN_FAKE_LLM", raising=False)
    events, ctx = record_ctx()

    def fail(*_args, **_kwargs):
        llm._emit_live_progress("Waiting for model...")
        raise RuntimeError("synthetic provider failure")
        yield  # Keep the production iterator contract.

    monkeypatch.setattr(llm, "stream_response_with_history", fail)
    with pytest.raises(RuntimeError, match="synthetic provider failure"):
        list(handlers._stream_chat_reply([{"role": "user", "content": "hi"}], "", ctx=ctx))
    llm._emit_live_progress("After failure")
    assert _chunks(events) == ["Waiting for model..."]


def test_chat_harness_streams_thought_and_reply_and_returns_session(record_ctx, monkeypatch):
    """The harness route preserves live channel types and resumable metadata."""
    import config
    from core import harness_clients
    from core.harness_clients.base import HarnessEvent, HarnessResult

    # IPC selection must win over a stale value in the long-lived brain worker.
    monkeypatch.setattr(config, "CHAT_EXECUTION_MODE", "openwand", raising=False)
    monkeypatch.setattr(config, "CHAT_LLM_MODEL", "gpt-5.6-sol", raising=False)
    monkeypatch.setattr(config, "OPENWAND_CODEX_MODEL", "gpt-5.6-luna", raising=False)
    monkeypatch.setattr(config, "TRUST_PRIVACY_MODE", False)

    def fake_run(provider, prompt, **kwargs):
        assert provider == "codex"
        assert "Continue this" in prompt
        assert kwargs["model"] == "gpt-5.6-luna"
        assert kwargs["session_id"] == "thread-old"
        kwargs["on_event"](HarnessEvent("status", "Opening conversation in ChatGPT..."))
        kwargs["on_event"](HarnessEvent("status", "Preparing ChatGPT turn..."))
        kwargs["on_event"](HarnessEvent("status", "Model is thinking..."))
        kwargs["on_event"](HarnessEvent("progress", "Reading file"))
        kwargs["on_event"](HarnessEvent("thought", "Inspecting"))
        kwargs["on_event"](HarnessEvent("reply", "Finished"))
        return HarnessResult("codex", "Finished", "thread-new", "/repo")

    monkeypatch.setattr(harness_clients, "run_harness", fake_run)
    events, ctx = record_ctx()
    result = handlers.HANDLERS["brain.chat"](
        ctx,
        messages=[{"role": "user", "content": "Continue this"}],
        memory_enabled=False,
        harness_provider="codex",
        conversation_owner="agent",
        harness_session={"provider": "codex", "session_id": "thread-old", "cwd": "/repo"},
    )

    chunks = [data for event, data in events if event == "reply.chunk"]
    assert chunks == [
        {"text": "Starting ChatGPT...", "is_progress": True, "is_thought": False},
        {"text": "Opening conversation in ChatGPT...", "is_progress": True, "is_thought": False},
        {"text": "Preparing ChatGPT turn...", "is_progress": True, "is_thought": False},
        {"text": "Model is thinking...", "is_progress": True, "is_thought": False},
        {"text": "Reading file\n", "is_progress": True, "is_thought": True},
        {"text": "Inspecting", "is_progress": False, "is_thought": True},
        {"text": "Finished", "is_progress": False, "is_thought": False},
    ]
    assert result["harness"] == {
        "provider": "codex",
        "session_id": "thread-new",
        "cwd": "/repo",
        "conversation_owner": "agent",
        "clear_session": False,
    }
    assert result["display_segments"] == [
        {"text": "Reading file\nInspecting", "is_thought": True},
        {"text": "Finished", "is_thought": False},
    ]


def test_chat_harness_forwards_newest_user_image_as_turn_input(record_ctx, monkeypatch, tmp_path):
    """The latest attached image reaches the harness as a temp file, then goes away."""
    import base64
    from pathlib import Path

    import config
    from core import harness_clients
    from core.harness_clients.base import HarnessResult
    from core.system import paths

    monkeypatch.setattr(config, "TRUST_PRIVACY_MODE", False)
    monkeypatch.setattr(config, "CHAT_LLM_MODEL", "gpt-5.6-sol", raising=False)
    monkeypatch.setattr(config, "VISION_LLM_MODEL", "gpt-5.6-luna", raising=False)
    monkeypatch.setattr(config, "OPENWAND_CODEX_MODEL", "gpt-5.5", raising=False)
    captured = {}

    def fake_run(provider, prompt, **kwargs):
        image_paths = [Path(value) for value in kwargs.get("images", ())]
        captured["bytes"] = [path.read_bytes() for path in image_paths]
        captured["paths"] = image_paths
        captured["model"] = kwargs.get("model")
        return HarnessResult("codex", "A chart", "thread-new", "/repo")

    monkeypatch.setattr(harness_clients, "run_harness", fake_run)
    monkeypatch.setattr(paths, "USER_DATA_DIR", tmp_path)
    events, ctx = record_ctx()

    old_png = b"\x89PNG\r\n\x1a\n" + b"old"
    new_png = b"\x89PNG\r\n\x1a\n" + b"new"
    handlers.HANDLERS["brain.chat"](
        ctx,
        messages=[
            {
                "role": "user",
                "content": "first image",
                "image_base64": base64.b64encode(old_png).decode("ascii"),
            },
            {"role": "assistant", "content": "noted"},
            {
                "role": "user",
                "content": "what is in this one?",
                "image_base64": base64.b64encode(new_png).decode("ascii"),
            },
        ],
        memory_enabled=False,
        harness_provider="codex",
    )

    # Only the newest user turn's image is this turn's input; older images
    # stay in the text history. The temp file is gone after the turn.
    assert captured["bytes"] == [new_png]
    assert captured["model"] == "gpt-5.5"
    assert not captured["paths"][0].exists()


def test_chat_harness_returns_image_when_the_turn_has_no_text(record_ctx, monkeypatch):
    """Image-only harness output remains a durable result and visible live status."""
    import config
    from core import harness_clients
    from core.harness_clients.base import HarnessEvent, HarnessResult

    monkeypatch.setattr(config, "CHAT_EXECUTION_MODE", "openwand", raising=False)
    monkeypatch.setattr(config, "TRUST_PRIVACY_MODE", False)
    attachment = {
        "kind": "image",
        "source": "codex_image_generation",
        "path": "/repo/generated.png",
        "name": "generated.png",
    }

    def fake_run(provider, _prompt, **kwargs):
        kwargs["on_event"](
            HarnessEvent(
                kind="image",
                text="Image generated.",
                attachment=attachment,
            )
        )
        return HarnessResult(
            provider,
            "",
            "thread-image",
            "/repo",
            attachments=(attachment,),
        )

    monkeypatch.setattr(harness_clients, "run_harness", fake_run)
    events, ctx = record_ctx()
    result = handlers.HANDLERS["brain.chat"](
        ctx,
        messages=[{"role": "user", "content": "Generate a test image"}],
        memory_enabled=False,
        harness_provider="codex",
        conversation_owner="agent",
    )

    assert result["text"] == ""
    assert result["attachments"] == [attachment]
    chunks = [data for event, data in events if event == "reply.chunk"]
    assert chunks == [
        {"text": "Starting ChatGPT...", "is_progress": True, "is_thought": False},
        {"text": "Image generated.", "is_progress": True, "is_thought": False},
    ]
    done = [data for event, data in events if event == "reply.done"][-1]
    assert done["text"] == ""
    assert done["attachments"] == [attachment]


def test_openwand_owned_harness_turn_sends_full_history_without_resuming(record_ctx, monkeypatch):
    """OpenWand ownership keeps OpenWand canonical and clears an older provider link."""
    import config
    from core import harness_clients
    from core.harness_clients.base import HarnessResult

    monkeypatch.setattr(config, "TRUST_PRIVACY_MODE", False)

    def fake_run(_provider, prompt, **kwargs):
        assert "Earlier question" in prompt
        assert "Earlier answer" in prompt
        assert "New question" in prompt
        assert kwargs["session_id"] == ""
        return HarnessResult("codex", "New answer", "throwaway-thread", "/repo")

    monkeypatch.setattr(harness_clients, "run_harness", fake_run)
    _events, ctx = record_ctx()
    result = handlers.HANDLERS["brain.chat"](
        ctx,
        messages=[
            {"role": "user", "content": "Earlier question"},
            {"role": "assistant", "content": "Earlier answer"},
            {"role": "user", "content": "New question"},
        ],
        memory_enabled=False,
        harness_provider="codex",
        conversation_owner="openwand",
        harness_session={"provider": "codex", "session_id": "thread-old", "cwd": "/repo"},
    )

    assert result["harness"] == {
        "provider": "codex",
        "session_id": "",
        "cwd": "/repo",
        "conversation_owner": "openwand",
        "clear_session": True,
    }


@pytest.mark.parametrize("provider", ["openwand", "codex", "claude"])
@pytest.mark.parametrize("owner", ["openwand", "agent"])
def test_chat_execution_provider_by_conversation_owner_matrix(
    record_ctx, monkeypatch, provider, owner
):
    """Every execution provider/owner combination selects the correct continuation contract."""
    import config
    from core import harness_clients
    from core.harness_clients.base import HarnessResult

    monkeypatch.setattr(config, "TRUST_PRIVACY_MODE", False)
    harness_calls = []

    def fake_harness(selected_provider, prompt, **kwargs):
        harness_calls.append((selected_provider, prompt, dict(kwargs)))
        return HarnessResult(selected_provider, f"{selected_provider} answer", "new-session", "/repo")

    monkeypatch.setattr(harness_clients, "run_harness", fake_harness)
    monkeypatch.setattr(
        handlers,
        "_stream_chat_reply",
        lambda *_args, **_kwargs: iter(["openwand answer"]),
    )
    events, ctx = record_ctx()
    result = handlers.HANDLERS["brain.chat"](
        ctx,
        messages=[
            {"role": "user", "content": "Earlier question"},
            {"role": "assistant", "content": "Earlier answer"},
            {"role": "user", "content": "Continue now"},
        ],
        memory_enabled=False,
        harness_provider=provider,
        conversation_owner=owner,
        harness_session={"provider": provider, "session_id": "old-session", "cwd": "/repo"},
    )

    if provider == "openwand":
        assert harness_calls == []
        assert result["text"] == "openwand answer"
        assert "harness" not in result
    else:
        assert len(harness_calls) == 1
        selected_provider, prompt, kwargs = harness_calls[0]
        assert selected_provider == provider
        assert kwargs["session_id"] == ("old-session" if owner == "agent" else "")
        assert ("Earlier question" in prompt) is (owner == "openwand")
        assert "Continue now" in prompt
        assert result["text"] == f"{provider} answer"
        assert result["harness"]["conversation_owner"] == owner
        assert result["harness"]["session_id"] == ("new-session" if owner == "agent" else "")
        assert result["harness"]["clear_session"] is (owner == "openwand")
    assert [data["text"] for event, data in events if event == "reply.done"] == [result["text"]]


def test_changing_harness_workspace_starts_a_clean_provider_session(
    record_ctx,
    monkeypatch,
    tmp_path,
):
    """A provider session must never carry context into a different project."""
    import config
    from core import harness_clients
    from core.harness_clients.base import HarnessResult

    monkeypatch.setattr(config, "TRUST_PRIVACY_MODE", False)
    workspace_changes = {
        "source": "harness_file_events",
        "files": [{"path": "module.py", "added": 1, "deleted": 1}],
    }

    def fake_run(_provider, _prompt, **kwargs):
        assert kwargs["session_id"] == ""
        assert kwargs["cwd"] == str(tmp_path)
        return HarnessResult(
            "codex",
            "Done",
            "thread-new",
            str(tmp_path),
            workspace_changes=workspace_changes,
        )

    monkeypatch.setattr(harness_clients, "run_harness", fake_run)
    _events, ctx = record_ctx()
    result = handlers.HANDLERS["brain.chat"](
        ctx,
        messages=[{"role": "user", "content": "Work here"}],
        memory_enabled=False,
        harness_provider="codex",
        conversation_owner="agent",
        harness_session={"provider": "codex", "session_id": "thread-old", "cwd": "/old"},
        harness_cwd=str(tmp_path),
    )

    assert result["harness"]["session_id"] == "thread-new"
    assert result["harness"]["cwd"] == str(tmp_path)
    assert result["harness"]["workspace_changes"] == workspace_changes


def test_chat_uses_addon_modified_final_response(record_ctx, monkeypatch):
    """Verify chat commits the addon-transformed final text."""
    calls: dict[str, object] = {}

    def fake_stream(*_args, **_kwargs):
        """Emit raw chat text."""
        yield "chat raw"

    class FakeManager:
        """Coordinate fake manager behavior."""
        def transform_response_text(self, payload):
            """Replace final assistant text."""
            calls["transform"] = dict(payload)
            return "addon: " + str(payload.get("text") or "")

    fake_addon_manager = types.ModuleType("core.addon_manager")
    fake_addon_manager.get_manager = lambda: FakeManager()
    monkeypatch.setitem(sys.modules, "core.addon_manager", fake_addon_manager)
    monkeypatch.setattr(handlers, "_addon_startup_done", True)
    monkeypatch.setattr(handlers, "_stream_chat_reply", fake_stream)

    events, ctx = record_ctx()
    result = handlers.HANDLERS["brain.chat"](
        ctx,
        messages=[{"role": "user", "content": "hello"}],
        memory_context="(none)",
    )

    assert result["text"] == "addon: chat raw"
    assert _chunks(events) == ["addon: chat raw"]
    assert [data for event, data in events if event == "reply.done"] == [{"text": "addon: chat raw"}]
    assert calls["transform"] == {"text": "chat raw", "surface": "chat", "role": "assistant"}


def test_chat_memory_disabled_skips_retrieval(record_ctx, monkeypatch):
    """Verify chat memory disabled skips retrieval behavior."""
    from core.memory_store import store

    class FailingManager:
        """Coordinate failing manager behavior."""
        def retrieve_relevant(self, _query):
            """Verify retrieve relevant behavior."""
            raise AssertionError("memory should not be fetched")

    monkeypatch.setattr(store, "get_manager", lambda: FailingManager())

    events, ctx = record_ctx()
    result = handlers.HANDLERS["brain.chat"](
        ctx,
        messages=[{"role": "user", "content": "what do you know about me"}],
        memory_enabled=False,
    )

    assert result["text"].startswith("[fake-chat]")
    assert "".join(_chunks(events)) == result["text"]


def test_chat_reloads_config_before_live_file_tools(record_ctx, monkeypatch):
    """Verify chat refreshes TOOL_FILE_ROOTS before live local-file tools run."""
    import config

    reloads = []
    monkeypatch.setattr(config, "reload", lambda: reloads.append(True))

    events, ctx = record_ctx()
    result = handlers.HANDLERS["brain.chat"](
        ctx,
        messages=[{"role": "user", "content": "create hello.py"}],
        memory_enabled=False,
        use_tools=True,
        allowed_tools=["create_file"],
        file_access_mode="ask",
    )

    assert result["text"].startswith("[fake-chat]")
    assert "".join(_chunks(events)) == result["text"]
    assert reloads == [True]


def test_chat_precancelled_yields_empty(record_ctx):
    """Verify chat precancelled yields empty behavior."""
    events, ctx = record_ctx()
    ctx.cancelled = True
    result = handlers.HANDLERS["brain.chat"](
        ctx,
        messages=[{"role": "user", "content": "anything"}],
        memory_context="(none)",
    )

    assert result["text"] == ""
    assert _chunks(events) == []


def test_live_file_approval_callback_emits_request_and_accepts_response(record_ctx):
    """Verify live file approval callback waits for the matching response."""
    events, ctx = record_ctx()
    decision = {"value": {}}
    finished = threading.Event()

    def wait_for_approval():
        """Run the blocking approval callback in a worker thread."""
        try:
            decision["value"] = handlers._live_file_approval_callback(ctx)({
                "action": "edit_file",
                "path": "note.txt",
            })
        finally:
            finished.set()

    thread = threading.Thread(target=wait_for_approval, daemon=True)
    thread.start()
    try:
        request = None
        for _ in range(50):
            requests = [data for event, data in events if event == "live_file.approval.request"]
            if requests:
                request = requests[0]
                break
            threading.Event().wait(0.02)
        assert request is not None
        assert request["action"] == "edit_file"

        result = handlers.HANDLERS["brain.live_file.approval.respond"](
            approval_id=request["approval_id"],
            approved=False,
            feedback="Use a smaller patch.",
        )
        assert result == {"ok": True, "approved": False, "feedback": "Use a smaller patch."}
        assert finished.wait(2.0)
    finally:
        ctx.cancelled = True
        thread.join(timeout=2.0)

    assert decision["value"] == {"approved": False, "feedback": "Use a smaller patch."}


@pytest.mark.parametrize("method", ["brain.chat", "brain.query"])
def test_provider_image_chunks_stay_attachments_in_both_brain_surfaces(method, record_ctx, monkeypatch):
    import config
    from core.llm_clients.image_output import ImageOutputChunk

    images = [{"kind": "image", "data_url": f"data:image/png;base64,{data}"} for data in ["b25l", "dHdv"]]
    monkeypatch.setattr(config, "CHAT_EXECUTION_MODE", "openwand", raising=False)
    monkeypatch.setattr(config, "TRUST_PRIVACY_MODE", False)
    monkeypatch.setattr(handlers, "_stream_chat_reply", lambda *_a, **_kw: iter([ImageOutputChunk(images)]))
    monkeypatch.setattr(handlers, "_stream_query_reply", lambda *_a, **_kw: iter([ImageOutputChunk(images)]))
    events, ctx = record_ctx()
    kwargs = {"messages": [{"role": "user", "content": "Create two images"}]} if method == "brain.chat" else {"intent_prompt": "Create two images"}
    result = handlers.HANDLERS[method](ctx, memory_enabled=False, **kwargs)
    assert result["text"] == ""
    assert result["attachments"] == images
    assert not _chunks(events)
    assert [payload for event, payload in events if event == "reply.done"][-1]["attachments"] == images


def test_harness_inline_images_survive_forwarding_and_are_deduplicated(record_ctx, monkeypatch):
    import config
    from core import harness_clients
    from core.harness_clients.base import HarnessEvent, HarnessResult

    monkeypatch.setattr(config, "TRUST_PRIVACY_MODE", False)
    images = [{"kind": "image", "name": "generated.png", "data_url": f"data:image/png;base64,{data}"}
              for data in ["b25l", "dHdv"]]
    def run(provider, _prompt, **kwargs):
        for image in images:
            kwargs["on_event"](HarnessEvent(kind="image", text="Image generated.", attachment=image))
        return HarnessResult(provider, "", "session", "/repo", attachments=tuple(images))
    monkeypatch.setattr(harness_clients, "run_harness", run)
    _, ctx = record_ctx()
    result = handlers.HANDLERS["brain.chat"](ctx, messages=[{"role": "user", "content": "Draw two"}],
        harness_provider="codex", memory_enabled=False)
    assert result["attachments"] == images


@pytest.mark.parametrize("allowed, provider, offered", [
    (["show_screen_guide"], "claude", True),
    ([], "claude", False),
    (["show_screen_guide"], "codex", True),
])
def test_chat_harness_gets_the_screen_guide_only_when_offered(record_ctx, monkeypatch, allowed, provider, offered):
    """The supervisor decides when a guide target exists; only Claude can call OpenWand's guide."""
    import config
    from core import harness_clients
    from core.harness_clients.base import HarnessResult

    monkeypatch.setattr(config, "TRUST_PRIVACY_MODE", False)
    seen: dict = {}

    def fake_run(provider_name, prompt, **kwargs):
        seen["callback"] = kwargs.get("screen_guide_callback")
        seen["apps"] = list(kwargs.get("screen_guide_apps") or [])
        return HarnessResult(provider_name, "Done", "session", "/repo")

    monkeypatch.setattr(harness_clients, "run_harness", fake_run)
    _events, ctx = record_ctx()
    handlers.HANDLERS["brain.chat"](
        ctx,
        messages=[{"role": "user", "content": "Show me where to click to save"}],
        memory_enabled=False,
        harness_provider=provider,
        conversation_owner="agent",
        allowed_tools=allowed,
        screen_guide_apps=["paintdotnet", "Discord"],
    )

    assert callable(seen["callback"]) is offered
    assert seen["apps"] == (["paintdotnet", "Discord"] if offered else [])
