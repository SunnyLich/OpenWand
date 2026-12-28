"""The converter shared by Codex and Claude: what they ask, what the user decides, and what they are told."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from core.harness_clients.claude import _answer_for_claude, _request_from_claude
from core.harness_clients.codex import _answer_for_codex, _request_from_codex
from core.harness_clients.converter import HarnessAnswer, HarnessRequest, HarnessTurn
from core.stop_signal import StopSignal

COMMAND = "item/commandExecution/requestApproval"
FILES = "item/fileChange/requestApproval"
QUESTION = "item/tool/requestUserInput"


def _command() -> HarnessRequest:
    return HarnessRequest("command", "Claude", "run command", preview="rm notes.txt")


def _codex(method: str, item: dict | None = None, **params) -> HarnessRequest:
    request = _request_from_codex(method, params, item or {})
    assert request is not None
    return request


def test_both_agents_ask_for_a_command_in_the_same_words(tmp_path: Path) -> None:
    codex = _codex(COMMAND, command="rm notes.txt", cwd=str(tmp_path), reason="Clean up").for_window()
    claude = _request_from_claude("Bash", {"command": "rm notes.txt", "description": "Clean up"}, tmp_path).for_window()

    assert (codex.pop("asker"), claude.pop("asker")) == ("ChatGPT", "Claude")
    assert codex == claude
    assert codex["kind"] == "command" and codex["diff"] == "rm notes.txt"


def test_both_agents_ask_for_a_file_change_in_the_same_words(tmp_path: Path) -> None:
    note = tmp_path / "note.txt"
    note.write_text("old\n", encoding="utf-8")
    codex = _codex(FILES, {"changes": [{"path": str(note), "diff": "-old\n+new"}]})
    claude = _request_from_claude("Edit", {"file_path": str(note), "old_string": "old", "new_string": "new"}, tmp_path)
    whole_file = _request_from_claude("Write", {"file_path": str(note), "content": "new\n"}, tmp_path)

    assert {codex.kind, claude.kind, whole_file.kind} == {"file_change"}
    assert {codex.path, claude.path, whole_file.path} == {str(note)}
    for request in (codex, claude, whole_file):
        assert "-old" in request.preview and "+new" in request.preview


def test_both_agents_ask_questions_in_the_same_words(tmp_path: Path) -> None:
    options = [{"label": "Blue", "description": "Like the sky"}, {"label": "Red", "description": "Like a rose"}]
    codex = _codex(QUESTION, questions=[{"id": "colour", "header": "Colour", "question": "Which?", "options": options}])
    claude = _request_from_claude(
        "AskUserQuestion", {"questions": [{"header": "Colour", "question": "Which?", "options": options}]}, tmp_path,
    )

    assert codex.kind == claude.kind == "user_input"
    for request in (codex, claude):
        [question] = request.for_window()["questions"]
        assert question["question"] == "Which?" and question["options"] == options


def test_an_answer_reaches_each_agent_in_its_own_words(tmp_path: Path) -> None:
    pytest.importorskip("claude_agent_sdk")
    decided = {"approved": True, "answers": {"colour": {"answers": ["Blue"]}, "Which?": {"answers": ["Blue", "Red"]}}}
    answer = HarnessAnswer.from_window(decided)

    assert _answer_for_codex(QUESTION, {}, answer)["answers"]["colour"] == {"answers": ["Blue"]}
    asked = {"questions": [{"question": "Which?"}]}
    assert _answer_for_claude(asked, answer).updated_input["answers"]["Which?"] == "Blue, Red"


@pytest.mark.parametrize(
    ("answer", "for_codex", "claude_goes_on", "claude_is_interrupted"),
    [
        (HarnessAnswer(approved=True), "accept", True, False),
        (HarnessAnswer(), "decline", False, False),
        (HarnessAnswer(stopped=True), "cancel", False, True),
    ],
    ids=["yes", "no", "stopped"],
)
def test_a_decision_reaches_each_agent_in_its_own_words(answer, for_codex, claude_goes_on, claude_is_interrupted) -> None:
    pytest.importorskip("claude_agent_sdk")
    assert _answer_for_codex(COMMAND, {}, answer) == {"decision": for_codex}
    result = _answer_for_claude({"command": "ls"}, answer)
    assert (result.behavior == "allow") is claude_goes_on
    assert getattr(result, "interrupt", False) is claude_is_interrupted


def test_a_command_that_wants_to_reach_a_host_names_the_host() -> None:
    request = _codex(COMMAND, networkApprovalContext={"host": "example.com", "protocol": "https"}, command=None)
    assert (request.kind, request.preview) == ("permission", "https://example.com")


def test_what_the_user_wants_instead_is_passed_on() -> None:
    turn = HarnessTurn(ask_user=lambda _request: {"approved": False, "feedback": "Archive it."})
    answer = turn.ask(_command())
    assert not answer.approved
    assert answer.feedback == "Archive it." and "Archive it." in answer.refusal


@pytest.mark.parametrize("kind", ["command", "file_change", "plan"])
def test_plan_only_declines_a_change_without_asking(kind: str) -> None:
    asked = []
    turn = HarnessTurn(ask_user=lambda request: asked.append(request) or True)
    answer = turn.ask(HarnessRequest(kind, "Claude", "change something"), read_only=True)
    assert not answer.approved and "plan only" in answer.refusal
    assert asked == []


def test_plan_only_still_lets_the_agent_ask_questions() -> None:
    turn = HarnessTurn(ask_user=lambda _request: {"approved": True, "answers": {"q": {"answers": ["Yes"]}}})
    answer = turn.ask(HarnessRequest("user_input", "Claude", "ask"), read_only=True)
    assert answer.approved and answer.answers == {"q": ["Yes"]}


def _fails(_request: dict) -> bool:
    raise RuntimeError("the window process is gone")


@pytest.mark.parametrize("ask_user", [None, _fails, lambda _request: None, lambda _request: {}],
                         ids=["nobody to ask", "asking fails", "no answer", "empty answer"])
def test_anything_but_a_yes_is_a_no(ask_user) -> None:
    answer = HarnessTurn(ask_user=ask_user).ask(_command())
    assert not answer.approved and not answer.stopped


def test_a_stop_while_the_window_is_open_is_told_apart_from_a_no() -> None:
    stop = StopSignal()

    def stopped_by_the_user(_request: dict) -> dict:
        stop.stop()
        return {"approved": True}  # clicked at the same moment: the stop still wins

    answer = HarnessTurn(ask_user=stopped_by_the_user, stop=stop).ask(_command())
    assert answer.stopped and not answer.approved


def test_nothing_is_asked_after_a_stop() -> None:
    asked, stop = [], StopSignal()
    stop.stop()
    assert HarnessTurn(ask_user=asked.append, stop=stop).ask(_command()).stopped
    assert asked == []


def test_windows_open_one_at_a_time() -> None:
    """Agents that work in parallel don't cover one window with the next."""
    open_now, most = 0, 0

    def window(_request: dict) -> bool:
        nonlocal open_now, most
        open_now += 1
        most = max(most, open_now)
        time.sleep(0.02)
        open_now -= 1
        return True

    turn = HarnessTurn(ask_user=window)
    agents = [threading.Thread(target=turn.ask, args=(_command(),)) for _ in range(5)]
    for agent in agents:
        agent.start()
    for agent in agents:
        agent.join(5)
    assert most == 1
