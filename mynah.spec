# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Mynah — onedir, windowed (no console).

Build:
  Windows:  pyinstaller --noconfirm mynah.spec   ->   dist/Mynah/Mynah.exe
  macOS:    pyinstaller --noconfirm mynah.spec   ->   dist/Mynah.app  (menu-bar agent)

The build bundles the per-OS **engine packs** so a healthy install needs no engine download:
Windows ships **Vulkan + CPU**, macOS ships **Metal**, and both ship the Parakeet
(transcribe.cpp) pack. CI stages them into ``build/_engines/whispercpp-<backend>/`` and
``build/_engines/transcribecpp-<pack>/`` (see ``scripts/stage_engines.py``) and they're added
to ``datas`` below as ``_engines/…`` — at runtime :func:`mynah.transcriber.bundled_engine_dir`
and :func:`mynah.transcriber.parakeet.parakeet_dir` find them under ``sys._MEIPASS/_engines``.
The **model** is still fetched on first run (shared Hugging Face cache).

If ``build/_engines`` is absent (a plain local ``pyinstaller mynah.spec`` with no staging) the
build still works — it just falls back to the download-on-first-run behaviour. faster-whisper /
CTranslate2 are gone, so nothing CUDA-related is collected here.
"""

import os
import sys

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_dynamic_libs

sys.path.insert(0, SPECPATH)  # noqa: F821 (PyInstaller defines it) — mynah/__init__.py has no imports
from mynah import __version__  # noqa: E402 — the Mac app's version, so it never goes stale

IS_MACOS = sys.platform == "darwin"

datas = [
    ("mynah/assets/*.png", "mynah/assets"),
    ("mynah/assets/*.ico", "mynah/assets"),
    ("mynah/manifest.json", "mynah"),       # pinned component manifest
]
binaries = []

# Bundled engine packs (CI stages them here; see scripts/stage_engines.py). Each
# build/_engines/whispercpp-<backend>/ becomes _engines/whispercpp-<backend>/ in the bundle;
# the same for Parakeet's build/_engines/transcribecpp-<pack>/ (its licenses/ subfolder too).
# Optional: if the dir is missing, the app downloads the engine on first run as before.
_engines_root = os.path.join("build", "_engines")
if os.path.isdir(_engines_root):
    for _name in sorted(os.listdir(_engines_root)):
        _pack = os.path.join(_engines_root, _name)
        if os.path.isdir(_pack):
            # The folder itself (not "<pack>/*"): PyInstaller then keeps subfolders such as
            # licenses/ (a globbed folder would have its files flattened into the pack root).
            datas.append((_pack, os.path.join("_engines", _name)))
            print(f"spec: bundling engine pack {_name}")
else:
    print("spec: no build/_engines — engine packs will download on first run")

# Per-OS input + tray backends. pynput/pystray pick a backend module by platform at import
# time; PyInstaller's static analysis misses the one it isn't running on, so pin it explicitly.
if IS_MACOS:
    hiddenimports = [
        "pynput.keyboard._darwin", "pynput.mouse._darwin",
        "pystray._darwin",
    ]
    # pystray's + pynput's darwin backends are built on pyobjc (Quartz / AppKit / Foundation),
    # and our permissions helper uses ApplicationServices. Pull the whole pyobjc surface so no
    # framework binding is missing at runtime. HIServices is critical: pynput does
    # `import HIServices; HIServices.AXIsProcessTrusted()` to check the Accessibility grant, and
    # that symbol is a lazily-bound pyobjc constant whose metadata must be collected or the
    # hotkey listener dies with `KeyError: 'AXIsProcessTrusted'`. AVFoundation backs the
    # Microphone-permission probe (permissions._microphone_state) — without it the Settings panel
    # shows the mic grant as a permanent "? check" even when it's granted.
    for pkg in ("objc", "Quartz", "AppKit", "Foundation", "ApplicationServices",
                "AVFoundation", "CoreFoundation", "HIServices", "PyObjCTools"):
        try:
            d, b, h = collect_all(pkg)
            datas += d
            binaries += b
            hiddenimports += h
        except Exception:
            pass
else:
    hiddenimports = [
        "pynput.keyboard._win32", "pynput.mouse._win32",
        "pystray._win32",
    ]

# sounddevice ships the PortAudio library under _sounddevice_data/ — pull it in.
datas += collect_data_files("sounddevice")
binaries += collect_dynamic_libs("sounddevice")

# huggingface_hub (model manager) + its HTTP stack — bundle code/data/certs.
for pkg in ("huggingface_hub", "requests", "certifi"):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h


a = Analysis(
    ["run_mynah.py"],          # repo-root launcher (absolute import; PyInstaller-safe)
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        # Single-engine now: make sure no heavyweight ASR/ML stack sneaks in via a stray import.
        "faster_whisper", "ctranslate2", "torch", "tensorflow", "onnxruntime",
        "scipy", "matplotlib", "pandas",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Mynah",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,                       # windowed — no console (logs go to mynah.log)
    icon=("mynah/assets/mynah.icns" if IS_MACOS else "mynah/assets/mynah.ico"),
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="Mynah",
)

if IS_MACOS:
    # Ship a proper .app: a menu-bar agent (LSUIElement → no Dock icon), with the privacy usage
    # string macOS requires before it will even show the Microphone prompt. Code-signing /
    # notarization is deferred (ship unsigned + documented Gatekeeper step); CI ad-hoc signs the
    # bundle so TCC grants stay stable across rebuilds (permissions bind to the code identity).
    app = BUNDLE(
        coll,
        name="Mynah.app",
        icon="mynah/assets/mynah.icns",
        bundle_identifier="com.mynah.mynah",
        info_plist={
            "CFBundleName": "Mynah",
            "CFBundleDisplayName": "Mynah",
            "CFBundleShortVersionString": __version__,
            "CFBundleVersion": __version__,
            "LSUIElement": True,            # menu-bar agent, no Dock icon / app switcher entry
            "LSMinimumSystemVersion": "12.0",
            "NSMicrophoneUsageDescription":
                "Mynah transcribes your speech locally while you hold the dictation hotkey. "
                "Audio never leaves your Mac.",
            "NSHighResolutionCapable": True,
        },
    )
