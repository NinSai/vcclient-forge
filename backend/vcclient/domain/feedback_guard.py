"""Echo/feedback guard (feature 13): detect a howling loop, duck, recover.

The loop being guarded: converted output -> speakers -> microphone ->
conversion again. Detection runs on the *output* chunk about to be played
(that is what must be ducked to break the loop), with the mic input chunk
that produced it as confirming evidence when the caller supplies it.

A chunk is only treated as feedback when several signs agree, so normal
speech (broadband, bursty, level-varying) is untouched:

- **Sustained narrowband energy**: one FFT bin in 300-6000 Hz holds most of
  the band power, at a stable dominant frequency, for >= ~0.4 s. Speech
  harmonics spread power across bins; a feedback howl concentrates it.
- plus at least one of:
  - **Level growth / runaway**: RMS climbing >= ~6 dB across the recent
    window (the loop gain > 1 signature), or already saturated
    (RMS > -6 dBFS narrowband).
  - **Input/output correlation**: the mic input shows the same dominant
    frequency narrowband (the output coming back in), or the input
    sub-frame envelope correlates with the previous output envelope.
    Sample-level correlation is *not* used: RVC pitch/timbre shift breaks
    it, and input/output sample rates may differ.

Response: fast attack (10 ms) to ``duck_gain_db`` (default -24 dB), or to
near-mute (-60 dB) when the level is already saturated; hold while
detection persists plus ``hold_ms``; then a linear-in-dB recovery ramp
over ``recovery_ms``. Re-detection during recovery re-ducks immediately.

Bypass is bit-identical: disabled, empty input, or enabled with gain
exactly 1.0 and no detection returns the *same array object* unchanged.
No added latency (gain-only, no lookahead). Default off.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from typing import Literal

import numpy as np
from pydantic import BaseModel, Field

from vcclient.logger import logger

_BAND_HZ = (300.0, 6000.0)
_WINDOW_SEC = 2.0  # feature history kept
_MIN_SUSTAIN_SEC = 0.4  # narrowband must persist this long
_MUTE_GAIN_DB = -60.0


class FeedbackGuardSettings(BaseModel):
    """Persisted settings; default off, conservative when first enabled."""

    enabled: bool = False
    sensitivity: float = Field(default=0.5, ge=0.0, le=1.0)
    duck_gain_db: float = Field(default=-24.0, ge=-60.0, le=-3.0)
    hold_ms: float = Field(default=800.0, ge=0.0, le=10000.0)
    recovery_ms: float = Field(default=1500.0, ge=100.0, le=10000.0)

    # Thresholds derived from sensitivity (0 = hardest to trigger).
    @property
    def concentration_threshold(self) -> float:
        return 0.65 - 0.20 * self.sensitivity  # 0.65 .. 0.45

    @property
    def growth_threshold_db(self) -> float:
        return 9.0 - 5.0 * self.sensitivity  # 9 .. 4 dB

    @property
    def min_level_db(self) -> float:
        # Below this RMS a narrowband tone is not a loop worth ducking.
        return -42.0 + 12.0 * self.sensitivity  # -42 .. -30 dBFS


class _Features(BaseModel):
    rms_db: float
    peak: float
    concentration: float  # top-bin share of band power, 0..1
    dominant_freq_hz: float | None


def analyze_chunk(samples: np.ndarray, sample_rate: int) -> _Features:
    """RMS + narrowband concentration of one mono chunk. Pure."""
    x = samples.astype(np.float64, copy=False).ravel()
    if x.size == 0 or sample_rate <= 0:
        return _Features(rms_db=-120.0, peak=0.0, concentration=0.0, dominant_freq_hz=None)
    rms = float(np.sqrt(np.mean(x * x)))
    rms_db = 20.0 * math.log10(rms) if rms > 1e-9 else -120.0
    peak = float(np.max(np.abs(x)))
    if x.size < 256:
        return _Features(rms_db=rms_db, peak=peak, concentration=0.0, dominant_freq_hz=None)
    windowed = (x - np.mean(x)) * np.hanning(x.size)
    power = np.abs(np.fft.rfft(windowed)) ** 2
    freqs = np.fft.rfftfreq(x.size, d=1.0 / sample_rate)
    band = (freqs >= _BAND_HZ[0]) & (freqs <= min(_BAND_HZ[1], sample_rate / 2.0))
    band_power = power[band]
    total = float(np.sum(band_power))
    if total <= 1e-18:
        return _Features(rms_db=rms_db, peak=peak, concentration=0.0, dominant_freq_hz=None)
    top = int(np.argmax(band_power))
    # Include immediate neighbours: Hann leakage of a pure tone spreads
    # into adjacent bins, and chunk boundaries shift the peak by a bin.
    lo, hi = max(0, top - 1), min(band_power.size, top + 2)
    concentration = float(np.sum(band_power[lo:hi])) / total
    return _Features(
        rms_db=rms_db,
        peak=peak,
        concentration=concentration,
        dominant_freq_hz=float(freqs[band][top]),
    )


def _envelope(samples: np.ndarray, frames: int = 20) -> np.ndarray:
    x = samples.astype(np.float64, copy=False).ravel()
    if x.size < frames:
        return np.zeros(frames)
    trimmed = x[: x.size - (x.size % frames)].reshape(frames, -1)
    return np.sqrt(np.mean(trimmed * trimmed, axis=1))


def _correlation(a: np.ndarray, b: np.ndarray) -> float:
    if a.size != b.size or a.size == 0:
        return 0.0
    a_c, b_c = a - np.mean(a), b - np.mean(b)
    denom = float(np.sqrt(np.sum(a_c**2) * np.sum(b_c**2)))
    return float(np.sum(a_c * b_c) / denom) if denom > 1e-12 else 0.0


class FeedbackGuard:
    """Stateful processor; one per session (module singleton by default)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.settings = FeedbackGuardSettings()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._history: deque[tuple[float, _Features]] = deque()  # (end_time_sec, features)
            self._time_sec = 0.0
            self._gain_db = 0.0
            self._state: Literal["ok", "ducking", "recovering"] = "ok"
            self._hold_until_sec = 0.0
            self._recovery_from_db = 0.0
            self._prev_output_envelope: np.ndarray | None = None
            self._last_event: dict | None = None
            self._event_count = 0
            self._last_features: _Features | None = None

    def apply_settings(self, settings: FeedbackGuardSettings) -> dict:
        with self._lock:
            was_enabled = self.settings.enabled
            self.settings = settings
            if was_enabled and not settings.enabled:
                self._gain_db = 0.0
                self._state = "ok"
                self._history.clear()
            return self._status_locked()

    def status(self) -> dict:
        with self._lock:
            return self._status_locked()

    def _status_locked(self) -> dict:
        return {
            "settings": self.settings.model_dump(),
            "enabled": self.settings.enabled,
            "state": self._state,
            "warning": self._state != "ok",
            "gain_db": round(self._gain_db, 2),
            "event_count": self._event_count,
            "last_event": self._last_event,
            "last_rms_db": round(self._last_features.rms_db, 1) if self._last_features else None,
            "last_concentration": round(self._last_features.concentration, 3) if self._last_features else None,
            "last_dominant_freq_hz": (
                round(self._last_features.dominant_freq_hz, 1)
                if self._last_features and self._last_features.dominant_freq_hz
                else None
            ),
        }

    # -- detection ---------------------------------------------------------

    def _detect(
        self,
        features: _Features,
        input_features: _Features | None,
        envelope_corr: float,
    ) -> str | None:
        """Return a reason string if the recent window is a feedback loop."""
        s = self.settings
        if features.rms_db < s.min_level_db or features.dominant_freq_hz is None:
            return None
        if features.concentration < s.concentration_threshold:
            return None
        window = [(t, f) for t, f in self._history if t > self._time_sec - _WINDOW_SEC]
        if not window:
            return None
        span = self._time_sec - window[0][0]
        if span < _MIN_SUSTAIN_SEC:
            return None
        # Sustained: most of the window narrowband at a stable frequency.
        stable = [
            f
            for _t, f in window
            if f.concentration >= s.concentration_threshold * 0.85
            and f.dominant_freq_hz is not None
            and abs(f.dominant_freq_hz - features.dominant_freq_hz) <= max(30.0, 0.03 * features.dominant_freq_hz)
        ]
        if len(stable) < 0.8 * len(window):
            return None
        # Growth: last-third mean RMS vs first-third mean RMS.
        third = max(1, len(window) // 3)
        early = float(np.mean([f.rms_db for _t, f in window[:third]]))
        late = float(np.mean([f.rms_db for _t, f in window[-third:]]))
        growth_db = late - early
        saturated = features.rms_db > -6.0
        correlated = envelope_corr > 0.6 or (
            input_features is not None
            and input_features.dominant_freq_hz is not None
            and input_features.concentration >= s.concentration_threshold * 0.85
            and abs(input_features.dominant_freq_hz - features.dominant_freq_hz)
            <= max(30.0, 0.04 * features.dominant_freq_hz)
            and input_features.rms_db >= s.min_level_db
        )
        if saturated:
            return "sustained narrowband at saturating level"
        if growth_db >= s.growth_threshold_db:
            return f"sustained narrowband growing {growth_db:.1f} dB"
        if correlated and growth_db >= s.growth_threshold_db * 0.5:
            return "input/output correlation with growing narrowband"
        return None

    # -- processing ----------------------------------------------------------

    def process(
        self,
        waveform: np.ndarray,
        sample_rate: int,
        *,
        input_samples: np.ndarray | None = None,
        input_sample_rate: int | None = None,
    ) -> np.ndarray:
        """Duck ``waveform`` if it is a feedback loop; else return it as-is.

        ``input_samples`` is the mic chunk that produced this output (any
        rate; pass ``input_sample_rate`` if it differs). Bit-identical
        bypass when disabled or when gain is exactly unity.
        """
        if not self.settings.enabled or waveform.size == 0 or sample_rate <= 0:
            return waveform
        with self._lock:
            return self._process_locked(waveform, sample_rate, input_samples, input_sample_rate)

    def _process_locked(
        self,
        waveform: np.ndarray,
        sample_rate: int,
        input_samples: np.ndarray | None,
        input_sample_rate: int | None,
    ) -> np.ndarray:
        s = self.settings
        is_int16 = waveform.dtype == np.int16
        x = waveform.astype(np.float64) / 32768.0 if is_int16 else waveform.astype(np.float64, copy=False)
        x = x.ravel()
        chunk_sec = x.size / sample_rate
        self._time_sec += chunk_sec

        features = analyze_chunk(x, sample_rate)
        self._last_features = features
        self._history.append((self._time_sec, features))
        while self._history and self._history[0][0] <= self._time_sec - _WINDOW_SEC:
            self._history.popleft()

        input_features = None
        envelope_corr = 0.0
        if input_samples is not None and input_samples.size:
            in_x = (
                input_samples.astype(np.float64) / 32768.0
                if input_samples.dtype == np.int16
                else input_samples.astype(np.float64, copy=False)
            )
            input_features = analyze_chunk(in_x, input_sample_rate or sample_rate)
            if self._prev_output_envelope is not None:
                envelope_corr = _correlation(_envelope(in_x), self._prev_output_envelope)
        self._prev_output_envelope = _envelope(x)

        reason = self._detect(features, input_features, envelope_corr)
        if reason is not None:
            target_db = _MUTE_GAIN_DB if features.rms_db > -6.0 else s.duck_gain_db
            if self._state == "ok":
                self._event_count += 1
                self._last_event = {
                    "reason": reason,
                    "dominant_freq_hz": round(features.dominant_freq_hz or 0.0, 1),
                    "rms_db": round(features.rms_db, 1),
                    "duck_gain_db": target_db,
                    "at_epoch": time.time(),
                }
                logger.warning(
                    "Feedback guard ducking: %s at %.0f Hz, %.1f dBFS -> %.0f dB",
                    reason,
                    features.dominant_freq_hz or 0.0,
                    features.rms_db,
                    target_db,
                )
            self._state = "ducking"
            self._hold_until_sec = self._time_sec + s.hold_ms / 1000.0
            return self._apply_gain(waveform, x, target_db, attack_ms=10.0, sample_rate=sample_rate)

        if self._state == "ducking" and self._time_sec >= self._hold_until_sec:
            self._state = "recovering"
            self._recovery_from_db = self._gain_db
        if self._state == "recovering":
            # Linear-in-dB ramp back to unity over recovery_ms.
            step_db = abs(self._recovery_from_db or s.duck_gain_db) * chunk_sec / (s.recovery_ms / 1000.0)
            target_db = min(0.0, self._gain_db + step_db)
            out = self._apply_gain(waveform, x, target_db, attack_ms=None, sample_rate=sample_rate)
            if target_db >= 0.0:
                self._state = "ok"
                self._gain_db = 0.0
                self._history.clear()  # judge the recovered signal fresh
            return out
        if self._state == "ducking":  # holding, no fresh detection this chunk
            return self._apply_gain(waveform, x, self._gain_db, attack_ms=None, sample_rate=sample_rate)
        return waveform  # gain exactly 1.0: bit-identical

    def _apply_gain(
        self,
        original: np.ndarray,
        x: np.ndarray,
        target_db: float,
        *,
        attack_ms: float | None,
        sample_rate: int,
    ) -> np.ndarray:
        start_db = self._gain_db
        if attack_ms is not None and target_db < start_db:
            ramp = max(1, int(attack_ms / 1000.0 * sample_rate))
            gains_db = np.empty(x.size, dtype=np.float64)
            head = min(ramp, x.size)
            gains_db[:head] = np.linspace(start_db, target_db, head, endpoint=False)
            gains_db[head:] = target_db
        else:
            gains_db = np.linspace(start_db, target_db, x.size, endpoint=False)
        self._gain_db = target_db
        y = x * (10.0 ** (gains_db / 20.0))
        if original.dtype == np.int16:
            return np.clip(y * 32768.0, -32768.0, 32767.0).astype(np.int16)
        return y.astype(np.float32)


_guard: FeedbackGuard | None = None
_guard_lock = threading.Lock()


def get_feedback_guard() -> FeedbackGuard:
    global _guard
    with _guard_lock:
        if _guard is None:
            _guard = FeedbackGuard()
        return _guard


def apply_feedback_guard(
    waveform: np.ndarray,
    sample_rate: int,
    *,
    input_samples: np.ndarray | None = None,
    input_sample_rate: int | None = None,
) -> np.ndarray:
    """One-line hook for voice_changer._convert_chunk (see router docstring).

    Defaults to off (bit-identical) until the router/panel enables it, so
    wiring this hook before the router is safe.
    """
    return get_feedback_guard().process(
        waveform,
        sample_rate,
        input_samples=input_samples,
        input_sample_rate=input_sample_rate,
    )
