"""Claude Code started while the user types: used once, only when it fits the question, never asked twice."""
from __future__ import annotations

import asyncio
import sys
import threading
from types import SimpleNamespace

import pytest

from core.harness_clients import claude
from core.harness_clients.converter import HarnessTurn
from core.stop_signal import StoppedByUser, StopSignal

APPS = ["soffice.bin", "Discord"]


def _message(kind: str, **fields):
    return type(kind, (), fields)()


def _result(text: str):
    return _message("ResultMessage", is_error=False, result=text, session_id=f"session-{text}")


class FakeSdk:
    """Stands in for the Claude Agent SDK and counts what OpenWand starts."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.options: list[SimpleNamespace] = []
        self.connected = threading.Event()
        self.closed = threading.Event()
        # What happens to the first Claude Code. Any later one just answers "cold".
        self.hold_connect: threading.Event | None = None
        self.connect_error: Exception | None = None
        self.replies = [_result("warm")]
        self.reply_error: Exception | None = None
        self.on_question = lambda options: None


@pytest.fixture
def sdk(monkeypatch, tmp_path):
    fake = FakeSdk()

    class ClaudeSDKClient:
        def __init__(self, options) -> None:
            self.options = options
            self.first = not fake.options
            fake.options.append(options)

        async def connect(self) -> None:
            fake.events.append("started")
            if self.first and fake.hold_connect is not None:
                await asyncio.to_thread(fake.hold_connect.wait, 5)
            if self.first and fake.connect_error is not None:
                raise fake.connect_error
            fake.connected.set()

        async def query(self, prompt) -> None:
            fake.events.append(f"asked {prompt if isinstance(prompt, str) else [item async for item in prompt]}")
            await asyncio.to_thread(fake.on_question, self.options)

        async def receive_response(self):
            for reply in fake.replies if self.first else [_result("cold")]:
                yield reply
            if self.first and fake.reply_error is not None:
                raise fake.reply_error

        async def disconnect(self) -> None:
            fake.events.append("closed")
            fake.closed.set()

    monkeypatch.setitem(sys.modules, "claude_agent_sdk", SimpleNamespace(
        ClaudeAgentOptions=lambda **kwargs: SimpleNamespace(**kwargs), ClaudeSDKClient=ClaudeSDKClient,
        tool=lambda name, description, schema: lambda handler: handler,
        create_sdk_mcp_server=lambda name, tools: {"name": name, "tools": list(tools)},
    ))
    monkeypatch.setitem(sys.modules, "claude_agent_sdk.types", SimpleNamespace(
        PermissionResultAllow=lambda **kwargs: ("allow", kwargs), PermissionResultDeny=lambda **kwargs: ("deny", kwargs),
    ))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "login"))
    yield fake
    claude.close_warm_claude()


def _ask(cwd, prompt="Where?", session_id="", **extra):
    extra = {"screen_guide": lambda request: {"status": "started"}, "screen_guide_apps": APPS, **extra}
    return claude.run_claude(prompt, HarnessTurn(**extra), cwd=cwd, session_id=session_id)


def _warm(cwd, **extra):
    return claude.prewarm_claude(cwd, **{"offer_guide": True, "apps": APPS, **extra})


def test_a_question_goes_to_the_claude_code_started_while_the_user_typed(sdk, tmp_path):
    assert _warm(tmp_path) == {"ready": True, "cached": False}
    assert _warm(tmp_path, apps=list(reversed(APPS))) == {"ready": True, "cached": True}
    assert sdk.connected.wait(5)
    assert not [event for event in sdk.events if event.startswith("asked")]

    result = _ask(tmp_path)

    assert (result.text, result.session_id, result.cwd) == ("warm", "session-warm", str(tmp_path))
    assert sdk.closed.wait(5)
    assert sdk.events == ["started", "asked Where?", "closed"]
    # Each question is its own conversation, so it is never used again.
    assert _ask(tmp_path, "And now?").text == "cold"


def test_a_question_sent_while_claude_code_is_still_starting_waits_for_it(sdk, tmp_path):
    sdk.hold_connect = threading.Event()
    _warm(tmp_path)
    threading.Timer(0.2, sdk.hold_connect.set).start()

    assert _ask(tmp_path).text == "warm"
    assert sdk.events.count("started") == 1


def test_approvals_and_the_guide_go_to_the_question_being_asked(sdk, tmp_path):
    asked: list = []
    replies: list = []

    def approve(request):
        asked.append("approval")
        return True

    def guide(request):
        asked.append(request)
        return {"status": "started"}

    def use_both(options):
        handler = options.mcp_servers["openwand"]["tools"][0]
        steps = [{"instruction": "Click File", "labels": ["File"]}]
        replies.append(asyncio.run(options.can_use_tool("Write", {"file_path": "a"}, None)))
        replies.append(asyncio.run(handler({"steps": steps})))

    sdk.on_question = use_both
    _warm(tmp_path)
    assert sdk.connected.wait(5)
    # Nobody has asked anything yet, so nothing may be approved.
    assert asyncio.run(sdk.options[0].can_use_tool("Write", {}, None))[0] == "deny"

    _ask(tmp_path, ask_user=approve, screen_guide=guide)

    assert replies[0][0] == "allow"
    assert '"status": "started"' in replies[1]["content"][0]["text"]
    assert asked[0] == "approval" and asked[1]["steps"][0]["labels"] == ["File"]


@pytest.mark.parametrize("change", ["apps", "no guide", "folder", "conversation", "thinking", "signed in again"])
def test_one_started_for_something_else_is_not_used(sdk, tmp_path, monkeypatch, change):
    _warm(tmp_path)
    assert sdk.connected.wait(5)
    extra, cwd = {}, tmp_path
    if change == "apps":
        extra["screen_guide_apps"] = ["Discord"]
    elif change == "no guide":
        extra["screen_guide"] = None
    elif change == "folder":
        cwd = tmp_path / "other"
        cwd.mkdir()
    elif change == "conversation":
        extra["session_id"] = "earlier"
    elif change == "thinking":
        monkeypatch.setattr("config.OPENWAND_CLAUDE_REASONING_EFFORT", "max", raising=False)
    else:
        (tmp_path / "login").mkdir()
        (tmp_path / "login/.credentials.json").write_text("{}", encoding="utf-8")

    assert _ask(cwd, **extra).text == "cold"


def test_a_failed_start_costs_nothing_but_the_head_start(sdk, tmp_path):
    sdk.hold_connect = threading.Event()
    sdk.connect_error = OSError("Claude Code did not start")
    _warm(tmp_path)
    threading.Timer(0.1, sdk.hold_connect.set).start()

    assert _ask(tmp_path).text == "cold"


def test_one_that_died_before_it_heard_the_question_is_replaced(sdk, tmp_path):
    sdk.replies, sdk.reply_error = [], OSError("gone")
    _warm(tmp_path)

    assert _ask(tmp_path).text == "cold"


def test_a_question_claude_began_to_answer_is_never_asked_again(sdk, tmp_path):
    sdk.replies = [_message("SystemMessage", subtype="init", data={"session_id": "s"})]
    sdk.reply_error = OSError("gone")
    _warm(tmp_path)

    with pytest.raises(claude.ClaudeHarnessError, match="gone"):
        _ask(tmp_path)
    assert sdk.events.count("started") == 1


def test_it_closes_when_nobody_asks(sdk, tmp_path, monkeypatch):
    monkeypatch.setattr(claude, "_WARM_SECONDS", 0.05)
    _warm(tmp_path)

    assert sdk.closed.wait(5)
    assert _ask(tmp_path).text == "cold"


def test_new_settings_replace_it(sdk, tmp_path, monkeypatch):
    _warm(tmp_path)
    assert sdk.connected.wait(5)
    monkeypatch.setattr("config.OPENWAND_CLAUDE_REASONING_EFFORT", "max", raising=False)

    assert _warm(tmp_path)["cached"] is False
    assert sdk.closed.wait(5)
    _ask(tmp_path)
    assert [getattr(options, "effort", "") == "max" for options in sdk.options] == [False, True]


def test_pictures_go_along_with_the_question(sdk, tmp_path):
    picture = tmp_path / "screenshot.jpg"
    picture.write_bytes(b"pixels")
    _warm(tmp_path)

    _ask(tmp_path, images=[str(picture)])

    asked = next(event for event in sdk.events if event.startswith("asked"))
    assert "Where?" in asked and "'image/jpeg'" in asked and "'cGl4ZWxz'" in asked


def test_a_question_stopped_while_claude_code_starts_is_never_asked(sdk, tmp_path):
    sdk.hold_connect = threading.Event()
    stop = StopSignal()
    _warm(tmp_path)
    threading.Timer(0.1, lambda: (stop.stop(), sdk.hold_connect.set())).start()

    with pytest.raises(StoppedByUser):
        _ask(tmp_path, stop=stop)
    assert sdk.events[0] == "started"
    assert not [event for event in sdk.events if event.startswith("asked")]
