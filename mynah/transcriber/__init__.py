"""Pluggable ASR backend. `build_transcriber` constructs the engine for the chosen model.

Two engines: **transcribe.cpp** runs Parakeet (the default model, in a worker child, see
:mod:`mynah.transcriber.parakeet`), and **whisper.cpp** runs the Whisper models.
whisper.cpp's GPU backend is **Vulkan** for every PC vendor (NVIDIA/AMD/Intel) and **Metal** on a Mac,
and there is a **CPU** build for machines with no usable GPU. Each backend is a self-contained
``whisper.cpp`` build the component manager installs into its own dir
(``engines/whispercpp-{vulkan,cpu}`` under
``runtime_data_dir()``); the active one is chosen by ``[hardware] backend`` (``auto`` follows
the GPU probe, and a GPU load that fails under ``auto`` is retried once on the CPU). Everything runs on the **one GGML model format**, resolved from the
shared Hugging Face cache (see :mod:`mynah.models`).

``engine`` is effectively informational now — ``auto`` and every alias resolve to whisper.cpp
(the legacy ``faster-whisper`` / ``cuda`` / ``cpu`` values still parse, for back-compat, and
map to the whisper.cpp build present). The cheap LID + VAD the multilingual gate needs run
in-process against the same ``whisper.dll`` (see :mod:`mynah.whispercpp_native`).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .base import Transcriber

__all__ = ["Transcriber", "build_transcriber", "ggml_filename", "installed_ggml_models",
           "whispercpp_binary_dir", "lid_model_path", "vad_model_path",
           "engine_dir", "bundled_engine_dir", "active_engine_dir", "backend_present",
           "installed_backends", "normalize_backend", "resolve_backend", "set_backend",
           "engine_for_file", "is_model_file", "load_transcriber"]

# Legacy engine values from the dual-engine era; accepted and remapped to whisper.cpp so
# existing configs keep working after the single-engine rework.
_LEGACY_ALIASES = {"faster-whisper", "faster-whisper-cuda", "cuda", "cpu"}
_WCPP_ENGINES = {"auto", "whispercpp", "whisper.cpp", "whispercpp-cuda",
                 "whispercpp-server", "whispercpp-vulkan", "whispercpp-cpu"}

# whisper.cpp GPU/CPU backends, in `auto`-resolution priority. Platform-specific: on macOS
# the only GPU backend is **Metal**, then the CPU floor; on Windows/Linux **Vulkan**, then CPU.
# (CUDA was removed in 0.6.0: a saved ``cuda`` maps to ``auto``, see normalize_backend.)
_BACKENDS = ("metal", "cpu") if sys.platform == "darwin" else ("vulkan", "cpu")

# The backend `auto` falls back to when nothing is installed yet — so paths are well-defined
# for setup + error messages. Metal on macOS, Vulkan elsewhere.
_DEFAULT_BACKEND = "metal" if sys.platform == "darwin" else "vulkan"

# Process-wide backend preference set once by the app from `[hardware] backend` (and on a live
# change in Settings). Lets the existing `whispercpp_binary_dir(model_cfg)` call sites resolve
# the right per-backend engine dir without threading `[hardware]` through every signature.
_selected_backend: str | None = None

# Does the hardware probe see a GPU? Probed once per process (it is slowish); see _gpu_found.
_has_gpu: bool | None = None


def normalize_backend(pref: str | None) -> str:
    """A backend value this platform can run: one of ``_BACKENDS``, else ``auto``. A saved
    ``cuda`` (removed in 0.6.0) or an unknown value becomes ``auto``."""
    pref = str(pref or "auto").strip().lower()
    return pref if pref in _BACKENDS else "auto"


def set_backend(pref: str | None) -> None:
    """Record the active `[hardware] backend` preference (auto | vulkan | metal | cpu)."""
    global _selected_backend
    _selected_backend = (pref or None)


def ggml_filename(name: str) -> str:
    """GGML weight filename for a model name, e.g. ``large-v3-turbo-q5_0`` ->
    ``ggml-large-v3-turbo-q5_0.bin``. Accepts an already-qualified filename too."""
    name = str(name).strip()
    if name.startswith("ggml-"):
        return name if name.endswith(".bin") else name + ".bin"
    return f"ggml-{name}.bin"


# --- engine (whisper.cpp build) location --------------------------------------------------

def _engines_root() -> Path:
    from ..platform_layer import runtime_data_dir

    return runtime_data_dir() / "engines"


def engine_dir(backend: str) -> Path:
    """The per-backend whisper.cpp build dir the component manager **downloads** into, e.g.
    ``engines/whispercpp-vulkan`` under ``runtime_data_dir()``. This is the *install target*;
    use :func:`active_engine_dir` to resolve the dir actually used at runtime (which prefers a
    pack bundled inside the frozen app)."""
    return _engines_root() / f"whispercpp-{backend}"


def _bundled_root() -> Path | None:
    """Root of the engine packs **bundled inside the frozen app**, or None when not frozen.

    PyInstaller unpacks bundled ``datas`` under ``sys._MEIPASS`` (onefile) or beside the
    executable in the COLLECT dir (onedir — what we ship). We place packs under
    ``_engines/whispercpp-<backend>`` there (see ``scripts/stage_engines.py`` + ``mynah.spec``),
    so a healthy install needs no engine download: Vulkan+CPU on Windows, Metal on macOS."""
    if not getattr(sys, "frozen", False):
        return None
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(sys.executable)
    return Path(base) / "_engines"


def bundled_engine_dir(backend: str) -> Path | None:
    """The bundled pack dir for ``backend`` if it ships inside this build, else None."""
    root = _bundled_root()
    if root is None:
        return None
    cand = root / f"whispercpp-{backend}"
    return cand if _is_file(_server_exe(cand)) else None


def active_engine_dir(backend: str) -> Path:
    """The engine dir actually used at runtime for ``backend``: a **bundled** pack (shipped in
    the frozen app) wins over a **downloaded** one. Falls back to the download dir path so
    callers always get a well-defined location (even before anything is installed)."""
    return bundled_engine_dir(backend) or engine_dir(backend)


def _server_exe(bdir: Path) -> Path:
    name = "whisper-server.exe" if os.name == "nt" else "whisper-server"
    return bdir / name


def _is_file(p: Path) -> bool:
    """``Path.is_file`` that never raises. A locked/ACL-broken file (e.g. a half-written pack
    from a disk-full extraction) is treated as **not** a usable file, so a broken backend is
    skipped rather than offered and then crashing on load."""
    try:
        return p.is_file()
    except OSError:
        return False


def backend_present(backend: str) -> bool:
    """Is a usable whisper-server present for ``backend`` — either **bundled** in the frozen
    app or **downloaded** into the runtime dir?"""
    return _is_file(_server_exe(active_engine_dir(backend)))


def installed_backends() -> list[str]:
    """Backends whose engine pack is actually present (bundled or downloaded)."""
    return [b for b in _BACKENDS if backend_present(b)]


def _gpu_found() -> bool:
    """Does the hardware probe (:func:`mynah.hardware.probe_gpu`) see a GPU? Cached."""
    global _has_gpu
    if _has_gpu is None:
        try:
            from ..hardware import probe_gpu

            _has_gpu = probe_gpu().has_gpu
        except Exception:
            _has_gpu = True  # unknown: try the GPU; load_transcriber falls back to the CPU
    return _has_gpu


def _is_auto(pref: str | None = None) -> bool:
    return normalize_backend(
        pref or _selected_backend or os.environ.get("MYNAH_BACKEND")) == "auto"


def resolve_backend(pref: str | None = None) -> str:
    """Map a backend preference to a concrete backend name.

    ``auto`` (the default) follows the hardware probe: a GPU picks the GPU pack (Metal on
    macOS, Vulkan elsewhere), no GPU picks the CPU pack. It takes the first **present** pack in
    that order — a pack bundled in the frozen app counts the same as a downloaded one; if
    nothing is present yet it resolves to the first in that order so paths are well-defined for
    setup + error messages. A concrete preference is honoured as-is; ``cuda`` (removed)
    resolves like ``auto``."""
    pref = normalize_backend(pref or _selected_backend or os.environ.get("MYNAH_BACKEND"))
    if pref in _BACKENDS:
        return pref
    order = _BACKENDS if _gpu_found() else ("cpu",) + tuple(b for b in _BACKENDS if b != "cpu")
    for b in order:
        if backend_present(b):
            return b
    return order[0]


def whispercpp_binary_dir(model_cfg: dict | None = None) -> Path:
    """The active whisper.cpp build dir (env > config pin > the per-backend pack dir the
    component manager installs into). The same build serves the ASR server, the LID and VAD."""
    model_cfg = model_cfg or {}
    env = os.environ.get("MYNAH_WHISPERCPP_DIR")
    if env:
        return Path(env)
    pin = model_cfg.get("whispercpp_dir")
    if pin:
        return Path(pin)
    return active_engine_dir(resolve_backend(model_cfg.get("backend")))


# --- model / multilingual weight locations (shared HF cache, see mynah.models) ----------

def _wcpp_model_dir() -> Path:
    """Local drop-in dir for hand-placed GGML weights (a user-placed ``ggml-<name>.bin`` here
    wins over the HF cache). Models normally live in the shared HF cache (:mod:`mynah.models`)."""
    from .. import models

    return models.local_models_dir()


def installed_ggml_models() -> list[str]:
    """ASR model names available to the picker — present in the local drop-in dir **or** the
    shared HF cache. The tiny LID and Silero VAD weights are filtered out (not selectable)."""
    from .. import models

    return models.installed_asr_models()


def lid_model_path(name: str = "tiny") -> Path:
    """GGML weight used by the multilingual LID gate (resolved from env/local/HF cache; falls
    back to the expected local path so a missing-weight error is legible)."""
    from .. import models

    p = models.resolve_lid_model(name)
    return p if p is not None else (models.local_models_dir() / ggml_filename(name))


def vad_model_path() -> Path:
    """GGML Silero VAD weight (env override, else local drop-in, else the shared HF cache)."""
    from .. import models

    p = models.resolve_vad_model()
    return p if p is not None else (models.local_models_dir() / models.VAD_FILENAME)


def _wcpp_paths(model_cfg: dict) -> tuple[Path, Path]:
    """Resolve (binary_dir, model_path) for the ASR server. An explicit single-file pin
    (``MYNAH_WHISPERCPP_MODEL`` / ``whispercpp_model``) wins; otherwise the selected model
    name maps to its GGML weight in the shared HF cache (or the local drop-in dir), so the
    Settings model picker actually switches weights."""
    from .. import models

    bdir = whispercpp_binary_dir(model_cfg)
    explicit = (os.environ.get("MYNAH_WHISPERCPP_MODEL")
                or model_cfg.get("whispercpp_model"))
    if explicit:
        return Path(bdir), Path(explicit)
    name = model_cfg.get("name") or "large-v3"
    resolved = models.resolve_asr_model(name)
    if resolved is None:  # not downloaded yet — expected local path for a legible error
        resolved = models.local_models_dir() / ggml_filename(name)
    return Path(bdir), Path(resolved)


# --- the user's own model file (Settings, "Add a model file…") ----------------------------

_FILE_ENGINES = {".bin": "whispercpp", ".gguf": "transcribecpp"}


def engine_for_file(path) -> str:
    """The engine for a user's model file: ``.bin`` (GGML) -> whisper.cpp, ``.gguf`` ->
    transcribe.cpp. Anything else raises ValueError."""
    ext = Path(str(path)).suffix.lower()
    if ext not in _FILE_ENGINES:
        raise ValueError(f"{Path(str(path)).name}: pick a .bin (Whisper) or .gguf "
                         "(transcribe.cpp) model file")
    return _FILE_ENGINES[ext]


def is_model_file(name) -> bool:
    """True when a model name is a path to the user's own file (not a catalog name)."""
    s = str(name or "")
    return (Path(s).suffix.lower() in _FILE_ENGINES
            and ("/" in s or "\\" in s or Path(s).is_absolute()))


def _build_from_file(model_cfg: dict) -> Transcriber:
    """Build the engine for the user's own model file. Mynah never copies or changes it."""
    path = Path(model_cfg["name"])
    if not _is_file(path):
        raise FileNotFoundError(f"{path.name}: file not found ({path})")
    if engine_for_file(path) == "transcribecpp":
        from .parakeet import build_parakeet

        return build_parakeet(model=path, backend=resolve_backend(model_cfg.get("backend")))
    from .whispercpp_server import WhisperCppServer

    bdir = whispercpp_binary_dir(model_cfg)
    if not _is_file(_server_exe(bdir)):
        raise FileNotFoundError(f"whisper.cpp not found: need {_server_exe(bdir).name} in "
                                f"{bdir}. Download a Whisper model in Settings first.")
    return WhisperCppServer(model_path=str(path), binary_dir=str(bdir),
                            port=int(os.environ.get("MYNAH_WHISPERCPP_PORT", "0")))


def _wcpp_available(bdir: Path, model: Path) -> bool:
    return _is_file(_server_exe(bdir)) and _is_file(model)


def _build_wcpp(model_cfg: dict) -> Transcriber:
    from .whispercpp_server import WhisperCppServer

    bdir, model = _wcpp_paths(model_cfg)
    return WhisperCppServer(
        model_path=str(model), binary_dir=str(bdir),
        port=int(os.environ.get("MYNAH_WHISPERCPP_PORT", "0")),  # 0 => pick a free port
    )


def load_transcriber(t: Transcriber, model_cfg: dict) -> Transcriber:
    """Load ``t`` (built by :func:`build_transcriber` from ``model_cfg``) and return the loaded
    engine. Under the **Auto** backend a GPU load that fails is retried once on the CPU, with
    one log line (e.g. Parakeet on a PC whose GPU has no working Vulkan driver). An explicit
    backend pick never falls back: its error is raised as it is."""
    try:
        t.load()
        return t
    except Exception as e:
        backend = resolve_backend(model_cfg.get("backend"))
        if backend == "cpu" or not _is_auto(model_cfg.get("backend")):
            raise
        print(f"! {backend} load failed ({e}); the backend is Auto, so trying the CPU once.")
        try:
            cpu = build_transcriber(dict(model_cfg, backend="cpu"))
            cpu.load()
        except Exception as e2:
            print(f"X the CPU load failed too: {e2}")
            raise e from None
        return cpu


def build_transcriber(model_cfg: dict) -> Transcriber:
    """Construct the whisper.cpp backend (the only engine).

    ``engine`` is accepted for back-compat — ``auto`` and the whisper.cpp aliases all build
    the server, and the legacy ``faster-whisper`` / ``cuda`` / ``cpu`` values are remapped
    to it (the active acceleration is whatever build ``binary_dir`` holds). Raises with
    install guidance if the binary/model aren't present (no second engine to fall back to).
    """
    from .parakeet import PARAKEET_NAME, build_parakeet

    if model_cfg.get("name") == PARAKEET_NAME:  # transcribe.cpp, in its own worker child
        return build_parakeet(backend=resolve_backend(model_cfg.get("backend")))
    if is_model_file(model_cfg.get("name")):  # the user's own .bin / .gguf
        return _build_from_file(model_cfg)

    engine = str(model_cfg.get("engine", "auto")).lower()
    if engine in _LEGACY_ALIASES:
        print(f"! engine '{engine}' is from the dual-engine era; Mynah is now "
              "single-engine, so it runs whisper.cpp (the build in MYNAH_WHISPERCPP_DIR).")
    elif engine not in _WCPP_ENGINES:
        raise ValueError(
            f"Unknown engine '{engine}'. Supported: auto, whispercpp "
            f"(legacy {sorted(_LEGACY_ALIASES)} are remapped to whisper.cpp).")

    bdir, model = _wcpp_paths(model_cfg)
    if not _wcpp_available(bdir, model):
        raise FileNotFoundError(
            f"whisper.cpp not found: need {_server_exe(bdir).name} in {bdir} and "
            f"{model.name} in {model.parent}. Install an engine pack + model from Settings "
            "(first run opens setup automatically), or point MYNAH_WHISPERCPP_DIR / "
            "MYNAH_WHISPERCPP_MODEL at a whisper.cpp build + GGML model. Mynah is "
            "single-engine — there is no faster-whisper fallback.")
    return _build_wcpp(model_cfg)
