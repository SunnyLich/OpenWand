"""Screen guide plan parsing, label matching, truthful tool results, and its setting."""
from __future__ import annotations

import json
import os
import sys

import pytest

import config
from core import screen_guide
from core.screen_guide import label_key, local_target, model_target, read_plan

PLAN = [
    {"instruction": "Open the File menu", "labels": ["File"]},
    {"instruction": "Choose Export", "labels": ["Export", "Export as"]},
    {"instruction": "Save the PDF", "labels": ["Save"]},
]


def test_read_plan_normalizes_whitespace_and_keeps_valid_steps():
    steps = read_plan([
        {"instruction": "  Open   the File menu ", "labels": [" File ", 3, "Fi  le"]},
    ])
    assert steps == [{"instruction": "Open the File menu", "labels": ["File", "Fi le"]}]


@pytest.mark.parametrize("plan", [
    None,
    [],
    "File",
    [{"instruction": "Click", "labels": ["File"]}] * (screen_guide.MAX_STEPS + 1),
    [{"instruction": "", "labels": ["File"]}],
    [{"instruction": "x" * 121, "labels": ["File"]}],
    [{"instruction": "Click", "labels": []}],
    [{"instruction": "Click", "labels": ["a", "b", "c", "d", "e", "f"]}],
    [{"instruction": "Click", "labels": ["x" * 61]}],
    [{"instruction": "Click", "labels": ["..."]}],
    [{"instruction": "Click"}],
    ["not a step"],
])
def test_read_plan_rejects_the_whole_plan_when_any_step_is_invalid(plan):
    assert read_plan(plan) == []


def test_label_key_ignores_case_accelerators_trailing_marks_and_ocr_slips():
    assert label_key("&Save As…") == "save as"
    assert label_key("  Export  › ") == "export"
    assert label_key("ＦＩＬＥ") == "file"
    assert label_key("Flle") == "file"
    assert label_key("Fi1e") == "file"
    assert label_key("Edlt") == "edit"
    assert label_key("Options:") == "options"


def test_local_target_picks_a_unique_whole_label_for_the_current_step():
    rows = ["Home", "File", "Insert"]
    assert local_target(PLAN, rows, 0, returning=False, dialog=False) == {"row": 1, "step": 0, "advance": True}


def test_local_target_uses_alternatives_but_only_the_current_step_going_forward():
    rows = ["Export as", "Print"]
    assert local_target(PLAN, rows, 1, returning=False, dialog=False) == {"row": 0, "step": 1, "advance": True}
    # Going forward, an earlier step's label is not a local answer; the model decides.
    assert local_target(PLAN, ["File", "View"], 1, returning=False, dialog=False) == {}


def test_local_target_leaves_duplicate_or_missing_labels_to_the_model():
    assert local_target(PLAN, ["File", "file"], 0, returning=False, dialog=False) == {}
    assert local_target(PLAN, ["Home", "View"], 0, returning=False, dialog=False) == {}


def test_local_target_returning_from_a_dialog_prefers_its_cancel_button():
    rows = ["Save", "Cancel", "File"]
    assert local_target(PLAN, rows, 2, returning=True, dialog=True) == {"row": 1, "step": 2, "advance": False}
    # Returning without a dialog searches every earlier step.
    assert local_target(PLAN, ["File"], 2, returning=True, dialog=False) == {"row": 0, "step": 0, "advance": True}


def test_look_ahead_moves_on_when_the_next_label_newly_appears():
    """A click on a button's edge opened the menu; the next step is now visible."""
    before = ["File", "Edit", "View"]
    after = ["File", "Edit", "View", "New", "Export", "Print"]
    assert local_target(PLAN, after, 0, returning=False, dialog=False, previous=before) == {
        "row": 4, "step": 1, "advance": True,
    }
    # Without the earlier labels the guide stays on the step the user is on.
    assert local_target(PLAN, after, 0, returning=False, dialog=False) == {"row": 0, "step": 0, "advance": True}


def test_look_ahead_ignores_a_next_label_that_was_already_visible():
    rows = ["File", "Export"]
    assert local_target(PLAN, rows, 0, returning=False, dialog=False, previous=rows) == {
        "row": 0, "step": 0, "advance": True,
    }


def test_look_ahead_needs_a_unique_label_and_a_next_step():
    before = ["File"]
    assert local_target(PLAN, ["File", "Export", "Export"], 0, returning=False, dialog=False, previous=before) == {
        "row": 0, "step": 0, "advance": True,
    }
    assert local_target(PLAN, ["Save", "Done"], 2, returning=False, dialog=False, previous=["Done"]) == {
        "row": 0, "step": 2, "advance": True,
    }


def test_look_ahead_is_off_while_returning():
    before = ["Save"]
    after = ["Save", "Export"]
    assert local_target(PLAN, after, 0, returning=True, dialog=False, previous=before) == {}


@pytest.mark.parametrize(("reply", "expected"), [
    ('{"row": 2, "advance": true}', {"row": 2, "step": 1, "advance": True}),
    ('{"row": 0, "advance": false}', {"row": 0, "step": 1, "advance": False}),
    ('{"row": null, "advance": false}', {}),
    ('{"row": 3, "advance": true}', {}),
    ('{"row": -1, "advance": true}', {}),
    ('{"row": true, "advance": true}', {}),
    ('{"row": 1, "advance": "yes"}', {}),
    ('[1, true]', {}),
    ("not json", {}),
    (None, {}),
])
def test_model_target_accepts_only_a_row_in_the_latest_capture(reply, expected):
    assert model_target(reply, row_count=3, step=1) == expected


def test_execute_tool_rejects_an_invalid_plan():
    assert json.loads(screen_guide.execute_tool({"steps": []}))["status"] == "invalid_plan"


@pytest.mark.parametrize(("response", "status"), [
    ({"status": "started"}, "started"),
    ({"status": "cancelled"}, "cancelled"),
    ({"status": "unavailable"}, "unavailable"),
    ({"status": "requested"}, "unavailable"),
    ({}, "unavailable"),
    (None, "unavailable"),
])
def test_tool_outcome_only_reports_known_decisions(response, status):
    outcome = screen_guide.tool_outcome(response)
    assert outcome["status"] == status
    assert outcome["message"]


def test_execute_tool_passes_the_named_app_to_the_guide():
    steps = [{"instruction": "Click File", "labels": ["File", "檔案"]}]

    named = json.loads(screen_guide.execute_tool({"app": "  Paint.NET ", "steps": steps}))
    unnamed = json.loads(screen_guide.execute_tool({"app": 7, "steps": steps}))

    assert named["_openwand_ui_request"] == {"action": screen_guide.TOOL_NAME, "steps": steps, "app": "Paint.NET"}
    assert "app" not in unnamed["_openwand_ui_request"]


def test_app_not_found_lists_the_open_apps_for_the_model():
    outcome = screen_guide.tool_outcome({
        "status": screen_guide.APP_NOT_FOUND, "open_apps": ["*未命名 - Paint.NET 5.1.12", "", 3, "Claude"],
    })

    assert outcome["status"] == screen_guide.APP_NOT_FOUND
    assert outcome["open_apps"] == ["*未命名 - Paint.NET 5.1.12", "Claude"]
    assert "open_apps" not in screen_guide.tool_outcome({"status": "started"})


def test_open_programs_become_the_choices_for_app():
    schema = {"type": "object", "properties": {"app": {"type": "string"}, "steps": {"type": "array"}}}

    description, chosen = screen_guide.with_open_apps(
        "Show a guide.", schema, ["paintdotnet", "Discord", "PAINTDOTNET", "", 3],
    )

    assert chosen["properties"]["app"]["enum"] == ["paintdotnet", "Discord"]
    assert description.endswith("Open programs now: paintdotnet, Discord.")
    assert "enum" not in schema["properties"]["app"]  # the shared schema is left alone
    assert screen_guide.with_open_apps("Show a guide.", schema, []) == ("Show a guide.", schema)


class _GuideRegistry:
    def execute(self, name, inputs):  # noqa: ANN001
        assert name == screen_guide.TOOL_NAME
        return screen_guide.execute_tool(inputs)


def _run_guide_tool(monkeypatch, callback):
    from core.llm_clients import client

    monkeypatch.setattr(client, "_TOOL_REGISTRY", _GuideRegistry())
    client.set_live_model_tool_ui_callback(callback)
    try:
        return json.loads(client._execute_model_tool(
            screen_guide.TOOL_NAME, {"steps": PLAN}, allowed_tools=[screen_guide.TOOL_NAME],
        ))
    finally:
        client.set_live_model_tool_ui_callback(None)


@pytest.mark.parametrize("status", ["started", "cancelled", "unavailable"])
def test_tool_result_reports_the_users_decision(monkeypatch, status):
    requests = []

    def decide(request):
        requests.append(request)
        return {"status": status}

    result = _run_guide_tool(monkeypatch, decide)

    assert requests == [{"action": screen_guide.TOOL_NAME, "steps": PLAN}]
    assert result["status"] == status
    assert "_openwand_ui_request" not in result
    if status != "started":
        assert "Do not say a guide started" in result["message"]


def test_tool_result_never_claims_a_guide_without_a_live_ui(monkeypatch):
    assert _run_guide_tool(monkeypatch, None)["status"] == "unavailable"

    def broken(_request):
        raise RuntimeError("UI went away")

    assert _run_guide_tool(monkeypatch, broken)["status"] == "unavailable"


@pytest.mark.usefixtures("isolated_default_profile")
def test_screen_guide_warning_setting_defaults_on_persists_and_reloads(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("# test settings\n", encoding="utf-8")
    monkeypatch.setattr(config, "_ENV_FILE", env_file)
    monkeypatch.setattr(config, "_LOADED_DOTENV_KEYS", set())
    # Record the variable so monkeypatch removes it again after reload sets it.
    monkeypatch.setenv("SCREEN_GUIDE_WARNING", "True")
    monkeypatch.delenv("SCREEN_GUIDE_WARNING")
    config.reload()
    assert config.SCREEN_GUIDE_WARNING is True

    assert config.set_screen_guide_warning(False) is False
    assert config.SCREEN_GUIDE_WARNING is False
    assert "SCREEN_GUIDE_WARNING=False" in env_file.read_text(encoding="utf-8")
    config.reload()
    assert config.SCREEN_GUIDE_WARNING is False

    config.set_screen_guide_warning(True)
    config.reload()
    assert config.SCREEN_GUIDE_WARNING is True
    assert env_file.read_text(encoding="utf-8").count("SCREEN_GUIDE_WARNING=") == 1


windows_qt = pytest.mark.skipif(sys.platform != "win32", reason="the screen guide UI is Windows-only")


@pytest.fixture
def qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    return widgets.QApplication.instance() or widgets.QApplication(sys.argv)


@windows_qt
@pytest.mark.parametrize(("button", "choice"), [
    ("cancel_button", "cancel"),
    ("continue_button", "continue"),
    ("never_button", "never"),
])
def test_permission_prompt_names_the_app_and_returns_each_choice(qt_app, button, choice):
    from PySide6.QtWidgets import QLabel

    from ui.screen_guide import ScreenGuideWarning

    dialog = ScreenGuideWarning("Untitled - Notepad")
    try:
        assert dialog.objectName() == "screenGuideWarning"
        assert dialog.windowTitle() == "Screen guide permission"
        labels = {label.objectName(): label for label in dialog.findChildren(QLabel)}
        assert labels["screenGuideWarningApp"].text() == "OpenWand wants to guide you in Untitled - Notepad"
        assert labels["screenGuideWarningPermission"].text() == (
            "See your Untitled - Notepad window while the guide is open"
        )
        assert not labels["screenGuideWarningIcon"].pixmap().isNull()
        assert labels["screenGuideWarningDetail"].text() == (
            "OpenWand reads the window's text on this computer to find each button, and you do every click. "
            "If it can't find a button, it may send that text (never the picture) to your AI model."
        )
        buttons = [dialog.cancel_button, dialog.continue_button, dialog.never_button]
        assert [button.text() for button in buttons] == ["Don't allow", "Allow this time", "Always allow"]
        assert [button.accessibleName() for button in buttons] == ["Don't allow", "Allow this time", "Always allow"]
        assert dialog.continue_button.isDefault()

        getattr(dialog, button).click()

        assert dialog.choice == choice
    finally:
        dialog.deleteLater()


@windows_qt
def test_permission_prompt_for_an_untitled_window_uses_whole_sentences(qt_app):
    from PySide6.QtWidgets import QLabel

    from ui.screen_guide import ScreenGuideWarning

    dialog = ScreenGuideWarning("")
    try:
        labels = {label.objectName(): label.text() for label in dialog.findChildren(QLabel)}
        assert labels["screenGuideWarningApp"] == "OpenWand wants to guide you in this app"
        assert labels["screenGuideWarningPermission"] == "See this app's window while the guide is open"
    finally:
        dialog.deleteLater()


@windows_qt
def test_closing_the_permission_prompt_does_not_allow(qt_app):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from ui.screen_guide import ScreenGuideWarning

    for close in (lambda dialog: dialog.reject(), lambda dialog: QTest.keyClick(dialog, Qt.Key.Key_Escape)):
        dialog = ScreenGuideWarning("Settings")
        try:
            dialog.choice = "unset"
            close(dialog)
            assert dialog.choice == "cancel"
        finally:
            dialog.deleteLater()


@windows_qt
@pytest.mark.parametrize("close", [
    lambda dialog: dialog.continue_button.click(),
    lambda dialog: dialog.never_button.click(),
    lambda dialog: dialog.cancel_button.click(),
    lambda dialog: dialog.close(),
], ids=["allow", "always-allow", "dont-allow", "close"])
def test_the_permission_prompt_leaves_the_screen_without_a_fade(qt_app, monkeypatch, close):
    import ui.screen_guide as module

    dialog = module.ScreenGuideWarning("Notepad")
    calls = []
    monkeypatch.setattr(module, "skip_fade_out", lambda hwnd: calls.append((hwnd, dialog.isVisible())))
    try:
        dialog.show()
        hwnd = int(dialog.winId())
        close(dialog)

        # Asked for while the prompt was still up: once it is hidden the fade has started.
        assert calls == [(hwnd, True)]
        assert not dialog.isVisible()
    finally:
        dialog.deleteLater()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows window transitions")
def test_windows_accepts_turning_a_windows_fade_off():
    import ctypes
    from ctypes import wintypes

    from core.platform.windows_screen_guide import skip_fade_out

    user = ctypes.WinDLL("user32", use_last_error=True)
    user.CreateWindowExW.argtypes = (
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    )
    user.CreateWindowExW.restype = wintypes.HWND
    user.DestroyWindow.argtypes = (wintypes.HWND,)
    hwnd = user.CreateWindowExW(0, "STATIC", "never shown", 0x00C00000, 0, 0, 100, 100, None, None, None, None)
    assert hwnd
    try:
        assert skip_fade_out(hwnd) is True
    finally:
        user.DestroyWindow(hwnd)
    assert skip_fade_out(hwnd) is False


class _FakeTarget:
    """An app window the test switches between active and not active.

    It has no way to be brought forward, like an app Windows won't activate:
    the guide then asks the user to click it.
    """

    def __init__(self, name="Untitled - Notepad", *, active=False, blocked=False):
        self.name = name
        self.active = active
        self.blocked = blocked
        self.closed = False

    def alive(self):
        return not self.closed

    def box(self):
        return (100, 100, 700, 500)

    def surface(self):
        from core.platform.windows_screen_guide import Surface

        return Surface(1, self.box(), False) if self.active else None

    def mouse(self):
        return False, (0, 0)

    def secondary_down(self):
        return False

    def key_down(self, _code):
        return False

    def capture_blocked(self, _surface):
        return self.blocked

    def covered_areas(self, _surface):
        return []


@pytest.fixture
def guide(qt_app):
    from ui.screen_guide import ScreenGuide

    guide = ScreenGuide(lambda *_args: None)
    guide.clicks.start = lambda: False
    # No real captures: the tests only follow the guide's own state.
    guide.capture_timer.timeout.disconnect()
    shown: list[str] = []
    show_status = guide._show_status

    def record(status, box=None):
        shown.append(status)
        show_status(status, box)

    guide._show_status = record
    guide.shown = shown
    yield guide
    guide.close()


@windows_qt
def test_guide_starts_with_the_plan_when_the_app_is_already_active(guide):
    target = _FakeTarget(active=True)

    assert guide.start(target, PLAN, lambda: None)

    assert guide.shown == ["Looking for the next step…"]
    assert not guide.focus_step and guide.step == 0


class _ForwardTarget(_FakeTarget):
    """An app the guide can bring to the front itself."""

    def bring_forward(self):
        self.active = True
        return True


@windows_qt
def test_guide_brings_the_app_forward_and_shows_the_whole_plan(guide):
    target = _ForwardTarget(active=False)

    assert guide.start(target, PLAN, lambda: None)

    # No click on the app needed: the guide activated it and went straight to the plan.
    assert guide.shown == ["Looking for the next step…"]
    assert not guide.focus_step and not guide.paused
    assert guide.plan.text().splitlines() == [
        "▶ 1. Open the File menu", "   2. Choose Export", "   3. Save the PDF",
    ]
    guide.step = 1
    guide._show_status("")
    assert guide.plan.text().splitlines()[:2] == ["✓ 1. Open the File menu", "▶ 2. Choose Export"]


@windows_qt
@pytest.mark.parametrize(("name", "text"), [
    ("Untitled - Notepad", "Click the Untitled - Notepad window or its taskbar button to start."),
    ("", "Click this app's window or its taskbar button to start."),
])
def test_guide_asks_for_a_click_instead_of_pulling_the_app_forward(guide, name, text):
    from PySide6.QtTest import QTest

    target = _FakeTarget(name, active=False)

    assert guide.start(target, PLAN, lambda: None)
    QTest.qWait(300)

    assert guide.status.text() == text and guide.status.accessibleName() == text
    assert guide.next.isHidden() and not guide.previous.isEnabled()
    # Nothing is read until the app is active.
    assert not guide.capture_timer.isActive() and guide.pending is None

    target.active = True
    guide._tick()

    assert guide.status.text() == "Looking for the next step…"
    assert not guide.next.isHidden()
    # The click step is not one of the plan's steps.
    assert guide.step == 0 and not guide.focus_step and not guide.paused


@windows_qt
def test_guide_skips_the_click_step_when_windows_activates_the_app(guide):
    from PySide6.QtTest import QTest

    target = _FakeTarget(active=False)

    assert guide.start(target, PLAN, lambda: None)
    # Windows activates the app right after Chat hides.
    target.active = True
    QTest.qWait(300)

    assert not any("taskbar button" in text for text in guide.shown)
    assert guide.status.text() == "Looking for the next step…"


def _in_review(guide, target):
    """Start a guide on an active app and open a privacy review for its current capture."""
    assert guide.start(target, PLAN, lambda: None)
    guide.capture_timer.stop()
    guide.token = "capture-1"
    assert guide.begin_review("capture-1")
    assert guide.dock.isHidden()


@windows_qt
def test_after_a_review_the_guide_carries_on_when_the_app_is_still_active(guide):
    target = _FakeTarget(active=True)
    _in_review(guide, target)

    assert guide.end_review() is True

    assert guide.target is target and not guide.paused
    assert guide.status.text() == "Looking for the next step…"
    assert guide.token == "capture-1"  # the reviewed text may still be sent


@windows_qt
def test_after_a_review_the_guide_pauses_instead_of_pulling_the_app_forward(guide):
    target = _FakeTarget(active=True)
    _in_review(guide, target)
    # Closing the review dialog left another window in front.
    target.active = False

    assert guide.end_review() is False

    assert guide.target is target and guide.paused
    assert guide.status.text() == "Paused. Go back to Untitled - Notepad to continue."
    assert guide.token == "" and not guide.capture_timer.isActive()

    target.active = True
    guide._tick()

    assert not guide.paused and guide.capture_timer.isActive()
    assert guide.status.text() == "Looking for the next step…"


@windows_qt
def test_after_a_review_the_guide_ends_when_the_app_window_is_gone(guide):
    target = _FakeTarget(active=True)
    _in_review(guide, target)
    target.active = False
    target.closed = True

    assert guide.end_review() is False

    assert guide.target is None


@windows_qt
@pytest.mark.parametrize("active", [True, False], ids=["app-active", "app-not-active"])
def test_a_cancelled_review_ends_the_guide_whichever_window_is_in_front(guide, active):
    target = _FakeTarget(active=True)
    _in_review(guide, target)
    target.active = active
    sent: list[tuple] = []
    guide.emit = lambda *args: sent.append(args)

    assert guide.end_review(cancelled=True) is False

    assert guide.target is None
    assert not any(name == "ui.screen_guide.cancel" for name, *_ in sent)


@windows_qt
@pytest.mark.parametrize(("answer", "active", "returned", "ended"), [
    ({"approved": True, "decision": "redacted"}, True, {"approved": True, "decision": "redacted"}, False),
    ({"approved": True, "decision": "redacted"}, False, {"decision": "cancel"}, False),
    ({"approved": False, "decision": "cancel"}, True, {"decision": "cancel"}, True),
    ({"approved": False, "decision": "cancel"}, False, {"decision": "cancel"}, True),
], ids=["send-active", "send-not-active", "cancel-active", "cancel-not-active"])
def test_ui_host_review_answers_and_ends_or_pauses_the_guide(guide, answer, active, returned, ended):
    import types

    from runtime.workers.ui_host import QtProtocolHost

    target = _FakeTarget(active=True)
    _in_review(guide, target)
    guide.reviewing = False  # the host opens the review itself
    target.active = True

    def review(**_params):
        target.active = active  # where the foreground is once the review dialog closes
        return dict(answer)

    host = types.SimpleNamespace(_screen_guide=guide, _privacy_review_request=review)

    assert QtProtocolHost._screen_guide_request(host, "review", {"token": "capture-1"}) == returned
    assert (guide.target is None) is ended
    assert guide.paused is (not ended and not active)


@windows_qt
@pytest.mark.parametrize(("covered", "status"), [
    (False, "Couldn’t find the next step."),
    (True, "Couldn't find the next step. Another window may be covering it."),
])
def test_not_found_mentions_a_covering_window_only_when_one_was_blanked(guide, covered, status):
    target = _FakeTarget(active=True)
    guide.start(target, PLAN, lambda: None)
    guide.token = "scan"
    guide.capture_covered = covered

    guide.result("scan", {"row": None, "step": 0})

    assert guide.status.text() == status


def _capture_once(guide, target):
    """What the capture timer would do: read the window and let the text reader finish."""
    guide.capture_timer.stop()
    guide._read_pixels(target, guide.surface)
    if guide.pending is not None:
        guide.pending[1].result(timeout=5)
        guide._poll_ocr()
    return guide.status.text(), guide.capture_timer.isActive()


@windows_qt
@pytest.mark.parametrize(("name", "status"), [
    ("Untitled - Notepad", "Untitled - Notepad doesn't allow OpenWand to read its window."),
    ("", "This app doesn't allow OpenWand to read its window."),
])
def test_blocked_only_when_the_apps_display_affinity_says_so(guide, monkeypatch, name, status):
    import ui.screen_guide as module

    target = _FakeTarget(name, active=True, blocked=True)
    guide.start(target, PLAN, lambda: None)

    def grab(*_args):
        raise AssertionError("a window that excludes itself from capture is not captured")

    monkeypatch.setattr(module, "grab", grab)

    assert _capture_once(guide, target) == (status, False)


@windows_qt
@pytest.mark.parametrize("pixel", [b"\x00\x00\x00\xff", b"\xff\xff\xff\xff"], ids=["black", "white"])
def test_blank_pictures_are_retried_for_about_two_seconds_then_not_found(guide, monkeypatch, pixel):
    import ui.screen_guide as module
    from core.platform.windows_screen_guide import Frame

    target = _FakeTarget(active=True)
    guide.start(target, PLAN, lambda: None)
    blank = Frame(pixel * 64, (8, 8), (100, 100), (1.0, 1.0))
    monkeypatch.setattr(module, "grab", lambda _surface, _covered=(): blank)
    monkeypatch.setattr(guide.ocr, "recognize", lambda _frame, english=True: [])

    results = [_capture_once(guide, target) for _ in range(module._EMPTY_RETRIES + 1)]

    assert results[:-1] == [("Looking for the next step…", True)] * module._EMPTY_RETRIES
    assert module._EMPTY_RETRIES * module._EMPTY_RETRY_MS == 2000
    assert results[-1] == ("Couldn’t find the next step.", False)
    assert not any("allow OpenWand" in text for text, _ in results)


@windows_qt
def test_click_area_covers_button_padding_or_the_real_control(qt_app):
    from ui.screen_guide import click_area

    label = (100, 200, 140, 216)
    left, top, right, bottom = click_area(label, None)
    assert left <= 100 - 12 and right >= 140 + 12
    assert top <= 200 - 7 and bottom >= 216 + 7
    assert click_area(label, (80, 190, 170, 230)) == (80, 190, 170, 230)


# --- The reader runs inside ui_host ---

_READ_LIKE_UI_HOST = """
import os, sys, threading, time

# ui_host's protocol thread spends its life blocked in this read. While it is, loading a
# native module that touches stdin as it starts (numpy's OpenBLAS does) never returns,
# and it holds Windows' loader lock: the whole UI freezes.
threading.Thread(target=lambda: os.read(0, 1), daemon=True).start()
time.sleep(0.5)

from PySide6.QtWidgets import QApplication
app = QApplication([])

import mss
from PIL import Image, ImageDraw

from core.platform import windows_ocr
from core.platform.windows_screen_guide import Surface, grab
from ui.screen_guide import ScreenGuide

class Shot:
    def __init__(self, region):
        image = Image.new("RGB", (region["width"], region["height"]), "white")
        ImageDraw.Draw(image).text((40, 40), "7  C  Export", fill="black")
        self.size, self.bgra = image.size, image.convert("RGBA").tobytes("raw", "BGRA")

class Screen:
    monitors = [{"left": 0, "top": 0, "width": 6000, "height": 1000}]
    __enter__ = lambda self: self
    __exit__ = lambda self, *_exc: False
    grab = lambda self, region: Shot(region)

mss.MSS = Screen

class Engine:
    read = lambda self, pixels, size: [[("Export", 10, 10, 50, 14)]]
    release = lambda self: None

guide = ScreenGuide(lambda *_args: None)
try:
    guide.executor.submit(guide.ocr.prewarm).result()
except Exception:  # not Windows, or no Windows OCR language
    windows_ocr.load_engines = lambda: (Engine(), None)
# A plain read, one with a covered part, and one large enough to be scaled down.
for box, covered in (((0, 0, 400, 200), []), ((0, 0, 400, 200), [(0, 0, 20, 20)]), ((0, 0, 5000, 200), [])):
    frame = grab(Surface(1, box, False), covered)
    guide.executor.submit(guide.ocr.recognize, frame, english=True).result()
heavy = {"numpy", "scipy", "pandas", "torch", "cv2", "onnxruntime"} & set(sys.modules)
print("heavy:", sorted(heavy), flush=True)
os._exit(0)
"""


def test_reading_a_window_loads_no_heavy_native_module_and_never_waits_on_stdin():
    import subprocess

    child = subprocess.Popen(
        [sys.executable, "-c", _READ_LIKE_UI_HOST],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
    )
    try:
        # Not communicate(): it would close stdin and end the blocked read.
        child.wait(timeout=90)
        assert (child.stdout.read().strip(), child.returncode) == ("heavy: []", 0), child.stderr.read()
    finally:
        child.kill()
        child.wait()
        for pipe in (child.stdin, child.stdout, child.stderr):
            pipe.close()
