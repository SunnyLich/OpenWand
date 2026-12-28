"""What OpenWand promises the user, checked with the real Codex and Claude Code programs.

Every test runs once per program and expects the same of both: that is what the
shared converter is for. Only the AI model is a stand-in, so the tests need no
account and cost nothing. A program that isn't installed is skipped.
"""
from __future__ import annotations

import base64
import os
import shutil
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from support.stand_in_model import Run, Say, StandInModel, Use, stand_in_model

import config
from core.harness_clients import claude, codex
from core.harness_clients.base import HarnessResult, run_harness
from core.stop_signal import StoppedByUser, StopSignal

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the commands in these tests are for a Unix shell")

PIXEL = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg=="


@dataclass
class Agent:
    """One of the real programs, in a home of its own."""

    name: str
    model: StandInModel
    work: Path
    _set: Callable[[str, object], None]

    def approvals(self, mode: str) -> None:
        self._set(f"OPENWAND_{self.name.upper()}_APPROVAL_MODE", mode)

    def ask(self, prompt: str = "Please do it.", *, stop: StopSignal | None = None, **extra: object) -> HarnessResult:
        with (stop or StopSignal()).governs_this_thread():
            return run_harness(self.name, prompt, cwd=self.work, **extra)

    def is_stopped(self, stop: StopSignal, when: Callable[[], bool], **extra: object) -> float:
        """Ask, stop as soon as ``when`` says so, and return how long the program went on."""
        pressed: list[float] = []

        def press() -> None:
            while not when():
                time.sleep(0.01)
            pressed.append(time.monotonic())
            stop.stop()

        threading.Thread(target=press, daemon=True).start()
        with pytest.raises(StoppedByUser):
            self.ask(stop=stop, **extra)
        return time.monotonic() - pressed[0]


@pytest.fixture(params=["codex", "claude"])
def agent(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Agent]:
    name = request.param
    found = os.getenv("OPENWAND_CODEX_CLI") or shutil.which("codex") if name == "codex" else (
        claude._claude_executable(required=False)
    )
    if not found:
        pytest.skip(f"{name} isn't installed")
    home, work = tmp_path / "home", tmp_path / "work"
    for folder in (home, work):
        folder.mkdir()
    with stand_in_model() as model:
        (home / "config.toml").write_text(
            'model = "stand-in"\nmodel_provider = "stand_in"\n'
            f'[model_providers.stand_in]\nname = "Stand-in"\nbase_url = "{model.url}/v1"\nwire_api = "responses"\n'
            "[features]\ndefault_mode_request_user_input = true\n[analytics]\nenabled = false\n",
            encoding="utf-8",
        )
        for key, value in {
            "HOME": str(home), "OPENWAND_CODEX_HOME": str(home), "CLAUDE_CONFIG_DIR": str(home),
            "ANTHROPIC_BASE_URL": model.url, "ANTHROPIC_API_KEY": "stand-in", "NO_PROXY": "127.0.0.1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "IS_SANDBOX": "1",  # or Claude Code refuses "full access" when the tests run as root
        }.items():
            monkeypatch.setenv(key, value)
        for key in ("MODEL", "SYSTEM_PROMPT", "REASONING_EFFORT"):
            monkeypatch.setattr(config, f"OPENWAND_{name.upper()}_{key}", "", raising=False)
        yield Agent(name, model, work, lambda key, value: monkeypatch.setattr(config, key, value, raising=False))
        codex.close_persistent_codex()
        claude.close_warm_claude()


def test_the_user_is_asked_and_a_yes_lets_it_go_on(agent: Agent) -> None:
    agent.approvals("ask")
    made = agent.work / "made.txt"
    agent.model.steps = [Run(f"echo hello > {made}", outside=True), Say("It is there.")]
    asked: list[dict] = []

    result = agent.ask(approval_callback=lambda request: asked.append(request) or not made.exists())

    assert [(request["kind"], request["asker"]) for request in asked] == [
        ("command", "ChatGPT" if agent.name == "codex" else "Claude"),
    ]
    assert f"echo hello > {made}" in asked[0]["diff"]
    assert made.read_text(encoding="utf-8") == "hello\n"
    assert result.text.strip() == "It is there."


def test_a_no_keeps_it_from_happening_and_the_model_hears_what_the_user_wants(agent: Agent) -> None:
    agent.approvals("ask")
    made = agent.work / "made.txt"
    agent.model.steps = [Run(f"echo hello > {made}", outside=True), Say("I won't.")]

    result = agent.ask(approval_callback=lambda _request: {"approved": False, "feedback": "Call it notes.txt."})

    assert not made.exists()
    assert result.text.strip() == "I won't."
    heard = agent.model.asked[-1]
    assert "Call it notes.txt." in heard.said + "".join(heard.results)


def test_plan_only_means_nobody_is_asked_and_nothing_changes(agent: Agent) -> None:
    agent.approvals("read_only")
    made = agent.work / "made.txt"
    agent.model.steps = [Run(f"echo hello > {made}", outside=True), Say("Here is the plan.")]
    asked: list[dict] = []

    result = agent.ask(approval_callback=lambda request: asked.append(request) or True)

    assert asked == []
    assert not made.exists()
    assert result.text.strip() == "Here is the plan."


def test_a_question_reaches_the_user_and_the_answer_reaches_the_model(agent: Agent) -> None:
    agent.approvals("ask")
    question = {
        "header": "Colour", "question": "Which colour?",
        "options": [{"label": "Red", "description": "Warm"}, {"label": "Blue", "description": "Cold"}],
    }
    tool = Use("request_user_input", {"questions": [{**question, "id": "colour"}]}) if agent.name == "codex" else (
        Use("AskUserQuestion", {"questions": [{**question, "multiSelect": False}]})
    )
    agent.model.steps = [tool, Say("Blue it is.")]
    asked: list[dict] = []

    def answer(request: dict) -> dict:
        asked.append(request)
        return {"approved": True, "answers": {request["questions"][0]["id"]: {"answers": ["Blue"]}}}

    result = agent.ask(approval_callback=answer)

    assert [request["kind"] for request in asked] == ["user_input"]
    assert asked[0]["questions"][0]["question"] == "Which colour?"
    assert "Blue" in agent.model.asked[-1].results[-1]
    assert result.text.strip() == "Blue it is."


def test_a_picture_reaches_the_model(agent: Agent, tmp_path: Path) -> None:
    picture = tmp_path / "screenshot.png"
    picture.write_bytes(base64.b64decode(PIXEL))
    agent.model.steps = [Say("A single dot.")]

    agent.ask("What is this?", images=[str(picture)])

    assert agent.model.asked[0].images == [PIXEL]


def test_stop_cuts_an_answer_off(agent: Agent) -> None:
    agent.model.steps = [Say("word " * 400, pause=0.05)]
    heard: list[str] = []

    went_on = agent.is_stopped(
        StopSignal(), when=lambda: len(heard) > 5,
        on_event=lambda event: heard.append(event.text) if event.kind == "reply" else None,
    )

    assert went_on < 3
    time.sleep(1)
    assert not agent.model.asked[0].answered


def test_stop_ends_a_job(agent: Agent) -> None:
    agent.approvals("full_access")
    agent.model.steps = [Run(f"echo {number} > {agent.work}/{number}.txt") for number in range(30)]

    went_on = agent.is_stopped(StopSignal(), when=lambda: (agent.work / "2.txt").exists())
    files, asked = sorted(agent.work.iterdir()), len(agent.model.asked)

    assert went_on < 3
    time.sleep(2)
    assert (sorted(agent.work.iterdir()), len(agent.model.asked)) == (files, asked)


def test_stop_ends_the_command_that_is_running(agent: Agent) -> None:
    agent.approvals("full_access")
    begun, late = agent.work / "begun.txt", agent.work / "late.txt"
    agent.model.steps = [Run(f"touch {begun}; sleep 4; touch {late}")]

    went_on = agent.is_stopped(StopSignal(), when=begun.exists)

    assert went_on < 3
    time.sleep(4)
    assert not late.exists()


def test_a_stop_counts_even_when_the_user_is_being_asked(agent: Agent) -> None:
    agent.approvals("ask")
    made = agent.work / "made.txt"
    agent.model.steps = [Run(f"echo hello > {made}", outside=True)]
    stop = StopSignal()

    def stopped_then_yes(_request: dict) -> bool:
        stop.stop()
        return True

    with pytest.raises(StoppedByUser):
        agent.ask(stop=stop, approval_callback=stopped_then_yes)

    time.sleep(1)
    assert not made.exists()
    assert len(agent.model.asked) == 1


def test_the_next_question_is_answered_after_a_stop(agent: Agent) -> None:
    agent.model.steps = [Say("word " * 400, pause=0.05)]
    agent.is_stopped(StopSignal(), when=lambda: len(agent.model.asked) == 1)
    agent.model.steps = [Say("Here I am.")]

    assert agent.ask("Are you there?").text.strip() == "Here I am."
