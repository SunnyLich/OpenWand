"""Show real intent pickers on a private Windows desktop and report key capture.

Run as a script. The private desktop keeps the windows off the user's screen,
and a recording stand-in for ``keyboard`` keeps their typing untouched. Prints
one JSON object, or ``{"skipped": reason}`` when no desktop can be created.
"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
HOOKS: dict[object, tuple[str, object]] = {}


def use_private_desktop() -> bool:
    """Move this thread to a new desktop before Qt creates any window."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.CreateDesktopW.restype = ctypes.c_void_p
    user32.CreateDesktopW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]
    user32.SetThreadDesktop.argtypes = [ctypes.c_void_p]
    handle = user32.CreateDesktopW(f"openwand-test-{os.getpid()}", None, None, 0, 0x10000000, None)
    return bool(handle and user32.SetThreadDesktop(handle))


def install_recording_keyboard() -> None:
    """Replace ``keyboard`` so that no real key can be captured."""
    module = types.ModuleType("keyboard")

    def on_press_key(name, callback, suppress=False):
        token = object()
        HOOKS[token] = (name, callback)
        return token

    module.on_press_key = on_press_key
    module.unhook = lambda token: HOOKS.pop(token)
    sys.modules["keyboard"] = module


def swallowed(name: str) -> bool:
    """Return whether pressing a key now would be kept from the user's app."""
    event = types.SimpleNamespace(event_type="down", name=name)
    return any(not callback(event) for key, callback in list(HOOKS.values()) if key == name)


def main() -> dict[str, object]:
    """Exercise a visible, an off-screen, and an unpainted picker."""
    if not use_private_desktop():
        return {"skipped": "cannot create a private desktop"}
    install_recording_keyboard()
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    from ui.intent_overlay import IntentOverlay

    def wait(milliseconds: int) -> None:
        loop = QEventLoop()
        QTimer.singleShot(milliseconds, loop.quit)
        loop.exec()

    def open_picker(cancelled: list[bool]):
        HOOKS.clear()
        picker = IntentOverlay(caller_idx=0, context_items=[], defer_focus=True)
        picker.cancelled.connect(lambda: cancelled.append(True))
        picker.show()
        wait(80)
        picker.activate_after_context()
        wait(200)
        return picker

    def wait_for_release(cancelled: list[bool]) -> bool:
        deadline = time.monotonic() + 4.0
        while not cancelled and time.monotonic() < deadline:
            wait(50)
        return bool(cancelled) and not HOOKS

    result: dict[str, object] = {}
    cancelled: list[bool] = []
    picker = open_picker(cancelled)
    result["visible_takes_key"] = swallowed("space")
    wait(1700)
    result["visible_stays_open"] = not cancelled and picker.isVisible()
    picker.move(-9000, -9000)
    wait(20)
    result["off_screen_takes_key"] = swallowed("space")
    result["off_screen_released"] = wait_for_release(cancelled)

    cancelled = []
    normal_paint = IntentOverlay.paintEvent

    def failing_paint(self, event):
        self._painting = True
        raise RuntimeError("paint failed")

    IntentOverlay.paintEvent = failing_paint
    picker = open_picker(cancelled)
    result["unpainted_takes_key"] = swallowed("space")
    result["unpainted_released"] = wait_for_release(cancelled)
    IntentOverlay.paintEvent = normal_paint
    return result


if __name__ == "__main__":
    print(json.dumps(main()), flush=True)
    os._exit(0)
