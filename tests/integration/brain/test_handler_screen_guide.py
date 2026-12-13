"""Brain-side screen guide: the waiting start request and label resolution."""
from __future__ import annotations

import json

import pytest
from openwand_brain import handlers

import config
from core.screen_guide import TOOL_NAME

PLAN = [
    {"instruction": "Open the File menu", "labels": ["File"]},
    {"instruction": "Choose Export", "labels": ["Export"]},
]


def _answering_ctx(record_ctx, response):
    """A context whose supervisor answers each start request immediately."""
    events, ctx = record_ctx()
    original = ctx._emit

    def emit(event, data, req_id):
        original(event, data, req_id)
        if event == "model_tool.ui.request" and data.get("request_id"):
            handlers.HANDLERS["brain.model_tool.ui.respond"](request_id=data["request_id"], response=response)

    ctx._emit = emit
    return events, ctx


def test_guide_start_waits_for_and_returns_the_users_decision(record_ctx):
    events, ctx = _answering_ctx(record_ctx, {"status": "cancelled"})

    answer = handlers._model_tool_ui_callback(ctx)({"action": TOOL_NAME, "steps": PLAN})

    assert answer == {"status": "cancelled"}
    [(event, payload)] = events
    assert event == "model_tool.ui.request"
    assert payload["action"] == TOOL_NAME and payload["steps"] == PLAN and payload["request_id"]
    assert handlers._MODEL_TOOL_UI_REQUESTS == {}


def test_guide_start_reports_cancelled_when_the_reply_is_stopped(record_ctx):
    events, ctx = record_ctx()
    ctx.cancelled = True

    assert handlers._model_tool_ui_callback(ctx)({"action": TOOL_NAME, "steps": PLAN}) == {"status": "cancelled"}
    assert handlers._MODEL_TOOL_UI_REQUESTS == {}


def test_other_model_tool_requests_do_not_wait(record_ctx):
    events, ctx = record_ctx()
    request = {"action": "show_virtual_workspace", "endpoint": "http://127.0.0.1:1/"}

    assert handlers._model_tool_ui_callback(ctx)(request) is None
    assert events == [("model_tool.ui.request", request)]


def test_respond_to_an_unknown_request_is_harmless():
    assert handlers.HANDLERS["brain.model_tool.ui.respond"](request_id="gone", response={})["ok"] is False
    with pytest.raises(ValueError):
        handlers.HANDLERS["brain.model_tool.ui.respond"](request_id="")


@pytest.fixture
def model(monkeypatch):
    """Count and capture what the fallback would send to the model."""
    from core.llm_clients import client

    sent: list[dict] = []

    def stream_response(prompt, **kwargs):
        sent.append({"prompt": prompt, **kwargs})
        yield json.dumps({"row": 1, "advance": True})

    monkeypatch.setattr(client, "stream_response", stream_response)
    monkeypatch.setattr(handlers, "_offline_brain", lambda: False)
    monkeypatch.setattr(config, "PROMPT_INJECTION_WARN", False, raising=False)
    handlers._SCREEN_GUIDE_ANSWERS.clear()
    yield sent
    handlers._SCREEN_GUIDE_ANSWERS.clear()


def _resolve(ctx, rows, **kwargs):
    params = {"steps": PLAN, "rows": rows, "step": 0, "session": "guide-test", **kwargs}
    return handlers.HANDLERS["brain.screen_guide.resolve"](ctx, **params)


def test_local_matches_send_nothing(record_ctx, model):
    events, ctx = record_ctx()

    assert _resolve(ctx, ["Home", "File"]) == {"row": 1, "step": 0, "advance": True}
    assert model == []
    assert events == []


def test_look_ahead_reaches_the_brain(record_ctx, model):
    _, ctx = record_ctx()

    result = _resolve(ctx, ["File", "Export"], previous=["File", "Edit"])

    assert result == {"row": 1, "step": 1, "advance": True}
    assert model == []


def test_unchanged_window_text_is_sent_to_the_model_once(record_ctx, model, monkeypatch):
    monkeypatch.setattr(config, "TRUST_PRIVACY_MODE", False, raising=False)
    _, ctx = record_ctx()
    rows = ["Home", "Fichier"]

    assert _resolve(ctx, rows) == {"row": 1, "step": 0, "advance": True}
    assert _resolve(ctx, rows) == {"row": 1, "step": 0, "advance": True}
    assert len(model) == 1
    assert "r1: Fichier" in model[0]["ambient_context"]

    # New text is a new question.
    _resolve(ctx, [*rows, "Aide"])
    assert len(model) == 2
    # Another guide does not reuse this guide's answers.
    _resolve(ctx, rows, session="another-guide")
    assert len(model) == 3


def test_fallback_follows_the_privacy_mode(record_ctx, model, monkeypatch):
    rows = ["Home", "Mail jane.doe@example.com"]
    monkeypatch.setattr(config, "PRIVACY_REVIEW_BEFORE_SEND", False, raising=False)

    monkeypatch.setattr(config, "TRUST_PRIVACY_MODE", True, raising=False)
    _, ctx = record_ctx()
    _resolve(ctx, rows, session="private")
    assert "jane.doe@example.com" not in model[-1]["ambient_context"]

    monkeypatch.setattr(config, "TRUST_PRIVACY_MODE", False, raising=False)
    _resolve(ctx, rows, session="open")
    assert "jane.doe@example.com" in model[-1]["ambient_context"]


def test_cancelled_privacy_review_sends_nothing(record_ctx, model, monkeypatch):
    monkeypatch.setattr(config, "TRUST_PRIVACY_MODE", True, raising=False)
    monkeypatch.setattr(config, "PRIVACY_REVIEW_BEFORE_SEND", True, raising=False)
    events, ctx = record_ctx()
    original = ctx._emit

    def emit(event, data, req_id):
        original(event, data, req_id)
        if event == "privacy.review.request":
            handlers.HANDLERS["brain.privacy.review.respond"](approval_id=data["approval_id"], decision="cancel")

    ctx._emit = emit

    assert _resolve(ctx, ["Home", "Mail jane.doe@example.com"]) == {"cancelled": True}
    assert [event for event, _ in events] == ["privacy.review.request"]
    assert model == []
