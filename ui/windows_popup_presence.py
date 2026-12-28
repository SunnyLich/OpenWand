"""Windows facts about whether a popup is really on screen.

Qt's ``isVisible()`` only says that the popup was asked to show. The intent
picker takes keys away from every other app, so it must check what Windows
actually displays. Every function here is a plain Win32 query that touches no
Qt object, so the keyboard-hook thread can call it even while the UI thread is
stuck.
"""
from __future__ import annotations

import ctypes
import os
import sys

_GA_ROOT = 2
_GWL_EXSTYLE = -20
_WS_EX_SEE_THROUGH = 0x00080000 | 0x00000020  # LAYERED | TRANSPARENT
_DWMWA_CLOAKED = 14
_MODIFIER_KEYS = {"shift": (0x10,), "ctrl": (0x11,), "alt": (0x12,), "win": (0x5B, 0x5C)}
_MOUSE_BUTTONS = (0x01, 0x02, 0x04)
_user32 = None
_dwmapi = None


def _load():
    """Return private user32/dwmapi handles with typed signatures."""
    global _user32, _dwmapi
    if _user32 is None and sys.platform == "win32":
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        for name, result, arguments in (
            ("IsWindowVisible", wintypes.BOOL, (wintypes.HWND,)),
            ("IsIconic", wintypes.BOOL, (wintypes.HWND,)),
            ("GetWindowRect", wintypes.BOOL, (wintypes.HWND, ctypes.POINTER(wintypes.RECT))),
            ("WindowFromPoint", wintypes.HWND, (wintypes.POINT,)),
            ("GetAncestor", wintypes.HWND, (wintypes.HWND, wintypes.UINT)),
            ("GetWindowLongW", ctypes.c_long, (wintypes.HWND, ctypes.c_int)),
            ("GetForegroundWindow", wintypes.HWND, ()),
            (
                "GetWindowThreadProcessId",
                wintypes.DWORD,
                (wintypes.HWND, ctypes.POINTER(wintypes.DWORD)),
            ),
            ("MonitorFromWindow", ctypes.c_void_p, (wintypes.HWND, wintypes.DWORD)),
            ("GetAsyncKeyState", ctypes.c_short, (ctypes.c_int,)),
            ("GetCursorPos", wintypes.BOOL, (ctypes.POINTER(wintypes.POINT),)),
        ):
            function = getattr(user32, name)
            function.restype = result
            function.argtypes = arguments
        _dwmapi = ctypes.WinDLL("dwmapi")
        _user32 = user32
    return _user32


def is_own_window(hwnd: int) -> bool:
    """Return whether a window belongs to this process."""
    user32 = _load()
    if user32 is None or not hwnd:
        return False
    from ctypes import wintypes

    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
    return int(pid.value) == os.getpid()


def foreground_window() -> int:
    """Return the window that currently receives typing, or 0 between windows."""
    user32 = _load()
    return int(user32.GetForegroundWindow() or 0) if user32 is not None else 0


def is_displayed(hwnd: int) -> bool:
    """Return whether Windows shows this window on a connected monitor.

    False for a window that is hidden, minimized, cloaked (for example on
    another virtual desktop), or outside every monitor.
    """
    user32 = _load()
    if user32 is None or not hwnd:
        return False
    if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
        return False
    if not user32.MonitorFromWindow(hwnd, 0):  # MONITOR_DEFAULTTONULL
        return False
    cloaked = ctypes.c_int(0)
    try:
        _dwmapi.DwmGetWindowAttribute(
            ctypes.c_void_p(hwnd), _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
        )
    except OSError:
        return True
    return not cloaked.value


def is_seen(hwnd: int) -> bool:
    """Return whether some of a displayed window is not covered by another app.

    Recording and gaming tools keep a see-through window over the whole screen.
    Only an ordinary window counts as covering the popup.
    """
    user32 = _load()
    if not is_displayed(hwnd):
        return False
    from ctypes import wintypes

    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return False
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 0 or height <= 0:
        return False
    for across, down in ((4, 4), (1, 1), (7, 1), (1, 7), (7, 7)):
        point = wintypes.POINT(rect.left + width * across // 8, rect.top + height * down // 8)
        top = user32.WindowFromPoint(point)
        root = user32.GetAncestor(top, _GA_ROOT) if top else 0
        # A menu opened from the popup lies over it and belongs to it.
        if root and (root == hwnd or is_own_window(root)):
            return True
        if root and user32.GetWindowLongW(root, _GWL_EXSTYLE) & _WS_EX_SEE_THROUGH:
            return True
    return False


def pressed_modifiers() -> frozenset[str]:
    """Return the modifier keys held right now."""
    user32 = _load()
    if user32 is None:
        return frozenset()
    return frozenset(
        name
        for name, codes in _MODIFIER_KEYS.items()
        if any(user32.GetAsyncKeyState(code) & 0x8000 for code in codes)
    )


def mouse_pressed_outside() -> bool:
    """Return whether a mouse button went down over another app since last asked."""
    user32 = _load()
    if user32 is None:
        return False
    # Read every button: the "pressed since last call" bit clears when read.
    pressed = [bool(user32.GetAsyncKeyState(code) & 0x8001) for code in _MOUSE_BUTTONS]
    if not any(pressed):
        return False
    from ctypes import wintypes

    point = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(point)):
        return False
    return not is_own_window(int(user32.WindowFromPoint(point) or 0))
