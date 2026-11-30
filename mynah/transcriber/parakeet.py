"""EXPERIMENTAL: NVIDIA Parakeet TDT 0.6B v3 via transcribe.cpp (MIT), resident on the GPU.

Not released, not in the catalog. It exists only when ``MYNAH_PARAKEET_DIR`` points at a
transcribe.cpp native build (the folder holding ``transcribe.dll`` and its ``ggml-*.dll``);
the GGUF comes from ``MYNAH_PARAKEET_MODEL`` or the shared HF cache. Without the env var
nothing changes for anyone.

Why a child process and not ctypes in the app process: transcribe.cpp ships its own
``ggml.dll`` / ``ggml-base.dll`` / ``ggml-vulkan.dll`` — the same file names as the whisper.cpp
build that the LID, the VAD and the wake-word spotter load in-process. Windows reuses a DLL
that is already loaded under the same name, so ``transcribe.dll`` binds to whisper's ggml and
fails to load (WinError 127, "procedure could not be found"). So the ctypes binding runs in one
resident worker (``python -m mynah.transcriber.parakeet``): the model loads once and stays in
VRAM, like ``whisper-server``; each clip goes over a pipe.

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
PARAKEET_LABEL = f"{PARAKEET_NAME} (experimental)"
HF_REPO = "handy-computer/parakeet-tdt-0.6b-v3-gguf"
GGUF_FILENAME = "parakeet-tdt-0.6b-v3-Q8_0.gguf"
SR = 16000

# transcribe.h constants (v0.5.2).
_BACKEND_VULKAN = 3
_ABI_MODEL_LOAD_PARAMS, _ABI_SESSION_PARAMS, _ABI_RUN_PARAMS = 0, 1, 2
_LOG_LEVEL_WARN, _LOG_LEVEL_ERROR = 2, 3


def parakeet_dir() -> Path | None:
    """The transcribe.cpp bin folder, or None when the experiment is off."""
    d = os.environ.get("MYNAH_PARAKEET_DIR")
    return Path(d) if d else None


def parakeet_model_path() -> Path | None:
    """``MYNAH_PARAKEET_MODEL`` → local drop-in → shared HF cache."""
    from .. import models

    return models.resolve_file(HF_REPO, GGUF_FILENAME, env_var="MYNAH_PARAKEET_MODEL")


def build_parakeet() -> "ParakeetTranscriber":
    bdir = parakeet_dir()
    if bdir is None:
        raise FileNotFoundError(
            f"{PARAKEET_NAME} is experimental: set MYNAH_PARAKEET_DIR to a transcribe.cpp "
            "native build folder (with transcribe.dll).")
    if not (bdir / "transcribe.dll").is_file():
        raise FileNotFoundError(f"transcribe.dll not found in {bdir} (MYNAH_PARAKEET_DIR)")
    model = parakeet_model_path()
    if model is None:
        raise FileNotFoundError(
            f"{GGUF_FILENAME} not found: download it from huggingface.co/{HF_REPO} into the "
            "HF cache, or set MYNAH_PARAKEET_MODEL to the GGUF path.")
    return ParakeetTranscriber(model, bdir)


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


class ParakeetTranscriber(Transcriber):
    """Parakeet kept resident in a child process (see the module docstring for why).

    A worker that dies is started again on the next clip (and a clip it died on is retried
    once). A worker that hangs is killed: 120 s for a load (like whisper-server), 30 s plus
    twice the clip length for a clip. The worker exits by itself when the app dies."""

    LOAD_TIMEOUT_S = 120.0

    def __init__(self, gguf_path, binary_dir) -> None:
        self.gguf_path = Path(gguf_path)
        self.binary_dir = Path(binary_dir)
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._device = "?"
        self._warned_pin = False

    def _worker_cmd(self) -> list[str]:
        return [sys.executable, "-m", "mynah.transcriber.parakeet",
                str(self.binary_dir), str(self.gguf_path), str(os.getpid())]

    @staticmethod
    def _clip_timeout(n_samples: int) -> float:
        return 30.0 + 2.0 * n_samples / SR

    def load(self) -> None:
        # The worker must import this same checkout of the package.
        root = str(Path(__file__).resolve().parents[2])
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(
            p for p in (root, os.environ.get("PYTHONPATH")) if p))
        self._proc = subprocess.Popen(
            self._worker_cmd(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env,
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
        return (f"transcribe.cpp {self._device} worker [{self.gguf_path.name}] "
                f"(experimental, {state})")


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

    def __init__(self, binary_dir: Path, gguf: Path) -> None:
        os.add_dll_directory(str(binary_dir))
        L = self.lib = ctypes.CDLL(str(binary_dir / "transcribe.dll"))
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
        mp.backend = _BACKEND_VULKAN  # the user's rule: GPU only, never a silent CPU fallback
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


def _serve(binary_dir: str, gguf: str, ppid: int | None = None) -> int:
    if ppid:
        threading.Thread(target=_exit_with_parent, args=(ppid,), daemon=True).start()
    # The pipe protocol owns fd 1: move everything else (Python and native prints) to stderr.
    out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    inp = sys.stdin.buffer
    try:
        lib = _ParakeetLib(Path(binary_dir), Path(gguf))
        try:
            lib.run(np.zeros(SR, dtype=np.float32))  # first run compiles the Vulkan shaders
        except RuntimeError:
            pass
    except Exception as e:
        _write_msg(out, {"error": str(e)})
        return 1
    _write_msg(out, {"device": f"{lib.version} Vulkan"})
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
    sys.exit(_serve(sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else None))
