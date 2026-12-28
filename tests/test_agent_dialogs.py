"""The windows in which an agent asks the user: what they say, what they show, and what they give back."""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6", reason="PySide6 not installed")

from ui.approval_text import approval_text

LONG_COMMAND = "echo start\n" + "echo step\n" * 300 + "rm -rf important"


def _ask(kind: str, **request) -> dict:
    return {"kind": kind, "asker": "Claude", "action": "WebFetch", "details": {}, **request}


@pytest.mark.parametrize(
    ("request_", "says", "question"),
    [
        (_ask("command", diff="npm test", path="/work"), "Claude wants to run a command.", "Run this command?"),
        (_ask("file_change", diff="-a\n+b", path="/work/a.txt"), "Claude wants to change files.", "Approve this file change?"),
        (_ask("plan", diff="1. Do it"), "Claude wants to carry out its plan.", "Carry out this plan?"),
        (_ask("permission", diff="https://example.com"), "Claude wants more access.", "Allow this access?"),
        (_ask("tool", diff='{"url": "x"}'), "Claude wants to use WebFetch.", "Allow this tool?"),
    ],
    ids=["command", "file change", "plan", "permission", "tool"],
)
def test_each_request_is_put_in_words_that_fit_it(request_: dict, says: str, question: str) -> None:
    text = approval_text(request_)
    assert text.lines[0] == says
    assert text.question == question
    assert "OpenWand wants permission" not in text.for_bubble()


def test_the_bubble_shows_the_command_and_sums_up_a_change() -> None:
    command = approval_text(_ask("command", diff="npm test", path="/work", details={"reason": "Check it"})).for_bubble()
    change = approval_text(_ask("file_change", diff="--- a\n+++ b\n-old\n+new\n+more", path="/work/a.txt")).for_bubble()

    assert command.splitlines()[1:] == ["Why: Check it", "Folder: /work", "npm test", "Run this command?"]
    assert "Target: /work/a.txt" in change and "Diff: +2 -1 lines" in change
    assert "+new" not in change


def test_a_long_command_is_marked_as_cut_in_the_bubble() -> None:
    shown = approval_text(_ask("command", diff=LONG_COMMAND)).for_bubble()
    assert "…" in shown and "rm -rf important" not in shown


@pytest.mark.parametrize("language", ["es", "fr", "zh", "zh-Hant"])
def test_every_language_names_who_asks(qapp, monkeypatch, language: str) -> None:
    import config
    from ui import i18n

    english = {kind: approval_text(_ask(kind)) for kind in ("command", "file_change", "plan", "permission", "tool")}
    monkeypatch.setattr(config, "APP_LANGUAGE", language)
    i18n.set_language(language, app=qapp)
    try:
        for kind, original in english.items():
            translated = approval_text(_ask(kind))
            assert "Claude" in translated.lines[0]
            assert translated.lines[0] != original.lines[0]
            assert translated.question != original.question
    finally:
        i18n.set_language("en", app=qapp)


def test_the_chat_shows_a_whole_command_before_it_can_be_approved(qapp) -> None:
    """The end of a command matters as much as its beginning."""
    from PySide6.QtWidgets import QFrame, QLabel

    from ui.chat_window import ChatWindow

    window = ChatWindow([{"id": "chat", "messages": [], "context_policy": {}}], lambda _messages, **_kwargs: iter(()))
    try:
        window.show()
        qapp.processEvents()
        window.request_live_file_approval({**_ask("command", diff=LONG_COMMAND), "_on_decision": lambda _result: None})
        panel = window.findChild(QFrame, "liveFileApprovalPanel")
        text = "\n".join(label.text() for label in panel.findChildren(QLabel))
        assert "Claude wants to run a command." in text
        assert "rm -rf important" in text
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()


@pytest.mark.parametrize("opens", ["late", "again"])
def test_the_chat_shows_a_waiting_request_whenever_it_opens(qapp, monkeypatch, opens: str) -> None:
    """The first chat window waits until the add-ons are known. Opening it again builds its messages anew."""
    from types import SimpleNamespace

    from PySide6.QtCore import QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QFrame, QPushButton

    from core.conversation_store import store
    from runtime.workers.ui_host import QtProtocolHost, _close_decision

    monkeypatch.setattr(store, "load_projects", lambda: [{"id": "general", "name": "General"}])
    host = QtProtocolHost.__new__(QtProtocolHost)
    host._chat = None
    host._chat_message_actions_ready = opens == "again"
    long_answer = {"role": "assistant", "content": "One more paragraph.\n\n" * 60}
    host._all_conversations = [{"id": "chat", "messages": [long_answer], "context_policy": {}}]
    host._active_conversation_idx = 0
    host._active_project_id = "general"
    host._make_chat_send_fn = lambda: lambda _messages, **_kwargs: iter(())
    host.emit = lambda *_args: None
    host._ensure_bubble = lambda: SimpleNamespace(start_thinking=lambda: None, clear=lambda: None)
    shown = []

    def while_it_waits() -> None:
        host._chat_message_actions([]) if opens == "late" else host._show_chat()
        QTest.qWait(50)
        # As when the desktop gives a new window its size.
        host._chat.setMinimumSize(0, 0)
        host._chat.resize(host._chat.width(), host._chat.height() // 2)
        QTest.qWait(100)
        panels = [panel for panel in host._chat.findChildren(QFrame, "liveFileApprovalPanel") if panel.isVisible()]
        shown.extend(
            button for panel in panels for button in panel.findChildren(QPushButton)
            if button.text() == "Approve" and not button.visibleRegion().isEmpty()
        )
        shown[0].click() if shown else _close_decision("waiting")

    def notify_agent_approval(_text: str, **_buttons: object) -> dict:
        QTimer.singleShot(0, while_it_waits)
        return {"shown": True, "actionable": True}

    host._ensure_overlay = lambda: SimpleNamespace(notify_agent_approval=notify_agent_approval)
    try:
        assert host._live_file_approval_request(**_ask("command", approval_id="waiting")) == {
            "approved": True, "feedback": "", "surface": "chat",
        }
        assert len(shown) == 1
    finally:
        host._chat.close()
        host._chat.deleteLater()
        qapp.processEvents()


@pytest.fixture
def bubble(qapp):
    from ui.bubble import SpeechBubble

    bubble = SpeechBubble()
    yield bubble
    bubble.close()
    bubble.deleteLater()
    qapp.processEvents()


def _click(bubble, rect) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    QTest.mouseClick(bubble, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, rect.center())


def _ask_in_bubble(bubble, still_asks, text: str = "Run this command?", approve=lambda: None) -> None:
    bubble.show_notice(
        text, timeout_ms=0, still_asks=still_asks, actions=[("Approve", approve), ("Decline", lambda: None)],
    )


@pytest.mark.parametrize("still_asks", [lambda: True, None], ids=["for the running answer", "for an agent run"])
def test_closing_the_bubble_stops_the_answer_that_asks(bubble, still_asks) -> None:
    """An agent run has a window of its own for its approvals, so there the bubble is only a notice."""
    stopped = []
    bubble.set_stop_callback(lambda: stopped.append(True))
    _ask_in_bubble(bubble, still_asks)

    _click(bubble, bubble._close_rect())

    assert stopped == ([True] if still_asks else [])
    assert not bubble.isVisible()


def _everything_else_that_changes_a_bubble(bubble) -> None:
    from ui.response_state import ResponseState

    bubble.show_progress("Using tools...")
    bubble.show_transcript("what the user said")
    bubble.show_listening()
    bubble.start_thinking()
    bubble.start_word_reveal()
    bubble.sync_response(ResponseState())
    bubble.set_live_mode(True)
    bubble.set_live_mode(False)
    bubble.clear()
    bubble.append_chunk("Written meanwhile.")
    bubble.finish(flush_remaining=True)


def test_nothing_takes_the_place_of_a_question_in_the_bubble(bubble) -> None:
    """A notice in its place left no buttons, and its X closed the notice instead of stopping the answer."""
    waits = ["for the user"]
    _ask_in_bubble(bubble, lambda: bool(waits), approve=waits.clear)

    _everything_else_that_changes_a_bubble(bubble)
    assert bubble._full_text == "Run this command?" and bubble.isVisible()
    assert [label for label, _action in bubble._notice_actions] == ["Approve", "Decline"]

    _click(bubble, bubble._action_rects[0])
    assert bubble._full_text == "Written meanwhile."


def test_a_second_question_waits_for_the_first(bubble) -> None:
    first, second, third = [True], [True], [True]
    _ask_in_bubble(bubble, lambda: first[0], "First?")
    _ask_in_bubble(bubble, lambda: second[0], "Second?")
    _ask_in_bubble(bubble, lambda: third[0], "Third?")
    bubble.append_chunk("Written meanwhile.")

    second[0] = False  # decided in the chat window before its turn came
    first[0] = False
    bubble.show_held_back()
    assert bubble._full_text == "Third?"

    third[0] = False
    bubble.show_held_back()
    assert bubble._full_text.endswith("Written meanwhile.")


def test_words_still_being_spoken_do_not_end_up_in_a_question(bubble) -> None:
    from PySide6.QtTest import QTest

    bubble.append_chunk("I will create it")
    bubble.start_word_reveal()
    bubble.schedule_words(["I", "will", "create", "it"], [0, 60, 120, 180])
    _ask_in_bubble(bubble, lambda: True)
    QTest.qWait(400)
    assert bubble._full_text == "Run this command?"


COLOURS = [{"label": "Blue & green", "description": "Like the sea"}, {"label": "Red", "description": "Like a rose"}]


def _answer_window(monkeypatch, answer, **question) -> tuple[dict, dict]:
    """Open the question window, let ``answer`` use it as the user would, and return its result."""
    from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel

    from runtime.workers.ui_host import QtProtocolHost

    seen: dict = {}

    def use(dialog: QDialog) -> int:
        seen["title"] = dialog.windowTitle()
        seen["labels"] = [label.text() for label in dialog.findChildren(QLabel)]
        pressed = answer(dialog)
        buttons = dialog.findChild(QDialogButtonBox)
        buttons.button(pressed or QDialogButtonBox.StandardButton.Ok).click()
        return dialog.result()

    monkeypatch.setattr(QDialog, "exec", use)
    host = QtProtocolHost.__new__(QtProtocolHost)
    host._chat = host._overlay = None
    result = host._live_file_approval_request(
        **_ask("user_input", questions=[{"id": "colour", "question": "Which colour?", **question}]),
    )
    return result, seen


def _choice(dialog, label: str):
    from PySide6.QtWidgets import QAbstractButton

    return next(button for button in dialog.findChildren(QAbstractButton) if button.text() == label)


def test_the_question_window_says_who_asks_and_explains_the_choices(qapp, monkeypatch) -> None:
    result, seen = _answer_window(monkeypatch, lambda dialog: _choice(dialog, "Red").click(), options=COLOURS)
    assert seen["title"] == "Claude needs your input"
    assert {"Which colour?", "Like the sea", "Like a rose"} <= set(seen["labels"])
    assert result["approved"] and result["answers"] == {"colour": {"answers": ["Red"]}}


def test_several_choices_can_be_picked_where_the_agent_allows_it(qapp, monkeypatch) -> None:
    def pick_both(dialog) -> None:
        _choice(dialog, "Blue && green").click()
        _choice(dialog, "Red").click()

    result, _seen = _answer_window(monkeypatch, pick_both, options=COLOURS, multiSelect=True)
    assert result["answers"] == {"colour": {"answers": ["Blue & green", "Red"]}}


@pytest.mark.parametrize("options", [COLOURS, []], ids=["instead of the choices", "without choices"])
def test_the_user_can_answer_in_their_own_words(qapp, monkeypatch, options) -> None:
    from PySide6.QtWidgets import QLineEdit

    result, _seen = _answer_window(
        monkeypatch, lambda dialog: dialog.findChild(QLineEdit).setText(" Purple "), options=options, isOther=True,
    )
    assert result["answers"] == {"colour": {"answers": ["Purple"]}}


def test_a_secret_is_not_shown_while_it_is_typed(qapp, monkeypatch) -> None:
    from PySide6.QtWidgets import QLineEdit

    modes = []
    _answer_window(monkeypatch, lambda dialog: modes.append(dialog.findChild(QLineEdit).echoMode()), isSecret=True)
    assert modes == [QLineEdit.EchoMode.Password]


def test_cancelling_the_question_window_answers_nothing(qapp, monkeypatch) -> None:
    from PySide6.QtWidgets import QDialogButtonBox

    result, _seen = _answer_window(monkeypatch, lambda _dialog: QDialogButtonBox.StandardButton.Cancel, options=COLOURS)
    assert not result["approved"] and result["answers"] == {}
