"""Enhanced input cleanup: spectral-gating denoise + de-reverb approximation.

Honest scope (feature 6): this is classic NumPy STFT spectral subtraction,
NOT DeepFilterNet or any neural model. No model is downloaded and no extra
runtime dependency is added; a DeepFilterNet ONNX would need a bundled model
file plus a second streaming state machine, which was judged not lightweight
enough for this additive stage. It complements (does not replace) the
existing RNNoise suppression and noise gate in the input chain:

    mic -> [RNNoise] -> [this cleanup] -> HP/LP filters -> pitch -> RVC

Method, per STFT frame (Hann, 50% overlap):
- Denoise: per-bin noise PSD tracked with minimum-statistics-style
  asymmetric smoothing (falls fast, rises slowly), then Wiener-style
  spectral subtraction gain  G^2 = max(1 - a * N / |X|^2, floor^2).
- De-reverb approximation: late-reverb PSD estimated Lebart-style from the
  PSD ~80 ms ago decayed by an assumed RT60, subtracted the same way.
  This suppresses decaying tails after speech stops; it cannot remove
  early reflections or undo room coloration during speech.
- Gains are smoothed across frames to limit musical noise, and floored by
  ``max_attenuation_db`` so speech is never gated to silence.

Defaults are off. Bypass (disabled, or both strengths 0) returns the input
array unchanged, bit-identical. When enabled the stage adds exactly one
frame of algorithmic latency (see ``declared_latency_ms``), which the caller
must add to the LatencyBudget ``effects_ms`` term.
"""

from __future__ import annotations

import math
import time
from collections import deque

import numpy as np
from pydantic import BaseModel, Field

# Assumed room decay for the de-reverb tail estimate. Fixed on purpose:
# estimating RT60 live is unreliable and a wrong user knob is worse.
_ASSUMED_RT60_SEC = 0.5
_TAIL_DELAY_SEC = 0.08


def frame_size_for(sample_rate: int) -> int:
    """STFT frame: ~21 ms at 48 kHz, ~32 ms at 16 kHz (frequency resolution
    matters more than the extra delay at low rates)."""
    return 1024 if sample_rate >= 32000 else 512


class CleanupSettings(BaseModel):
    """Persisted settings; default off, safe strengths when first enabled."""

    enabled: bool = False
    denoise_strength: float = Field(default=0.7, ge=0.0, le=1.0)
    dereverb_strength: float = Field(default=0.5, ge=0.0, le=1.0)
    max_attenuation_db: float = Field(default=18.0, ge=0.0, le=36.0)

    @property
    def active(self) -> bool:
        return self.enabled and (self.denoise_strength > 0 or self.dereverb_strength > 0)

    def declared_latency_ms(self, sample_rate: int) -> float:
        """Algorithmic delay added when active: exactly one STFT frame."""
        if not self.active or sample_rate <= 0:
            return 0.0
        return frame_size_for(sample_rate) / sample_rate * 1000.0


class EnhancedCleanup:
    """Stateful streaming processor; one per session, process() per chunk.

    Input/output are mono float32, same length per call. The first
    ``frame_size`` output samples are zeros (the declared latency); call
    ``reset()`` on session restart or sample-rate change.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._sr: int | None = None
        self._frame = 0
        self._hop = 0
        self._window: np.ndarray | None = None
        self._pending = np.empty(0, dtype=np.float64)  # input not yet framed
        self._ola = np.empty(0, dtype=np.float64)  # overlap-add accumulator
        self._ola_norm = np.empty(0, dtype=np.float64)
        self._out = np.empty(0, dtype=np.float64)  # ready output FIFO
        self._noise_psd: np.ndarray | None = None
        self._prev_gain: np.ndarray | None = None
        self._psd_history: deque[np.ndarray] = deque()
        self._tail_delay_frames = 1
        self._tail_decay = 0.0

    def _configure(self, sample_rate: int) -> None:
        self.reset()
        self._sr = sample_rate
        self._frame = frame_size_for(sample_rate)
        self._hop = self._frame // 2
        self._window = np.hanning(self._frame + 1)[:-1]  # periodic Hann
        # Seed the output FIFO with one frame of zeros = declared latency.
        self._out = np.zeros(self._frame, dtype=np.float64)
        self._tail_delay_frames = max(1, round(_TAIL_DELAY_SEC * sample_rate / self._hop))
        self._tail_decay = 10.0 ** (-6.0 * _TAIL_DELAY_SEC / _ASSUMED_RT60_SEC)

    def process(self, waveform: np.ndarray, sample_rate: int, settings: CleanupSettings) -> np.ndarray:
        if not settings.active or waveform.size == 0 or sample_rate <= 0:
            return waveform  # bypass: bit-identical, no state touched
        if self._sr != sample_rate:
            self._configure(sample_rate)
        assert self._window is not None
        x = waveform.astype(np.float64, copy=False).ravel()
        self._pending = np.concatenate([self._pending, x])
        while self._pending.size >= self._frame:
            frame = self._pending[: self._frame]
            self._pending = self._pending[self._hop :]
            self._process_frame(frame, settings)
        out = self._out[: x.size]
        self._out = self._out[x.size :]
        return np.clip(out, -1.0, 1.0).astype(np.float32)

    def _process_frame(self, frame: np.ndarray, settings: CleanupSettings) -> None:
        assert self._window is not None
        spectrum = np.fft.rfft(frame * self._window)
        psd = (spectrum.real**2 + spectrum.imag**2) + 1e-12

        if self._noise_psd is None:
            self._noise_psd = psd.copy()
        else:
            # Minimum-statistics style, speech-presence aware: fall fast
            # toward pauses, adapt in noise-dominated bins (psd < 3N), and
            # near-hold in speech-dominated bins so sustained vowels do not
            # raise the noise estimate and suppress themselves.
            self._noise_psd = np.where(
                psd < self._noise_psd,
                0.5 * self._noise_psd + 0.5 * psd,
                np.where(
                    psd < 3.0 * self._noise_psd,
                    0.98 * self._noise_psd + 0.02 * psd,
                    0.999 * self._noise_psd + 0.001 * psd,
                ),
            )

        subtract = np.zeros_like(psd)
        if settings.denoise_strength > 0:
            # Over-subtraction factor 2 at full strength (classic spectral
            # subtraction); strength scales it linearly.
            subtract += 2.0 * settings.denoise_strength * self._noise_psd
        if settings.dereverb_strength > 0:
            if len(self._psd_history) >= self._tail_delay_frames:
                tail_psd = self._psd_history[0] * self._tail_decay
                subtract += 1.5 * settings.dereverb_strength * tail_psd
            self._psd_history.append(psd.copy())
            while len(self._psd_history) > self._tail_delay_frames:
                self._psd_history.popleft()

        floor = 10.0 ** (-settings.max_attenuation_db / 20.0)
        gain = np.sqrt(np.maximum(1.0 - subtract / psd, floor * floor))
        if self._prev_gain is not None:
            # Smooth gain rises (release) to limit musical noise; falls are
            # immediate so onsets/tails are caught.
            gain = np.where(gain > self._prev_gain, 0.5 * self._prev_gain + 0.5 * gain, gain)
        self._prev_gain = gain

        cleaned = np.fft.irfft(spectrum * gain, n=self._frame) * self._window
        if self._ola.size < self._frame:
            pad = self._frame - self._ola.size
            self._ola = np.concatenate([self._ola, np.zeros(pad)])
            self._ola_norm = np.concatenate([self._ola_norm, np.zeros(pad)])
        self._ola[: self._frame] += cleaned
        self._ola_norm[: self._frame] += self._window**2
        # Emit one hop; WOLA-normalize where the window sum is trustworthy.
        norm = self._ola_norm[: self._hop]
        hop_out = np.where(norm > 0.1, self._ola[: self._hop] / np.maximum(norm, 0.1), 0.0)
        self._out = np.concatenate([self._out, hop_out])
        self._ola = np.concatenate([self._ola[self._hop :], np.zeros(self._hop)])
        self._ola_norm = np.concatenate([self._ola_norm[self._hop :], np.zeros(self._hop)])


def benchmark_cleanup(sample_rate: int = 48000, seconds: float = 2.0) -> dict:
    """Measure CPU cost on synthetic noise+harmonic audio.

    Returns wall time per second of audio and the realtime factor; used by
    tests and reported to the user so the cost claim is measured, not guessed.
    """
    rng = np.random.default_rng(0)
    n = int(sample_rate * seconds)
    t = np.arange(n) / sample_rate
    signal = (0.3 * np.sin(2 * math.pi * 220 * t) + 0.1 * rng.standard_normal(n)).astype(np.float32)
    settings = CleanupSettings(enabled=True)
    proc = EnhancedCleanup()
    chunk = max(1, sample_rate // 10)  # 100 ms chunks, like a conversion chunk
    start = time.perf_counter()
    for i in range(0, n, chunk):
        proc.process(signal[i : i + chunk], sample_rate, settings)
    elapsed = time.perf_counter() - start
    return {
        "sample_rate": sample_rate,
        "audio_seconds": seconds,
        "elapsed_ms": round(elapsed * 1000.0, 2),
        "ms_per_audio_second": round(elapsed * 1000.0 / seconds, 2),
        "realtime_factor": round(seconds / elapsed, 1) if elapsed > 0 else None,
        "declared_latency_ms": round(settings.declared_latency_ms(sample_rate), 2),
    }
