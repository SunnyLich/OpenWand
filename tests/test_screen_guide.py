"""Screen guide plan parsing, label matching, truthful tool results, and its setting."""
from __future__ import annotations

import json
import os
import sys

import pytest

import config
from core import screen_guide
from core.screen_guide import label_key, local_target, question_context, read_plan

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
    assert local_target(PLAN, rows, 0, dialog=False) == {"row": 1, "step": 0, "advance": True}


def test_local_target_uses_alternatives_but_only_the_current_step_going_forward():
    rows = ["Export as", "Print"]
    assert local_target(PLAN, rows, 1, dialog=False) == {"row": 0, "step": 1, "advance": True}
    # Going forward, an earlier step's label is not a local answer; the model decides.
    assert local_target(PLAN, ["File", "View"], 1, dialog=False) == {}


def test_local_target_leaves_duplicate_or_missing_labels_to_the_model():
    assert local_target(PLAN, ["File", "file"], 0, dialog=False) == {}
    assert local_target(PLAN, ["Home", "View"], 0, dialog=False) == {}


@pytest.mark.parametrize("on_screen", [
    "Export as…", "Export as...", "Export As", "ExportAs", "&Export as", "Export as:",
    "Export as...  Ctrl+Shift+E", "Export as F12", "Export as... Strg+E", "Exp0rt as", "✓ Export as",
])
def test_local_target_matches_a_label_however_the_app_writes_it(on_screen):
    """The plan is written before the app is seen: dots, case, spacing, shortcuts and reading slips must not need a model."""
    assert local_target(PLAN, ["Print", on_screen], 1, dialog=False) == {
        "row": 1, "step": 1, "advance": True,
    }


@pytest.mark.parametrize("on_screen", ["Export as PDF", "Re-export", "Export all layers", "Exporter"])
def test_local_target_never_takes_a_longer_label_for_a_shorter_one(on_screen):
    assert local_target(PLAN, ["Print", on_screen], 1, dialog=False) == {}


def test_match_keys_go_from_exact_to_forgiving():
    assert screen_guide.match_keys("Save &As…  Ctrl+Shift+S")[1:] == ("save as", "saveas", "saveas")
    assert screen_guide.match_keys("Fi1e")[3] == screen_guide.match_keys("File")[3]
    assert screen_guide.match_keys("Forrnat")[3] == screen_guide.match_keys("Format")[3]
    # An exact match wins over a forgiving one, so "Save As" on screen is not taken for "SaveAs" elsewhere.
    assert local_target([{"instruction": "Save", "labels": ["Save As"]}], ["SaveAs", "Save As"], 0,
                        dialog=False) == {"row": 1, "step": 0, "advance": True}


def test_local_target_settles_a_repeated_label_by_where_it_is():
    """ "File" in the menu bar and again in the document: the menu bar's is on top. Without positions, the model decides."""
    rows = ["File", "Edit", "File"]
    boxes = [(10, 400, 40, 416), (60, 30, 90, 46), (10, 30, 40, 46)]
    assert local_target(PLAN, rows, 0, dialog=False) == {}
    assert local_target(PLAN, rows, 0, dialog=False, boxes=boxes) == {
        "row": 2, "step": 0, "advance": True,
    }
    # In a dialog the buttons are along the bottom; the same word above is a title or a field.
    rows, boxes = ["Save", "File name", "Save"], [(10, 5, 50, 20), (10, 60, 90, 76), (300, 200, 340, 216)]
    assert local_target(PLAN, rows, 2, dialog=True, boxes=boxes) == {
        "row": 2, "step": 2, "advance": True,
    }


def test_local_target_points_back_at_the_menu_when_the_steps_item_has_gone():
    """The user clicked elsewhere and the File menu closed: reopen it, with no model asked."""
    before, after = ["File", "Edit", "Export as"], ["File", "Edit"]
    assert local_target(PLAN, after, 1, dialog=False, previous=before) == {
        "row": 0, "step": 1, "advance": False,
    }
    # Nothing says the item was ever there: that is for the model.
    assert local_target(PLAN, after, 1, dialog=False, previous=after) == {}


def test_find_label_is_as_forgiving_as_a_plans_label():
    assert screen_guide.find_label(["Print", "Export as...  Ctrl+E"], "Export as") == 1
    assert screen_guide.find_label(["Print"], "Export as") is None
    assert screen_guide.find_label(["File", "File"], "File") is None
    assert screen_guide.find_label(["File", "File"], "File", boxes=[(0, 90, 9, 99), (0, 10, 9, 19)]) == 1


def test_look_ahead_moves_on_when_the_next_label_newly_appears():
    """A click on a button's edge opened the menu; the next step is now visible."""
    before = ["File", "Edit", "View"]
    after = ["File", "Edit", "View", "New", "Export", "Print"]
    assert local_target(PLAN, after, 0, dialog=False, previous=before) == {
        "row": 4, "step": 1, "advance": True,
    }
    # Without the earlier labels the guide stays on the step the user is on.
    assert local_target(PLAN, after, 0, dialog=False) == {"row": 0, "step": 0, "advance": True}


def test_look_ahead_ignores_a_next_label_that_was_already_visible():
    rows = ["File", "Export"]
    assert local_target(PLAN, rows, 0, dialog=False, previous=rows) == {
        "row": 0, "step": 0, "advance": True,
    }


def test_look_ahead_does_not_skip_a_step_that_has_only_just_appeared():
    """A dialog opened with both the choice and its Finish button: the choice comes first."""
    chart = [
        {"instruction": "Choose Chart", "labels": ["Chart"]},
        {"instruction": "Pick a bar chart", "labels": ["Bar"]},
        {"instruction": "Click Finish", "labels": ["Finish"]},
    ]
    menu = ["Image", "Chart", "Shape"]
    wizard = ["Chart Wizard", "Column", "Bar", "Pie", "Finish", "Cancel"]
    assert local_target(chart, wizard, 1, dialog=True, previous=menu) == {"row": 2, "step": 1, "advance": True}
    # A step that can't be read is still passed when the next one appears.
    assert local_target(chart, ["Chart Wizard", "Finish"], 1, dialog=True, previous=menu) == {
        "row": 1, "step": 2, "advance": True,
    }


def test_look_ahead_needs_a_unique_label_and_a_next_step():
    before = ["File"]
    assert local_target(PLAN, ["File", "Export", "Export"], 0, dialog=False, previous=before) == {
        "row": 0, "step": 0, "advance": True,
    }
    assert local_target(PLAN, ["Save", "Done"], 2, dialog=False, previous=["Done"]) == {
        "row": 0, "step": 2, "advance": True,
    }


def test_the_question_to_the_ai_has_the_plan_the_step_and_the_window_text():
    context = question_context("find", PLAN, 1, ["Archivo", "  Exportar  ", "", 7], dialog=False)

    assert context.startswith("[Screen guide]")
    assert "the user is on step 2" in context
    assert "1. Open the File menu (labels: File)" in context
    assert "Text read from the app's window just now" in context
    assert "\nArchivo\nExportar\n" in context
    assert "with the steps from step 2 on" in context
    assert "exactly as they appear" in context


def test_a_replan_question_asks_for_a_whole_new_plan_from_a_dialog():
    context = question_context("replan", PLAN, 0, [], dialog=True)

    assert "No text could be read from the dialog in front." in context
    assert "a new plan from the screen as it is now" in context


@pytest.mark.parametrize("status", ["updated", "ended"])
def test_the_ai_is_told_whether_its_new_steps_reached_a_running_guide(status):
    outcome = screen_guide.tool_outcome({"status": status})

    assert outcome["status"] == status
    assert ("now uses these steps" in outcome["message"]) is (status == "updated")


def test_execute_tool_rejects_an_invalid_plan():
    assert json.loads(screen_guide.execute_tool({"steps": []}))["status"] == "invalid_plan"


@pytest.mark.parametrize(("language", "noted"), [("zh-TW", True), ("fr-FR", True), ("en-US", False), ("", False)])
def test_the_ai_is_told_the_display_language_for_the_labels_it_guesses(language, noted):
    note = screen_guide.language_note(language)

    assert bool(note) is noted
    if noted:
        assert f"display language is {language}" in note and "English label as an alternative" in note
        assert "in the language the user writes in, until the tool's result says what the app shows" in note


@pytest.mark.parametrize(("steps", "problem"), [
    ([], "at least one step"),
    ([{"instruction": "Click", "labels": ["A"]}] * 9, "Too many steps: 9"),
    (["Save"], "Step 1 must be an object"),
    ([{"instruction": "Open File", "labels": ["File"]}, {"instruction": "x" * 121, "labels": ["Save"]}],
     "Step 2's instruction is longer than 120"),
    ([{"instruction": "Open File", "labels": []}], "Step 1 has no labels"),
    ([{"instruction": "Open File", "labels": ["a", "b", "c", "d", "e", "f"]}], "more than 5 labels"),
    ([{"instruction": "Open File", "labels": ["y" * 61]}], "label longer than 60"),
    ([{"instruction": "Open File", "labels": ["…"]}], "label with no text"),
])
def test_an_invalid_plan_says_which_step_is_wrong_and_why(steps, problem):
    result = json.loads(screen_guide.execute_tool({"steps": steps}))

    assert result["status"] == "invalid_plan"
    assert problem in result["message"]
    assert screen_guide.read_plan(steps) == []


def test_a_reply_that_was_replaced_is_not_reported_as_the_user_cancelling():
    outcome = screen_guide.tool_outcome({"status": "replaced"})

    assert outcome["status"] == "replaced"
    assert "do not say the user cancelled" in outcome["message"]
    # A closed window is only one of the reasons a guide can't start.
    assert "no longer available" not in screen_guide.tool_outcome({"status": "unavailable"})["message"]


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


@pytest.mark.parametrize(("found", "label"), [
    ("Insert", "Insert"), ("插入", "插入"), ("lnsert", "Insert"), ("Format", ""), ("", ""),
])
def test_the_plans_own_label_is_reported_for_what_is_on_screen(found, label):
    assert screen_guide.planned_label(["插入", "Insert"], found) == label


_TWO_LANGUAGES = [
    {"instruction": "Open the Insert menu", "labels": ["插入", "Insert"]},
    {"instruction": "Click Chart", "labels": ["圖表...", "圖表", "Chart...", "Chart"]},
    {"instruction": "Click Finish", "labels": ["完成"]},
]


@pytest.mark.parametrize(("shown", "names"), [
    ("Insert", ["Insert", "Chart...", ""]),
    ("插入", ["插入", "圖表...", "完成"]),
    ("", []), ("Format", []),
])
def test_the_first_step_found_tells_which_language_every_name_is_in(shown, names):
    assert screen_guide.names_on_screen(_TWO_LANGUAGES, shown) == names


def test_the_ai_is_told_the_names_the_app_shows_so_its_reply_uses_them():
    told = screen_guide.tool_outcome({"status": "started", "names": ["Insert", "Chart...", ""]})["message"]

    assert 'step 1 is "Insert", step 2 is "Chart...". If your reply names a control, use exactly that name' in told
    assert "step 3" not in told
    plain = screen_guide.tool_outcome({"status": "started"})["message"]
    assert told.startswith(plain)
    for names in ([], [""], [3], None):
        assert screen_guide.tool_outcome({"status": "started", "names": names})["message"] == plain
    assert "Insert" not in screen_guide.tool_outcome({"status": "cancelled", "names": ["Insert"]})["message"]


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

    assert chosen["properties"]["app"]["enum"] == ["Discord", "paintdotnet"]
    assert description.endswith("Open programs now: Discord, paintdotnet.")
    assert "enum" not in schema["properties"]["app"]  # the shared schema is left alone
    assert screen_guide.with_open_apps("Show a guide.", schema, []) == ("Show a guide.", schema)


def test_the_tool_text_does_not_change_when_the_user_switches_windows():
    schema = {"type": "object", "properties": {"app": {"type": "string"}}}

    # Windows lists the programs most recently used first, so the order changes with every switch.
    before = screen_guide.with_open_apps("Show a guide.", schema, ["chrome", "WINWORD", "notepad"])
    after = screen_guide.with_open_apps("Show a guide.", schema, ["notepad", "chrome", "WINWORD"])

    assert before == after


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
            "If it can't find a button, it sends that text (never the picture) to your AI model in this chat, "
            "and it stays in the chat's history."
        )
        buttons = [dialog.cancel_button, dialog.continue_button, dialog.never_button]
        assert [button.text() for button in buttons] == ["Don't allow", "Allow this time", "Always allow"]
        assert [button.accessibleName() for button in buttons] == ["Don't allow", "Allow this time", "Always allow"]
        # Pressing Enter must not allow: no button is the default.
        assert not any(button.isDefault() or button.autoDefault() for button in buttons)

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
def guide(qt_app, monkeypatch, tmp_path):
    import config
    from ui.screen_guide import ScreenGuide

    # The reply panel saves its layout when it closes, which can be at teardown:
    # never into the real settings file, and always from the default layout.
    monkeypatch.setattr(config, "_ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(config, "SCREEN_GUIDE_REPLY_LAYOUT", "")
    guide = ScreenGuide(lambda *_args: None)
    guide.clicks.start = lambda: False
    # No real captures: the tests only follow the guide's own state.
    guide.capture_timer.timeout.disconnect()
    guide.ask_timer.timeout.disconnect()
    shown: list[str] = []
    show_status = guide._show_status

    def record(status, box=None, **options):
        shown.append(status)
        show_status(status, box, **options)

    guide._show_status = record
    guide.shown = shown
    yield guide
    guide.close()


@windows_qt
def test_guide_starts_with_the_plan_when_the_app_is_already_active(guide):
    target = _FakeTarget(active=True)

    assert guide.start(target, PLAN)

    assert guide.shown == ["Looking for the next step…"]
    assert not guide.focus_step and guide.step == 0


@windows_qt
def test_guide_says_which_of_the_plans_labels_the_app_shows(guide):
    plan = [{"instruction": "Open the Insert menu", "labels": ["插入", "Insert"]}]
    assert guide.first_label() == {"label": "", "reading": False}

    assert guide.start(_FakeTarget(active=True), plan)
    assert guide.first_label() == {"label": "", "reading": True}

    # Windows' text reader took the capital I for a small l: the plan's label is told, not what was read.
    guide.learned[0] = "lnsert"
    assert guide.first_label() == {"label": "Insert", "reading": False}


class _ForwardTarget(_FakeTarget):
    """An app the guide can bring to the front itself."""

    def bring_forward(self):
        self.active = True
        return True


@windows_qt
def test_guide_brings_the_app_forward_and_shows_the_whole_plan(guide):
    target = _ForwardTarget(active=False)

    assert guide.start(target, PLAN)

    # No click on the app needed: the guide activated it and went straight to the plan.
    assert guide.shown == ["Looking for the next step…"]
    assert not guide.focus_step and not guide.paused
    assert guide._plan_text().splitlines() == [
        "▶ 1. Open the File menu", "   2. Choose Export", "   3. Save the PDF",
    ]
    assert [text.text() for _mark, text in guide.plan_labels] == [
        "1. Open the File menu", "2. Choose Export", "3. Save the PDF",
    ]
    guide.step = 1
    guide._show_status("")
    assert guide._plan_text().splitlines()[:2] == ["✓ 1. Open the File menu", "▶ 2. Choose Export"]
    assert [mark.text() for mark, _text in guide.plan_labels] == ["✓", "▸", ""]


@windows_qt
@pytest.mark.parametrize(("name", "text"), [
    ("Untitled - Notepad", "Click the Untitled - Notepad window or its taskbar button to start."),
    ("", "Click this app's window or its taskbar button to start."),
])
def test_guide_asks_for_a_click_instead_of_pulling_the_app_forward(guide, name, text):
    from PySide6.QtTest import QTest

    target = _FakeTarget(name, active=False)

    assert guide.start(target, PLAN)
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

    assert guide.start(target, PLAN)
    # Windows activates the app a moment later.
    target.active = True
    QTest.qWait(300)

    assert not any("taskbar button" in text for text in guide.shown)
    assert guide.status.text() == "Looking for the next step…"


def _in_review(guide, target):
    """Start a guide on an active app and open a privacy review for the text it is sending the AI."""
    assert guide.start(target, PLAN)
    guide.capture_timer.stop()
    guide.token = "capture-1"
    guide.asking = True
    assert guide.begin_review()
    assert guide.dock.isHidden()


@windows_qt
def test_after_a_review_the_guide_carries_on_when_the_app_is_still_active(guide):
    target = _FakeTarget(active=True)
    _in_review(guide, target)

    assert guide.end_review() is True

    assert guide.target is target and not guide.paused
    # The reviewed text goes on to the AI, and the bar says so.
    assert guide.status.text() == "Open the File menu\nAsking AI…"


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
    (False, "Open the File menu"),
    (True, "Open the File menu Another window may be covering it."),
])
def test_not_found_says_what_the_step_is_and_mentions_a_covering_window_only_when_one_was_blanked(
    guide, covered, status,
):
    target = _FakeTarget(active=True)
    guide.start(target, PLAN)
    guide.token = "scan"
    guide.capture_covered = covered

    guide.result("scan", {"row": None, "step": 0})

    assert guide.status.text().split("\n")[0] == status


class _FoundTarget(_FakeTarget):
    """An active app whose controls can be found; it notes where the bar was when asked what covers one."""

    def __init__(self, guide, pointer=(0, 0)):
        super().__init__(active=True)
        self.guide = guide
        self.pointer = pointer
        self.bar_was_on_the_control = None

    def box(self):
        return (0, 0, 800, 800)

    def mouse(self):
        return False, self.pointer

    def accepts_point(self, _surface, x, y):
        from PySide6.QtCore import QPoint

        self.bar_was_on_the_control = self.guide.dock.geometry().contains(QPoint(x, y))
        return not self.bar_was_on_the_control

    def control_box(self, _surface, _label):
        return None


def _find(guide, text, box, *, step=0):
    """Hand the guide one label read from the window and the answer that it is the control for ``step``."""
    from core.platform.windows_screen_guide import Label

    guide.capture_timer.stop()
    guide.token = "found"
    guide.rows = [Label(text, box)]
    guide.result("found", {"row": 0, "step": step, "advance": True})


@windows_qt
def test_the_bar_is_one_small_row_and_the_plan_opens_only_when_asked(guide):
    target = _FoundTarget(guide)
    assert guide.start(target, PLAN)

    # Looking: no line of words, no plan, only the counter showing it is busy.
    assert guide.status.text() == "Looking for the next step…"
    assert guide.notice.isHidden() and guide.plan.isHidden()
    assert guide.count.text() == "1 / 3 … ▾"
    looking = guide.dock.size()

    _find(guide, "File", (300, 300, 340, 316))

    assert guide.notice.isHidden() and guide.plan.isHidden() and guide.count.text() == "1 / 3 ▾"
    # The bar does not change size between looking and showing a step.
    assert guide.dock.size() == looking
    # One row, much smaller than the old bar with its plan list (about 400 x 130), even with
    # every button named in words. (Fonts in the test run are larger than on a desktop.)
    assert guide.dock.height() <= 40 and guide.dock.width() <= 520
    assert [guide.previous.text(), guide.next.text()] == ["Previous", "Skip"]
    assert guide.next.accessibleName() == "Skip this step" and guide.next.isEnabled()
    assert guide.count.accessibleName() == "Step 1 of 3"

    guide.count.click()
    assert not guide.plan.isHidden() and guide.count.text() == "1 / 3 ▴"
    assert guide.dock.height() > looking.height()
    guide.count.click()
    assert guide.plan.isHidden() and guide.dock.size() == looking


@windows_qt
def test_the_bar_moves_off_the_control_before_asking_what_covers_it(guide):
    target = _FoundTarget(guide)
    assert guide.start(target, PLAN)
    bar = guide.dock.geometry()
    # The control is right under the bar at the bottom centre of the screen.
    control = (bar.center().x() - 20, bar.center().y() - 8, bar.center().x() + 20, bar.center().y() + 8)

    _find(guide, "File", control)

    assert target.bar_was_on_the_control is False
    assert guide.box is not None and guide.status.text() == ""
    assert guide.dock_top and not guide.dock.geometry().intersects(bar)
    # It stays at the top for the next lookup instead of hopping back down.
    guide._scan()
    assert guide.dock_top


@windows_qt
def test_a_step_that_cannot_be_found_counts_down_to_looking_again_then_offers_retry(guide):
    """The bar says what the step is and when the guide will look again: 5 s, then 10 s, three times."""
    target = _FoundTarget(guide)
    assert guide.start(target, PLAN)
    for wait in (5, 10, 10):
        guide.capture_timer.stop()
        guide.token = "scan"
        guide.result("scan", {"row": None, "step": 0})
        assert guide.status.text() == f"Open the File menu\nAsking AI in {wait} s"
        # Retry is there all along, to look at once instead of waiting.
        assert not guide.notice.isHidden() and not guide.retry.isHidden() and guide.box is None
        assert guide.ask_timer.isActive() and guide.ask_timer.interval() == 1000
        for left in range(wait - 1, 0, -1):
            guide._count_down()
            assert guide.status.text() == f"Open the File menu\nAsking AI in {left} s"
        guide._count_down()
        # Time is up: the guide is looking, and may ask a model again.
        assert not guide.ask_timer.isActive()
        assert guide.status.text() == "Open the File menu\nAsking AI…"
        assert guide.ask_again and guide.capture_timer.isActive()

    # Still nothing: it stops looking on its own and says how to look again.
    guide.capture_timer.stop()
    guide.token = "scan"
    guide.result("scan", {"row": None, "step": 0})
    assert not guide.ask_timer.isActive()
    assert guide.status.text() == "Open the File menu\nPress Retry to ask AI again."
    assert not guide.retry.isHidden() and guide.next.isEnabled()

    guide.retry.click()
    assert guide.auto_asks == 0
    assert guide.step == 0 and guide.capture_timer.isActive()
    assert guide.notice.isHidden()

    guide.capture_timer.stop()
    guide.next.click()
    assert guide.step == 1 and guide.capture_timer.isActive()
    assert guide.count.text() == "2 / 3 … ▾"


@windows_qt
def test_the_last_click_says_done_before_the_guide_leaves(guide, monkeypatch):
    from PySide6.QtTest import QTest

    import ui.screen_guide as module

    monkeypatch.setattr(module, "_DONE_MS", 60)
    ended = []
    guide.ended = lambda: ended.append(True)
    target = _FoundTarget(guide)
    assert guide.start(target, PLAN)
    guide.step = 2
    _find(guide, "Save", (300, 300, 340, 316), step=2)

    guide._advance()

    assert guide.done and guide.target is target and ended == []
    assert guide.status.text() == "Done" and not guide.notice.isHidden()
    assert guide.count.text() == "✓" and guide.count.accessibleName() == "Done"
    assert not guide.next.isEnabled() and not guide.previous.isEnabled() and guide.retry.isHidden()
    assert guide._plan_text().splitlines() == ["✓ 1. Open the File menu", "✓ 2. Choose Export", "✓ 3. Save the PDF"]

    QTest.qWait(200)

    assert guide.target is None and not guide.done and guide.dock.isHidden() and ended == [True]


@windows_qt
def test_skipping_the_last_step_ends_the_guide_without_saying_done(guide):
    target = _FoundTarget(guide)
    assert guide.start(target, PLAN)
    guide.step = 2

    guide.next.click()

    assert guide.target is None and "Done" not in guide.shown


@windows_qt
@pytest.mark.parametrize(("pointer", "rescans"), [((400, 400), True), ((5000, 400), False)], ids=["over-app", "elsewhere"])
def test_scrolling_the_app_reads_the_window_again_without_moving_on(guide, pointer, rescans):
    import ui.screen_guide as module

    target = _FoundTarget(guide, pointer)
    assert guide.start(target, PLAN)
    _find(guide, "File", (300, 300, 340, 316))
    assert guide.box is not None
    guide.seen = ["File"]
    guide.clicks.take_wheel = lambda: True

    guide._tick()

    assert (guide.box is None) is rescans
    assert guide.capture_timer.isActive() is rescans
    if rescans:
        assert guide.capture_timer.interval() == module._SCROLL_SETTLE_MS
        # Scrolling is not doing a step: a label that scrolls into view must not count as progress.
        assert not guide.look_ahead and guide.step == 0


@windows_qt
def test_arrow_and_page_keys_count_as_input_that_can_change_the_window():
    import ui.screen_guide as module

    assert {0x09, 0x0D, 0x12, 0x1B, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28} <= set(module._RESCAN_KEYS)


@windows_qt
def test_an_unanswered_permission_prompt_closes_itself_as_dont_allow(qt_app, monkeypatch):
    import ui.screen_guide as module

    # Before the supervisor stops waiting (600 s), so a late answer can't start a guide nobody expects.
    assert module._PROMPT_TIMEOUT_MS < 600_000
    monkeypatch.setattr(module, "_PROMPT_TIMEOUT_MS", 30)

    assert module.ask_to_start("Notepad", None) == module.CANCEL


@pytest.mark.usefixtures("isolated_default_profile")
def test_always_allow_is_remembered_for_one_program_only(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("# test settings\n", encoding="utf-8")
    monkeypatch.setattr(config, "_ENV_FILE", env_file)
    monkeypatch.setattr(config, "_LOADED_DOTENV_KEYS", set())
    for name in ("SCREEN_GUIDE_WARNING", "SCREEN_GUIDE_ALLOWED_APPS"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    config.reload()
    assert config.screen_guide_asks("notepad.exe") and config.screen_guide_asks("")

    assert config.allow_screen_guide_app("Notepad.exe") is True

    assert not config.screen_guide_asks("NOTEPAD.EXE") and not config.screen_guide_asks("notepad")
    # Every other program, and a window whose program isn't known, is still asked about.
    assert config.screen_guide_asks("KeePass.exe") and config.screen_guide_asks("")
    config.reload()
    assert config.SCREEN_GUIDE_ALLOWED_APPS == ["notepad"] and not config.screen_guide_asks("notepad.exe")
    # One program hosts every Store app, so it is never remembered.
    assert config.allow_screen_guide_app("ApplicationFrameHost.exe") is False
    assert config.screen_guide_asks("ApplicationFrameHost.exe")

    config.forget_screen_guide_apps()
    config.reload()
    assert config.SCREEN_GUIDE_ALLOWED_APPS == [] and config.screen_guide_asks("notepad.exe")
    # Turning the warning off in Settings still stops it for everything.
    config.set_screen_guide_warning(False)
    assert not config.screen_guide_asks("KeePass.exe")


def _read(guide, *labels):
    """What the text reader would hand back: these labels, read from the window just now."""
    import uuid
    from concurrent.futures import Future

    from core.platform.windows_screen_guide import Label

    reading: Future = Future()
    reading.set_result([Label(text, box) for text, box in labels])
    guide.capture_timer.stop()
    guide.token = uuid.uuid4().hex
    guide.pending = (guide.token, reading)
    guide._poll_ocr()


@windows_qt
def test_a_step_is_found_from_the_plan_alone_with_no_model_asked(guide):
    """The model thought the whole route through up front; a step then waits only for the window to be read."""
    sent = []
    guide.ask_ai = lambda question: sent.append(question) is None
    assert guide.start(_FoundTarget(guide), PLAN)

    _read(guide, ("Home", (10, 30, 50, 46)), ("File", (300, 300, 340, 316)))

    assert sent == [] and guide.box == (286, 291, 354, 325)
    assert guide.status.text() == "" and not guide.capture_timer.isActive()
    # The same holds for the next step: the label the plan named is on screen, so it is shown at once.
    guide.step = 1
    _read(guide, ("File", (300, 300, 340, 316)), ("Export as...  Ctrl+Shift+E", (300, 340, 470, 356)))
    assert sent == [] and guide.box == (286, 331, 484, 365)


@windows_qt
def test_a_step_that_is_not_on_screen_is_looked_for_twice_before_a_model_is_asked(guide):
    sent = []
    guide.ask_ai = lambda question: sent.append((question["kind"], question["rows"], question["step"])) is None
    forgot = []
    guide.ocr.forget_app = lambda: forgot.append(True)
    assert guide.start(_FoundTarget(guide), PLAN)
    guide.executor.submit(lambda: None).result(timeout=5)
    forgot.clear()

    # First look: the menu has not opened yet. Look again shortly; ask nobody.
    _read(guide, ("Home", (10, 30, 50, 46)))
    guide.executor.submit(lambda: None).result(timeout=5)
    assert sent == [] and guide.capture_timer.isActive() and forgot == [True]
    assert guide.capture_timer.interval() < 500

    # Second look finds it: still no model.
    _read(guide, ("Home", (10, 30, 50, 46)), ("File", (300, 300, 340, 316)))
    assert sent == [] and guide.box is not None

    # A later step whose words are nowhere on screen, twice running: only now is a model asked.
    guide._scan()
    guide.step = 1
    _read(guide, ("Archivo", (10, 30, 50, 46)))
    assert sent == []
    _read(guide, ("Archivo", (10, 30, 50, 46)))
    assert sent == [("find", ["Archivo"], 1)]
    assert guide.asking and guide.status.text() == "Choose Export\nAsking AI…"


@windows_qt
def test_back_shows_the_earlier_step_again_and_asks_no_model(guide):
    """Back only shows the step. The words it was found under are remembered, whatever the plan called it."""
    sent = []
    guide.ask_ai = lambda question: sent.append(question["step"]) is None
    assert guide.start(_FoundTarget(guide), PLAN)
    menu_bar = ("檔案", (10, 30, 50, 46))

    # Step 1: the app is in Chinese and the plan says "File", so the AI is asked, once.
    _read(guide, menu_bar)
    _read(guide, menu_bar)
    assert sent == [0]
    # It answers in the chat with the steps from there, in the app's words.
    assert guide.new_plan([{"instruction": "打開「檔案」選單", "labels": ["檔案"]}, *PLAN[1:]])
    assert guide.box is None and guide.capture_timer.isActive()
    _read(guide, menu_bar)
    assert guide.box == (2, 21, 64, 55) and guide.learned == {0: "檔案"}

    # On to step 2, found from the plan.
    guide.step = 1
    _read(guide, menu_bar, ("Export", (10, 60, 70, 76)))
    assert guide.box == (2, 51, 84, 85)

    # Back: step 1 is shown again from what was learned. No model, and nothing leads the user anywhere.
    guide.previous.click()
    assert guide.step == 0
    _read(guide, menu_bar, ("Export", (10, 60, 70, 76)))
    assert sent == [0] and guide.box == (2, 21, 64, 55) and guide.advance_step

    # Back and forth as often as the user likes: still that one question.
    for _ in range(3):
        guide.next.click()
        _read(guide, menu_bar, ("Export", (10, 60, 70, 76)))
        guide.previous.click()
        _read(guide, menu_bar)
    assert sent == [0]

    # Back to a step whose control is no longer on screen: nothing to highlight, so the bar says what to
    # click, in the words the app shows. No model, and no Retry, since nothing went wrong.
    guide.next.click()
    _read(guide, ("Export", (10, 60, 70, 76)))
    assert guide.step == 1 and guide.box is not None
    guide.previous.click()
    _read(guide, ("Export", (10, 60, 70, 76)))
    _read(guide, ("Export", (10, 60, 70, 76)))
    assert sent == [0] and guide.step == 0 and guide.box is None
    assert guide.status.text() == "Click 檔案" and not guide.notice.isHidden() and guide.retry.isHidden()
    assert not guide.shade.isVisible()


@windows_qt
def test_the_ais_steps_are_shown_where_the_control_is_after_reading_the_window_again(guide):
    """The AI takes a moment; the window may have moved on. The highlight follows a fresh reading."""
    sent = []
    guide.ask_ai = lambda question: sent.append(question["step"]) is None
    assert guide.start(_FoundTarget(guide), PLAN)
    _read(guide, ("Datei", (10, 30, 50, 46)))
    _read(guide, ("Datei", (10, 30, 50, 46)))
    assert guide.new_plan([{"instruction": "Open the Datei menu", "labels": ["Datei"]}])

    # Not shown from the old reading: the window is read again at once, with no wait to settle.
    assert guide.box is None and guide.capture_timer.isActive() and guide.capture_timer.interval() == 0
    # The app scrolled meanwhile: the control is shown where it is now, and no model is asked again.
    _read(guide, ("Datei", (10, 230, 50, 246)))
    assert guide.box == (2, 221, 64, 255) and sent == [0]

    # If it has gone altogether, the bar says what to click, in the app's words, and counts down.
    guide._scan()
    _read(guide, ("Hilfe", (70, 30, 110, 46)))
    _read(guide, ("Hilfe", (70, 30, 110, 46)))
    assert guide.box is None and guide.status.text() == "Click Datei\nAsking AI in 5 s"


@windows_qt
def test_a_dialog_is_read_after_windows_has_finished_opening_it(guide, monkeypatch):
    """Windows fades and grows a new dialog into place: words read meanwhile are missing or in the wrong spot."""
    import ui.screen_guide as module

    target = _FakeTarget(active=True)
    read = []
    now = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(guide, "_dock_over", lambda _surface: False)
    monkeypatch.setattr(guide, "_read_pixels", lambda _target, surface: read.append(surface.hwnd))
    assert guide.start(target, PLAN)
    guide.capture_timer.stop()
    main = target.surface()
    guide._capture()
    assert read == [main.hwnd]  # the app's own window is already there

    dialog = module.Surface(main.hwnd + 1, main.box, True)
    target.surface = lambda: dialog
    guide._capture()
    assert read == [main.hwnd] and guide.capture_timer.isActive()
    assert 0 < guide.capture_timer.interval() <= module._OPENING_MS
    now[0] += module._OPENING_MS / 1000
    guide.capture_timer.stop()
    guide._capture()
    assert read == [main.hwnd, dialog.hwnd]
    # It is read at once from then on.
    guide._capture()
    assert read == [main.hwnd, dialog.hwnd, dialog.hwnd]


@windows_qt
def test_back_and_skip_do_not_ask_a_model_again_about_the_same_screen(guide):
    sent = []
    guide.ask_ai = lambda question: sent.append(question["step"]) is None
    assert guide.start(_FoundTarget(guide), PLAN)
    unknown = ("Archivo", (10, 30, 50, 46))

    def look():
        _read(guide, unknown)
        if guide.capture_timer.isActive():  # the second look
            _read(guide, unknown)

    look()
    assert sent == [0] and guide.status.text() == "Open the File menu\nAsking AI…"
    guide.ask_finished()  # the AI's reply in the chat ended with no new steps
    assert guide.status.text().startswith("Open the File menu\n") and guide.ask_timer.isActive()

    # Skip and Back land on the same step and the same screen: the bar says what to do, and no model is asked.
    guide.next.click()
    look()
    guide.ask_finished()
    guide.previous.click()
    look()
    assert sent == [0, 1] and guide.status.text().startswith("Open the File menu\n")

    # Looking again on its own, after the wait, may ask again.
    guide._auto_ask()
    look()
    assert sent == [0, 1, 0]
    guide.ask_finished()

    # And so may a click in the app, which makes the screen new.
    guide.asked.clear()  # what a click in the app does
    look()
    assert sent == [0, 1, 0, 0]

    # While the AI is answering, the guide doesn't ask it a second question.
    guide.asked.clear()
    look()
    assert sent == [0, 1, 0, 0] and guide.status.text() == "Open the File menu\nAsking AI…"


@windows_qt
def test_when_the_ai_says_a_menu_must_be_opened_first_that_becomes_a_step(guide):
    sent = []
    guide.ask_ai = lambda question: sent.append(question["step"]) is None
    assert guide.start(_FoundTarget(guide), PLAN)
    guide.step = 1
    guide.learned = {0: "File"}
    screen = [("Datei", (10, 30, 50, 46)), ("Hilfe", (70, 30, 110, 46))]

    _read(guide, *screen)
    _read(guide, *screen)
    assert sent == [1]
    # The AI: "Export" is inside this menu; open it first. The steps done so far stay.
    assert guide.new_plan([
        {"instruction": "Open the Datei menu", "labels": ["Datei"]},
        {"instruction": "Choose Exportieren", "labels": ["Exportieren"]},
    ])
    assert [step["instruction"] for step in guide.steps] == [
        "Open the File menu", "Open the Datei menu", "Choose Exportieren",
    ]
    assert guide.step == 1 and guide.learned == {0: "File"} and guide.count.text().startswith("2 / 3")
    _read(guide, *screen)
    assert guide.box == (2, 21, 64, 55) and guide.advance_step

    # Skip returns to this step on the same screen: the same control is shown, with no question.
    guide.next.click()
    _read(guide, *screen)
    _read(guide, *screen)
    guide.ask_finished()
    guide.previous.click()
    _read(guide, *screen)
    assert sent == [1, 2] and guide.step == 1 and guide.box == (2, 21, 64, 55)


@windows_qt
def test_the_ais_steps_after_the_guide_ended_are_not_used(guide):
    assert guide.start(_FoundTarget(guide), PLAN)
    guide.stop()

    assert guide.new_plan(PLAN) is False
    assert guide.new_plan([]) is False


@windows_qt
def test_with_no_chat_to_ask_in_the_bar_says_what_the_step_is(guide):
    guide.ask_ai = lambda _question: False
    assert guide.start(_FoundTarget(guide), PLAN)

    _read(guide, ("Archivo", (10, 30, 50, 46)))
    _read(guide, ("Archivo", (10, 30, 50, 46)))

    assert not guide.asking and guide.status.text() == "Open the File menu" and not guide.retry.isHidden()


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
    guide.start(target, PLAN)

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
    guide.start(target, PLAN)
    blank = Frame(pixel * 64, (8, 8), (100, 100), (1.0, 1.0))
    monkeypatch.setattr(module, "grab", lambda _surface, _covered=(): blank)
    monkeypatch.setattr(guide.ocr, "recognize", lambda _frame, english=True: [])

    results = [_capture_once(guide, target) for _ in range(module._EMPTY_RETRIES + 1)]

    assert results[:-1] == [("Looking for the next step…", True)] * module._EMPTY_RETRIES
    assert module._EMPTY_RETRIES * module._EMPTY_RETRY_MS == 2000
    assert results[-1] == ("Open the File menu\nAsking AI in 5 s", False)
    assert not any("allow OpenWand" in text for text, _ in results)


@pytest.fixture
def bubble(guide):
    """OpenWand's reply bubble: a window on top of the app that the guide can ask to have taken away."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QWidget

    window = QWidget()
    window.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
    window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    window.setGeometry(400, 100, 200, 100)
    window.show()
    guide.bubble = lambda: window
    guide.hide_bubble = window.hide
    yield window
    window.close()


@windows_qt
def test_the_reply_bubble_stays_up_during_a_guide_and_its_words_are_not_read(guide, bubble, monkeypatch):
    import ui.screen_guide as module
    from core.platform.windows_screen_guide import Frame

    blanked = []

    def grab(_surface, covered=()):
        blanked.append(list(covered))
        return Frame(b"\x00\x00\x00\xff" * 64, (8, 8), (0, 0), (1.0, 1.0))

    monkeypatch.setattr(module, "grab", grab)
    monkeypatch.setattr(guide.ocr, "recognize", lambda _frame, english=True: [])
    target = _FoundTarget(guide)
    target.covered_areas = lambda _surface: [(1, 2, 3, 4)]
    assert guide.start(target, PLAN)
    # The tests' windows have no place on the real screen, so give each one its own.
    on_screen = (400, 100, 600, 200)
    monkeypatch.setattr(
        module, "native_window_rect", lambda hwnd: on_screen if hwnd == int(bubble.winId()) else (0, 0, 0, 0),
    )

    _capture_once(guide, target)
    assert bubble.isVisible() and blanked == [[(1, 2, 3, 4), on_screen]]

    # A click on it is not a click in the app.
    assert guide._on_dock((on_screen[0] + 20, on_screen[1] + 20))
    assert not guide._on_dock((on_screen[0] - 20, on_screen[1] - 20))

    # Found somewhere else: the bubble can stay.
    _find(guide, "File", (20, 600, 60, 616))
    assert guide.box is not None and bubble.isVisible()

    bubble.hide()
    _capture_once(guide, target)
    assert blanked[-1] == [(1, 2, 3, 4)]


@windows_qt
def test_the_reply_bubble_makes_way_for_what_the_guide_points_at(guide, bubble):
    target = _FoundTarget(guide)
    assert guide.start(target, PLAN)
    at = bubble.geometry()

    # The control is under the bubble.
    _find(guide, "File", (at.left() + 20, at.top() + 20, at.left() + 60, at.top() + 36))
    assert guide.box is not None and not bubble.isVisible()

    # The control is clear of it, and then the reply grows over it.
    guide._scan()
    bubble.show()
    _find(guide, "File", (20, 600, 60, 616))
    assert bubble.isVisible()
    guide.bubble_changed()
    assert bubble.isVisible()
    bubble.setGeometry(0, 560, 300, 100)
    guide.bubble_changed()
    assert not bubble.isVisible()


@windows_qt
def test_a_step_that_is_not_found_is_looked_for_under_the_reply_bubble(guide, bubble):
    sent = []
    guide.ask_ai = lambda question: sent.append(question["kind"]) is None
    assert guide.start(_FoundTarget(guide), PLAN)

    # The menu may still be opening: the bubble stays for the second look.
    _read(guide, ("Home", (10, 30, 50, 46)))
    assert bubble.isVisible() and guide.capture_timer.isActive()
    # Still nothing: look once more without the bubble, and only then ask the AI.
    _read(guide, ("Home", (10, 30, 50, 46)))
    assert not bubble.isVisible() and guide.capture_timer.isActive() and sent == []
    _read(guide, ("Home", (10, 30, 50, 46)))
    assert sent == ["find"]


@windows_qt
def test_an_empty_picture_is_looked_for_under_the_reply_bubble_too(guide, bubble):
    import ui.screen_guide as module

    assert guide.start(_FoundTarget(guide), PLAN)
    for _ in range(module._EMPTY_RETRIES):
        _read(guide)
        assert bubble.isVisible() and guide.capture_timer.isActive()
    _read(guide)
    assert not bubble.isVisible() and guide.capture_timer.isActive()


@windows_qt
def test_a_bubble_beside_the_app_stays_when_a_step_is_not_found(guide, bubble):
    sent = []
    guide.ask_ai = lambda question: sent.append(question["kind"]) is None
    assert guide.start(_FoundTarget(guide), PLAN)
    bubble.move(guide.target.box()[2] + 50, 100)
    _read(guide, ("Home", (10, 30, 50, 46)))
    _read(guide, ("Home", (10, 30, 50, 46)))
    assert bubble.isVisible() and sent == ["find"]


@windows_qt
def test_a_click_on_the_reply_bubble_goes_back_to_the_app_instead_of_pausing(guide, bubble, monkeypatch):
    import ui.screen_guide as module

    target = _ForwardTarget(active=True)
    assert guide.start(target, PLAN)
    guide.capture_timer.stop()
    active = [bubble]
    monkeypatch.setattr(module.QApplication, "activeWindow", staticmethod(lambda: active[0]))

    target.active = False
    guide._tick()
    assert target.active and not guide.paused

    # Any other window in front, Chat included, still pauses the guide.
    target.active, active[0] = False, None
    guide._tick()
    assert guide.paused and not target.active


@windows_qt
def test_the_ring_gives_the_words_room_but_keeps_off_other_words(qt_app):
    from ui.screen_guide import click_area, ring_area

    window = (0, 0, 800, 600)
    for height in (8, 13, 16, 20, 26, 40):
        label = (300, 300, 360, 300 + height)
        ring, clicks = ring_area(label, window), click_area(label, None)
        # Clear room on every side, and a click anywhere inside the ring counts as the click.
        assert 300 - ring[0] == ring[2] - 360 >= 11 and 300 - ring[1] == ring[3] - 300 - height >= 7
        assert clicks[0] <= ring[0] and clicks[1] <= ring[1] and ring[2] <= clicks[2] and ring[3] <= clicks[3]
    # A tight list or menu bar: the ring stops before the next words instead of crossing them.
    label = (300, 300, 340, 314)
    assert ring_area(label, window, [(300, 322, 350, 336)]) == (287, 294, 353, 320)
    assert ring_area(label, window, [(350, 300, 390, 314)]) == (292, 292, 348, 322)
    # Words far away, or only diagonally next to it, change nothing.
    assert ring_area(label, window, [(400, 300, 440, 314), (350, 322, 390, 336)]) == ring_area(label, window)
    # At the edge of the window the whole ring still shows.
    assert ring_area((9, 2, 33, 15), (0, 0, 800, 600))[:2] == (2, -2)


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


@windows_qt
def test_replan_is_always_there_and_greyed_out_while_the_ai_is_asked(guide):
    sent = []
    guide.ask_ai = lambda question: sent.append(question["kind"]) is None
    assert guide.start(_FoundTarget(guide), PLAN)
    assert guide.replan.isVisible() and guide.replan.isEnabled()

    # The step is not on screen: after a second look the AI is asked, and Replan waits.
    _read(guide, ("Home", (10, 30, 50, 46)))
    _read(guide, ("Home", (10, 30, 50, 46)))
    assert sent == ["find"] and not guide.replan.isEnabled()

    # The AI's reply ended with no new steps: Replan can be pressed again during the countdown.
    guide.ask_finished()
    assert guide.replan.isEnabled()


@windows_qt
def test_replan_reads_the_window_and_starts_the_new_plan_from_its_first_step(guide):
    sent = []
    guide.ask_ai = lambda question: sent.append(question) is None
    assert guide.start(_FoundTarget(guide), PLAN)
    _read(guide, ("File", (300, 300, 340, 316)))
    guide.step = 1

    guide.replan.click()
    _read(guide, ("檔案", (300, 300, 340, 316)), ("編輯", (360, 300, 400, 316)))

    data = sent[-1]
    assert data["kind"] == "replan" and data["session"] == guide.session
    assert data["rows"] == ["檔案", "編輯"] and data["step"] == 1 and data["steps"] == read_plan(PLAN)
    assert guide.status.text() == "Asking AI for a new plan…" and not guide.replan.isEnabled()

    assert guide.new_plan([
        {"instruction": "開啟「檔案」選單", "labels": ["檔案"]},
        {"instruction": "選擇「匯出」", "labels": ["匯出"]},
    ])
    assert guide.step == 0 and [step["labels"] for step in guide.steps] == [["檔案"], ["匯出"]]
    assert guide.count.text().startswith("1 / 2")
    _read(guide, ("檔案", (300, 300, 340, 316)))
    assert guide.box == (286, 291, 354, 325)


@windows_qt
def test_when_the_ai_cannot_make_a_new_plan_the_old_one_stays(guide):
    guide.ask_ai = lambda _question: True
    assert guide.start(_FoundTarget(guide), PLAN)
    guide.replan.click()
    _read(guide, ("Home", (10, 30, 50, 46)))

    # The AI's reply in the chat ended without sending a plan.
    guide.ask_finished()

    assert guide.steps == read_plan(PLAN) and guide.step == 0
    assert guide.status.text() == "Open the File menu\nAI couldn’t make a new plan."
    assert guide.retry.isVisible() and guide.replan.isEnabled()


@windows_qt
def test_the_bar_says_what_to_do_first_and_what_the_guide_does_dimmer_below(guide):
    assert guide.start(_FoundTarget(guide), PLAN)
    guide._show_status("Open the File menu\nAsking AI in 5 s", retry=True)

    assert guide.status.main.text() == "Open the File menu"
    assert guide.status.detail.text() == "Asking AI in 5 s" and not guide.status.detail.isHidden()
    assert guide.status.accessibleName() == "Open the File menu\nAsking AI in 5 s"
    style = guide.dock.styleSheet()
    assert f"QLabel#screenGuideStatus {{ color: {guide.dock.colors['text']}; }}" in style
    assert f"QLabel#screenGuideStatusDetail {{ color: {guide.dock.colors['text_dim']}; }}" in style

    guide._show_status("Click File")
    assert guide.status.detail.isHidden()


@windows_qt
def test_after_going_back_skip_becomes_next_and_asks_no_ai(guide):
    sent = []
    guide.ask_ai = lambda question: sent.append(question) is None
    assert guide.start(_FoundTarget(guide), PLAN)
    assert guide.next.text() == "Skip"
    _find(guide, "File", (300, 300, 340, 316))
    guide._advance()
    _find(guide, "Export", (300, 340, 360, 356), step=1)
    assert guide.next.text() == "Skip"

    guide.previous.click()
    _find(guide, "File", (300, 300, 340, 316))
    assert guide.next.text() == "Next" and guide.next.accessibleName() == "Next step"

    guide.next.click()
    assert guide.step == 1 and guide.back_only
    # The step's control isn't on screen now: the bar says what to click, and no AI is asked.
    guide.learned[1] = "Export"
    _read(guide, ("Home", (10, 30, 50, 46)))
    _read(guide, ("Home", (10, 30, 50, 46)))
    assert sent == [] and guide.status.text() == "Click Export"
    # Back at the furthest step, it is Skip again.
    assert guide.next.text() == "Skip"


@pytest.mark.parametrize(("saved", "expected"), [
    ("", ((560, 220), 200, True)),
    ("700,300,250,0", ((700, 300), 250, False)),
    ("10,10,50,1", ((340, 140), 120, True)),
    ("not a layout", ((560, 220), 200, True)),
])
def test_the_reply_panel_starts_small_with_the_steps_folded_or_as_the_user_left_it(qt_app, saved, expected):
    from ui.screen_guide import reply_layout

    size, steps_width, collapsed = reply_layout(saved)

    assert ((size.width(), size.height()), steps_width, collapsed) == expected


def test_the_reply_panel_sits_beside_the_bar_and_keeps_off_the_highlight(qt_app):
    from PySide6.QtCore import QRect, QRectF, QSize

    from ui.screen_guide import reply_position

    area = QRect(0, 0, 1920, 1040)
    size = QSize(560, 220)
    bottom_bar = QRect(800, 990, 320, 40)
    # Above the bar, centred on it.
    place = reply_position(size, area, bottom_bar)
    assert (place.x(), place.y()) == (bottom_bar.center().x() - 280, 990 - 8 - 220)
    # The highlight is right there: it moves to a side of the screen instead.
    near = QRectF(900, 800, 80, 30)
    place = QRect(reply_position(size, area, bottom_bar, near), size)
    assert area.contains(place) and not QRectF(place).intersects(near) and place.bottom() < bottom_bar.top()
    # With the bar at the top of the screen, it goes below the bar.
    top_bar = QRect(800, 10, 320, 40)
    assert reply_position(size, area, top_bar).y() > top_bar.bottom()


def _ask_on_step_two(guide):
    """Start the guide on its second step, whose control isn't on screen, so the AI is asked."""
    sent = []
    guide.ask_ai = lambda question: sent.append(question["step"]) is None
    assert guide.start(_FoundTarget(guide), PLAN)
    guide.step = 1
    guide.learned = {0: "File"}
    screen = [("Datei", (10, 30, 50, 46)), ("Hilfe", (70, 30, 110, 46))]
    _read(guide, *screen)
    _read(guide, *screen)
    assert sent == [1] and guide.asking
    return screen


@windows_qt
def test_the_ais_reply_is_shown_beside_the_bar_with_its_new_steps_marked(guide, monkeypatch):
    import config

    saved = []
    monkeypatch.setattr(config, "set_screen_guide_reply_layout", lambda *layout: saved.append(layout))
    _ask_on_step_two(guide)
    reply = "The export is in the Datei menu.\n" + "This version keeps Save As for its own format. " * 20
    assert guide.new_plan([
        {"instruction": "Open the Datei menu", "labels": ["Datei"]},
        {"instruction": "Choose Exportieren", "labels": ["Exportieren"]},
    ])
    assert not guide.reply.isVisible()  # the reply is still being written

    guide.ask_finished(reply)

    panel = guide.reply
    assert panel.isVisible() and guide.reply_wanted
    # All of it, however long: the panel scrolls rather than cutting it short.
    assert panel.text.toPlainText() == reply.strip()
    assert panel.title.text() == "AI updated the plan" and panel.changed.text() == "New steps from step 2"
    tags = [panel.rows.itemAt(i).widget() for i in range(panel.rows.count())]
    assert [tag.text() for tag in tags if tag is not None and tag.objectName() == "screenGuideNew"] == ["new", "new"]
    # It starts with the steps folded into numbers, the current one marked.
    assert panel.collapsed and panel.left.width() == 40
    assert [number.text() for number in panel.numbers] == ["✓", "2", "3"]
    assert panel.numbers[1].objectName() == "screenGuideCurrent"
    assert not panel.rail.isHidden() and panel.list.isHidden()

    # Unfolded, the steps are listed in full.
    panel.fold.click()
    assert not panel.collapsed and panel.rail.isHidden() and not panel.list.isHidden()

    # Close puts it away until the AI says something again; the user's change is remembered.
    panel.findChild(type(panel.fold), "screenGuideButton").click()
    assert not panel.isVisible() and not guide.reply_wanted
    assert saved and saved[-1][3] is False


@windows_qt
def test_the_reply_panel_goes_with_the_guide_and_is_not_saved_unless_the_user_changed_it(guide, monkeypatch):
    import config

    saved = []
    monkeypatch.setattr(config, "set_screen_guide_reply_layout", lambda *layout: saved.append(layout))
    _ask_on_step_two(guide)
    guide.ask_finished("Open the Datei menu first.")
    assert guide.reply.isVisible()
    # A reply with no new steps: the panel says what the AI said and marks nothing new.
    assert guide.reply.title.text() == "AI’s reply" and guide.reply.changed.text() == ""

    guide.stop()

    assert not guide.reply.isVisible() and saved == []


@windows_qt
def test_an_empty_reply_shows_no_panel(guide):
    _ask_on_step_two(guide)

    guide.ask_finished("  ")

    assert not guide.reply.isVisible() and not guide.reply_wanted
