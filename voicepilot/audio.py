"""Microphone capture, for push-to-talk and for always listening.

Opening an input device takes roughly 0.4 s on Windows, long enough to clip the
first word. So after each use the stream stays open for a while ("warm"), filling
only a short rolling buffer that is prepended to the next recording. When the
warm period lapses the stream closes and Windows stops showing the mic in use.

Always listening (see wake.py) keeps the stream open for good, with a longer rolling
buffer: the last few seconds can be read to look for the assistant's name, and a
recording can begin with audio from before it was started (what was said right after
the name, while it was still being recognised). The buffer lives in memory only and
is overwritten as it goes.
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
# Kept from just before the key was pressed, so the first word is never clipped
# (people start speaking as they press, or a moment before).
PREROLL_SECONDS = 0.5
AMBIENT_SECONDS = 20.0       # rolling buffer kept while always listening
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
        # Always listening: called with the loudest level since the last call, about
        # 16 times a second, whenever no utterance is being recorded.
        self.on_ambient: Callable[[float], None] | None = None
        self._always = False
        self._keep_seconds = PREROLL_SECONDS
        self._ambient_peak = 0.0
        self._last_ambient = 0.0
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
        ambient: float | None = None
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
                limit = int(self._keep_seconds * self._rate)
                while self._preroll and self._preroll_frames - len(self._preroll[0]) >= limit:
                    self._preroll_frames -= len(self._preroll.popleft())
                if self.on_ambient is not None and len(block):
                    level = float(np.sqrt(np.mean(block * block)))
                    self._ambient_peak = max(self._ambient_peak, level)
                    now = time.monotonic()
                    if now - self._last_ambient > 0.06:
                        self._last_ambient = now
                        ambient, self._ambient_peak = self._ambient_peak, 0.0
            recording = self._recording
        if fire_ready and self.on_ready:
            self.on_ready()
        if ambient is not None and self.on_ambient:
            self.on_ambient(ambient)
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
            if self.warm_seconds < 0 or self._always:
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

    def set_always(self, on: bool) -> None:
        """Always listening on or off. On: the microphone opens now and stays open,
        keeping the last AMBIENT_SECONDS in memory. Off: back to opening on demand
        (the stream closes after the usual warm period, or at once with close())."""
        with self._lock:
            self._always = on
            self._keep_seconds = AMBIENT_SECONDS if on else PREROLL_SECONDS
            self._ambient_peak = 0.0
            opened = self._stream is not None
            if on and self._close_timer:
                self._close_timer.cancel()
                self._close_timer = None
        if on and not opened:
            def opener() -> None:
                try:
                    self._open()
                except MicError as err:
                    log.error("%s", err)
                    if self.on_error:
                        self.on_error(str(err))
                    return
                with self._lock:
                    still_wanted = self._always or self._recording
                if not still_wanted:
                    self._schedule_close()

            threading.Thread(target=opener, name="mic-open", daemon=True).start()
        elif not on:
            with self._lock:
                recording = self._recording
            if not recording:
                self._schedule_close()

    @property
    def always(self) -> bool:
        return self._always

    def ambient(self, seconds: float) -> tuple[np.ndarray, int]:
        """The last ``seconds`` heard while no utterance was being recorded."""
        with self._lock:
            chunks = [] if self._recording else list(self._preroll)
            rate = self._rate
        if not chunks:
            return np.zeros(0, dtype=np.float32), rate
        samples = np.concatenate(chunks)
        return samples[-max(int(seconds * rate), 1):], rate

    def start(self, keep: float | None = None) -> None:
        """Begin an utterance. Returns at once; ``on_ready`` fires when audio is flowing.

        The utterance begins with what the rolling buffer holds: the usual fraction of
        a second, or, while always listening, the last ``keep`` seconds of it."""
        with self._lock:
            if self._close_timer:
                self._close_timer.cancel()
                self._close_timer = None
            self._generation += 1
            generation = self._generation
            self._chunks = list(self._preroll)
            self._frames = self._preroll_frames
            if keep is not None:
                wanted = max(int(keep * self._rate), 0)
                while self._chunks and self._frames - len(self._chunks[0]) >= wanted:
                    self._frames -= len(self._chunks.pop(0))
                if self._chunks and self._frames > wanted:
                    cut = self._frames - wanted
                    self._chunks[0] = self._chunks[0][cut:]
                    self._frames = wanted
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

    def stop(self, tail: bool = True) -> tuple[np.ndarray, int]:
        """End the utterance and return (samples, sample_rate). ``tail``: wait a moment
        first for the end of the last word (not needed when quiet is what ended it)."""
        if tail:
            time.sleep(TAIL_SECONDS)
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
