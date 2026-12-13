"""Windows' built-in OCR engine (Windows.Media.Ocr), called through ctypes.

Only Windows' own combase.dll is loaded: it activates the WinRT classes, and
every call goes through their COM vtables in the order Windows' metadata
declares. No third-party native module is involved, so Smart App Control,
which blocks unsigned native modules in a source checkout (pywinrt's
``_winrt`` included), has nothing to block. Pixels stay in memory.

Each thread joins the multithreaded apartment before its first call. An
engine reads one picture at a time.
"""
from __future__ import annotations

import ctypes
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from ctypes import POINTER, byref, c_float, c_int32, c_long, c_uint32, c_ulong, c_void_p, c_wchar_p
from functools import cache

type Word = tuple[str, int, int, int, int]  # text, x, y, width, height in the picture's pixels

TIMEOUT = 10.0  # seconds for one reading; the English engine takes ~0.04 s, Chinese ~0.4 s

_HRESULT = getattr(ctypes, "HRESULT", c_long)  # raises OSError for a failure code (Windows only)
_RO_INIT_MULTITHREADED = 1
_S_FALSE = 1
_RPC_E_CHANGED_MODE = -2147417850  # 0x80010106: the thread is already single-threaded
_BGRA8 = 87  # Windows.Graphics.Imaging.BitmapPixelFormat.Bgra8
_STARTED, _COMPLETED = 0, 1  # Windows.Foundation.AsyncStatus (2 canceled, 3 error)


class _Guid(ctypes.Structure):
    _fields_ = [("data", ctypes.c_ubyte * 16)]


def _guid(text: str) -> _Guid:
    guid = _Guid()
    ctypes.memmove(guid.data, uuid.UUID(text).bytes_le, 16)
    return guid


class _Rect(ctypes.Structure):  # Windows.Foundation.Rect
    _fields_ = [("x", c_float), ("y", c_float), ("width", c_float), ("height", c_float)]


# Interface ids from Windows' WinRT metadata. In a vtable, slots 0-2 are
# IUnknown's (QueryInterface, AddRef, Release) and 3-5 IInspectable's; a WinRT
# interface's own methods start at slot 6, in the order its metadata declares.
_IID_OCR_ENGINE_STATICS = _guid("5bffa85a-3384-3540-9940-699120d428a8")
_IID_SOFTWARE_BITMAP_STATICS = _guid("df0385db-672f-4a9d-806e-c2442f343e86")
_IID_BUFFER_FACTORY = _guid("71af914d-c10f-484b-bc50-14bc623b3a27")
_IID_BUFFER_BYTE_ACCESS = _guid("905a0fef-bc53-11df-8c49-001e4fc686da")  # IUnknown-based: its method is slot 3
_IID_ASYNC_INFO = _guid("00000036-0000-0000-c000-000000000046")
_IID_CLOSABLE = _guid("30d5a829-7fa4-4026-83bb-d75bae4ea99e")

# IOcrEngineStatics
_AVAILABLE_RECOGNIZER_LANGUAGES, _TRY_CREATE_FROM_LANGUAGE, _TRY_CREATE_FROM_USER_PROFILE_LANGUAGES = 7, 9, 10
_RECOGNIZE_ASYNC = 6  # IOcrEngine
_LANGUAGE_TAG = 6  # ILanguage
_GET_AT, _SIZE = 6, 7  # IVectorView<T>
_LINES = 6  # IOcrResult
_WORDS = 6  # IOcrLine
_BOUNDING_RECT, _TEXT = 6, 7  # IOcrWord
_STATUS, _ERROR_CODE, _CANCEL, _CLOSE_INFO = 7, 8, 9, 10  # IAsyncInfo
_GET_RESULTS = 8  # IAsyncOperation<OcrResult>
_CREATE_BUFFER = 6  # IBufferFactory
_PUT_LENGTH = 8  # IBuffer
_BUFFER = 3  # IBufferByteAccess
_CREATE_COPY_FROM_BUFFER = 9  # ISoftwareBitmapStatics
_CLOSE = 6  # IClosable


@cache
def _combase() -> ctypes.WinDLL:
    combase = ctypes.WinDLL("combase.dll")
    combase.RoInitialize.argtypes = [c_uint32]
    combase.RoInitialize.restype = c_long
    combase.WindowsCreateString.argtypes = [c_wchar_p, c_uint32, POINTER(c_void_p)]
    combase.WindowsCreateString.restype = _HRESULT
    combase.WindowsDeleteString.argtypes = [c_void_p]
    combase.WindowsDeleteString.restype = _HRESULT
    combase.WindowsGetStringRawBuffer.argtypes = [c_void_p, POINTER(c_uint32)]
    combase.WindowsGetStringRawBuffer.restype = c_void_p
    combase.RoGetActivationFactory.argtypes = [c_void_p, POINTER(_Guid), POINTER(c_void_p)]
    combase.RoGetActivationFactory.restype = _HRESULT
    return combase


_apartment = threading.local()


def _join_apartment() -> None:
    """Join this thread to the multithreaded apartment, once per thread."""
    if getattr(_apartment, "joined", False):
        return
    result = _combase().RoInitialize(_RO_INIT_MULTITHREADED)
    # S_FALSE: already joined. RPC_E_CHANGED_MODE: a single-threaded thread,
    # which WinRT works from as well.
    if result not in (0, _S_FALSE, _RPC_E_CHANGED_MODE):
        raise ctypes.WinError(result)
    _apartment.joined = True


@cache
def _prototype(restype: type, argtypes: tuple[type, ...]) -> type:
    return ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)


class _Object:
    """One reference to a COM object, released once."""

    __slots__ = ("pointer",)

    def __init__(self, pointer: c_void_p) -> None:
        self.pointer = pointer

    def __bool__(self) -> bool:
        return bool(self.pointer.value)

    def __enter__(self) -> _Object:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()

    def _method(self, slot: int, restype: type, argtypes: tuple[type, ...]) -> Callable:
        vtable = ctypes.cast(self.pointer, POINTER(POINTER(c_void_p))).contents
        return _prototype(restype, argtypes)(vtable[slot])

    def call(self, slot: int, *args: object, argtypes: tuple[type, ...] = ()) -> None:
        self._method(slot, _HRESULT, argtypes)(self.pointer, *args)

    def get(self, slot: int, *args: object, argtypes: tuple[type, ...] = ()) -> _Object:
        """Call a method whose last parameter receives an object (null when there is none)."""
        out = c_void_p()
        self.call(slot, *args, byref(out), argtypes=(*argtypes, POINTER(c_void_p)))
        return _Object(out)

    def text(self, slot: int) -> str:
        """Read a string (HSTRING) property."""
        out = c_void_p()
        self.call(slot, byref(out), argtypes=(POINTER(c_void_p),))
        return _take_string(out)

    def query(self, iid: _Guid) -> _Object:
        out = c_void_p()
        self.call(0, byref(iid), byref(out), argtypes=(POINTER(_Guid), POINTER(c_void_p)))
        return _Object(out)

    def release(self) -> None:
        if self.pointer.value:
            self._method(2, c_ulong, ())(self.pointer)
            self.pointer = c_void_p()


def _take_string(hstring: c_void_p) -> str:
    if not hstring.value:
        return ""
    combase = _combase()
    try:
        length = c_uint32()
        raw = combase.WindowsGetStringRawBuffer(hstring, byref(length))
        return ctypes.wstring_at(raw, length.value) if raw else ""
    finally:
        combase.WindowsDeleteString(hstring)


def _factory(class_name: str, iid: _Guid) -> _Object:
    combase = _combase()
    name = c_void_p()
    combase.WindowsCreateString(class_name, len(class_name), byref(name))
    try:
        out = c_void_p()
        combase.RoGetActivationFactory(name, byref(iid), byref(out))
        return _Object(out)
    finally:
        combase.WindowsDeleteString(name)


@contextmanager
def _items(view: _Object) -> Iterator[list[_Object]]:
    """The objects of an IVectorView, released when the block ends."""
    objects: list[_Object] = []
    try:
        size = c_uint32()
        view.call(_SIZE, byref(size), argtypes=(POINTER(c_uint32),))
        for index in range(size.value):
            objects.append(view.get(_GET_AT, c_uint32(index), argtypes=(c_uint32,)))
        yield objects
    finally:
        for item in objects:
            item.release()


def _bitmap(pixels: bytes, size: tuple[int, int]) -> _Object:
    """A SoftwareBitmap holding a copy of BGRA pixels."""
    width, height = size
    with (
        _factory("Windows.Storage.Streams.Buffer", _IID_BUFFER_FACTORY) as buffers,
        buffers.get(_CREATE_BUFFER, c_uint32(len(pixels)), argtypes=(c_uint32,)) as buffer,
    ):
        buffer.call(_PUT_LENGTH, c_uint32(len(pixels)), argtypes=(c_uint32,))
        with buffer.query(_IID_BUFFER_BYTE_ACCESS) as access:
            data = c_void_p()
            access.call(_BUFFER, byref(data), argtypes=(POINTER(c_void_p),))
            ctypes.memmove(data, pixels, len(pixels))
        with _factory("Windows.Graphics.Imaging.SoftwareBitmap", _IID_SOFTWARE_BITMAP_STATICS) as bitmaps:
            return bitmaps.get(
                _CREATE_COPY_FROM_BUFFER, buffer.pointer, c_int32(_BGRA8), c_int32(width), c_int32(height),
                argtypes=(c_void_p, c_int32, c_int32, c_int32),
            )


def _wait(info: _Object, timeout: float) -> int:
    """Poll an async operation until it ends or the time is up; return its status."""
    status = c_int32(_STARTED)
    deadline = time.monotonic() + timeout
    while True:
        info.call(_STATUS, byref(status), argtypes=(POINTER(c_int32),))
        if status.value != _STARTED or time.monotonic() >= deadline:
            return status.value
        time.sleep(0.002)


def _lines(result: _Object) -> list[list[Word]]:
    lines = []
    with result.get(_LINES) as view, _items(view) as ocr_lines:
        for line in ocr_lines:
            words = []
            with line.get(_WORDS) as word_view, _items(word_view) as ocr_words:
                for word in ocr_words:
                    box = _Rect()
                    word.call(_BOUNDING_RECT, byref(box), argtypes=(POINTER(_Rect),))
                    words.append((word.text(_TEXT), round(box.x), round(box.y), round(box.width), round(box.height)))
            lines.append(words)
    return lines


class OcrEngine:
    """One Windows.Media.Ocr.OcrEngine."""

    def __init__(self, engine: _Object) -> None:
        self._engine = engine

    def read(self, pixels: bytes, size: tuple[int, int], timeout: float = TIMEOUT) -> list[list[Word]]:
        """Each line of text in a BGRA picture, as (text, x, y, width, height) words.

        Raises TimeoutError, after cancelling, when the engine takes longer
        than ``timeout`` seconds, and OSError when it fails.
        """
        width, height = size
        if width <= 0 or height <= 0 or len(pixels) != width * height * 4:
            raise ValueError(f"{len(pixels)} bytes don't make a {width} x {height} BGRA picture")
        _join_apartment()
        bitmap = _bitmap(pixels, size)
        running = False
        try:
            with (
                self._engine.get(_RECOGNIZE_ASYNC, bitmap.pointer, argtypes=(c_void_p,)) as operation,
                operation.query(_IID_ASYNC_INFO) as info,
            ):
                running = True
                status = _wait(info, timeout)
                if status == _STARTED:
                    info.call(_CANCEL)
                    raise TimeoutError(f"Windows OCR did not finish within {timeout:g} s")
                running = False
                try:
                    if status != _COMPLETED:
                        code = c_int32()
                        info.call(_ERROR_CODE, byref(code), argtypes=(POINTER(c_int32),))
                        raise OSError(f"Windows OCR failed (status {status}, error 0x{code.value & 0xFFFFFFFF:08X})")
                    with operation.get(_GET_RESULTS) as result:
                        return _lines(result)
                finally:
                    info.call(_CLOSE_INFO)
        finally:
            # A cancelled reading may still use the picture; it keeps its own reference.
            if not running:
                with bitmap.query(_IID_CLOSABLE) as closable:
                    closable.call(_CLOSE)
            bitmap.release()

    def release(self) -> None:
        self._engine.release()


def _is_english(tag: str) -> bool:
    tag = tag.lower()
    return tag == "en" or tag.startswith("en-")


def _choose_engines[L, E](
    languages: list[tuple[str, L]],
    from_language: Callable[[L], E | None],
    from_user_profile: Callable[[], E | None],
) -> tuple[E, E | None]:
    """The engine for the user's profile languages (English when none of them can be read) and the English engine."""
    english_language = next((language for tag, language in languages if _is_english(tag)), None)
    english = from_language(english_language) if english_language is not None else None
    profile = from_user_profile() or english
    if profile is None:
        raise RuntimeError("No Windows OCR language is installed.")
    return profile, english


def load_engines() -> tuple[OcrEngine, OcrEngine | None]:
    """The engine for the user's profile languages and the English engine, or None when English isn't installed.

    The two may be the same engine. Raises RuntimeError when Windows has no OCR language.
    """
    _join_apartment()
    created: list[_Object] = []

    def keep(engine: _Object) -> OcrEngine | None:
        if not engine:
            return None
        created.append(engine)
        return OcrEngine(engine)

    try:
        with (
            _factory("Windows.Media.Ocr.OcrEngine", _IID_OCR_ENGINE_STATICS) as statics,
            statics.get(_AVAILABLE_RECOGNIZER_LANGUAGES) as view,
            _items(view) as languages,
        ):
            return _choose_engines(
                [(language.text(_LANGUAGE_TAG), language) for language in languages],
                lambda language: keep(statics.get(_TRY_CREATE_FROM_LANGUAGE, language.pointer, argtypes=(c_void_p,))),
                lambda: keep(statics.get(_TRY_CREATE_FROM_USER_PROFILE_LANGUAGES)),
            )
    except BaseException:
        for engine in created:
            engine.release()
        raise


def recognizer_languages() -> list[str]:
    """The language tags Windows can read text in on this computer."""
    _join_apartment()
    with (
        _factory("Windows.Media.Ocr.OcrEngine", _IID_OCR_ENGINE_STATICS) as statics,
        statics.get(_AVAILABLE_RECOGNIZER_LANGUAGES) as view,
        _items(view) as languages,
    ):
        return [language.text(_LANGUAGE_TAG) for language in languages]
