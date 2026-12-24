"""Output effects chain: 3-band EQ, compressor, limiter, loudness normalize.

NumPy DSP, mono float32. All effects default off; bypass returns the input
array unchanged (bit-identical). Each effect declares its added latency;
only the limiter lookahead adds any.
"""

from __future__ import annotations

import math

import numpy as np
from pydantic import BaseModel, Field


class OutputEffectsSettings(BaseModel):
    enabled: bool = False
    eq_low_db: float = Field(default=0.0, ge=-15.0, le=15.0)
    eq_mid_db: float = Field(default=0.0, ge=-15.0, le=15.0)
    eq_high_db: float = Field(default=0.0, ge=-15.0, le=15.0)
    compressor_enabled: bool = False
    compressor_threshold_db: float = Field(default=-18.0, ge=-60.0, le=0.0)
    compressor_ratio: float = Field(default=3.0, ge=1.0, le=20.0)
    limiter_enabled: bool = False
    limiter_ceiling_db: float = Field(default=-1.0, ge=-12.0, le=0.0)
    loudness_enabled: bool = False
    loudness_target_db: float = Field(default=-16.0, ge=-36.0, le=-6.0)

    @property
    def declared_latency_ms(self) -> float:
        return 5.0 if (self.enabled and self.limiter_enabled) else 0.0


def _biquad(kind: str, freq: float, gain_db: float, sr: int, q: float = 0.707) -> tuple[np.ndarray, np.ndarray]:
    a = 10.0 ** (gain_db / 40.0)
    w = 2.0 * math.pi * freq / sr
    alpha = math.sin(w) / (2.0 * q)
    cw = math.cos(w)
    if kind == "lowshelf":
        b = np.array(
            [
                a * ((a + 1) - (a - 1) * cw + 2 * math.sqrt(a) * alpha),
                2 * a * ((a - 1) - (a + 1) * cw),
                a * ((a + 1) - (a - 1) * cw - 2 * math.sqrt(a) * alpha),
            ]
        )
        aa = np.array(
            [
                (a + 1) + (a - 1) * cw + 2 * math.sqrt(a) * alpha,
                -2 * ((a - 1) + (a + 1) * cw),
                (a + 1) + (a - 1) * cw - 2 * math.sqrt(a) * alpha,
            ]
        )
    elif kind == "highshelf":
        b = np.array(
            [
                a * ((a + 1) + (a - 1) * cw + 2 * math.sqrt(a) * alpha),
                -2 * a * ((a - 1) + (a + 1) * cw),
                a * ((a + 1) + (a - 1) * cw - 2 * math.sqrt(a) * alpha),
            ]
        )
        aa = np.array(
            [
                (a + 1) - (a - 1) * cw + 2 * math.sqrt(a) * alpha,
                2 * ((a - 1) - (a + 1) * cw),
                (a + 1) - (a - 1) * cw - 2 * math.sqrt(a) * alpha,
            ]
        )
    else:  # peaking
        b = np.array([1 + alpha * a, -2 * cw, 1 - alpha * a])
        aa = np.array([1 + alpha / a, -2 * cw, 1 - alpha / a])
    return b / aa[0], aa / aa[0]


class OutputEffects:
    """Stateful processor; create one per session, call process() per chunk."""

    def __init__(self) -> None:
        self._zi: dict[str, np.ndarray] = {}
        self._comp_gain = 1.0
        self._loud_gain = 1.0
        self._delay: np.ndarray | None = None

    def reset(self) -> None:
        self.__init__()

    def _filter(self, x: np.ndarray, key: str, b: np.ndarray, a: np.ndarray) -> np.ndarray:
        # Direct-form II transposed, vectorized over the chunk via lfilter-like loop in blocks.
        zi = self._zi.get(key)
        if zi is None or zi.shape[0] != 2:
            zi = np.zeros(2, dtype=np.float64)
        y = np.empty_like(x, dtype=np.float64)
        z0, z1 = zi
        b0, b1, b2 = b
        _, a1, a2 = a
        for i, xn in enumerate(x):
            yn = b0 * xn + z0
            z0 = b1 * xn - a1 * yn + z1
            z1 = b2 * xn - a2 * yn
            y[i] = yn
        self._zi[key] = np.array([z0, z1])
        return y

    def process(self, waveform: np.ndarray, sample_rate: int, settings: OutputEffectsSettings) -> np.ndarray:
        if not settings.enabled or waveform.size == 0 or sample_rate <= 0:
            return waveform
        x = waveform.astype(np.float64, copy=True)
        sr = sample_rate
        if settings.eq_low_db:
            x = self._filter(x, "low", *_biquad("lowshelf", 200.0, settings.eq_low_db, sr))
        if settings.eq_mid_db:
            x = self._filter(x, "mid", *_biquad("peaking", 1000.0, settings.eq_mid_db, sr, q=1.0))
        if settings.eq_high_db:
            x = self._filter(x, "high", *_biquad("highshelf", 6000.0, settings.eq_high_db, sr))
        if settings.compressor_enabled:
            x = self._compress(x, sr, settings)
        if settings.loudness_enabled:
            x = self._loudness(x, settings)
        if settings.limiter_enabled:
            x = self._limit(x, sr, settings)
        return np.clip(x, -1.0, 1.0).astype(np.float32)

    def _envelope_gain(
        self, x: np.ndarray, sr: int, target_gain: float, attack_ms: float, release_ms: float, state: float
    ) -> tuple[np.ndarray, float]:
        # Smooth gain toward target with attack (gain falling) / release (rising).
        gains = np.empty_like(x)
        gain = state
        attack = math.exp(-1.0 / (attack_ms / 1000.0 * sr))
        release = math.exp(-1.0 / (release_ms / 1000.0 * sr))
        for i in range(x.size):
            coeff = attack if target_gain < gain else release
            gain = coeff * gain + (1.0 - coeff) * target_gain
            gains[i] = gain
        return gains, gain

    def _compress(self, x: np.ndarray, sr: int, s: OutputEffectsSettings) -> np.ndarray:
        rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
        level_db = 20.0 * math.log10(rms) if rms > 1e-9 else -120.0
        over = level_db - s.compressor_threshold_db
        target = 10.0 ** (-(over * (1.0 - 1.0 / s.compressor_ratio)) / 20.0) if over > 0 else 1.0
        gains, self._comp_gain = self._envelope_gain(x, sr, target, 10.0, 150.0, self._comp_gain)
        return x * gains

    def _loudness(self, x: np.ndarray, s: OutputEffectsSettings) -> np.ndarray:
        rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
        if rms <= 1e-6:  # silence: hold gain, never pump noise up
            return x * self._loud_gain
        target = float(np.clip(10.0 ** (s.loudness_target_db / 20.0) / rms, 0.25, 4.0))
        # Slow AGC: move at most ~1 dB per chunk toward target.
        step = float(np.clip(target / self._loud_gain, 0.89, 1.12))
        self._loud_gain *= step
        return x * self._loud_gain

    def _limit(self, x: np.ndarray, sr: int, s: OutputEffectsSettings) -> np.ndarray:
        ceiling = 10.0 ** (s.limiter_ceiling_db / 20.0)
        lookahead = max(1, int(0.005 * sr))
        if self._delay is None or self._delay.size != lookahead:
            self._delay = np.zeros(lookahead, dtype=np.float64)
        joined = np.concatenate([self._delay, x])
        self._delay = joined[x.size :]
        body = joined[: x.size]
        # Gain from peak in the lookahead window ahead of each sample.
        peaks = np.maximum(
            np.abs(body),
            np.abs(joined[lookahead : lookahead + x.size]) if joined.size >= lookahead + x.size else np.abs(body),
        )
        gain = np.minimum(1.0, ceiling / np.maximum(peaks, 1e-9))
        # Smooth gain falls instantly (lookahead), rises slowly.
        smoothed = np.empty_like(gain)
        g = 1.0
        release = math.exp(-1.0 / (0.05 * sr))
        for i in range(x.size):
            g = gain[i] if gain[i] < g else release * g + (1.0 - release) * gain[i]
            smoothed[i] = g
        return np.clip(body * smoothed, -ceiling, ceiling)
