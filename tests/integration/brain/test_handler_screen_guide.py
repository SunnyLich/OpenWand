"""Brain-side screen guide: the tool call waits for the guide's answer."""
from __future__ import annotations

import pytest
from openwand_brain import handlers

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
