"""The intent picker may take keys only while the user can really see it."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP, OTHER_APP, PICKER = 101, 202, 303


class Desktop:
    """Answers the Windows questions the picker asks."""

    def __init__(self) -> None:
        self.foreground = APP
        self.seen = True
        self.displayed = True
        self.modifiers: frozenset[str] = frozenset()
        self.clicked_elsewhere = False


@pytest.fixture
def hooks(monkeypatch):
    """Record key capture instead of taking keys from the person running tests."""
    live: dict[object, tuple[str, object]] = {}

    def on_press_key(name, callback, suppress=False):
        assert suppress
        token = object()
        live[token] = (name, callback)
        return token

    monkeypatch.setitem(
        sys.modules, "keyboard", SimpleNamespace(on_press_key=on_press_key, unhook=live.pop)
    )
    return live


@pytest.fixture
def rows(monkeypatch):
    """Configure one W action, the S prompt, and Ctrl+1 as the picker hotkey."""
    import config

    monkeypatch.setattr(
        config,
        "CALLER_ROWS",
        [{
            "hotkey": "ctrl+1",
            "intents": [{"key": "w", "label": "What?", "prompt": "What is this?"}],
            "custom_key": "s",
        }],
    )


def swallowed(hooks, name: str, reported_name: str | None = None) -> bool:
    """Press a key and return whether it was kept from the user's app."""
    event = SimpleNamespace(event_type="down", name=reported_name or name)
    callbacks = [callback for key, callback in list(hooks.values()) if key == name]
    return any(not callback(event) for callback in callbacks)


@pytest.fixture
def picker(qapp, hooks, rows, monkeypatch):
    """Open a picker that believes it is a real window on a controllable desktop."""
    import shiboken6

    import ui.intent_overlay as module

    desktop = Desktop()
    monkeypatch.setattr(module, "_IS_WIN", True)
    monkeypatch.setattr(module.IntentOverlay, "_has_native_window", lambda _self: True)
    monkeypatch.setattr(module.IntentOverlay, "_win_force_foreground", lambda _self: None)
    monkeypatch.setattr(module.IntentOverlay, "_focus_overlay", lambda _self: None)
    for name, answer in {
        "foreground_window": lambda: desktop.foreground,
        "is_own_window": lambda hwnd: hwnd == PICKER,
        "is_seen": lambda _hwnd: desktop.seen and desktop.displayed,
        "is_displayed": lambda _hwnd: desktop.displayed,
        "pressed_modifiers": lambda: desktop.modifiers,
        "mouse_pressed_outside": lambda: desktop.clicked_elsewhere,
    }.items():
        monkeypatch.setattr(module.presence, name, answer)
    overlay = module.IntentOverlay(
        caller_idx=0,
        context_items=[{"id": "browser", "key": "1", "label": "Browser", "state": "on"}],
    )
    overlay._presence_timer.setInterval(3_600_000)  # Each test decides when to check.
    events: list[object] = []
    overlay.cancelled.connect(lambda: events.append("cancelled"))
    overlay.intent_chosen.connect(lambda key, _prompt: events.append(key))
    overlay.show()
    qapp.processEvents()
    overlay._painted = True
    yield SimpleNamespace(overlay=overlay, desktop=desktop, events=events)
    if shiboken6.isValid(overlay):
        overlay.close_without_cancel()
    qapp.processEvents()


def test_offscreen_picker_never_takes_the_users_keys(qapp, hooks, rows, monkeypatch):
    """Test runs open hundreds of invisible pickers on a desktop someone is using."""
    import ui.intent_overlay as module

    monkeypatch.setattr(module, "_IS_WIN", True)
    assert qapp.platformName() == "offscreen"
    overlay = module.IntentOverlay(caller_idx=0, defer_focus=True)
    try:
        overlay.show()
        qapp.processEvents()
        overlay.activate_after_context()
        assert overlay._interaction_started
        assert not hooks
    finally:
        overlay.close_without_cancel()
        qapp.processEvents()


def test_visible_picker_takes_its_keys_and_still_works(picker, hooks, qapp):
    """W picks, T opens Tools, Escape closes, and closing gives every key back."""
    assert swallowed(hooks, "t")
    qapp.processEvents()
    assert picker.overlay._active_panel == "tools"

    assert swallowed(hooks, "escape", "esc")
    qapp.processEvents()
    assert picker.events == ["cancelled"]
    assert not hooks


def test_visible_picker_runs_the_chosen_action(picker, hooks, qapp):
    """The W key reaches the picker through the hook and fires once."""
    from PySide6.QtTest import QTest

    assert swallowed(hooks, "w")
    QTest.qWait(150)
    assert picker.events == ["W"]
    assert not hooks


@pytest.mark.parametrize("reason", ["unseen", "unpainted", "ui_stalled", "other_app", "left_picker"])
def test_keys_pass_at_once_when_the_picker_is_not_usable(picker, hooks, reason):
    """The key press itself checks the screen, without waiting for any message."""
    assert swallowed(hooks, "w")
    if reason == "unseen":
        picker.desktop.seen = False
    elif reason == "unpainted":
        picker.overlay._painted = False
    elif reason == "ui_stalled":
        picker.overlay._ui_beat = time.monotonic() - 5
    elif reason == "other_app":
        picker.desktop.foreground = OTHER_APP
    else:
        picker.desktop.foreground = PICKER
        assert swallowed(hooks, "t")
        picker.desktop.foreground = APP
    assert not any(swallowed(hooks, key) for key in ("w", "t", "space", "escape", "1"))


def test_openwand_hotkey_and_arrow_keys_pass_through_an_open_picker(picker, hooks):
    """Ctrl+1 must reopen the picker, and Down shares its scan code with 2."""
    assert swallowed(hooks, "1")
    assert not swallowed(hooks, "1", "end")
    picker.desktop.modifiers = frozenset({"ctrl"})
    assert not swallowed(hooks, "1")
    # Ctrl can still be down from the hotkey; W must not close a browser tab.
    assert swallowed(hooks, "w")


def test_picker_opened_between_two_foreground_windows_keeps_working(picker, hooks):
    """Windows briefly reports no foreground window during a focus change."""
    picker.overlay._capture_source_hwnd = 0
    picker.desktop.foreground = 0
    assert swallowed(hooks, "t")
    picker.desktop.foreground = APP
    assert swallowed(hooks, "t")
    picker.desktop.foreground = OTHER_APP
    assert not swallowed(hooks, "t")


@pytest.mark.parametrize("ever_seen", [True, False])
def test_unseen_picker_closes_itself_and_releases_its_keys(picker, hooks, ever_seen):
    """The user never has to press the hotkey again to get their keys back."""
    from ui.intent_overlay import _PRESENCE_LOST_TICKS, _PRESENCE_START_TICKS

    if ever_seen:
        picker.overlay._check_presence()
    picker.desktop.seen = False
    ticks = _PRESENCE_LOST_TICKS if ever_seen else _PRESENCE_START_TICKS
    for _ in range(ticks - 1):
        picker.overlay._check_presence()
    assert picker.events == [] and hooks
    picker.overlay._check_presence()
    assert picker.events == ["cancelled"]
    assert not hooks


def test_brief_flicker_does_not_close_the_picker(picker, hooks):
    """One missed check, such as during a focus change, is not a dismissal."""
    picker.overlay._check_presence()
    for _ in range(4):
        picker.desktop.seen = False
        picker.overlay._check_presence()
        picker.desktop.seen = True
        picker.overlay._check_presence()
    assert picker.events == [] and hooks


def test_failed_paint_closes_the_picker(picker, hooks):
    """A picker whose painting raised is transparent, so nobody can see it."""
    from ui.intent_overlay import _PRESENCE_START_TICKS

    picker.overlay._painting = True
    for _ in range(_PRESENCE_START_TICKS):
        picker.overlay._check_presence()
    assert picker.events == ["cancelled"]
    assert not hooks


def test_click_in_another_app_closes_an_unfocused_picker(picker, hooks):
    """Qt cannot see that click when Windows refused to focus the picker."""
    picker.desktop.clicked_elsewhere = True
    picker.overlay._check_presence()
    assert picker.events == ["cancelled"]
    assert not hooks


def test_covered_prompt_keeps_a_half_written_question(picker, qapp):
    """While typing a prompt, only a picker Windows no longer shows is closed."""
    from ui.intent_overlay import _PRESENCE_START_TICKS

    picker.overlay._enter_custom_mode(drop_trigger_key=False)
    picker.desktop.seen = False
    for _ in range(_PRESENCE_START_TICKS + 1):
        picker.overlay._check_presence()
    assert picker.events == []
    picker.desktop.displayed = False
    for _ in range(_PRESENCE_START_TICKS):
        picker.overlay._check_presence()
    assert picker.events == ["cancelled"]


def test_replaced_picker_cannot_clear_the_reference_to_the_new_one(qapp, hooks, rows, monkeypatch):
    """Qt deletes the old picker late; losing the new reference destroyed it."""
    import shiboken6
    from PySide6.QtCore import QCoreApplication, QEvent

    from runtime.workers.ui_host import QtProtocolHost

    host = QtProtocolHost.__new__(QtProtocolHost)
    host._intent = None
    host._intent_conversation_options = lambda: []
    host._intent_project_options = lambda: []
    host._intent_active_project_id = lambda: None
    host._intent_conversation_namespace_label = lambda: ""
    host.emit = lambda *_args: None
    host._show_intent(caller_idx=0, defer_focus=True)
    first = host._intent  # A menu or timer can keep the old picker alive like this.
    host._show_intent(caller_idx=0, defer_focus=True)
    second = host._intent
    try:
        QCoreApplication.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
        qapp.processEvents()
        assert not shiboken6.isValid(first)
        assert host._intent is second and shiboken6.isValid(second)
        assert host._activate_intent()["activated"] is True
    finally:
        if shiboken6.isValid(second):
            second.close_without_cancel()
        qapp.processEvents()


@pytest.mark.skipif(sys.platform != "win32", reason="needs real Windows windows")
def test_real_windows_pickers_release_keys_when_off_screen_or_blank():
    """Check real windows on a private desktop, away from the user's screen."""
    import os

    environment = {**os.environ, "QT_QPA_PLATFORM": "windows"}
    done = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "support" / "picker_presence_probe.py")],
        capture_output=True, text=True, timeout=60, cwd=ROOT, env=environment,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    result = json.loads(done.stdout.strip().splitlines()[-1])
    if "skipped" in result:
        pytest.skip(result["skipped"])
    assert result == {
        "visible_takes_key": True,
        "visible_stays_open": True,
        "off_screen_takes_key": False,
        "off_screen_released": True,
        "unpainted_takes_key": False,
        "unpainted_released": True,
    }
