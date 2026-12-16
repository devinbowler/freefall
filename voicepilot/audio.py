"""Microphone capture for push-to-talk.

Opening an input device takes roughly 0.4 s on Windows, long enough to clip the
first word. So after each use the stream stays open for a while ("warm"), filling
only a short rolling buffer that is prepended to the next recording. When the
warm period lapses the stream closes and Windows stops showing the mic in use.
"""
from __future__ import annotations

import collections
import logging
import threading
import time
from typing import Callable

import numpy as np
import sounddevice as sd

log = logging.getLogger("voicepilot.audio")

TARGET_RATE = 16000
PREROLL_SECONDS = 0.35
TAIL_SECONDS = 0.15
MAX_SECONDS = 120.0


class MicError(Exception):
    pass


def input_device_names() -> list[str]:
    """Names of input devices on the default (MME) host API, which resamples for us."""
    try:
        devices = sd.query_devices()
        default_api = sd.default.hostapi
    except Exception as err:
        log.warning("could not list audio devices: %s", err)
        return []
    names: list[str] = []
    for dev in devices:
        if dev["max_input_channels"] > 0 and dev["hostapi"] == default_api:
            if dev["name"] not in names:
                names.append(dev["name"])
    return names


def _find_device(name: str) -> int | None:
    if not name:
        return None
    try:
        default_api = sd.default.hostapi
        for index, dev in enumerate(sd.query_devices()):
            if (dev["max_input_channels"] > 0 and dev["hostapi"] == default_api
                    and dev["name"] == name):
                return index
    except Exception:
        pass
    log.warning("microphone %r not found; using the Windows default", name)
    return None


class Recorder:
    def __init__(self, device_name: str = "", warm_seconds: int = 45,
                 on_ready: Callable[[], None] | None = None,
                 on_level: Callable[[float], None] | None = None,
                 on_error: Callable[[str], None] | None = None) -> None:
        self.device_name = device_name
        self.warm_seconds = warm_seconds
        self.on_ready = on_ready
        self.on_level = on_level
        self.on_error = on_error
        self._lock = threading.RLock()
        self._stream: sd.InputStream | None = None
        self._rate = TARGET_RATE
        self._preroll: collections.deque[np.ndarray] = collections.deque()
        self._preroll_frames = 0
        self._chunks: list[np.ndarray] = []
        self._frames = 0
        self._recording = False
        self._generation = 0          # bumps on every start/cancel; stale openers check it
        self._ready_sent = False
        self._close_timer: threading.Timer | None = None
        self._last_level = 0.0
        self.started_at = 0.0

    # -- stream ------------------------------------------------------------------

    def _callback(self, indata, frames, time_info, status) -> None:
        block = indata[:, 0].copy()
        fire_ready = False
        with self._lock:
            if self._recording:
                if self._frames < MAX_SECONDS * self._rate:
                    self._chunks.append(block)
                    self._frames += len(block)
                if not self._ready_sent:
                    self._ready_sent = True
                    fire_ready = True
            else:
                self._preroll.append(block)
                self._preroll_frames += len(block)
                limit = int(PREROLL_SECONDS * self._rate)
                while self._preroll and self._preroll_frames - len(self._preroll[0]) >= limit:
                    self._preroll_frames -= len(self._preroll.popleft())
            recording = self._recording
        if fire_ready and self.on_ready:
            self.on_ready()
        if recording and self.on_level:
            now = time.monotonic()
            if now - self._last_level > 0.06:
                self._last_level = now
                self.on_level(float(np.sqrt(np.mean(block * block))) if len(block) else 0.0)

    def _open(self) -> None:
        device = _find_device(self.device_name)
        last_err: Exception | None = None
        for rate in (TARGET_RATE, None):
            try:
                if rate is None:
                    rate = int(sd.query_devices(device, "input")["default_samplerate"])
                stream = sd.InputStream(device=device, samplerate=rate, channels=1,
                                        dtype="float32", callback=self._callback)
                stream.start()
                with self._lock:
                    self._stream = stream
                    self._rate = rate
                return
            except Exception as err:
                last_err = err
        raise MicError(f"could not open the microphone: {last_err}")

    def _close(self) -> None:
        with self._lock:
            stream, self._stream = self._stream, None
            self._preroll.clear()
            self._preroll_frames = 0
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception as err:
                log.debug("closing mic stream: %s", err)

    def _schedule_close(self) -> None:
        with self._lock:
            if self._close_timer:
                self._close_timer.cancel()
                self._close_timer = None
            if self.warm_seconds < 0:
                return
            if self.warm_seconds == 0:
                delay = 0.01
            else:
                delay = float(self.warm_seconds)
            timer = threading.Timer(delay, self._close_if_idle)
            timer.daemon = True
            self._close_timer = timer
            timer.start()

    def _close_if_idle(self) -> None:
        with self._lock:
            if self._recording:
                return
        self._close()

    # -- public ------------------------------------------------------------------

    @property
    def recording(self) -> bool:
        return self._recording

    def start(self) -> None:
        """Begin an utterance. Returns at once; ``on_ready`` fires when audio is flowing."""
        with self._lock:
            if self._close_timer:
                self._close_timer.cancel()
                self._close_timer = None
            self._generation += 1
            generation = self._generation
            self._chunks = list(self._preroll)
            self._frames = self._preroll_frames
            self._preroll.clear()
            self._preroll_frames = 0
            self._ready_sent = False
            self._recording = True
            self.started_at = time.monotonic()
            warm = self._stream is not None
        if warm:
            return

        def opener() -> None:
            try:
                self._open()
            except MicError as err:
                with self._lock:
                    if self._generation == generation:
                        self._recording = False
                log.error("%s", err)
                if self.on_error:
                    self.on_error(str(err))
                return
            with self._lock:
                stale = self._generation != generation or not self._recording
            if stale:
                self._schedule_close()

        threading.Thread(target=opener, name="mic-open", daemon=True).start()

    def snapshot(self) -> tuple[np.ndarray, int]:
        """Everything recorded so far in this utterance, without stopping it."""
        with self._lock:
            chunks = list(self._chunks) if self._recording else []
            rate = self._rate
        if not chunks:
            return np.zeros(0, dtype=np.float32), rate
        return np.concatenate(chunks), rate

    def stop(self) -> tuple[np.ndarray, int]:
        """End the utterance and return (samples, sample_rate)."""
        time.sleep(TAIL_SECONDS)   # catch the tail of the last word
        with self._lock:
            self._recording = False
            chunks, self._chunks = self._chunks, []
            self._frames = 0
            rate = self._rate
        self._schedule_close()
        if not chunks:
            return np.zeros(0, dtype=np.float32), rate
        return np.concatenate(chunks), rate

    def cancel(self) -> None:
        with self._lock:
            self._generation += 1
            self._recording = False
            self._chunks = []
            self._frames = 0
        self._schedule_close()

    def reconfigure(self, device_name: str, warm_seconds: int) -> None:
        changed = device_name != self.device_name
        self.device_name = device_name
        self.warm_seconds = warm_seconds
        if changed and not self._recording:
            self._close()
        if warm_seconds < 0 and self._stream is None and not self._recording:
            threading.Thread(target=self._warm_up, daemon=True).start()

    def _warm_up(self) -> None:
        try:
            self._open()
        except MicError as err:
            log.warning("%s", err)

    def close(self) -> None:
        with self._lock:
            if self._close_timer:
                self._close_timer.cancel()
                self._close_timer = None
            self._recording = False
        self._close()


def is_silent(samples: np.ndarray, rate: int) -> bool:
    """True for clips too short or too quiet to contain a command."""
    if samples.size < 0.3 * rate:
        return True
    window = max(int(0.05 * rate), 1)
    usable = samples[: samples.size - samples.size % window]
    if usable.size == 0:
        return True
    rms = np.sqrt(np.mean(usable.reshape(-1, window) ** 2, axis=1))
    return float(rms.max()) < 0.004
