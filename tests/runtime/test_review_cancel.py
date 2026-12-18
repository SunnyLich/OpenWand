"""Pressing "Cancel send" in the review before sending ends a request without an error."""

from __future__ import annotations

import hashlib
import os
import textwrap
from pathlib import Path
from typing import Any

import pytest

from runtime.supervisor.ipc import WorkerClient, WorkerError, WorkerSpec
from tests.runtime.test_flows import FakeWorker, caller_config, context_handler, make_flow

CANCELLED = "PrivacyReviewCanceled: Privacy review canceled. Nothing was sent to the model."
PLAIN_CALLER = {"paste_back": False, "context_clipboard": False}


def _cancel(_params: dict[str, Any], _on_event) -> dict[str, Any]:
    raise WorkerError(CANCELLED, user_cancelled=True)


def _leak(_params: dict[str, Any], _on_event) -> dict[str, Any]:
    raise WorkerError("PrivacyLeakDetected: Sensitive text remained after scrubbing.")


def _shown_errors(ui: FakeWorker) -> list[dict[str, Any]]:
    notices = [call["params"] for call in ui.calls_for("ui.reply.notice")]
    errors = [call["params"] for call in ui.calls_for("ui.chat.error")]
    return errors + [
        notice for notice in notices
        if notice.get("severity") in {"error", "warning"} or "PrivacyReviewCanceled" in notice["text"]
    ]


@pytest.mark.parametrize("streaming", [False, True])
def test_the_real_worker_protocol_says_who_ended_the_request(tmp_path, streaming):
    root = Path(__file__).resolve().parents[2]
    (tmp_path / "review_cancel_worker.py").write_text(textwrap.dedent('''
        from runtime.bootstrap import configure_paths
        configure_paths(include_brain=True)
        from openwand_brain.host import _main
        from openwand_brain.handlers import HANDLERS
        from core.privacy_gateway import PrivacyLeakDetected, PrivacyReviewCanceled
        from core.prompt_injection import PromptInjectionReviewCanceled
        KINDS = {kind.__name__: kind for kind in (
            PrivacyLeakDetected, PrivacyReviewCanceled, PromptInjectionReviewCanceled)}
        def stop(kind):
            raise KINDS[kind]("stopped")
        HANDLERS["test.stop"] = stop
        raise SystemExit(_main())
    '''), encoding="utf-8")
    worker = WorkerClient(WorkerSpec("review-cancel", "review_cancel_worker", "brain", cwd=root, env={
        "PYTHONPATH": os.pathsep.join([str(tmp_path), str(root), str(root / "runtime/brain")]),
        "OPENWAND_BRAIN_FAKE_LLM": "1", "OPENWAND_DATA_ROOT": str(tmp_path / "data"),
        "OPENWAND_ADDONS_DIR": str(tmp_path / "addons"),
    }, restart_limit=0))
    ended_by_user = {}
    try:
        for kind in ("PrivacyReviewCanceled", "PromptInjectionReviewCanceled", "PrivacyLeakDetected"):
            with pytest.raises(WorkerError) as caught:
                if streaming:
                    worker.call_with_events("test.stop", {"kind": kind}, timeout=30, on_event=lambda *_a: None)
                else:
                    worker.call("test.stop", {"kind": kind}, timeout=30)
            assert str(caught.value) == f"{kind}: stopped"
            ended_by_user[kind] = caught.value.user_cancelled
    finally:
        worker.shutdown()
    assert ended_by_user == {
        "PrivacyReviewCanceled": True, "PromptInjectionReviewCanceled": True, "PrivacyLeakDetected": False,
    }


@pytest.mark.parametrize("guide", [False, True], ids=["chat", "guide-question"])
def test_a_cancelled_chat_message_ends_like_a_stopped_one(guide):
    _flow, _native, ui, _brain, _audio = make_flow(brain=FakeWorker(stream_handlers={"brain.chat": _cancel}))
    request = {"request_id": "chat-1", "messages": [{"role": "user", "content": "mail sam@example.test"}]}
    if guide:
        request["screen_guide_ask"] = {"session": "guide-1"}
    ui.emit("ui.chat.request", request)

    assert [call["params"] for call in ui.calls_for("ui.chat.done")] == [{"request_id": "chat-1", "cancelled": True}]
    assert not _shown_errors(ui)
    if guide:
        # The guide still hears that its question ended.
        assert ui.last_call("ui.screen_guide.ask_done")["params"] == {"session": "guide-1", "reply": ""}


@pytest.mark.parametrize("attached_chat", [False, True], ids=["bubble", "with-chat"])
def test_a_cancelled_question_clears_the_bubble_and_goes_idle(attached_chat):
    ui = FakeWorker({
        "ui.chat.begin_conversation": lambda _params: {"started": attached_chat, "conversation_index": 2},
    })
    with caller_config([PLAIN_CALLER]):
        _flow, _native, ui, _brain, _audio = make_flow(
            ui=ui, brain=FakeWorker(stream_handlers={"brain.query": _cancel}))
        before = len(ui.calls)
        ui.emit("ui.intent.chosen", {"custom": "Explain this"})

    assert not _shown_errors(ui)
    assert [call["params"] for call in ui.calls_for("ui.chat.done")] == (
        [{"conversation_index": 2, "text": "", "cancelled": True}] if attached_chat else []
    )
    methods = [call["method"] for call in ui.calls[before:]]
    assert methods[-2:] == ["ui.reply.reset", "ui.overlay.state"]
    assert ui.last_call("ui.overlay.state")["params"] == {"state": "idle"}


def test_a_blocked_leak_is_still_shown_as_an_error():
    brain = FakeWorker(stream_handlers={"brain.chat": _leak, "brain.query": _leak})
    with caller_config([PLAIN_CALLER]):
        _flow, _native, ui, _brain, _audio = make_flow(brain=brain)
        ui.emit("ui.chat.request", {"request_id": "chat-1", "messages": [{"role": "user", "content": "hi"}]})
        ui.emit("ui.intent.chosen", {"custom": "Explain this"})

    assert "PrivacyLeakDetected" in ui.last_call("ui.chat.error")["params"]["error"]
    notice = ui.last_call("ui.reply.notice")["params"]
    assert notice["severity"] == "error" and "PrivacyLeakDetected" in notice["text"]
    assert not ui.calls_for("ui.chat.done")


def test_a_cancelled_rewrite_pastes_nothing_and_shows_no_error():
    native = FakeWorker({"native.context.snapshot": context_handler(selected="bad grammar")})
    with caller_config([{**PLAIN_CALLER, "paste_back": True}]):
        _flow, native, ui, _brain, _audio = make_flow(
            native=native, brain=FakeWorker(stream_handlers={"brain.rewrite": _cancel}))
        ui.emit("ui.intent.chosen", {"custom": "Fix grammar"})

    assert not _shown_errors(ui)
    assert not native.calls_for("native.paste_text")
    assert ui.last_call("ui.overlay.state")["params"] == {"state": "idle"}


def test_a_cancelled_rewrite_comment_stays_open_for_another_try():
    answers = [_cancel, lambda _params, _on_event: {"text": "good grammar"}]
    brain = FakeWorker(stream_handlers={"brain.rewrite": lambda params, on_event: answers.pop(0)(params, on_event)})
    native = FakeWorker({"native.context.snapshot": context_handler(selected="bad grammar", pid=777, focus_token=9)})
    with caller_config([{**PLAIN_CALLER, "paste_back": True}]):
        flow, _native, ui, brain, _audio = make_flow(native=native, brain=brain)
        flow.begin_caller(0)
        key = ui.last_call("ui.rewrite.annotation.show")["params"]["annotation_id"]
        flow.submit_rewrite_annotation(key, "Fix grammar", False)
        assert ui.last_call("ui.rewrite.annotation.failure")["params"] == {
            "annotation_id": key, "message": "Cancelled",
        }
        flow.submit_rewrite_annotation(key, "Fix grammar", False)

    assert len(brain.calls_for("brain.rewrite")) == 2
    assert len(ui.calls_for("ui.rewrite.annotation.failure")) == 1


def _calc_native() -> dict[str, Any]:
    app = {"name": "Budget.ods — LibreOffice Calc", "process_name": "soffice.bin", "pid": 42, "window_id": 777}
    return {
        "native.context.snapshot": lambda _params: {
            "platform": "win32", "active_app": app, "selected_text": "", "clipboard_text": "",
            "app_selection_deferred": True,
        },
        "native.action.calc.snapshot": lambda _params: {"ok": True, "error": "", "selection": {
            "app": "libreoffice_calc", "document_title": app["name"], "window_id": 777, "pid": 42,
            "range": "A1:B2", "rows": 2, "columns": 2, "values": (("Month", "Revenue"), ("Jan", "12")),
            "selected_text": "Month\tRevenue\nJan\t12", "fingerprint": "test-fingerprint",
        }},
    }


def _browser_native() -> dict[str, Any]:
    from core.actions.adapters.browser import BrowserField, BrowserFormSnapshot

    fields = (BrowserField("field_1", "#name", "Name", "text", "", "Full name", True),)
    url = "https://example.test/contact"
    form = BrowserFormSnapshot(
        title="Contact form", url=url, target_id="page-1", fields=fields,
        fingerprint=BrowserFormSnapshot.compute_fingerprint(url, fields),
    )
    app = {"name": "Contact form - Google Chrome", "process_name": "chrome.exe", "pid": 42, "window_id": 777}
    return {
        "native.context.snapshot": lambda _params: {
            "platform": "win32", "active_app": app, "browser_url": url, "selected_text": "",
            "clipboard_text": "", "app_selection_deferred": False,
        },
        "native.action.browser.form_snapshot": lambda _params: {"ok": True, "snapshot": form.to_dict()},
    }


def _vscode_native(*, untitled: bool) -> dict[str, Any]:
    selected = "" if untitled else "return value"
    title = "Untitled-1" if untitled else "demo.py - project"
    app = {"name": f"{title} - Visual Studio Code", "process_name": "Code.exe", "pid": 42, "window_id": 777}
    return {
        "native.context.snapshot": lambda _params: {
            "platform": "win32", "active_app": app, "selected_text": selected, "clipboard_text": "",
            "app_selection_deferred": False, "focus_token": 9, "editor_point": {"x": 320.0, "y": 180.0},
        },
        "native.action.vscode.snapshot": lambda _params: {"ok": True, "error": "", "snapshot": {
            "app": "vscode", "file_path": "C:\\project\\demo.py", "display_name": "demo.py", "window_id": 777,
            "pid": 42, "text": f"# demo\n{selected}\n", "selected_text": selected, "selection_start": 7,
            "selection_end": 7 + len(selected), "fingerprint": "file-fingerprint",
            "selection_fingerprint": hashlib.sha256(selected.encode()).hexdigest(), "has_utf8_bom": False,
        }},
    }


@pytest.mark.parametrize(
    ("native", "prompt", "from_provider", "notice"),
    [
        (_calc_native(), "create a graph", True, "Calc action cancelled. Nothing was changed."),
        (_browser_native(), "Fill this form", True, "Browser form action cancelled. Nothing was changed."),
        (_vscode_native(untitled=False), "fix this bug", False, "VS Code change cancelled. Nothing was changed."),
        (_vscode_native(untitled=True), "create a small Python example", False,
         "VS Code change cancelled. Nothing was changed."),
    ],
    ids=["calc", "browser-form", "vscode", "vscode-untitled"],
)
def test_a_cancelled_app_action_says_nothing_was_changed(native, prompt, from_provider, notice):
    worker = FakeWorker(dict(native))
    ui = FakeWorker({"ui.show_intent": lambda _params: {}})
    brain = FakeWorker(stream_handlers={"brain.action.plan": _cancel})
    with caller_config([PLAIN_CALLER]):
        flow, worker, ui, brain, _audio = make_flow(native=worker, ui=ui, brain=brain)
        flow.begin_caller(0)
        chosen: dict[str, Any] = {"custom": prompt}
        if from_provider:
            provider = ui.last_call("ui.intent.action_provider")["params"]["action_provider"]
            suggestion = provider["suggested_intents"][0]
            chosen["intent_routing"] = {
                "mode": suggestion["mode"], "source": "provider", "suggestion_id": suggestion["id"],
                "provider_id": provider["id"], "app": provider["app"],
                "capability_type": suggestion["capability_type"], "planning_tool": suggestion["planning_tool"],
            }
        ui.emit("ui.intent.chosen", chosen)

    assert len(brain.calls_for("brain.action.plan")) == 1
    shown = ui.last_call("ui.reply.notice")["params"]
    assert shown["text"] == notice
    assert not _shown_errors(ui)
    assert not ui.calls_for("ui.action.preview.request")
    stages = [call["params"]["stage"] for call in ui.calls_for("ui.action.progress")]
    assert stages[-1] == "cancelled" and "failed" not in stages
    assert not [call for call in worker.calls if "apply" in call["method"] or "paste" in call["method"]]
    assert ui.last_call("ui.overlay.state")["params"] == {"state": "idle"}


@pytest.mark.parametrize(
    ("script_first", "notice"), [(False, "Summarize cancelled. Nothing ran."), (True, "Cancelled")],
)
def test_a_cancelled_action_file_does_not_claim_more_than_happened(monkeypatch, script_first, notice):
    from types import SimpleNamespace

    import core.action_files.execution as execution
    from runtime.supervisor.flows import PendingInvocation

    ran = []

    def run_script(_action, **kwargs):
        ran.append(kwargs)
        return SimpleNamespace(prompt="Summarize this", output="", paste_back=None)

    monkeypatch.setattr(execution, "run_action_script", run_script)
    ui = FakeWorker({"ui.action.preview.request": lambda _params: {"approved": True}})
    flow, _native, ui, _brain, _audio = make_flow(ui=ui, brain=FakeWorker(stream_handlers={"brain.query": _cancel}))
    pending = PendingInvocation(caller_idx=0, caller={**PLAIN_CALLER, "context_memory_mode": "off"}, context={})
    pending.context_ready.set()
    flow._run_action_file(pending, "Summarize", {"action_file": {  # noqa: SLF001 - the flow under test
        "path": "summarize.md", "name": "summarize", "label": "Summarize", "prompt": "Summarize",
        "run_script_first": script_first, "has_code": True,
    }})

    assert len(ran) == int(script_first)
    assert ui.last_call("ui.reply.notice")["params"]["text"] == notice
    assert not _shown_errors(ui)
