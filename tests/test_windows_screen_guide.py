"""Screen guide on Windows: read only the app's own pixels, clicks, capture blocking and the text reader."""
from __future__ import annotations

import ctypes
import sys
import types

import pytest

from core.platform import windows_ocr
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


# --- Text reader: Windows.Media.Ocr through ctypes, in this process ---

class _FakeEngine:
    def __init__(self, *lines, fail=False):
        self.lines = lines
        self.fail = fail
        self.reads = []
        self.released = 0

    def read(self, pixels, size):
        self.reads.append((pixels, size))
        if self.fail:
            raise OSError("The OCR engine failed.")
        return [list(line) for line in self.lines]

    def release(self):
        self.released += 1


@pytest.fixture
def fake_ocr(monkeypatch):
    """Stand-ins for the bridge's engines, so this runs on any machine."""
    state = types.SimpleNamespace(
        english=_FakeEngine([("Export", 10, 4, 50, 12), ("as", 64, 4, 14, 12)]),
        profile=_FakeEngine([("Exportar", 10, 4, 60, 12)]),
        loads=0,
    )

    def load_engines():
        state.loads += 1
        return state.profile or state.english, state.english

    monkeypatch.setattr(windows_ocr, "load_engines", load_engines)
    return state


FRAME = capture.Frame(b"\x00\x00\x00\xff" * 4, (2, 2), (100, 200), (1.0, 1.0))


@pytest.mark.parametrize(("english", "labels"), [
    (True, [capture.Label("Export as", (110, 204, 178, 216))]),
    (False, [capture.Label("Exportar", (110, 204, 170, 216))]),
])
def test_text_reader_uses_english_or_the_users_languages_in_process(fake_ocr, english, labels):
    assert capture.WindowsOcr().recognize(FRAME, english=english) == labels

    used, other = (fake_ocr.english, fake_ocr.profile) if english else (fake_ocr.profile, fake_ocr.english)
    assert used.reads == [(FRAME.pixels, (2, 2))]
    assert other.reads == []


def test_text_reader_loads_its_engines_once_and_close_releases_them(fake_ocr):
    ocr = capture.WindowsOcr()
    ocr.prewarm()
    ocr.prewarm()
    ocr.recognize(FRAME)
    assert fake_ocr.loads == 1

    ocr.close()
    assert (fake_ocr.english.released, fake_ocr.profile.released) == (1, 1)
    ocr.close()
    assert (fake_ocr.english.released, fake_ocr.profile.released) == (1, 1)
    ocr.recognize(FRAME)
    assert fake_ocr.loads == 2


def test_one_engine_serving_both_is_released_once(fake_ocr):
    fake_ocr.profile = None  # none of the user's languages can be read: English serves both
    ocr = capture.WindowsOcr()

    assert [label.text for label in ocr.recognize(FRAME, english=False)] == ["Export as"]
    ocr.close()

    assert fake_ocr.english.released == 1


def test_a_failed_reading_releases_the_engines_and_starts_fresh_next_time(fake_ocr):
    fake_ocr.english.fail = True
    ocr = capture.WindowsOcr()

    with pytest.raises(OSError):
        ocr.recognize(FRAME)

    assert (fake_ocr.english.released, fake_ocr.profile.released) == (1, 1)
    fake_ocr.english.fail = False
    assert ocr.recognize(FRAME)
    assert fake_ocr.loads == 2


@pytest.mark.parametrize(("languages", "profile", "chosen"), [
    (["zh-Hant-HK", "en-US"], "zh engine", ("zh engine", "en-US engine")),
    (["zh-Hant-HK"], "zh engine", ("zh engine", None)),
    # None of the user's languages can be read: English reads for both.
    (["en-GB"], None, ("en-GB engine", "en-GB engine")),
    (["EN"], "fr engine", ("fr engine", "EN engine")),
    (["eng", "fr-FR"], "fr engine", ("fr engine", None)),  # not an English tag
])
def test_engines_are_chosen_for_english_and_the_users_languages(languages, profile, chosen):
    engines = windows_ocr._choose_engines([(tag, tag) for tag in languages], lambda tag: f"{tag} engine", lambda: profile)

    assert engines == chosen


def test_an_english_language_windows_cannot_create_an_engine_for_is_skipped():
    assert windows_ocr._choose_engines([("en-US", "en-US")], lambda _tag: None, lambda: "zh engine") == ("zh engine", None)


def test_text_reader_reports_when_windows_has_no_ocr_language():
    with pytest.raises(RuntimeError, match="No Windows OCR language"):
        windows_ocr._choose_engines([], lambda _tag: "engine", lambda: None)


@pytest.mark.parametrize(("pixels", "size"), [(b"\x00" * 15, (2, 2)), (b"", (0, 0)), (b"\x00" * 16, (4, 2))])
def test_the_bridge_refuses_pixels_that_dont_make_the_picture(pixels, size):
    engine = windows_ocr.OcrEngine(windows_ocr._Object(ctypes.c_void_p()))

    with pytest.raises(ValueError, match="BGRA picture"):
        engine.read(pixels, size)


def test_nothing_imports_pywinrt_or_lists_its_packages():
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    importing = [
        str(path.relative_to(root))
        for folder in ("core", "ui", "runtime", "scripts", "packaging")
        for path in (root / folder).rglob("*.py")
        if re.search(r"^\s*(import|from)\s+winrt\b", path.read_text(encoding="utf-8-sig", errors="replace"), re.MULTILINE)
    ]
    listing = [
        name for name in ("requirements/requirements.txt", "requirements/requirements-windows.lock", "pyproject.toml")
        if (root / name).exists()
        and re.search(r"^\s*winrt", (root / name).read_text(encoding="utf-8"), re.MULTILINE | re.IGNORECASE)
    ]

    assert (importing, listing) == ([], [])


def _on_a_worker(function, *args, **kwargs):
    """Run on a worker thread, as the guide does: the bridge joins that thread to the multithreaded apartment."""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as worker:
        return worker.submit(function, *args, **kwargs).result(timeout=60)


def _need_windows_ocr():
    if sys.platform != "win32":
        pytest.skip("Windows OCR is Windows-only")
    if not _on_a_worker(windows_ocr.recognizer_languages):
        pytest.skip("No Windows OCR language is installed")


def _picture(image):
    return image.convert("RGBA").tobytes("raw", "BGRA"), image.size


def test_the_bridge_reads_a_drawn_word_with_its_box():
    _need_windows_ocr()
    from pathlib import Path

    from PIL import Image, ImageDraw, ImageFont

    font = Path("C:/Windows/Fonts/segoeui.ttf")
    if not font.exists():
        pytest.skip("Segoe UI is not installed")
    image = Image.new("RGB", (400, 140), "white")
    ImageDraw.Draw(image).text((40, 30), "Export", font=ImageFont.truetype(str(font), 24), fill="black")
    ink = Image.eval(image.convert("L"), lambda value: 255 - value).getbbox()

    def read():
        profile, english = windows_ocr.load_engines()
        try:
            return (english or profile).read(*_picture(image))
        finally:
            profile.release()
            if english is not None and english is not profile:
                english.release()

    [[(text, x, y, width, height)]] = _on_a_worker(read)

    assert text == "Export"
    assert all(abs(a - b) <= 3 for a, b in zip((x, y, x + width, y + height), ink, strict=True)), (x, y, width, height, ink)


def test_the_bridge_cancels_a_reading_that_runs_too_long_and_a_fresh_engine_reads_at_once():
    _need_windows_ocr()
    from pathlib import Path

    from PIL import Image, ImageDraw, ImageFont

    font = Path("C:/Windows/Fonts/segoeui.ttf")
    if not font.exists():
        pytest.skip("Segoe UI is not installed")
    image = Image.new("RGB", (3000, 2000), "white")
    draw = ImageDraw.Draw(image)
    face = ImageFont.truetype(str(font), 22)
    for row in range(60):
        draw.text((20, 10 + row * 32), "The quick brown fox jumps over the lazy dog " * 4, font=face, fill="black")

    def read():
        profile, english = windows_ocr.load_engines()
        try:
            with pytest.raises(TimeoutError):
                (english or profile).read(*_picture(image), timeout=0)
        finally:
            profile.release()
            if english is not None and english is not profile:
                english.release()
        profile, english = windows_ocr.load_engines()
        try:
            return (english or profile).read(*_picture(image))
        finally:
            profile.release()
            if english is not None and english is not profile:
                english.release()

    assert len(_on_a_worker(read)) == 60


def test_windows_ocr_reads_a_rendered_window_on_a_worker_thread():
    _need_windows_ocr()
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path

    from PIL import Image, ImageDraw, ImageFont

    font = Path("C:/Windows/Fonts/segoeui.ttf")
    if not font.exists():
        pytest.skip("Segoe UI is not installed")
    image = Image.new("RGB", (700, 120), "white")
    ImageDraw.Draw(image).text((10, 10), "File   Edit   Export as PDF", fill="black", font=ImageFont.truetype(str(font), 22))
    frame = capture.Frame(image.convert("RGBA").tobytes("raw", "BGRA"), image.size, (1000, 500), (1.0, 1.0))
    ocr = capture.WindowsOcr()
    # Like the guide: one worker thread, never the UI thread (the engine can't block a UI thread's apartment).
    with ThreadPoolExecutor(max_workers=1) as worker:
        try:
            rows = worker.submit(ocr.recognize, frame, english=True).result(timeout=30)
        finally:
            worker.submit(ocr.close).result()

    labels = {row.text: row.box for row in rows}
    assert "Export as PDF" in labels
    assert not [name for name in sys.modules if name == "winrt" or name.startswith("winrt.")]
    left, top, right, bottom = labels["Export as PDF"]
    assert 1000 < left < right < 1700 and 500 < top < bottom < 560


# --- Grouping words into labels ---

ONE_TO_ONE = capture.Frame(b"", (1000, 1000), (0, 0), (1.0, 1.0))


def _texts(*lines):
    return [label.text for label in capture._labels([list(line) for line in lines], ONE_TO_ONE)]


def test_stacked_chinese_labels_read_as_vertical_lines_become_whole_labels():
    # Windows OCR reads 準備 above 完成 as two vertical lines: 準 完, then 備 成.
    labels = capture._labels([
        [("準", 190, 35, 22, 21), ("完", 190, 111, 22, 21)],
        [("備", 214, 35, 22, 21), ("成", 214, 111, 22, 21)],
    ], ONE_TO_ONE)

    assert labels == [capture.Label("準備", (190, 35, 236, 56)), capture.Label("完成", (190, 111, 236, 132))]


@pytest.mark.parametrize(("lines", "texts"), [
    # A low comma still shares its line's row.
    pytest.param(
        [[("Sample", 49, 185, 66, 25), ("clicks:", 121, 185, 62, 25), ("0", 189, 186, 10, 20),
          (",", 201, 199, 4, 9), ("0", 209, 186, 10, 20)]],
        ["Sample clicks: 0 , 0"], id="low-comma"),
    pytest.param([[("Export", 10, 10, 50, 14), ("as", 64, 10, 14, 14), ("PDF", 82, 10, 28, 14)]],
                 ["Export as PDF"], id="ascii-multiword"),
    pytest.param([[("File", 10, 10, 30, 14), ("Edit", 80, 10, 28, 14)]], ["File", "Edit"], id="toolbar-gap"),
    # One OCR line across two rows of keys: % above 7.
    pytest.param([[("%", 46, 288, 18, 15), ("7", 50, 424, 10, 15)]], ["%", "7"], id="two-rows"),
    pytest.param([[("標", 67, 69, 17, 17), ("準", 85, 69, 17, 17)]], ["標準"], id="chinese-row"),
    pytest.param([[("OpenWand", 10, 10, 80, 16), ("設", 94, 10, 16, 16), ("定", 111, 10, 16, 16)]],
                 ["OpenWand 設定"], id="mixed"),
    # Korean puts spaces between words.
    pytest.param([[("설정", 10, 10, 30, 16), ("열기", 44, 10, 30, 16)]], ["설정 열기"], id="korean"),
    # Single characters stacked far apart are separate labels, not one.
    pytest.param([[("是", 10, 10, 16, 16), ("否", 10, 60, 16, 16)]], ["是", "否"], id="stacked-apart"),
    pytest.param([[("檔案", 10, 10, 32, 16)], [("編輯", 120, 10, 32, 16)]], ["檔案", "編輯"], id="chinese-toolbar-gap"),
])
def test_words_group_into_labels(lines, texts):
    assert _texts(*lines) == texts


# --- Lone characters ---

def test_only_missing_labels_of_one_or_two_characters_need_the_lone_pass():
    read = [capture.Label("CE", (0, 0, 1, 1)), capture.Label("7", (0, 0, 1, 1))]

    assert capture.short_missing(["Prepare", "Finish"], read) == {}
    assert capture.short_missing(["7", "CE"], read) == {}
    assert capture.short_missing(["7", "C", "0", "準備"], read) == {"c": "C", "0": "0", "準備": "準備"}


def _row_reader(*readings):
    """A reader for the lone pass's rows: one word per dark mark, left to right.

    Each reading lists the words for one call; None skips that mark, as the
    engine skips a character it can't read.
    """
    import numpy as np

    rows = []

    def read(row):
        texts = readings[min(len(rows), len(readings) - 1)]
        rows.append(row)
        dark = (np.asarray(row) < 128).any(axis=0).astype(int)
        edges = np.flatnonzero(np.diff(np.concatenate(([0], dark, [0]))))
        marks = zip(edges[::2].tolist(), edges[1::2].tolist(), strict=True)
        return [[(text, start, 20, end - start, 30) for text, (start, end) in zip(texts, marks, strict=False) if text]]

    read.rows = rows
    return read


def _glyph_frame(origin=(0, 0)):
    """A white window with two dark 10 x 15 marks standing alone, at x 20 and x 100."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (200, 60), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((20, 20, 29, 34), fill="black")
    draw.rectangle((100, 20, 109, 34), fill="black")
    return capture.Frame(image.convert("RGBA").tobytes("raw", "BGRA"), image.size, origin, (1.0, 1.0))


def test_lone_readings_are_spelled_as_the_plan_spells_them_and_mapped_back_to_the_window():
    read = _row_reader(["o", "c"])

    labels = capture.lone_labels(_glyph_frame((500, 300)), [], read, wanted={"0": "0", "c": "C"})

    # The English engine reads a lone 0 as the letter o; C comes back as c.
    # A box runs to the strong edge just past the mark.
    assert labels == [capture.Label("0", (520, 320, 531, 336)), capture.Label("C", (600, 320, 611, 336))]
    [_row] = read.rows  # both found in the first row


def test_lone_readings_that_are_not_wanted_are_dropped():
    assert capture.lone_labels(_glyph_frame(), [], _row_reader(["x", "7"]), wanted={"8": "8"}) == []


def test_an_unread_lone_character_is_read_again_closer_and_beside_one_already_read():
    read = _row_reader(["7", None], ["7", "8"])

    labels = capture.lone_labels(_glyph_frame(), [], read, wanted={"7": "7", "8": "8"})

    assert [label.text for label in labels] == ["7", "8"]
    first, second = read.rows
    assert second.width < first.width  # 1.25 character heights apart instead of 1.5


def test_one_reading_across_two_lone_characters_is_not_trusted():
    def read(row):
        return [[("78", 0, 20, row.width, 30)]]

    assert capture.lone_labels(_glyph_frame(), [], read, wanted={"7": "7", "8": "8"}) == []


def test_a_tall_outlined_key_is_read_in_its_own_row():
    candidates = [(0, 0, 10, 15), (20, 0, 30, 16), (40, 0, 141, 67)]  # 7, 8 and the = key's outline
    assert capture._height_groups(candidates) == [[0, 1], [2]]


@pytest.mark.parametrize(("wanted", "runs"), [
    (["Export as"], False),
    (["Export as", "Save"], False),
    (["7"], True),
    (["7", "Export as"], True),
])
def test_the_lone_pass_runs_only_for_a_missing_short_label(fake_ocr, monkeypatch, wanted, runs):
    calls = []

    def lone_labels(frame, words, read, *, wanted):
        calls.append(wanted)
        return [capture.Label("7", (1, 2, 3, 4))]

    monkeypatch.setattr(capture, "lone_labels", lone_labels)

    labels = capture.WindowsOcr().recognize(FRAME, english=True, wanted=wanted)

    assert calls == ([{"7": "7"}] if runs else [])
    assert [label.text for label in labels] == (["Export as", "7"] if runs else ["Export as"])


def test_a_failing_lone_pass_keeps_the_first_reading_and_starts_fresh_next_time(fake_ocr, monkeypatch):
    def lone_labels(*_args, **_kwargs):
        raise TimeoutError("Windows OCR did not finish within 10 s")

    monkeypatch.setattr(capture, "lone_labels", lone_labels)
    ocr = capture.WindowsOcr()

    assert [label.text for label in ocr.recognize(FRAME, wanted=["7"])] == ["Export as"]
    # A reading that timed out may still hold the engine.
    assert fake_ocr.english.released == 1
    ocr.recognize(FRAME)
    assert fake_ocr.loads == 2


def _keypad(dark):
    """Calculator's Standard keypad, drawn: 99 x 65 keys, digits standing alone in Segoe UI."""
    from pathlib import Path

    from PIL import Image, ImageDraw, ImageFont

    font = Path("C:/Windows/Fonts/segoeui.ttf")
    if not font.exists():
        pytest.skip("Segoe UI is not installed")
    rows = [["%", "CE", "C", "\u232b"], ["7", "8", "9", "\u00d7"], ["4", "5", "6", "\u2212"],
            ["1", "2", "3", "+"], ["+/\u2212", "0", ".", "="]]
    background, key, ink = ((32, 32, 32), (59, 59, 59), (255, 255, 255)) if dark else ((243, 243, 243), (255, 255, 255), (27, 27, 27))
    image = Image.new("RGB", (418, 40 + 68 * len(rows)), background)
    draw = ImageDraw.Draw(image)
    face = ImageFont.truetype(str(font), 20)
    keys = {}
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            box = (6 + c * 102, 34 + r * 68, 105 + c * 102, 99 + r * 68)
            draw.rounded_rectangle(box, radius=5, fill=(0, 95, 184) if text == "=" else key)
            draw.text(((box[0] + box[2]) // 2, (box[1] + box[3]) // 2), text, font=face, fill=ink, anchor="mm")
            keys[text] = box
    return image, keys


def _read_on_a_worker(ocr, frame, **options):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as worker:
        try:
            return worker.submit(ocr.recognize, frame, **options).result(timeout=60)
        finally:
            worker.submit(ocr.close).result()


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_windows_ocr_finds_calculator_keys_that_stand_alone(dark):
    _need_windows_ocr()
    image, keys = _keypad(dark)
    origin = (1000, 500)
    frame = capture.Frame(image.convert("RGBA").tobytes("raw", "BGRA"), image.size, origin, (1.0, 1.0))

    labels = _read_on_a_worker(capture.WindowsOcr(), frame, english=True, wanted=["7", "C", "0"])

    for text in ("7", "C", "0"):
        [box] = [label.box for label in labels if label.text == text]
        left, top, right, bottom = keys[text]
        centre = ((box[0] + box[2]) / 2 - origin[0], (box[1] + box[3]) / 2 - origin[1])
        assert left < centre[0] < right and top < centre[1] < bottom, text
