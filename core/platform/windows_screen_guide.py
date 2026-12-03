"""Foreground window capture and a reusable Windows OCR process."""
from __future__ import annotations

import ctypes
import json
import os
import queue
import subprocess
import threading
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from core.screen_guide import MAX_ROWS

_OCR_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
$profileEngine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
$english = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages |
    Where-Object { $_.LanguageTag -match '^en(-|$)' } |
    Select-Object -First 1
$englishEngine = if ($null -ne $english) { [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($english) }
if ($null -eq $profileEngine) { $profileEngine = $englishEngine }
if ($null -eq $profileEngine) { throw 'No Windows OCR language is installed.' }
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethodDefinition -and
    $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation' + [char]96 + '1'
} | Select-Object -First 1
$awaitOcr = $asTask.MakeGenericMethod([Windows.Media.Ocr.OcrResult])
$inputStream = [Console]::OpenStandardInput()
[Console]::WriteLine('ready')
while ($true) {
    $header = [Text.StringBuilder]::new()
    while (($byte = $inputStream.ReadByte()) -ne 10) {
        if ($byte -lt 0) { exit }
        $null = $header.Append([char]$byte)
    }
    $width, $height, $language = $header.ToString().Split(' ')
    $engine = if ($language -eq 'en' -and $null -ne $englishEngine) { $englishEngine } else { $profileEngine }
    $width = [int]$width
    $height = [int]$height
    $pixels = [byte[]]::new($width * $height * 4)
    $offset = 0
    while ($offset -lt $pixels.Length) {
        $read = $inputStream.Read($pixels, $offset, $pixels.Length - $offset)
        if ($read -eq 0) { exit }
        $offset += $read
    }
    $bitmap = [Windows.Graphics.Imaging.SoftwareBitmap]::new(
        [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8, $width, $height
    )
    try {
        $bitmap.CopyFromBuffer([System.Runtime.InteropServices.WindowsRuntime.WindowsRuntimeBufferExtensions]::AsBuffer($pixels))
        $task = $awaitOcr.Invoke($null, @($engine.RecognizeAsync($bitmap)))
        $task.Wait()
        $lines = [Collections.Generic.List[object]]::new()
        foreach ($line in $task.Result.Lines) {
            $words = [Collections.Generic.List[object]]::new()
            foreach ($word in $line.Words) {
                $box = $word.BoundingRect
                $words.Add(@($word.Text, [int]$box.X, [int]$box.Y, [int]$box.Width, [int]$box.Height))
            }
            $lines.Add($words.ToArray())
        }
        [Console]::WriteLine((ConvertTo-Json -InputObject $lines.ToArray() -Depth 5 -Compress))
    } finally {
        $bitmap.Dispose()
    }
}
"""

type Rect = tuple[int, int, int, int]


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
    return user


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


class WindowTarget:
    """Track one original app, its owned dialogs, and its native menus."""

    def __init__(self, hwnd: int) -> None:
        self.user = _user32()
        self.root = int(self.user.GetAncestor(hwnd, 3) or 0)
        self.pid, _ = _pid_and_thread(self.user, self.root)
        if not self.pid or self.pid == os.getpid() or _class_name(self.user, self.root) in {
            "Progman", "WorkerW", "Shell_TrayWnd",
        }:
            raise ValueError("Open a window to guide first.")

    def belongs(self, hwnd: int) -> bool:
        pid, _ = _pid_and_thread(self.user, hwnd)
        return pid == self.pid and self.user.GetAncestor(hwnd, 3) == self.root

    def own_foreground(self) -> bool:
        return _pid_and_thread(self.user, int(self.user.GetForegroundWindow() or 0))[0] == os.getpid()

    def restore(self) -> None:
        if self.own_foreground():
            self.user.SetForegroundWindow(wintypes.HWND(self.root))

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
                return Surface(menu, _window_rect(self.user, menu), False)
        return Surface(hwnd, _window_rect(self.user, hwnd), hwnd != self.root)

    def accepts_point(self, surface: Surface, x: int, y: int) -> bool:
        hit = int(self.user.WindowFromPoint(wintypes.POINT(x, y)) or 0)
        return hit == surface.hwnd or self.belongs(hit)

    def mouse(self) -> tuple[bool, tuple[int, int]]:
        point = wintypes.POINT()
        self.user.GetCursorPos(ctypes.byref(point))
        return bool(self.user.GetAsyncKeyState(1) & 0x8000), (point.x, point.y)

    def key_down(self, code: int) -> bool:
        return bool(self.user.GetAsyncKeyState(code) & 0x8000)


def grab(surface: Surface) -> Frame:
    """Grab only the foreground app or its open menu. Keep pixels in memory."""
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
    if max(width, height) <= 4096:
        return Frame(image.bgra, (width, height), (left, top), (1.0, 1.0))
    resized = Image.frombytes("RGB", image.size, image.bgra, "raw", "BGRX")
    resized.thumbnail((4096, 4096))
    return Frame(
        resized.convert("RGBA").tobytes("raw", "BGRA"), resized.size,
        (left, top), (width / resized.width, height / resized.height),
    )


def _labels(lines: list, frame: Frame) -> list[Label]:
    # Windows OCR sometimes joins a toolbar or menu column into one line.
    # Wide word gaps separate controls while preserving normal multiword labels.
    labels: list[Label] = []
    ox, oy = frame.origin
    sx, sy = frame.scale
    for line in lines:
        groups: list[list] = []
        right = -1
        for word in line:
            _, x, _, width, height = word
            if not groups or x - right > max(8, height * 0.65):
                groups.append([])
            groups[-1].append(word)
            right = x + width
        for group in groups:
            text = " ".join(word[0] for word in group).strip()[:120]
            if not text:
                continue
            left = min(word[1] for word in group)
            top = min(word[2] for word in group)
            right = max(word[1] + word[3] for word in group)
            bottom = max(word[2] + word[4] for word in group)
            box = (ox + round(left * sx), oy + round(top * sy), ox + round(right * sx), oy + round(bottom * sy))
            labels.append(Label(text, box))
            if len(labels) == MAX_ROWS:
                return labels
    return labels


class WindowsOcr:
    """Keep the Windows OCR engine warm across a guide's captures."""

    def __init__(self) -> None:
        self._process: subprocess.Popen | None = None
        self._output: queue.Queue[bytes] | None = None

    def _start(self) -> None:
        system = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        powershell = system / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        process = subprocess.Popen(
            [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _OCR_SCRIPT],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        output: queue.Queue[bytes] = queue.Queue()
        self._process = process
        self._output = output

        def read_lines() -> None:
            try:
                for line in process.stdout:
                    output.put(line)
            finally:
                output.put(b"")

        threading.Thread(target=read_lines, name="Screen guide OCR output", daemon=True).start()
        if output.get(timeout=8).strip() != b"ready":
            raise RuntimeError("Windows OCR could not start.")

    def prewarm(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return
        self.close()
        try:
            self._start()
        except Exception:
            self.close()
            raise

    def recognize(self, frame: Frame, *, english: bool = True) -> list[Label]:
        try:
            self.prewarm()
            width, height = frame.size
            language = "en" if english else "profile"
            self._process.stdin.write(f"{width} {height} {language}\n".encode("ascii"))
            self._process.stdin.write(frame.pixels)
            self._process.stdin.flush()
            return _labels(json.loads(self._output.get(timeout=5)), frame)
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        process, self._process = self._process, None
        self._output = None
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=2)
            process.stdin.close()
            process.stdout.close()
