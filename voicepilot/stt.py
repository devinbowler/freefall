"""Local speech-to-text: NVIDIA Parakeet TDT 0.6B v2 running on the CPU via sherpa-onnx.

Nothing leaves the machine. The model (about 460 MB) is downloaded once from the
sherpa-onnx project's GitHub releases into ``models/``.
"""
from __future__ import annotations

import logging
import shutil
import tarfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable

import numpy as np

from .config import MODELS_DIR

log = logging.getLogger("voicepilot.stt")

MODEL_NAME = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"
MODEL_URL = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
             f"{MODEL_NAME}.tar.bz2")
MODEL_FILES = ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt")

Progress = Callable[[str, float], None]   # (message, fraction 0..1 or -1)

# Threads per reading. Measured on a 12-thread PC, 3 s of speech, nothing else running:
# 4 threads take 0.43 s but 4.2 s of processor time (the runtime's idle threads spin);
# 2 threads 0.35 s and 1.4 s; 1 thread 0.50 s and 0.5 s. In a day of real use one thread
# came out slower than that (0.45 s for two seconds of speech, 0.75 s for four), and
# every reading sits between the user and what they asked for. So two: the quickest,
# for a third of the processor time of four. Always listening makes these readings
# only while somebody is speaking near the microphone.
# (A second, single-threaded copy of the model just for the looks at room talk was
# tried: cheapest, but another 650 MB of memory.)
BEST_THREADS = 2


def model_dir() -> Path:
    return MODELS_DIR / MODEL_NAME


def model_ready() -> bool:
    d = model_dir()
    return all((d / name).is_file() for name in MODEL_FILES)


def download_model(progress: Progress | None = None) -> Path:
    """Fetch and unpack the speech model. Safe to call when it is already there."""
    if model_ready():
        return model_dir()
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    archive = MODELS_DIR / f"{MODEL_NAME}.tar.bz2"
    partial = archive.with_suffix(".part")

    def report(msg: str, frac: float) -> None:
        if progress:
            progress(msg, frac)

    report("Downloading speech model", 0.0)
    request = urllib.request.Request(MODEL_URL, headers={"User-Agent": "voice-pilot"})
    with urllib.request.urlopen(request, timeout=60) as resp, open(partial, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        last = 0.0
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            now = time.monotonic()
            if now - last > 0.25:
                last = now
                mb = done / 1e6
                if total:
                    report(f"Downloading speech model ({mb:.0f} of {total / 1e6:.0f} MB)",
                           done / total)
                else:
                    report(f"Downloading speech model ({mb:.0f} MB)", -1)
    if total and done != total:
        partial.unlink(missing_ok=True)
        raise OSError(f"speech model download was cut short ({done} of {total} bytes)")
    partial.replace(archive)

    report("Unpacking speech model", -1)
    staging = MODELS_DIR / f"{MODEL_NAME}.unpack"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    with tarfile.open(archive, "r:bz2") as tar:
        tar.extractall(staging, filter="data")   # "data" refuses paths outside staging
    unpacked = staging / MODEL_NAME
    if not unpacked.is_dir():
        raise OSError("speech model archive did not contain the expected folder")
    shutil.rmtree(model_dir(), ignore_errors=True)
    unpacked.replace(model_dir())
    shutil.rmtree(staging, ignore_errors=True)
    archive.unlink(missing_ok=True)
    if not model_ready():
        raise OSError("speech model files are missing after unpacking")
    report("Speech model ready", 1.0)
    return model_dir()


# Settings for the runtime under the model, measured on a 5 s sentence (2 threads):
# as shipped it kept 1140 MB after use and spent 1.9 s of processor time per reading;
# with these it keeps 760 MB and spends 1.2 s, and is no slower (0.70 s against 0.85).
# The arena and the memory pattern are buffers kept between readings; spinning is idle
# threads burning a core while they wait for work.
_RUNTIME_SETTINGS = """\
EnableCpuMemArena=0
EnableMemPattern=0
SessionConfig.session.intra_op.allow_spinning=0
SessionConfig.session.inter_op.allow_spinning=0
"""


def _provider() -> str:
    """The runtime to use, with our settings file when it can be written. (The library
    reads the file named after "cpu:" and stops the program if it is not there.)"""
    path = MODELS_DIR / "runtime.cfg"
    try:
        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        if not path.is_file() or path.read_text(encoding="ascii") != _RUNTIME_SETTINGS:
            path.write_text(_RUNTIME_SETTINGS, encoding="ascii")
    except (OSError, UnicodeError) as err:
        log.warning("could not write the runtime settings (%s); using the defaults", err)
        return "cpu"
    return f"cpu:{path}" if path.is_file() else "cpu"


class Transcriber:
    """The speech model. ``transcribe`` is safe to call from any one thread at a time.

    It is loaded when made, can be put away to give its memory back (:meth:`release`)
    and comes back by itself the next time something is to be read, or ahead of that
    with :meth:`warm`."""

    def __init__(self, threads: int = 4) -> None:
        self.threads = threads
        self._lock = threading.Lock()
        self._recognizer = None
        self.last_used = time.monotonic()
        self.loads = 0
        with self._lock:
            self._load()

    def _load(self) -> None:
        import sherpa_onnx

        d = model_dir()
        started = time.perf_counter()
        self._recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(d / "encoder.int8.onnx"),
            decoder=str(d / "decoder.int8.onnx"),
            joiner=str(d / "joiner.int8.onnx"),
            tokens=str(d / "tokens.txt"),
            num_threads=self.threads,
            sample_rate=16000,
            feature_dim=80,
            decoding_method="greedy_search",
            model_type="nemo_transducer",
            provider=_provider(),
        )
        self.loads += 1
        log.info("speech model loaded%s in %.1fs", " again" if self.loads > 1 else "",
                 time.perf_counter() - started)

    @property
    def loaded(self) -> bool:
        return self._recognizer is not None

    def release(self) -> bool:
        """Put the model away and give its memory back. False if something is being
        read right now (then it stays)."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if self._recognizer is None:
                return False
            self._recognizer = None     # the last reference: the model is freed here
        finally:
            self._lock.release()
        return True

    def warm(self) -> None:
        """Have the model ready soon: starts loading it, if it was put away, without
        waiting. (A reading asked for meanwhile simply waits for the load.)"""
        self.last_used = time.monotonic()
        if self._recognizer is not None:
            return

        def load() -> None:
            with self._lock:
                if self._recognizer is None:
                    try:
                        self._load()
                    except Exception:
                        log.exception("could not load the speech model again")

        threading.Thread(target=load, name="stt-load", daemon=True).start()

    def transcribe(self, samples: np.ndarray, sample_rate: int) -> str:
        """Float32 mono audio in [-1, 1] at any sample rate -> text."""
        return self.transcribe_timed(samples, sample_rate)[0]

    def transcribe_quietly(self, samples: np.ndarray,
                           sample_rate: int) -> tuple[str, list[str], list[float]]:
        """:meth:`transcribe_timed` without a line in the log: for the many short reads
        made while always listening for the assistant's name."""
        return self.transcribe_timed(samples, sample_rate, quiet=True)

    def transcribe_timed(self, samples: np.ndarray, sample_rate: int,
                         quiet: bool = False) -> tuple[str, list[str], list[float]]:
        """Like :meth:`transcribe`, plus the pieces of text the model produced and when
        (seconds into ``samples``) each one starts. The pieces joined make the text."""
        audio = np.ascontiguousarray(samples, dtype=np.float32).reshape(-1)
        if audio.size == 0:
            return "", [], []
        with self._lock:
            self.last_used = time.monotonic()
            if self._recognizer is None:
                self._load()                # it was put away: back it comes
            started = time.perf_counter()
            stream = self._recognizer.create_stream()
            stream.accept_waveform(sample_rate, audio)
            self._recognizer.decode_stream(stream)
            result = stream.result
            text = (result.text or "").strip()
            tokens = list(getattr(result, "tokens", []) or [])
            times = [float(t) for t in (getattr(result, "timestamps", []) or [])]
            if not quiet:
                log.info("transcribed %.1fs of audio in %.2fs", audio.size / sample_rate,
                         time.perf_counter() - started)
        if len(tokens) != len(times):
            tokens, times = [], []
        return text, tokens, times
