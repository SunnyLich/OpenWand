"""Screen guide capture: read only the app's own pixels."""
from __future__ import annotations

import sys
import types

import pytest

from core.platform import windows_screen_guide as capture
from core.platform.windows_screen_guide import OtherWindow, Surface, blank_areas, covering_areas

APP_PID, APP_ROOT, OPENWAND_PID = 100, 1, 999
SURFACE = Surface(APP_ROOT, (0, 0, 800, 600), False)


def _window(hwnd, pid, box, *, root_owner=None, app_window=True, click_through=False):
    return OtherWindow(hwnd, pid, hwnd if root_owner is None else root_owner, box, app_window, click_through)


def _covered(*windows, surface=SURFACE):
    return covering_areas(windows, surface, root=APP_ROOT, pid=APP_PID, own_pid=OPENWAND_PID)


def test_another_apps_window_on_top_is_covered_only_where_it_overlaps():
    chat = _window(20, 200, (600, 400, 1000, 900))
    assert _covered(chat) == [(600, 400, 800, 600)]


def test_always_on_top_and_taskbar_windows_count_when_they_overlap():
    sticky_note = _window(21, 201, (10, 10, 210, 110), app_window=False)
    taskbar = _window(22, 202, (0, 560, 1920, 620), app_window=False)
    beside = _window(23, 203, (900, 0, 1200, 300))
    assert _covered(sticky_note, taskbar, beside) == [(10, 10, 210, 110), (0, 560, 800, 600)]


def test_the_apps_own_dialogs_menus_and_helper_windows_are_never_covering():
    dialog = _window(30, APP_PID, (100, 100, 400, 300), root_owner=APP_ROOT)
    menu = _window(31, APP_PID, (50, 20, 250, 300), app_window=False)
    # Store and WebView2 apps draw popups in another process, owned by the app's window.
    webview_popup = _window(32, 300, (300, 300, 500, 450), root_owner=APP_ROOT, app_window=False)
    assert _covered(dialog, menu, webview_popup) == []


def test_openwands_spotlight_and_dock_and_click_through_overlays_are_not_covering():
    dock = _window(40, OPENWAND_PID, (300, 500, 500, 560), app_window=False)
    overlay = _window(41, 400, (0, 0, 1920, 1080), app_window=False, click_through=True)
    assert _covered(dock, overlay) == []


def test_a_second_full_window_of_the_same_process_covers():
    other_explorer_window = _window(50, APP_PID, (400, 0, 900, 300))
    assert _covered(other_explorer_window) == [(400, 0, 800, 300)]


def test_a_dialog_surface_is_compared_with_its_own_bounds():
    dialog = Surface(60, (200, 150, 600, 450), True)
    app_window_below_counts_as_self = _window(APP_ROOT, APP_PID, (0, 0, 800, 600))
    other = _window(61, 500, (500, 400, 700, 500))
    assert _covered(app_window_below_counts_as_self, other, surface=dialog) == [(500, 400, 600, 450)]


def _bgra(width, height, pattern=b"\x00\xff\x00\xff"):
    return bytearray(pattern * (width * height))


def test_blanked_areas_become_one_flat_colour_and_nothing_else_changes():
    box = (100, 50, 110, 56)  # 10 x 6 pixels at an offset, like a window on screen
    pixels = _bgra(10, 6)
    out = blank_areas(bytes(pixels), box, [(104, 52, 120, 60)])

    def pixel(x, y):
        start = ((y - box[1]) * 10 + (x - box[0])) * 4
        return out[start:start + 4]

    blank = b"\x80\x80\x80\xff"
    assert all(pixel(x, y) == blank for x in range(104, 110) for y in range(52, 56))
    assert all(pixel(x, y) == b"\x00\xff\x00\xff" for x in range(100, 104) for y in range(50, 56))
    assert all(pixel(x, y) == b"\x00\xff\x00\xff" for x in range(100, 110) for y in range(50, 52))
    assert len(out) == len(pixels)


def test_blanking_ignores_areas_outside_the_capture():
    pixels = bytes(_bgra(4, 4))
    assert blank_areas(pixels, (0, 0, 4, 4), [(10, 10, 20, 20)]) == pixels


class _FakeShot:
    def __init__(self, region):
        self.size = (region["width"], region["height"])
        self.bgra = bytes(_bgra(*self.size, b"\x10\x20\x30\xff"))


class _FakeMss:
    """mss with a made-up desktop: a 1920 x 1080 primary and a 1280 x 1024 screen to its left."""

    monitors = [{"left": -1280, "top": 0, "width": 3200, "height": 1080}]

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def grab(self, region):
        self.region = region
        return _FakeShot(region)


@pytest.fixture
def fake_mss(monkeypatch):
    module = types.ModuleType("mss")
    module.MSS = module.mss = _FakeMss
    monkeypatch.setitem(sys.modules, "mss", module)
    return module


def test_grab_blanks_covered_parts_before_the_pixels_leave_capture(fake_mss):
    frame = capture.grab(Surface(1, (100, 100, 300, 200), False), [(250, 150, 400, 400), (0, 0, 50, 50)])

    assert frame.covered == ((250, 150, 300, 200),)
    width = frame.size[0]
    start = ((160 - 100) * width + (260 - 100)) * 4
    assert frame.pixels[start:start + 4] == b"\x80\x80\x80\xff"
    assert frame.pixels[:4] == b"\x10\x20\x30\xff"


def test_grab_without_covering_windows_keeps_the_capture(fake_mss):
    frame = capture.grab(Surface(1, (100, 100, 300, 200), False))
    assert frame.covered == ()
    assert set(frame.pixels[i:i + 4] for i in range(0, len(frame.pixels), 4)) == {b"\x10\x20\x30\xff"}


LEFT, RIGHT = 0x01, 0x02  # VK_LBUTTON, VK_RBUTTON: the physical buttons
LEFT_DOWN, LEFT_UP, RIGHT_DOWN, RIGHT_UP = 0x0001, 0x0002, 0x0004, 0x0008  # RI_MOUSE_* flags


@pytest.mark.parametrize(("flags", "primary", "events"), [
    (LEFT_DOWN, LEFT, [True]),
    (LEFT_UP, LEFT, [False]),
    (LEFT_DOWN | LEFT_UP, LEFT, [True, False]),  # a tap reported in one record
    (RIGHT_DOWN, LEFT, []),
    (0, LEFT, []),
    # Swapped buttons: the physical right button is the primary one.
    (RIGHT_DOWN, RIGHT, [True]),
    (RIGHT_UP, RIGHT, [False]),
    (LEFT_DOWN, RIGHT, []),
])
def test_raw_input_reports_only_the_primary_buttons_presses_and_releases(flags, primary, events):
    assert capture.raw_button_events(flags, primary) == events


def _raw_record(kind, flags):
    import ctypes

    record = capture._RawInputMouse()
    record.header.dwType = kind
    record.header.dwSize = ctypes.sizeof(record)
    record.mouse.state.buttons.usButtonFlags = flags
    return bytes(record)


def test_raw_input_records_are_read_as_getrawinputdata_returns_them():
    assert capture.raw_mouse_events(_raw_record(0, LEFT_DOWN), LEFT) == [True]
    # Keyboard and HID records, and short reads, are ignored.
    assert capture.raw_mouse_events(_raw_record(1, LEFT_DOWN), LEFT) == []
    assert capture.raw_mouse_events(_raw_record(0, LEFT_DOWN)[:10], LEFT) == []


@pytest.mark.skipif(sys.platform != "win32", reason="Raw Input is Windows-only")
def test_raw_input_listener_starts_and_stops_cleanly_or_reports_it_cannot():
    clicks = capture.PrimaryClicks()
    started = clicks.start()
    try:
        assert clicks.running is started
    finally:
        clicks.stop()
    assert not clicks.running
    assert clicks.drain() == []


@pytest.mark.parametrize(("affinity", "blocked"), [(0, False), (0x01, True), (0x11, True)])
def test_capture_is_blocked_only_by_the_display_affinity_of_the_window_read(monkeypatch, affinity, blocked):
    target = object.__new__(capture.WindowTarget)
    target.root = APP_ROOT
    asked = []

    def display_affinity(hwnd):
        asked.append(hwnd)
        return affinity

    monkeypatch.setattr(capture, "display_affinity", display_affinity)

    assert target.capture_blocked(Surface(APP_ROOT, (0, 0, 800, 600), False)) is blocked
    # An active dialog is read instead of the app window, so its own affinity counts.
    assert target.capture_blocked(Surface(70, (100, 100, 300, 200), True)) is blocked
    assert asked == [APP_ROOT, 70]
    # A menu has no affinity of its own.
    assert target.capture_blocked(Surface(71, (10, 10, 200, 300), False)) is False
