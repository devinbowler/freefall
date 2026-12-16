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


class Transcriber:
    """Loads the model once; ``transcribe`` is safe to call from any one thread at a time."""

    def __init__(self, threads: int = 4) -> None:
        import sherpa_onnx

        d = model_dir()
        started = time.perf_counter()
        self._recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(d / "encoder.int8.onnx"),
            decoder=str(d / "decoder.int8.onnx"),
            joiner=str(d / "joiner.int8.onnx"),
            tokens=str(d / "tokens.txt"),
            num_threads=threads,
            sample_rate=16000,
            feature_dim=80,
            decoding_method="greedy_search",
            model_type="nemo_transducer",
        )
        self._lock = threading.Lock()
        log.info("speech model loaded in %.1fs", time.perf_counter() - started)

    def transcribe(self, samples: np.ndarray, sample_rate: int) -> str:
        """Float32 mono audio in [-1, 1] at any sample rate -> text."""
        return self.transcribe_timed(samples, sample_rate)[0]

    def transcribe_timed(self, samples: np.ndarray,
                         sample_rate: int) -> tuple[str, list[str], list[float]]:
        """Like :meth:`transcribe`, plus the pieces of text the model produced and when
        (seconds into ``samples``) each one starts. The pieces joined make the text."""
        audio = np.ascontiguousarray(samples, dtype=np.float32).reshape(-1)
        if audio.size == 0:
            return "", [], []
        with self._lock:
            started = time.perf_counter()
            stream = self._recognizer.create_stream()
            stream.accept_waveform(sample_rate, audio)
            self._recognizer.decode_stream(stream)
            result = stream.result
            text = (result.text or "").strip()
            tokens = list(getattr(result, "tokens", []) or [])
            times = [float(t) for t in (getattr(result, "timestamps", []) or [])]
            log.info("transcribed %.1fs of audio in %.2fs", audio.size / sample_rate,
                     time.perf_counter() - started)
        if len(tokens) != len(times):
            tokens, times = [], []
        return text, tokens, times
