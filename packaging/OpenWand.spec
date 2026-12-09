# -*- mode: python ; coding: utf-8 -*-
# PyInstaller specification for the Windows OpenWand executable bundle.

from pathlib import Path
import os
import sys
import PySide6
from PyInstaller.utils.hooks import collect_all, collect_submodules

# The screen guide's Windows OCR (the pywinrt winrt-* packages in
# requirements.txt) needs nothing here: winrt-runtime registers its own
# PyInstaller hook, which bundles every installed projection with the
# _table.pywinrt file it loads at import.

# LiteParse ships a loose pdfium.dll that its native extension loads at
# runtime; PyInstaller's dependency scanner does not pick it up, so collect
# the package's data/binaries explicitly or the frozen app panics on parse.
LITEPARSE_DATAS, LITEPARSE_BINARIES, LITEPARSE_HIDDENIMPORTS = collect_all("liteparse")
ANYDOC_DATAS, ANYDOC_BINARIES, ANYDOC_HIDDENIMPORTS = collect_all("anydoc")
LANGUAGE_TAGS_DATAS, LANGUAGE_TAGS_BINARIES, LANGUAGE_TAGS_HIDDENIMPORTS = collect_all("language_tags")
CLAUDE_SDK_DATAS, CLAUDE_SDK_BINARIES, CLAUDE_SDK_HIDDENIMPORTS = collect_all("claude_agent_sdk")
ZIAMATH_DATAS, ZIAMATH_BINARIES, ZIAMATH_HIDDENIMPORTS = collect_all("ziamath")
LATEX2MATHML_DATAS, LATEX2MATHML_BINARIES, LATEX2MATHML_HIDDENIMPORTS = collect_all("latex2mathml")

# Installer-owned speech SDKs live in one pinned, user-writable package layer.
# Exclude them explicitly or PyInstaller can create a second bundled copy that
# disagrees with Settings and the runtime status checker.
INSTALLER_OWNED_SPEECH_EXCLUDES = [
    "av",
    "ctranslate2",
    "faster_whisper",
    "flatbuffers",
    "onnxruntime",
    "elevenlabs",
]

def _repo_root() -> Path:
    start = Path(SPECPATH).resolve()
    candidates = [start, *start.parents]
    for candidate in candidates:
        if (candidate / ".python-version").exists() and (candidate / "requirements/requirements.txt").exists():
            return candidate
    return start


ROOT = _repo_root()
# Full journey drivers and fake services are opt-in test-build dependencies.
JOURNEY_BUILD = os.environ.get("OPENWAND_BUILD_JOURNEYS") == "1"
JOURNEY_HIDDENIMPORTS = ["scripts.user_journeys.keyring_backend"] if JOURNEY_BUILD else []
JOURNEY_EXCLUDES = [] if JOURNEY_BUILD else ["scripts.user_journeys"]
sys.path.insert(0, str(ROOT / "runtime" / "brain"))
APP_ICON_ICO = ROOT / "assets" / "app.ico"
WINDOWS_LAUNCHER_FILES = [
    ("Uninstall OpenWand.bat", str(ROOT / "Uninstall OpenWand.bat"), "EXECUTABLE"),
]
PYSIDE6_ROOT = Path(PySide6.__file__).resolve().parent
RUNTIME_WORKER_HIDDENIMPORTS = collect_submodules("runtime.workers")
BRAIN_HIDDENIMPORTS = collect_submodules("openwand_brain")
MODULE_MODE_HIDDENIMPORTS = [
    "core.addon_host",
    "scripts.optional_tts_installer",
]
# Optional packages are installed after PyInstaller analysis and can therefore
# import modules that the frozen app did not otherwise need. Keep this explicit
# list in the base bundle without pulling pip and all of its vendored packages
# into the release.
OPTIONAL_RUNTIME_HIDDENIMPORTS = [
    "cProfile",
    "cmath",
    "filecmp",
    "huggingface_hub.dataclasses",
    "pickletools",
    "pstats",
    "timeit",
    "tqdm.contrib.logging",
]
QT_RUNTIME_DLLS = [
    (str(path), "PySide6")
    for pattern in (
        "concrt*.dll",
        "msvcp140*.dll",
        "vcruntime140*.dll",
    )
    for path in PYSIDE6_ROOT.glob(pattern)
]
UV_BINARIES = [
    (str(path), "bin")
    for path in (
        ROOT / "bin" / "uv.exe",
        ROOT / "tools" / "uv.exe",
    )
    if path.exists()
]
BUNDLED_ADDON_DATAS = [
    (str(path), dest)
    for path, dest in (
        (ROOT / "addons" / "mcp_bridge", "addons/mcp_bridge"),
        (ROOT / "addons" / "ui_lab", "addons/ui_lab"),
        (ROOT / "addons" / "virtual_workspace", "addons/virtual_workspace"),
    )
    if path.exists()
]


block_cipher = None


a = Analysis(
    [str(ROOT / "runtime" / "supervisor" / "app.py")],
    pathex=[str(ROOT)],
    binaries=QT_RUNTIME_DLLS + LITEPARSE_BINARIES + ANYDOC_BINARIES + LANGUAGE_TAGS_BINARIES + CLAUDE_SDK_BINARIES + ZIAMATH_BINARIES + LATEX2MATHML_BINARIES + UV_BINARIES,
    datas=[
        (str(ROOT / "assets"), "assets"),
        (str(ROOT / "ui" / "locales"), "ui/locales"),
        (str(ROOT / ".env.example"), "."),
        (str(ROOT / "pyproject.toml"), "."),
        (str(ROOT / "licenses" / "AnyDoc-LICENSE.txt"), "licenses"),
        (str(ROOT / "requirements" / "optional"), "requirements/optional"),
    ] + BUNDLED_ADDON_DATAS + LITEPARSE_DATAS + ANYDOC_DATAS + LANGUAGE_TAGS_DATAS + CLAUDE_SDK_DATAS + ZIAMATH_DATAS + LATEX2MATHML_DATAS,
    hiddenimports=[
        "pynput.keyboard._win32",
        "pynput.mouse._win32",
        "win32clipboard",
        "win32con",
        "win32gui",
        "win32process",
        "comtypes",
        "comtypes.client",
    ] + JOURNEY_HIDDENIMPORTS + MODULE_MODE_HIDDENIMPORTS + OPTIONAL_RUNTIME_HIDDENIMPORTS + RUNTIME_WORKER_HIDDENIMPORTS + BRAIN_HIDDENIMPORTS + LITEPARSE_HIDDENIMPORTS + ANYDOC_HIDDENIMPORTS + LANGUAGE_TAGS_HIDDENIMPORTS + CLAUDE_SDK_HIDDENIMPORTS + ZIAMATH_HIDDENIMPORTS + LATEX2MATHML_HIDDENIMPORTS,
    hookspath=[str(ROOT / "packaging" / "hooks")],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        *JOURNEY_EXCLUDES,
        *INSTALLER_OWNED_SPEECH_EXCLUDES,
        "pip",
        "pytest",
        "tests",
        "tmp_debug_agent",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

if not JOURNEY_BUILD and any(name.startswith("scripts.user_journeys") for name, *_ in a.pure):
    raise RuntimeError("Release bundle unexpectedly contains user-journey tooling")

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="OpenWand",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(APP_ICON_ICO) if APP_ICON_ICO.exists() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    WINDOWS_LAUNCHER_FILES,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="OpenWand",
)
