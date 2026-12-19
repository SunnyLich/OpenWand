"""Screen guide placement on made-up monitor layouts: negative coordinates, mixed scaling, spanning windows."""
from __future__ import annotations

import sys
import types

import pytest
from PySide6.QtCore import QPoint, QRect, QRectF, QSize, QSizeF

import ui.rewrite_annotation as rewrite_annotation
from core.platform import windows_screen_guide as capture
from core.platform.windows_screen_guide import Surface
from ui.screen_guide import (
    _logical_rect,
    _screen_for,
    caption_rect,
    dock_position,
    prompt_position,
    spotlight_area,
)

TASKBAR = 48  # Qt pixels at the bottom of each screen


class _Screen:
    """A QScreen stand-in. Qt keeps a screen's physical top-left and divides its size by the scale."""

    def __init__(self, name, left, top, width, height, scale=1.0):
        self.name = name
        self.scale = scale
        self._geometry = QRect(left, top, round(width / scale), round(height / scale))

    def geometry(self):
        return QRect(self._geometry)

    def availableGeometry(self):
        return self._geometry.adjusted(0, 0, 0, -TASKBAR)

    def devicePixelRatio(self):
        return self.scale

    def __repr__(self):
        return self.name


# Physical pixels, primary screen first, as Qt lists them.
LEFT_OF_PRIMARY = [_Screen("primary", 0, 0, 1920, 1080), _Screen("left", -1920, 0, 1920, 1080)]
SCALED_PRIMARY = [_Screen("primary", 0, 0, 2560, 1440, 1.5), _Screen("right", 2560, 0, 1920, 1080)]
SCALED_LEFT = [_Screen("primary", 0, 0, 1920, 1080), _Screen("left", -2560, 0, 2560, 1440, 1.5)]
ONE_SCREEN = [_Screen("primary", 0, 0, 1920, 1080)]


@pytest.fixture(autouse=True)
def windows_coordinates(monkeypatch):
    # The physical-to-Qt conversion only runs on Windows; these layouts are made up, so run it anywhere.
    monkeypatch.setattr(rewrite_annotation.sys, "platform", "win32")


def _inside(rect, area):
    rect = QRectF(rect)
    return QRectF(area).contains(rect)


@pytest.mark.parametrize(("screens", "box", "screen", "expected"), [
    pytest.param(LEFT_OF_PRIMARY, (-1500, 100, -900, 500), "left", QRectF(-1500, 100, 600, 400), id="negative-left"),
    pytest.param(SCALED_PRIMARY, (300, 150, 900, 450), "primary", QRectF(200, 100, 400, 200), id="150%"),
    pytest.param(SCALED_PRIMARY, (2660, 100, 3260, 500), "right", QRectF(2660, 100, 600, 400), id="100%-next-to-150%"),
    pytest.param(SCALED_LEFT, (-2260, 150, -1660, 450), "left", QRectF(-2360, 100, 400, 200), id="150%-left-of-100%"),
])
def test_window_pixels_map_to_qt_positions_on_the_screen_showing_them(screens, box, screen, expected):
    rect = _logical_rect(box, screens)

    assert rect == expected
    assert _screen_for(rect, screens).name == screen
    assert _screen_for(rect, screens).geometry().contains(rect.center().toPoint())


def test_a_window_spanning_two_screens_highlights_each_control_on_its_own_screen():
    # 150% primary on the left, 100% screen on the right; the window straddles the edge at x = 2560.
    window = (2000, 200, 3400, 800)
    on_primary = _logical_rect((2100, 300, 2200, 330), SCALED_PRIMARY)
    on_right = _logical_rect((2900, 300, 3000, 330), SCALED_PRIMARY)

    primary_area, primary_hole = spotlight_area(on_primary, _screen_for(on_primary, SCALED_PRIMARY))
    right_area, right_hole = spotlight_area(on_right, _screen_for(on_right, SCALED_PRIMARY))

    assert (primary_area, primary_hole) == (QRect(0, 0, 1707, 960), QRectF(1400, 200, 200 / 3, 20))
    assert (right_area, right_hole) == (QRect(2560, 0, 1920, 1080), QRectF(340, 300, 100, 30))
    # The prompt goes on the screen under the window's centre, wholly inside it.
    prompt = prompt_position(QSize(400, 200), window, SCALED_PRIMARY)
    assert _inside(QRect(prompt, QSize(400, 200)), SCALED_PRIMARY[1].availableGeometry())


def test_a_window_partly_off_the_desktop_uses_the_screen_that_shows_it():
    # Hanging off the left screen's outer edge: its centre is on no screen.
    window = (-2600, 100, -1700, 700)
    rect = _logical_rect(window, LEFT_OF_PRIMARY)

    screen = _screen_for(rect, LEFT_OF_PRIMARY)

    assert screen.name == "left"
    prompt = prompt_position(QSize(400, 200), window, LEFT_OF_PRIMARY)
    assert _inside(QRect(prompt, QSize(400, 200)), screen.availableGeometry())
    dock = dock_position(QSize(360, 60), screen.availableGeometry())
    assert _inside(QRect(dock, QSize(360, 60)), screen.availableGeometry())


def test_a_control_cut_by_the_screen_edge_is_still_highlighted():
    # UI Automation reports the whole control, part of it past the right edge.
    control = _logical_rect((1850, 500, 1990, 530), ONE_SCREEN)

    screen = _screen_for(control, ONE_SCREEN)

    assert screen is ONE_SCREEN[0]
    area, hole = spotlight_area(control, screen)
    caption = caption_rect(hole, area.size(), QSizeF(200, 30))
    assert _inside(caption, QRect(QPoint(0, 0), area.size()))


def test_nothing_on_any_screen_falls_back_to_the_primary_screen():
    assert _screen_for(QRectF(9000, 9000, 50, 50), SCALED_LEFT).name == "primary"
    # Centred on the primary screen's free area (1920 x 1032).
    assert prompt_position(QSize(400, 200), None, SCALED_LEFT) == QPoint(759, 415)


@pytest.mark.parametrize("screen", [SCALED_PRIMARY[0], LEFT_OF_PRIMARY[1], SCALED_LEFT[1]], ids=repr)
def test_dock_sits_at_the_bottom_of_the_screen_and_moves_up_only_off_the_control(screen):
    area = screen.availableGeometry()
    size = QSize(200, 34)
    under_the_bar = QRectF(area.center().x() - 40, area.bottom() - 50, 80, 30)
    low_but_aside = QRectF(area.left() + 100, area.bottom() - 50, 80, 30)

    low = dock_position(size, area)
    high = dock_position(size, area, near=under_the_bar)
    aside = dock_position(size, area, near=low_but_aside)

    for position in (low, high, aside):
        assert _inside(QRect(position, size), area)
    assert low.y() > area.center().y() > high.y()
    assert low.x() == high.x() == area.center().x() - 100
    # A control that is low on the screen but not under the bar leaves the bar where it is.
    assert aside == low
    # Once at the top it stays there, rather than hopping back for the next lookup.
    assert dock_position(size, area, at_top=True) == high
    assert dock_position(size, area, near=QRectF(area.center().x() - 40, area.top() + 10, 80, 30), at_top=True) == low
    # It also keeps off the reply bubble, unless the other side is needed for the control.
    bubble = QRectF(area.center().x() - 60, area.bottom() - 140, 400, 120)
    assert dock_position(size, area, bubble=bubble) == high
    assert dock_position(size, area, bubble=bubble.translated(400, 0)) == low
    at_the_top = QRectF(area.center().x() - 40, area.top() + 10, 80, 30)
    assert dock_position(size, area, near=at_the_top, bubble=bubble) == low


@pytest.mark.parametrize(("hole", "expected"), [
    pytest.param(QRectF(600, 500, 80, 20), QRectF(690, 495, 200, 30), id="beside-on-the-right"),
    pytest.param(QRectF(1880, 500, 30, 20), QRectF(1670, 495, 200, 30), id="right-edge-goes-left"),
    pytest.param(QRectF(100, 1060, 50, 15), QRectF(160, 1042, 200, 30), id="bottom-edge-stays-on-screen"),
    pytest.param(QRectF(-40, 300, 100, 20), QRectF(70, 295, 200, 30), id="control-from-the-screen-to-the-left"),
    pytest.param(QRectF(20, 500, 1880, 20), QRectF(20, 530, 200, 30), id="no-room-beside-goes-below"),
    pytest.param(QRectF(20, 1050, 1880, 20), QRectF(20, 1010, 200, 30), id="no-room-beside-or-below-goes-above"),
])
def test_spotlight_caption_stays_on_its_screen_beside_the_control(hole, expected):
    caption = caption_rect(hole, QSize(1920, 1080), QSizeF(200, 30))

    assert caption == expected
    assert QRectF(0, 0, 1920, 1080).contains(caption)
    # Never on the control itself, and never right under it when there is room beside.
    assert not caption.intersects(hole)


def test_on_a_menu_bar_the_caption_goes_below_instead_of_over_the_next_menu():
    file_menu = QRectF(100, 10, 40, 20)
    menu_bar = [QRectF(150, 10, 40, 20), QRectF(200, 10, 40, 20), QRectF(250, 10, 50, 20)]

    caption = caption_rect(file_menu, QSize(1920, 1080), QSizeF(200, 30), menu_bar)

    assert caption == QRectF(100, 40, 200, 30)
    assert not any(caption.intersects(other) for other in menu_bar)


def test_in_a_menu_the_caption_goes_beside_instead_of_over_the_next_item():
    item = QRectF(100, 100, 120, 20)
    menu = [QRectF(100, 125, 120, 20), QRectF(100, 150, 120, 20), QRectF(100, 75, 120, 20)]

    caption = caption_rect(item, QSize(1920, 1080), QSizeF(200, 30), menu)

    assert caption == QRectF(230, 95, 200, 30)


def test_when_every_place_covers_some_words_the_caption_covers_least():
    control = QRectF(500, 500, 40, 20)
    # Words all round; the fewest are on the left.
    others = [
        QRectF(550, 480, 300, 60), QRectF(280, 500, 20, 10),
        QRectF(400, 530, 400, 40), QRectF(400, 450, 400, 40),
    ]

    caption = caption_rect(control, QSize(1920, 1080), QSizeF(200, 30), others)

    assert caption == QRectF(290, 495, 200, 30)


def test_prompt_larger_than_its_screen_keeps_its_top_left_corner_visible():
    small = _Screen("small", -800, 0, 800, 600)
    position = prompt_position(QSize(1000, 700), (-700, 100, -100, 500), [small])
    assert position == QPoint(-800, 0)


class _Shot:
    def __init__(self, region):
        self.size = (region["width"], region["height"])
        self.bgra = b"\x10\x20\x30\xff" * (region["width"] * region["height"])


class _DesktopMss:
    """A 1920 x 1080 primary and a 1280 x 1024 screen to its left, as mss reports the whole desktop."""

    monitors = [{"left": -1280, "top": 0, "width": 3200, "height": 1080}]

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def grab(self, region):
        self.region = region
        return _Shot(region)


def test_a_window_partly_off_the_desktop_is_captured_and_its_labels_land_where_they_are(monkeypatch):
    module = types.ModuleType("mss")
    module.MSS = module.mss = _DesktopMss
    monkeypatch.setitem(sys.modules, "mss", module)

    frame = capture.grab(Surface(1, (-1500, 100, -1000, 400), False), [(-1600, 100, -1200, 200)])

    assert (frame.origin, frame.size) == ((-1280, 100), (280, 300))
    assert frame.covered == ((-1280, 100, -1200, 200),)
    [label] = capture._labels([[("Save", 100, 150, 40, 12)]], frame)
    assert label == capture.Label("Save", (-1180, 250, -1140, 262))
