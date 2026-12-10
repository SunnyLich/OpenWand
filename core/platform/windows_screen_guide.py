"""Foreground window capture, Raw Input clicks and in-process Windows OCR for the screen guide."""
from __future__ import annotations

import ctypes
import logging
import os
import queue
import threading
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from ctypes import wintypes
from dataclasses import dataclass
from itertools import pairwise

from core.screen_guide import MAX_ROWS, label_key

log = logging.getLogger(__name__)

type Rect = tuple[int, int, int, int]

_GA_ROOT = 2
_GA_ROOTOWNER = 3
_GW_OWNER = 4
_GW_HWNDNEXT = 2
_GWL_STYLE = -16
_GWL_EXSTYLE = -20
_WS_CHILD = 0x40000000
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_TOPMOST = 0x00000008
_WS_EX_NOACTIVATE = 0x08000000
_DWMWA_CLOAKED = 14
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_WS_CAPTION = 0x00C00000
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
# What a covered part of the app looks like to the text reader: one flat colour, so no text.
_BLANK_BGRA = b"\x80\x80\x80\xff"
_SM_SWAPBUTTON = 23
_VK_LBUTTON = 0x01
_VK_RBUTTON = 0x02
_SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
_MIN_GUIDE_SIZE = (160, 100)


@dataclass(frozen=True)
class Surface:
    hwnd: int
    box: Rect
    dialog: bool


@dataclass(frozen=True)
class Frame:
    pixels: bytes
    size: tuple[int, int]
    origin: tuple[int, int]
    scale: tuple[float, float]
    # Parts of the window that other windows covered and that were blanked out.
    covered: tuple[Rect, ...] = ()


@dataclass(frozen=True)
class OtherWindow:
    """A visible top-level window above the surface being read, as the covering check sees it."""

    hwnd: int
    pid: int
    root_owner: int
    box: Rect
    # An unowned window with a title bar: a full window of its own, not a menu or popup.
    app_window: bool
    # Layered and click-through: an overlay that clicks pass through, like OpenWand's spotlight.
    click_through: bool


@dataclass(frozen=True)
class Label:
    text: str
    box: Rect


class _GuiThreadInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND), ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


def _user32():
    user = ctypes.windll.user32
    user.GetForegroundWindow.restype = wintypes.HWND
    user.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
    user.GetAncestor.restype = wintypes.HWND
    user.WindowFromPoint.argtypes = (wintypes.POINT,)
    user.WindowFromPoint.restype = wintypes.HWND
    user.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
    user.GetWindow.restype = wintypes.HWND
    user.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
    user.GetWindowLongW.restype = ctypes.c_long
    user.GetTopWindow.argtypes = (wintypes.HWND,)
    user.GetTopWindow.restype = wintypes.HWND
    return user


def primary_button_vk() -> int:
    """Return the physical button that acts as the primary (left) click.

    ``GetAsyncKeyState`` and Raw Input report physical buttons, so
    users who swapped buttons in Windows click with the physical right one.
    """
    swapped = bool(ctypes.windll.user32.GetSystemMetrics(_SM_SWAPBUTTON))
    return _VK_RBUTTON if swapped else _VK_LBUTTON


def _cloaked(hwnd: int) -> bool:
    value = ctypes.c_int(0)
    try:
        ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), _DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value),
        )
    except OSError:
        return False
    return bool(value.value)


def display_affinity(hwnd: int) -> int:
    """The window's display affinity: 0 (WDA_NONE), 1 (WDA_MONITOR) or 0x11 (WDA_EXCLUDEFROMCAPTURE)."""
    affinity = wintypes.DWORD(0)
    try:
        if not ctypes.windll.user32.GetWindowDisplayAffinity(wintypes.HWND(hwnd), ctypes.byref(affinity)):
            return 0
    except (AttributeError, OSError):
        return 0
    return int(affinity.value)


def window_title(hwnd: int) -> str:
    user = ctypes.windll.user32
    length = int(user.GetWindowTextLengthW(wintypes.HWND(hwnd)) or 0)
    if length <= 0:
        return ""
    buffer = ctypes.create_unicode_buffer(min(length, 1024) + 1)
    user.GetWindowTextW(wintypes.HWND(hwnd), buffer, len(buffer))
    return " ".join(buffer.value.split())


def guidable(hwnd: int, *, is_own: Callable[[int], bool]) -> bool:
    """Whether a top-level window is an ordinary app window the user works in.

    Always-on-top windows, tool palettes, owned popups, cloaked (hidden) store
    apps, minimized and tiny windows, the desktop, the taskbar, and OpenWand's
    own windows are never guided.
    """
    user = _user32()
    if not hwnd or not user.IsWindow(wintypes.HWND(hwnd)) or not user.IsWindowVisible(wintypes.HWND(hwnd)):
        return False
    if user.IsIconic(wintypes.HWND(hwnd)) or int(user.GetAncestor(hwnd, _GA_ROOT) or 0) != hwnd:
        return False
    if user.GetWindow(hwnd, _GW_OWNER) or _class_name(user, hwnd) in _SHELL_CLASSES:
        return False
    style = int(user.GetWindowLongW(hwnd, _GWL_STYLE)) & 0xFFFFFFFF
    extended = int(user.GetWindowLongW(hwnd, _GWL_EXSTYLE)) & 0xFFFFFFFF
    if style & _WS_CHILD or extended & (_WS_EX_TOOLWINDOW | _WS_EX_TOPMOST | _WS_EX_NOACTIVATE):
        return False
    left, top, right, bottom = _window_rect(user, hwnd)
    if right - left < _MIN_GUIDE_SIZE[0] or bottom - top < _MIN_GUIDE_SIZE[1]:
        return False
    pid, _ = _pid_and_thread(user, hwnd)
    if not pid or pid == os.getpid() or is_own(hwnd) or _cloaked(hwnd):
        return False
    return bool(window_title(hwnd))


def find_guide_window(hwnd: int = 0, *, is_own: Callable[[int], bool]) -> int:
    """Return the app window a guide may run in, or 0.

    With ``hwnd`` (the window captured when the user pressed the hotkey) only
    that window is checked. Without it, the foreground app is used; when the
    foreground is OpenWand itself (for example Chat), the app directly behind
    OpenWand's windows is used, skipping anything that is not an ordinary app
    window.
    """
    user = _user32()
    if hwnd:
        root = int(user.GetAncestor(hwnd, _GA_ROOTOWNER) or 0)
        return root if guidable(root, is_own=is_own) else 0
    foreground = int(user.GetForegroundWindow() or 0)
    root = int(user.GetAncestor(foreground, _GA_ROOTOWNER) or 0) if foreground else 0
    if root and guidable(root, is_own=is_own):
        return root
    if not root or not is_own(root):
        return 0
    seen: set[int] = set()
    current = int(user.GetWindow(root, _GW_HWNDNEXT) or 0)
    while current and current not in seen and len(seen) < 400:
        seen.add(current)
        if guidable(current, is_own=is_own):
            return current
        if user.IsWindowVisible(wintypes.HWND(current)) and not is_own(current):
            extended = int(user.GetWindowLongW(current, _GWL_EXSTYLE)) & 0xFFFFFFFF
            if not (extended & (_WS_EX_TOOLWINDOW | _WS_EX_TOPMOST | _WS_EX_NOACTIVATE)) and not _cloaked(current):
                # The first ordinary visible window behind OpenWand is the
                # one the user last worked in; if it can't be guided, none is.
                if not user.GetWindow(current, _GW_OWNER) and not user.IsIconic(wintypes.HWND(current)):
                    left, top, right, bottom = _window_rect(user, current)
                    if right - left >= _MIN_GUIDE_SIZE[0] and bottom - top >= _MIN_GUIDE_SIZE[1]:
                        return 0
        current = int(user.GetWindow(current, _GW_HWNDNEXT) or 0)
    return 0


def _pid_and_thread(user, hwnd: int) -> tuple[int, int]:
    pid = wintypes.DWORD()
    thread = user.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return pid.value, int(thread)


def _class_name(user, hwnd: int) -> str:
    name = ctypes.create_unicode_buffer(256)
    user.GetClassNameW(wintypes.HWND(hwnd), name, len(name))
    return name.value


def _window_rect(user, hwnd: int) -> Rect:
    rect = wintypes.RECT()
    user.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect))
    return (rect.left, rect.top, rect.right, rect.bottom)


def _visible_rect(user, hwnd: int) -> Rect:
    """The window as drawn on screen.

    ``GetWindowRect`` includes the invisible resize border (about 8 px at
    100% scaling), so pixels of whatever is behind the window would be read
    too. DWM's extended frame bounds stop at the visible edge.
    """
    rect = wintypes.RECT()
    try:
        result = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), _DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect),
        )
    except OSError:
        result = -1
    if result != 0 or rect.right <= rect.left or rect.bottom <= rect.top:
        return _window_rect(user, hwnd)
    return (rect.left, rect.top, rect.right, rect.bottom)


def intersection(first: Rect, second: Rect) -> Rect | None:
    left, top = max(first[0], second[0]), max(first[1], second[1])
    right, bottom = min(first[2], second[2]), min(first[3], second[3])
    return (left, top, right, bottom) if left < right and top < bottom else None


def covering_areas(
    windows: Iterable[OtherWindow], surface: Surface, *, root: int, pid: int, own_pid: int,
) -> list[Rect]:
    """Parts of the surface that windows of other apps cover, topmost windows included.

    ``windows`` are the visible windows above the surface. The app's own
    dialogs, menus, popups and tooltips are never covering, whichever process
    draws them (Store and WebView2 apps use helper processes), and neither are
    OpenWand's spotlight and dock. Another full window of the same process
    (a second Explorer window, say) does cover.
    """
    areas: list[Rect] = []
    for window in windows:
        if window.hwnd in {surface.hwnd, root} or window.root_owner == root or window.pid == own_pid:
            continue
        if window.click_through or (window.pid == pid and not window.app_window):
            continue
        area = intersection(window.box, surface.box)
        if area is not None:
            areas.append(area)
    return areas


def blank_areas(pixels: bytes, box: Rect, areas: Sequence[Rect]) -> bytes:
    """Paint covered parts of a BGRA capture of ``box`` one flat colour so no text is read there."""
    width = box[2] - box[0]
    data = bytearray(pixels)
    stride = width * 4
    for area in areas:
        clipped = intersection(area, box)
        if clipped is None:
            continue
        start_x = clipped[0] - box[0]
        row = _BLANK_BGRA * (clipped[2] - clipped[0])
        for y in range(clipped[1] - box[1], clipped[3] - box[1]):
            start = y * stride + start_x * 4
            data[start:start + len(row)] = row
    return bytes(data)


class WindowTarget:
    """Track one original app, its owned dialogs, and its native menus."""

    def __init__(self, hwnd: int) -> None:
        self.user = _user32()
        self.root = int(self.user.GetAncestor(hwnd, _GA_ROOTOWNER) or 0)
        self.pid, _ = _pid_and_thread(self.user, self.root)
        if not self.pid or self.pid == os.getpid() or _class_name(self.user, self.root) in _SHELL_CLASSES:
            raise ValueError("Open a window to guide first.")
        self.primary = primary_button_vk()

    @property
    def name(self) -> str:
        return window_title(self.root)

    def alive(self) -> bool:
        return bool(self.user.IsWindow(wintypes.HWND(self.root)))

    def box(self) -> Rect:
        return _visible_rect(self.user, self.root)

    def belongs(self, hwnd: int) -> bool:
        pid, _ = _pid_and_thread(self.user, hwnd)
        return pid == self.pid and self.user.GetAncestor(hwnd, _GA_ROOTOWNER) == self.root

    def surface(self) -> Surface | None:
        hwnd = int(self.user.GetForegroundWindow() or 0)
        if not self.belongs(hwnd):
            return None
        _, thread = _pid_and_thread(self.user, hwnd)
        info = _GuiThreadInfo(cbSize=ctypes.sizeof(_GuiThreadInfo))
        self.user.GetGUIThreadInfo(thread, ctypes.byref(info))
        if info.hwndMenuOwner:
            menus: list[int] = []
            callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            @callback_type
            def find_menu(window, _data):
                if self.user.IsWindowVisible(wintypes.HWND(window)) and _class_name(self.user, window) == "#32768":
                    menus.append(int(window))
                return True

            self.user.EnumThreadWindows(thread, find_menu, 0)
            if menus:
                menu = menus[0]
                # Menus have no invisible border.
                return Surface(menu, _window_rect(self.user, menu), False)
        return Surface(hwnd, _visible_rect(self.user, hwnd), hwnd != self.root)

    def capture_blocked(self, surface: Surface) -> bool:
        """Whether the window being read asked Windows to keep it out of screen captures.

        Only the display affinity (WDA_MONITOR or WDA_EXCLUDEFROMCAPTURE) of the
        app window, or of its active dialog, says so. A black or white picture
        alone never does: it may be dark, empty or still drawing. Menus have
        no affinity of their own.
        """
        if surface.hwnd != self.root and not surface.dialog:
            return False
        return display_affinity(surface.hwnd) != 0

    def covered_areas(self, surface: Surface) -> list[Rect]:
        """Parts of the surface other apps' windows cover right now, to blank before reading text."""
        return covering_areas(self._windows_above(surface), surface, root=self.root, pid=self.pid, own_pid=os.getpid())

    def _windows_above(self, surface: Surface) -> list[OtherWindow]:
        user = self.user
        windows: list[OtherWindow] = []
        seen: set[int] = set()
        current = int(user.GetTopWindow(None) or 0)
        while current and current not in seen and len(seen) < 4000:
            seen.add(current)
            if current == surface.hwnd:
                return windows
            handle = wintypes.HWND(current)
            if user.IsWindowVisible(handle) and not user.IsIconic(handle) and not _cloaked(current):
                style = int(user.GetWindowLongW(current, _GWL_STYLE)) & 0xFFFFFFFF
                extended = int(user.GetWindowLongW(current, _GWL_EXSTYLE)) & 0xFFFFFFFF
                pid, _ = _pid_and_thread(user, current)
                windows.append(OtherWindow(
                    current, pid, int(user.GetAncestor(current, _GA_ROOTOWNER) or 0), _visible_rect(user, current),
                    app_window=not user.GetWindow(current, _GW_OWNER) and style & _WS_CAPTION == _WS_CAPTION,
                    click_through=bool(extended & _WS_EX_TRANSPARENT) and bool(extended & _WS_EX_LAYERED),
                ))
            current = int(user.GetWindow(current, _GW_HWNDNEXT) or 0)
        # The surface was not found in the z-order (it closed meanwhile): nothing is known to cover it.
        return []

    def accepts_point(self, surface: Surface, x: int, y: int) -> bool:
        """Whether a click at this point reaches the app rather than a covering window.

        Store apps (hosted by ApplicationFrameHost) and WebView2 apps draw their
        content in child windows of another process, so the hit is compared by
        its top-level window, not only by process.
        """
        hit = int(self.user.WindowFromPoint(wintypes.POINT(x, y)) or 0)
        if not hit:
            return False
        if hit == surface.hwnd or self.belongs(hit):
            return True
        root = int(self.user.GetAncestor(hit, _GA_ROOT) or 0)
        return root in {surface.hwnd, self.root} or int(self.user.GetAncestor(hit, _GA_ROOTOWNER) or 0) == self.root

    def control_box(self, surface: Surface, label: Rect) -> Rect | None:
        """Return a classic child control's bounds around a label, when there is one."""
        x, y = (label[0] + label[2]) // 2, (label[1] + label[3]) // 2
        hit = int(self.user.WindowFromPoint(wintypes.POINT(x, y)) or 0)
        if not hit or hit in {surface.hwnd, self.root}:
            return None
        if int(self.user.GetAncestor(hit, _GA_ROOT) or 0) not in {surface.hwnd, self.root}:
            return None
        left, top, right, bottom = _window_rect(self.user, hit)
        label_area = max(1, (label[2] - label[0]) * (label[3] - label[1]))
        width, height = right - left, bottom - top
        if not (left <= label[0] and top <= label[1] and right >= label[2] and bottom >= label[3]):
            return None
        if width > 640 or height > 160 or width * height > label_area * 24:
            return None
        return (left, top, right, bottom)

    def mouse(self) -> tuple[bool, tuple[int, int]]:
        point = wintypes.POINT()
        self.user.GetCursorPos(ctypes.byref(point))
        return bool(self.user.GetAsyncKeyState(self.primary) & 0x8000), (point.x, point.y)

    def secondary_down(self) -> bool:
        other = _VK_LBUTTON if self.primary == _VK_RBUTTON else _VK_RBUTTON
        return bool(self.user.GetAsyncKeyState(other) & 0x8000)

    def key_down(self, code: int) -> bool:
        return bool(self.user.GetAsyncKeyState(code) & 0x8000)


def native_window_rect(hwnd: int) -> Rect:
    return _window_rect(_user32(), hwnd)


class _RawInputDevice(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", wintypes.USHORT), ("usUsage", wintypes.USHORT),
        ("dwFlags", wintypes.DWORD), ("hwndTarget", wintypes.HWND),
    ]


class _RawInputHeader(ctypes.Structure):
    _fields_ = [
        ("dwType", wintypes.DWORD), ("dwSize", wintypes.DWORD),
        ("hDevice", wintypes.HANDLE), ("wParam", wintypes.WPARAM),
    ]


class _RawMouseButtons(ctypes.Structure):
    _fields_ = [("usButtonFlags", wintypes.USHORT), ("usButtonData", wintypes.USHORT)]


class _RawMouseButtonState(ctypes.Union):
    _fields_ = [("ulButtons", wintypes.ULONG), ("buttons", _RawMouseButtons)]


class _RawMouse(ctypes.Structure):
    _fields_ = [
        ("usFlags", wintypes.USHORT), ("state", _RawMouseButtonState), ("ulRawButtons", wintypes.ULONG),
        ("lLastX", wintypes.LONG), ("lLastY", wintypes.LONG), ("ulExtraInformation", wintypes.ULONG),
    ]


class _RawInputMouse(ctypes.Structure):
    _fields_ = [("header", _RawInputHeader), ("mouse", _RawMouse)]


class _WindowClass(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT), ("lpfnWndProc", ctypes.c_void_p), ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
    ]


# Raw mouse button flags (RI_MOUSE_*) for the physical left and right buttons: (down, up).
_RAW_BUTTON_FLAGS = {_VK_LBUTTON: (0x0001, 0x0002), _VK_RBUTTON: (0x0004, 0x0008)}
_RIM_TYPEMOUSE = 0


def raw_button_events(button_flags: int, primary: int) -> list[bool]:
    """The primary button's presses (True) and releases (False) in one raw mouse event.

    Raw Input reports physical buttons, so with swapped buttons the primary is
    the physical right button.
    """
    down, up = _RAW_BUTTON_FLAGS[primary]
    return [pressed for pressed, flag in ((True, down), (False, up)) if button_flags & flag]


def raw_mouse_events(data: bytes, primary: int) -> list[bool]:
    """Read one RAWINPUT record as GetRawInputData returns it."""
    if len(data) < ctypes.sizeof(_RawInputMouse):
        return []
    record = _RawInputMouse.from_buffer_copy(data[:ctypes.sizeof(_RawInputMouse)])
    if record.header.dwType != _RIM_TYPEMOUSE:
        return []
    return raw_button_events(record.mouse.state.buttons.usButtonFlags, primary)


class PrimaryClicks:
    """Record primary-button presses and releases with Raw Input.

    A hidden message-only window on its own thread registers for raw mouse
    input with RIDEV_INPUTSINK, so Windows hands it a copy of every button
    event, whichever app is in front, after the event has already gone to
    that app. Unlike a low-level mouse hook, the pointer never waits on
    Python. Events queue up, so taps shorter than a polling interval
    (touchpad taps) still count. When raw input can't be registered,
    ``start`` returns False and the guide polls the button state instead.
    """

    _WM_INPUT = 0x00FF
    _WM_QUIT = 0x0012
    _RIDEV_REMOVE = 0x00000001
    _RIDEV_INPUTSINK = 0x00000100
    _RID_INPUT = 0x10000003
    _HWND_MESSAGE = -3
    _ERROR_CLASS_ALREADY_EXISTS = 1410
    _CLASS_NAME = "OpenWandScreenGuideRawInput"

    def __init__(self) -> None:
        self._events: queue.SimpleQueue[tuple[bool, tuple[int, int]]] = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._ready = threading.Event()
        self._running = False
        self._primary = _VK_LBUTTON

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> bool:
        if self._running:
            return True
        self.drain()
        self._primary = primary_button_vk()
        self._ready.clear()
        thread = threading.Thread(target=self._run, name="Screen guide raw mouse input", daemon=True)
        self._thread = thread
        thread.start()
        self._ready.wait(2.0)
        return self._running

    def stop(self) -> None:
        thread, self._thread = self._thread, None
        if thread is not None and self._thread_id:
            ctypes.windll.user32.PostThreadMessageW(self._thread_id, self._WM_QUIT, 0, 0)
            thread.join(timeout=2.0)
        self._running = False
        self._thread_id = 0
        self.drain()

    def drain(self) -> list[tuple[bool, tuple[int, int]]]:
        events = []
        while True:
            try:
                events.append(self._events.get_nowait())
            except queue.Empty:
                return events

    @staticmethod
    def _api():
        user = ctypes.WinDLL("user32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        user.RegisterClassW.argtypes = (ctypes.POINTER(_WindowClass),)
        user.RegisterClassW.restype = wintypes.ATOM
        user.CreateWindowExW.argtypes = (
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        )
        user.CreateWindowExW.restype = wintypes.HWND
        user.DestroyWindow.argtypes = (wintypes.HWND,)
        user.RegisterRawInputDevices.argtypes = (ctypes.POINTER(_RawInputDevice), wintypes.UINT, wintypes.UINT)
        user.RegisterRawInputDevices.restype = wintypes.BOOL
        user.GetRawInputData.argtypes = (
            wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID, ctypes.POINTER(wintypes.UINT), wintypes.UINT,
        )
        user.GetRawInputData.restype = wintypes.UINT
        user.GetMessagePos.restype = wintypes.DWORD
        kernel.GetModuleHandleW.restype = wintypes.HMODULE
        return user, kernel

    def _run(self) -> None:
        user, kernel = self._api()
        instance = kernel.GetModuleHandleW(None)
        window_class = _WindowClass(
            lpfnWndProc=ctypes.cast(user.DefWindowProcW, ctypes.c_void_p).value,
            hInstance=instance, lpszClassName=self._CLASS_NAME,
        )
        if not user.RegisterClassW(ctypes.byref(window_class)) and ctypes.get_last_error() != self._ERROR_CLASS_ALREADY_EXISTS:
            self._ready.set()
            return
        hwnd = user.CreateWindowExW(
            0, self._CLASS_NAME, None, 0, 0, 0, 0, 0, wintypes.HWND(self._HWND_MESSAGE), None, instance, None,
        )
        if not hwnd:
            self._ready.set()
            return
        device = _RawInputDevice(0x01, 0x02, self._RIDEV_INPUTSINK, hwnd)  # generic desktop, mouse
        if not user.RegisterRawInputDevices(ctypes.byref(device), 1, ctypes.sizeof(device)):
            user.DestroyWindow(hwnd)
            self._ready.set()
            return
        message = wintypes.MSG()
        # Create this thread's message queue before stop() may post WM_QUIT.
        user.PeekMessageW(ctypes.byref(message), None, 0x0400, 0x0400, 0)
        self._thread_id = int(kernel.GetCurrentThreadId())
        self._running = True
        self._ready.set()
        buffer = ctypes.create_string_buffer(256)
        size = wintypes.UINT()
        header_size = ctypes.sizeof(_RawInputHeader)
        try:
            while user.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                if message.message == self._WM_INPUT:
                    size.value = len(buffer)
                    read = user.GetRawInputData(message.lParam, self._RID_INPUT, buffer, ctypes.byref(size), header_size)
                    if read != 0xFFFFFFFF:
                        pressed = raw_mouse_events(buffer.raw[:read], self._primary)
                        if pressed:
                            # Where the pointer was when Windows queued this input.
                            position = int(user.GetMessagePos())
                            point = (ctypes.c_short(position & 0xFFFF).value, ctypes.c_short(position >> 16).value)
                            for down in pressed:
                                self._events.put((down, point))
                user.TranslateMessage(ctypes.byref(message))
                user.DispatchMessageW(ctypes.byref(message))
        finally:
            device.dwFlags = self._RIDEV_REMOVE
            device.hwndTarget = None
            user.RegisterRawInputDevices(ctypes.byref(device), 1, ctypes.sizeof(device))
            user.DestroyWindow(hwnd)
            self._running = False


def grab(surface: Surface, covered: Sequence[Rect] = ()) -> Frame:
    """Grab only the foreground app or its open menu. Keep pixels in memory.

    ``covered`` parts (other apps' windows on top) are blanked before anything reads the pixels.
    """
    import mss
    from PIL import Image

    left, top, right, bottom = surface.box
    mss_factory = getattr(mss, "MSS", mss.mss)
    with mss_factory() as capture:
        desktop = capture.monitors[0]
        left = max(left, desktop["left"])
        top = max(top, desktop["top"])
        right = min(right, desktop["left"] + desktop["width"])
        bottom = min(bottom, desktop["top"] + desktop["height"])
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0:
            raise ValueError("The window is outside the desktop.")
        image = capture.grab({"left": left, "top": top, "width": width, "height": height})
    box = (left, top, right, bottom)
    blanked = tuple(area for area in (intersection(area, box) for area in covered) if area is not None)
    pixels = blank_areas(image.bgra, box, blanked) if blanked else image.bgra
    if max(width, height) <= 4096:
        return Frame(pixels, (width, height), (left, top), (1.0, 1.0), blanked)
    resized = Image.frombytes("RGB", image.size, pixels, "raw", "BGRX")
    resized.thumbnail((4096, 4096))
    return Frame(
        resized.convert("RGBA").tobytes("raw", "BGRA"), resized.size,
        (left, top), (width / resized.width, height / resized.height), blanked,
    )


type _Word = tuple[str, int, int, int, int]  # text, x, y, width, height in the picture's pixels


def _screen_box(frame: Frame, left: float, top: float, right: float, bottom: float) -> Rect:
    ox, oy = frame.origin
    sx, sy = frame.scale
    return ox + round(left * sx), oy + round(top * sy), ox + round(right * sx), oy + round(bottom * sy)


def _wide(char: str) -> bool:
    return unicodedata.east_asian_width(char) in ("W", "F")


def _unspaced(char: str) -> bool:
    """Chinese and Japanese characters: written without spaces. Korean puts spaces between words."""
    hangul = "\u1100" <= char <= "\u11ff" or "\u3130" <= char <= "\u318f" or "\uac00" <= char <= "\ud7af"
    return _wide(char) and not hangul


def _same_row(a: _Word, b: _Word, share: float) -> bool:
    """Whether two words overlap vertically by at least ``share`` of the shorter one's height."""
    overlap = min(a[2] + a[4], b[2] + b[4]) - max(a[2], b[2])
    return overlap >= share * min(a[4], b[4])


def _all_wide(group: list[_Word]) -> bool:
    chars = [char for word in group for char in word[0] if not char.isspace()]
    return bool(chars) and all(_wide(char) for char in chars)


def _joined(group: list[_Word]) -> str:
    text = group[0][0]
    for previous, word in pairwise(group):
        unspaced = previous[0] and word[0] and _unspaced(previous[0][-1]) and _unspaced(word[0][0])
        text += ("" if unspaced else " ") + word[0]
    return text


def _join_wide_pieces(groups: list[list[_Word]]) -> list[list[_Word]]:
    """Join groups of East Asian characters that sit side by side on one row.

    Windows OCR reads short labels stacked one above the other (準備 above
    完成) as vertical lines (準 完, 備 成); after those lines are split into
    rows, this puts 準+備 and 完+成 back together.
    """
    while True:
        wide = [index for index, group in enumerate(groups) if _all_wide(group)]
        following: dict[int, tuple[int, int]] = {}  # group -> (gap, the group right after it)
        for i in wide:
            last = groups[i][-1]
            for j in wide:
                first = groups[j][0]
                gap = first[1] - (last[1] + last[3])
                if i != j and _same_row(last, first, 0.5) and -2 <= gap <= max(8, 0.65 * max(last[4], first[4])):
                    if i not in following or gap < following[i][0]:
                        following[i] = (gap, j)
        # Each group is followed by at most one other and follows at most one: the closest.
        before: dict[int, tuple[int, int]] = {}
        for i, (gap, j) in following.items():
            if j not in before or gap < before[j][0]:
                before[j] = (gap, i)
        links = {i: j for j, (_gap, i) in before.items()}
        if not links:
            return groups
        joined: list[list[_Word]] = []
        used: set[int] = set()
        for index in range(len(groups)):
            if index in used or index in before:
                continue
            group = list(groups[index])
            used.add(index)
            step = links.get(index)
            while step is not None and step not in used:
                group += groups[step]
                used.add(step)
                step = links.get(step)
            joined.append(group)
        # A ring of links (boxes that overlap oddly) has no start; keep its groups apart.
        joined += [groups[index] for index in range(len(groups)) if index not in used]
        groups = joined


def _word_groups(lines: list[list[_Word]]) -> list[list[_Word]]:
    """Split OCR lines into labels, then join East Asian pieces back up.

    Windows OCR sometimes joins a toolbar or menu column into one line. A line
    is split where the next word leaves the previous word's row or where a wide
    gap separates two controls; normal multiword labels stay whole.
    """
    groups: list[list[_Word]] = []
    for line in lines:
        current: list[_Word] = []
        for word in line:
            if current:
                last = current[-1]
                gap = word[1] - (last[1] + last[3])
                # 0.2 of a row: a low comma ("Sample clicks: 0 , 0") still shares its line's row.
                if not _same_row(word, last, 0.2) or gap > max(8, word[4] * 0.65):
                    groups.append(current)
                    current = []
            current.append(word)
        if current:
            groups.append(current)
    return _join_wide_pieces(groups)


def _labels(lines: list, frame: Frame) -> list[Label]:
    labels: list[Label] = []
    for group in _word_groups(lines):
        text = _joined(group).strip()[:120]
        if not text:
            continue
        left = min(word[1] for word in group)
        top = min(word[2] for word in group)
        right = max(word[1] + word[3] for word in group)
        bottom = max(word[2] + word[4] for word in group)
        labels.append(Label(text, _screen_box(frame, left, top, right, bottom)))
        if len(labels) == MAX_ROWS:
            return labels
    return labels


# --- Lone characters ---
# Windows OCR skips characters that stand alone, such as the digits on
# Calculator's keys, even enlarged. When the guide wants a label of one or two
# characters that the first reading lacks, they are found from the picture's
# own ink and read again, trimmed and set close together in one row.
_LONE_HEIGHT = (8, 80)  # picture pixels
_LONE_MAX = 80
_LONE_MARGIN = 16
_LONE_ROW_WIDTH = 4000  # before the 2x enlargement; the engine takes up to 10000 px
# Space between characters, in character heights, tried in turn for the ones
# still unread. Further apart (2 heights or more) both engines skip them again;
# closer, the English engine may run them together ("789").
_LONE_SPACINGS = (1.5, 1.25)


def short_missing(wanted: Iterable[str], labels: Iterable[Label]) -> dict[str, str]:
    """The wanted labels of one or two characters that the reading lacks, by label key."""
    found = {label_key(label.text) for label in labels}
    return {
        key: text for text in wanted
        if sum(not char.isspace() for char in text) <= 2 and (key := label_key(text)) and key not in found
    }


def _ink_mask(gray):
    """Strong edges only: text strokes, not the faint fills and borders of buttons."""
    import numpy as np

    pixels = gray.astype(np.int16)
    dx = np.abs(np.diff(pixels, axis=1, prepend=pixels[:, :1]))
    dy = np.abs(np.diff(pixels, axis=0, prepend=pixels[:1, :]))
    return np.maximum(dx, dy) > 60


def _xy_cut(mask, top: int, left: int, out: list[Rect], depth: int = 0) -> list[Rect]:
    """Split the ink at runs of more than 2 empty rows or columns; return each piece's tight box."""
    import numpy as np

    rows = np.flatnonzero(mask.any(axis=1))
    if rows.size == 0 or depth > 40:
        return out
    cols = np.flatnonzero(mask.any(axis=0))
    mask = mask[rows[0]:rows[-1] + 1, cols[0]:cols[-1] + 1]
    top, left = top + int(rows[0]), left + int(cols[0])
    for axis in (0, 1):
        filled = np.flatnonzero(mask.any(axis=1 - axis))
        breaks = np.flatnonzero(np.diff(filled) > 2)
        if breaks.size:
            starts = np.concatenate(([filled[0]], filled[breaks + 1]))
            ends = np.concatenate((filled[breaks], [filled[-1]]))
            for start, end in zip(starts.tolist(), ends.tolist(), strict=True):
                if axis == 0:
                    _xy_cut(mask[start:end + 1, :], top + start, left, out, depth + 1)
                else:
                    _xy_cut(mask[:, start:end + 1], top, left + start, out, depth + 1)
            return out
    out.append((left, top, left + mask.shape[1], top + mask.shape[0]))
    return out


def _overlaps(a: Rect, b: Rect) -> bool:
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])


def _merge_close(boxes: list[Rect]) -> list[Rect]:
    """Join the pieces of one character or short label, such as the strokes of a ÷ or ± sign."""
    merged: list[Rect] = []
    for box in sorted(boxes):
        for index, other in enumerate(merged):
            height = max(box[3] - box[1], other[3] - other[1])
            same_line = min(box[3], other[3]) - max(box[1], other[1]) > -0.2 * height
            if same_line and box[0] - other[2] < 0.35 * height and box[0] >= other[0]:
                merged[index] = (min(box[0], other[0]), min(box[1], other[1]), max(box[2], other[2]), max(box[3], other[3]))
                break
        else:
            merged.append(box)
    return merged


def _lone_candidates(gray, words: list[_Word]) -> list[Rect]:
    """Boxes of lone characters the first reading skipped, in reading order."""
    low, high = _LONE_HEIGHT
    read = [(x - 2, y - 2, x + width + 2, y + height + 2) for _text, x, y, width, height in words]
    # A piece inside a word already read, or taller than any character, can't become one.
    pieces = [
        box for box in _xy_cut(_ink_mask(gray), 0, 0, [])
        if box[3] - box[1] <= high and not any(_overlaps(box, other) for other in read)
    ]
    candidates = []
    for box in _merge_close(pieces):
        width, height = box[2] - box[0], box[3] - box[1]
        if low <= height <= high and 2 <= width <= 2.5 * height and not any(_overlaps(box, other) for other in read):
            candidates.append(box)
    candidates.sort(key=lambda box: (box[1] // 8, box[0]))
    return candidates[:_LONE_MAX]


def _lone_crop(gray, box: Rect):
    """One character, dark on light with full contrast, with a 1 px margin."""
    import numpy as np
    from PIL import Image, ImageOps

    left, top, right, bottom = box
    pixels = np.ascontiguousarray(gray[max(0, top - 1):bottom + 1, max(0, left - 1):right + 1])
    crop = Image.fromarray(pixels)
    if np.median(np.concatenate((pixels[0], pixels[-1]))) < 128:
        crop = ImageOps.invert(crop)
    return ImageOps.autocontrast(crop)


def _height_groups(candidates: list[Rect]) -> list[list[int]]:
    """Candidates of similar height, each group read as its own row.

    One tall box (Calculator's = key, whose outline encloses its glyph) would
    otherwise shrink every digit in the row past reading.
    """
    order = sorted(range(len(candidates)), key=lambda i: candidates[i][3] - candidates[i][1])
    groups: list[list[int]] = []
    for index in order:
        height = candidates[index][3] - candidates[index][1]
        if groups and height <= 1.5 * (candidates[groups[-1][0]][3] - candidates[groups[-1][0]][1]):
            groups[-1].append(index)
        else:
            groups.append([index])
    return [sorted(group, key=lambda i: (candidates[i][1] // 8, candidates[i][0])) for group in groups]


def _read_row(crops: list, read: Callable, spacing: int) -> list[tuple[int, str]]:
    """Set the crops in one row, enlarge it 2x, read it, and give each word to the crop it came from."""
    from PIL import Image

    height = max(crop.height for crop in crops)
    width = sum(crop.width for crop in crops) + spacing * (len(crops) - 1) + 2 * _LONE_MARGIN
    row = Image.new("L", (width, height + 2 * _LONE_MARGIN), 255)
    spans = []
    x = _LONE_MARGIN
    for crop in crops:
        row.paste(crop, (x, _LONE_MARGIN + (height - crop.height) // 2))
        spans.append((x, x + crop.width))
        x += crop.width + spacing
    row = row.resize((row.width * 2, row.height * 2), Image.LANCZOS)
    found = []
    for line in read(row):
        for text, word_x, _word_y, word_width, _word_height in line:
            start, end = word_x / 2, (word_x + word_width) / 2
            hits = [index for index, (left, right) in enumerate(spans) if min(end, right) > max(start, left)]
            if len(hits) > 1:
                continue  # one reading across several characters can't be trusted
            if not hits:
                centre = (start + end) / 2
                nearest = min(range(len(spans)), key=lambda index: abs(sum(spans[index]) / 2 - centre))
                if not spans[nearest][0] - spacing / 2 <= centre <= spans[nearest][1] + spacing / 2:
                    continue
                hits = [nearest]
            found.append((hits[0], text))
    return found


def _lone_found(texts: dict[int, list[str]], wanted: dict[str, str]) -> dict[int, str]:
    """The readings that are wanted labels, by candidate, spelled as the plan spells them."""
    found = {}
    for index, parts in texts.items():
        key = label_key("".join(parts))
        # The English engine reads a lone 0 as the letter o.
        if key == "o" and "0" in wanted and "o" not in wanted:
            key = "0"
        if key in wanted:
            found[index] = wanted[key]
    return found


def lone_labels(frame: Frame, words: list[_Word], read: Callable, *, wanted: dict[str, str]) -> list[Label]:
    """Find the wanted short labels among lone characters the first reading skipped.

    ``words`` are the first reading's words and ``read`` reads a PIL picture with
    the same engine, returning its lines of words. ``wanted`` maps label keys to
    the plan's spelling. Only readings that match a wanted label are returned,
    spelled as the plan spells them ("C", not the "c" the engine reads).
    """
    import numpy as np
    from PIL import Image

    gray = np.asarray(Image.frombytes("RGB", frame.size, frame.pixels, "raw", "BGRX").convert("L"))
    candidates = _lone_candidates(gray, words)
    texts: dict[int, list[str]] = {}
    for group in _height_groups(candidates):
        crops = {index: _lone_crop(gray, candidates[index]) for index in group}
        for factor in _LONE_SPACINGS:
            unread = [index for index in group if index not in texts]
            if not unread or len(set(_lone_found(texts, wanted).values())) == len(wanted):
                break
            # Each character left unread sits between ones already read: the engine
            # skips a character standing alone, and a symbol such as + or an icon
            # can make it skip its neighbours.
            read_ones = [index for index in group if index in texts]
            order = []
            for position, index in enumerate(unread):
                order += read_ones[position:position + 1] + [index]
            order += read_ones[len(unread):]
            spacing = max(6, int(factor * max(crops[index].height for index in order)))
            readings: dict[int, list[str]] = {}
            start = 0
            while start < len(order):
                end, width = start, 2 * _LONE_MARGIN
                while end < len(order) and (end == start or width + crops[order[end]].width + spacing <= _LONE_ROW_WIDTH):
                    width += crops[order[end]].width + spacing
                    end += 1
                row = order[start:end]
                for position, text in _read_row([crops[index] for index in row], read, spacing):
                    readings.setdefault(row[position], []).append(text)
                start = end
            for index in unread:
                if index in readings:
                    texts[index] = readings[index]
    found = _lone_found(texts, wanted)
    order = sorted(found, key=lambda index: (candidates[index][1] // 8, candidates[index][0]))
    return [Label(found[index], _screen_box(frame, *candidates[index])) for index in order]


def _is_english(tag: str) -> bool:
    tag = tag.lower()
    return tag == "en" or tag.startswith("en-")


def _ocr_lines(result) -> list[list[tuple[str, int, int, int, int]]]:
    """Each OCR line as (text, x, y, width, height) words, in the picture's pixels."""
    lines = []
    for line in result.lines:
        words = []
        for word in line.words:
            box = word.bounding_rect
            words.append((word.text, round(box.x), round(box.y), round(box.width), round(box.height)))
        lines.append(words)
    return lines


class WindowsOcr:
    """Read text with Windows' built-in OCR engine (Windows.Media.Ocr), in this process.

    The pywinrt ``winrt-*`` packages call the engine directly, so no helper
    process starts and the pixels never leave OpenWand. Calls come from the
    guide's single OCR worker thread, never the UI thread, and one at a time,
    as the engine allows only one recognition at once. ``prewarm`` loads the
    engines while the user reads the permission prompt; ``close`` drops them
    so Windows can unload the recognizer while no guide runs.
    """

    def __init__(self) -> None:
        # (engine for the user's profile languages, English engine or None)
        self._engines: tuple[object, object | None] | None = None
        self._apartment_thread: int | None = None

    def _join_apartment(self) -> None:
        if self._apartment_thread == threading.get_ident():
            return
        from winrt.runtime import ApartmentType, init_apartment

        try:
            init_apartment(ApartmentType.MULTI_THREADED)
        except OSError:
            pass  # This thread already belongs to an apartment; WinRT works from either kind.
        self._apartment_thread = threading.get_ident()

    def _load(self) -> tuple[object, object | None]:
        self._join_apartment()
        if self._engines is not None:
            return self._engines
        import winrt.windows.globalization  # noqa: F401  # the language objects the engine lists
        from winrt.windows.media.ocr import OcrEngine

        english_language = next(
            (language for language in OcrEngine.available_recognizer_languages if _is_english(language.language_tag)),
            None,
        )
        english = OcrEngine.try_create_from_language(english_language) if english_language is not None else None
        profile = OcrEngine.try_create_from_user_profile_languages() or english
        if profile is None:
            raise RuntimeError("No Windows OCR language is installed.")
        self._engines = (profile, english)
        return self._engines

    def prewarm(self) -> None:
        self._load()

    @staticmethod
    def _read(engine, pixels: bytes, size: tuple[int, int]) -> list[list[_Word]]:
        from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap

        bitmap = SoftwareBitmap.create_copy_from_buffer(pixels, BitmapPixelFormat.BGRA8, *size)
        try:
            return _ocr_lines(engine.recognize_async(bitmap).get())
        finally:
            bitmap.close()

    def recognize(self, frame: Frame, *, english: bool = True, wanted: Iterable[str] = ()) -> list[Label]:
        """Read the frame's labels.

        ``wanted`` holds the labels the guide is looking for. When one of one or
        two characters is missing, lone characters are read in a second pass.
        """
        try:
            profile, english_engine = self._load()
            engine = english_engine if english and english_engine is not None else profile
            lines = self._read(engine, frame.pixels, frame.size)
        except Exception:
            self.close()
            raise
        labels = _labels(lines, frame)
        missing = short_missing(wanted, labels)
        if not missing:
            return labels
        try:
            extra = lone_labels(
                frame, [word for line in lines for word in line],
                lambda row: self._read(engine, row.convert("RGBA").tobytes("raw", "BGRA"), row.size),
                wanted=missing,
            )
        except Exception:
            log.warning("Screen guide could not read lone characters", exc_info=True)
            return labels
        return labels[:MAX_ROWS - len(extra)] + extra

    def close(self) -> None:
        self._engines = None
