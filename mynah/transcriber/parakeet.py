"""NVIDIA Parakeet TDT 0.6B v3 via transcribe.cpp (MIT), kept resident like whisper-server.

The transcribe.cpp native pack (``transcribe.dll`` / ``libtranscribe.dylib`` and its ggml
libraries) installs on demand into ``runtime_data_dir()/engines/transcribecpp-<pack>``
(:mod:`mynah.components`); ``MYNAH_PARAKEET_DIR`` points at another build (dev override).
The GGUF comes from ``MYNAH_PARAKEET_MODEL`` or the shared HF cache. The Windows pack holds
Vulkan + CPU, the macOS pack Metal + CPU; the ``[hardware] backend`` picks GPU or CPU.

Why a child process and not ctypes in the app process: transcribe.cpp ships its own
``ggml.dll`` / ``ggml-base.dll`` / ``ggml-vulkan.dll`` — the same file names as the whisper.cpp
build that the LID, the VAD and the wake-word spotter load in-process. Windows reuses a DLL
that is already loaded under the same name, so ``transcribe.dll`` binds to whisper's ggml and
fails to load (WinError 127, "procedure could not be found"). So the ctypes binding runs in one
resident worker: the model loads once and stays in memory, like ``whisper-server``; each clip
goes over a pipe. From source the worker is ``python -m mynah.transcriber.parakeet``; the frozen
app runs its own executable as ``Mynah --parakeet-worker`` (see :func:`mynah.cli.main`).

Parakeet writes punctuation and capitals itself. It cannot be pinned to a language: a pinned
language is ignored (logged once).
"""

from __future__ import annotations

import ctypes
import json
import os
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

from .base import Transcriber

PARAKEET_NAME = "parakeet-tdt-0.6b-v3"
HF_REPO = "handy-computer/parakeet-tdt-0.6b-v3-gguf"
GGUF_FILENAME = "parakeet-tdt-0.6b-v3-Q8_0.gguf"
SR = 16000

# transcribe.h constants (v0.5.2).
_BACKEND_CPU, _BACKEND_METAL, _BACKEND_VULKAN = 1, 2, 3
_ABI_MODEL_LOAD_PARAMS, _ABI_SESSION_PARAMS, _ABI_RUN_PARAMS = 0, 1, 2
_LOG_LEVEL_WARN, _LOG_LEVEL_ERROR = 2, 3


# The one native pack per platform: Windows x64 = Vulkan + CPU, macOS arm64 = Metal + CPU.
PACK = "metal" if sys.platform == "darwin" else "vulkan"
PACK_NAME = f"transcribecpp-{PACK}"


def lib_filename() -> str:
    if sys.platform == "win32":
        return "transcribe.dll"
    return "libtranscribe.dylib" if sys.platform == "darwin" else "libtranscribe.so"


def parakeet_dir() -> Path:
    """The transcribe.cpp pack folder: ``MYNAH_PARAKEET_DIR`` (dev override), else the pack
    bundled in the frozen app (``_engines/transcribecpp-<pack>``), else the on-demand install
    dir under ``runtime_data_dir()``."""
    d = os.environ.get("MYNAH_PARAKEET_DIR")
    if d:
        return Path(d)
    from . import _bundled_root

    root = _bundled_root()
    if root is not None and pack_present(root / PACK_NAME):
        return root / PACK_NAME
    from ..platform_layer import runtime_data_dir

    return runtime_data_dir() / "engines" / PACK_NAME


def pack_present(bdir: Path | None = None) -> bool:
    try:
        return ((bdir or parakeet_dir()) / lib_filename()).is_file()
    except OSError:
        return False


def device_for_backend(backend: str) -> str:
    """Mynah backend (vulkan | metal | cpu) -> the worker's device: ``cpu`` or ``gpu``."""
    return "cpu" if str(backend).lower() == "cpu" else "gpu"


def parakeet_model_path() -> Path | None:
    """``MYNAH_PARAKEET_MODEL`` → local drop-in → shared HF cache."""
    from .. import models

    return models.resolve_file(HF_REPO, GGUF_FILENAME, env_var="MYNAH_PARAKEET_MODEL")


def build_parakeet(model: Path | None = None, backend: str = "vulkan") -> "ParakeetTranscriber":
    """The Parakeet engine for ``model`` (a GGUF; default: the catalog Parakeet) on
    ``backend``. Raises FileNotFoundError when the pack or the model is missing."""
    bdir = parakeet_dir()
    if not pack_present(bdir):
        raise FileNotFoundError(
            f"transcribe.cpp engine not found: need {lib_filename()} in {bdir}. Download "
            f"{PARAKEET_NAME} in Settings, Models (it installs the engine too).")
    if model is None:
        model = parakeet_model_path()
        if model is None:
            raise FileNotFoundError(
                f"{GGUF_FILENAME} not found: download {PARAKEET_NAME} in Settings, Models.")
    return ParakeetTranscriber(model, bdir, backend=device_for_backend(backend))


# --- the app side: a resident worker process ----------------------------------------------

def _read_exact(f, n: int) -> bytes:
    data = f.read(n)
    if data is None or len(data) != n:
        raise EOFError("parakeet worker closed the pipe")
    return data


def _read_msg(f) -> dict:
    (n,) = struct.unpack("<I", _read_exact(f, 4))
    return json.loads(_read_exact(f, n).decode("utf-8"))


def _write_msg(f, msg: dict) -> None:
    body = json.dumps(msg, ensure_ascii=False).encode("utf-8")
    f.write(struct.pack("<I", len(body)) + body)
    f.flush()


class _WorkerDied(RuntimeError):
    pass


def _child_stderr():
    """The worker's stderr. A windowed (frozen) app has no console: hand the worker the app's
    log file when it has one, else DEVNULL, so the worker's fd 2 is always valid."""
    try:
        sys.stderr.fileno()
        return sys.stderr
    except (AttributeError, OSError, ValueError):
        return subprocess.DEVNULL


class ParakeetTranscriber(Transcriber):
    """Parakeet kept resident in a child process (see the module docstring for why).

    A worker that dies is started again on the next clip (and a clip it died on is retried
    once). A worker that hangs is killed: 120 s for a load (like whisper-server), 30 s plus
    twice the clip length for a clip. The worker exits by itself when the app dies."""

    LOAD_TIMEOUT_S = 120.0
    # On the GPU, each new clip-length group compiles its own shaders on first use: up to
    # ~6 s per group, ~20 s in all, when the driver's shader cache is cold (Vulkan, RTX 2080).
    # One noise clip per group covers 1-50 s dictations.
    GPU_WARM_UP_S = (2.0, 2.5, 3.0, 6.0, 12.0, 25.0)

    @property
    def warm_up_seconds(self) -> tuple[float, ...]:
        return self.GPU_WARM_UP_S if self.backend == "gpu" else (1.0,)

    def __init__(self, gguf_path, binary_dir, backend: str = "gpu") -> None:
        self.gguf_path = Path(gguf_path)
        self.binary_dir = Path(binary_dir)
        self.backend = backend  # "gpu" (Vulkan / Metal) or "cpu"
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._device = "?"
        self._warned_pin = False

    def _worker_cmd(self) -> list[str]:
        args = [str(self.binary_dir), str(self.gguf_path), str(os.getpid()), self.backend]
        if getattr(sys, "frozen", False):  # the app's own executable, in worker mode
            return [sys.executable, "--parakeet-worker", *args]
        return [sys.executable, "-m", "mynah.transcriber.parakeet", *args]

    @staticmethod
    def _clip_timeout(n_samples: int) -> float:
        return 30.0 + 2.0 * n_samples / SR

    def load(self) -> None:
        # The worker must import this same checkout of the package.
        root = str(Path(__file__).resolve().parents[2])
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(
            p for p in (root, os.environ.get("PYTHONPATH")) if p))
        self._proc = subprocess.Popen(
            self._worker_cmd(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=_child_stderr(), env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            ready = self._exchange(None, self.LOAD_TIMEOUT_S)
        except _WorkerDied as e:
            raise RuntimeError(f"parakeet worker exited during load ({e})") from None
        if "error" in ready:
            self.unload()
            raise RuntimeError(f"parakeet load failed: {ready['error']}")
        self._device = ready.get("device", "?")

    def _exchange(self, payload: bytes | None, timeout: float) -> dict:
        """Send ``payload`` (if any) and read one reply. On a hang the timer kills the worker,
        which makes the blocked read return. A dead or killed worker is reaped (_proc=None)."""
        proc = self._proc
        fired = threading.Event()
        timer = threading.Timer(timeout, lambda: (fired.set(), proc.kill()))
        timer.daemon = True
        timer.start()
        try:
            if payload is not None:
                proc.stdin.write(payload)
                proc.stdin.flush()
            return _read_msg(proc.stdout)
        except (OSError, EOFError, ValueError):
            proc.kill()
            code = proc.wait()
            self._proc = None
            if fired.is_set():
                raise TimeoutError(f"parakeet worker hung for {timeout:.0f}s; killed it") from None
            raise _WorkerDied(f"code {code}") from None
        finally:
            timer.cancel()

    def transcribe(self, audio: np.ndarray, language: str | None = None) -> str:
        if language and not self._warned_pin:
            print(f"! {PARAKEET_NAME} can't pin a language; ignoring '{language}' (auto-detect).")
            self._warned_pin = True
        if audio is None or len(audio) == 0:
            return ""
        pcm = np.ascontiguousarray(audio, dtype="<f4")
        payload = struct.pack("<I", len(pcm)) + pcm.tobytes()
        with self._lock:
            for attempt in (1, 2):
                if self._proc is None:  # killed after a hang or a death: start it again
                    print("! parakeet worker is not running; starting it again.")
                    self.load()
                try:
                    reply = self._exchange(payload, self._clip_timeout(len(pcm)))
                    break
                except _WorkerDied as e:
                    if attempt == 2:
                        raise RuntimeError(f"parakeet worker died twice on this clip ({e})") \
                            from None
                    print(f"! parakeet worker died ({e}); retrying the clip once.")
        if "error" in reply:
            raise RuntimeError(f"parakeet: {reply['error']}")
        return " ".join(reply.get("text", "").split())

    def unload(self) -> None:
        if self._proc is None:
            return
        try:
            self._proc.stdin.close()  # EOF ends the worker loop, which frees the model
            self._proc.wait(timeout=10)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
        self._proc = None

    @property
    def description(self) -> str:
        state = "running" if self._proc and self._proc.poll() is None else "stopped"
        return f"transcribe.cpp {self._device} worker [{self.gguf_path.name}] ({state})"


# --- the worker side: ctypes binding to transcribe.dll ------------------------------------

class _ModelLoadParams(ctypes.Structure):
    _fields_ = [("struct_size", ctypes.c_uint64), ("backend", ctypes.c_int),
                ("device", ctypes.c_void_p), ("no_mmap", ctypes.c_bool)]


class _SessionParams(ctypes.Structure):
    _fields_ = [("struct_size", ctypes.c_uint64), ("n_threads", ctypes.c_int),
                ("kv_type", ctypes.c_int), ("n_ctx", ctypes.c_int32)]


class _RunParams(ctypes.Structure):
    _fields_ = [("struct_size", ctypes.c_uint64), ("task", ctypes.c_int),
                ("timestamps", ctypes.c_int), ("pnc", ctypes.c_int), ("itn", ctypes.c_int),
                ("diarize", ctypes.c_int), ("language", ctypes.c_char_p),
                ("target_language", ctypes.c_char_p), ("keep_special_tags", ctypes.c_bool),
                ("family", ctypes.c_void_p), ("spec_k_drafts", ctypes.c_int32),
                ("vocabulary", ctypes.c_void_p), ("n_vocabulary", ctypes.c_int32),
                ("prompt", ctypes.c_char_p), ("prefix", ctypes.c_char_p)]


_LOG_CB_T = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p)


def _quiet_log(level, text, _user):  # keep warnings/errors, drop the per-run chatter
    if level in (_LOG_LEVEL_WARN, _LOG_LEVEL_ERROR) and text:
        print(text.decode("utf-8", "replace").rstrip(), file=sys.stderr)


class _ParakeetLib:
    """``transcribe.dll`` with the few prototypes the worker needs, one model + one session."""

    def __init__(self, binary_dir: Path, gguf: Path, device: str = "gpu") -> None:
        if hasattr(os, "add_dll_directory"):
            os.add_dll_directory(str(binary_dir))
        L = self.lib = ctypes.CDLL(str(binary_dir / lib_filename()))
        vp, P = ctypes.c_void_p, ctypes.POINTER
        for name, res, args in (
            ("transcribe_version", ctypes.c_char_p, []),
            ("transcribe_status_string", ctypes.c_char_p, [ctypes.c_int]),
            ("transcribe_abi_struct_size", ctypes.c_size_t, [ctypes.c_int]),
            ("transcribe_log_set", None, [_LOG_CB_T, vp]),
            ("transcribe_init_backends", ctypes.c_int, [ctypes.c_char_p]),
            ("transcribe_model_load_params_init", None, [P(_ModelLoadParams)]),
            ("transcribe_model_load_file", ctypes.c_int,
             [ctypes.c_char_p, P(_ModelLoadParams), P(vp)]),
            ("transcribe_session_params_init", None, [P(_SessionParams)]),
            ("transcribe_session_init", ctypes.c_int, [vp, P(_SessionParams), P(vp)]),
            ("transcribe_run_params_init", None, [P(_RunParams)]),
            ("transcribe_run", ctypes.c_int,
             [vp, P(ctypes.c_float), ctypes.c_int, P(_RunParams)]),
            ("transcribe_full_text", ctypes.c_char_p, [vp]),
            ("transcribe_session_free", None, [vp]),
            ("transcribe_model_free", None, [vp]),
        ):
            fn = getattr(L, name)
            fn.restype, fn.argtypes = res, args
        self.version = L.transcribe_version().decode()
        # The structs are filled by the DLL's *_init: a size mismatch would corrupt memory.
        for abi_id, cls in ((_ABI_MODEL_LOAD_PARAMS, _ModelLoadParams),
                            (_ABI_SESSION_PARAMS, _SessionParams),
                            (_ABI_RUN_PARAMS, _RunParams)):
            if L.transcribe_abi_struct_size(abi_id) != ctypes.sizeof(cls):
                raise RuntimeError(f"transcribe.dll {self.version}: {cls.__name__} layout "
                                   "differs from this binding (built for v0.5.2)")
        self._log_cb = _LOG_CB_T(_quiet_log)
        L.transcribe_log_set(self._log_cb, None)
        self._check(L.transcribe_init_backends(str(binary_dir).encode("utf-8")), "init backends")

        mp = _ModelLoadParams()
        L.transcribe_model_load_params_init(ctypes.byref(mp))
        # GPU when asked for (never a silent CPU fallback); CPU when the backend is CPU.
        gpu = _BACKEND_METAL if sys.platform == "darwin" else _BACKEND_VULKAN
        mp.backend = _BACKEND_CPU if device == "cpu" else gpu
        self.device = ("CPU" if device == "cpu"
                       else "Metal" if gpu == _BACKEND_METAL else "Vulkan")
        self.model = ctypes.c_void_p()
        self._check(L.transcribe_model_load_file(str(gguf).encode("utf-8"), ctypes.byref(mp),
                                                 ctypes.byref(self.model)), "load model")
        sp = _SessionParams()
        L.transcribe_session_params_init(ctypes.byref(sp))
        self.session = ctypes.c_void_p()
        self._check(L.transcribe_session_init(self.model, ctypes.byref(sp),
                                              ctypes.byref(self.session)), "open session")

    def _check(self, status: int, what: str) -> None:
        if status != 0:
            msg = self.lib.transcribe_status_string(status).decode("utf-8", "replace")
            raise RuntimeError(f"{what}: {msg} ({status})")

    def run(self, pcm: np.ndarray) -> str:
        rp = _RunParams()
        self.lib.transcribe_run_params_init(ctypes.byref(rp))  # language stays NULL = auto
        ptr = pcm.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
        self._check(self.lib.transcribe_run(self.session, ptr, len(pcm), ctypes.byref(rp)),
                    "run")
        return (self.lib.transcribe_full_text(self.session) or b"").decode("utf-8", "replace")

    def close(self) -> None:
        self.lib.transcribe_session_free(self.session)
        self.lib.transcribe_model_free(self.model)


def _exit_with_parent(ppid: int) -> None:
    """Thread: end this worker when the app process ends, even mid-load (a hung or slow
    native load never reads the pipe, so it would not see the pipe close)."""
    if sys.platform == "win32":
        k32 = ctypes.WinDLL("kernel32")
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(0x00100000, False, ppid)  # SYNCHRONIZE
        if h:
            k32.WaitForSingleObject(ctypes.c_void_p(h), 0xFFFFFFFF)
    else:
        while os.getppid() == ppid:
            time.sleep(1)
    os._exit(1)


def _serve(binary_dir: str, gguf: str, ppid: int | None = None, device: str = "gpu") -> int:
    if ppid:
        threading.Thread(target=_exit_with_parent, args=(ppid,), daemon=True).start()
    # The pipe protocol owns fd 0 and fd 1. Work on the raw fds (a windowed frozen app may
    # have no sys.stdin / sys.stdout objects) and move every other print to stderr.
    out = os.fdopen(os.dup(1), "wb")
    inp = os.fdopen(os.dup(0), "rb")
    try:
        os.dup2(2, 1)
    except OSError:  # no usable stderr: drop the prints
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    sys.stdout = sys.stderr
    try:
        lib = _ParakeetLib(Path(binary_dir), Path(gguf), device)
        try:
            lib.run(np.zeros(SR, dtype=np.float32))  # first run compiles the Vulkan shaders
        except RuntimeError:
            pass
    except Exception as e:
        _write_msg(out, {"error": str(e)})
        return 1
    _write_msg(out, {"device": f"{lib.version} {lib.device}"})
    try:
        while True:
            head = inp.read(4)
            if len(head) < 4:
                return 0  # the app closed the pipe
            (n,) = struct.unpack("<I", head)
            pcm = np.frombuffer(_read_exact(inp, n * 4), dtype="<f4").copy()
            try:
                _write_msg(out, {"text": lib.run(pcm)})
            except Exception as e:
                _write_msg(out, {"error": str(e)})
    finally:
        lib.close()


if __name__ == "__main__":
    sys.exit(_serve(sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else None,
                    sys.argv[4] if len(sys.argv) > 4 else "gpu"))
