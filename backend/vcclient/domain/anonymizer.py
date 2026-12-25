"""Voice anonymizer preset: pitch/formant disguise without an RVC model.

Honest scope (feature 9): this is a *disguise*, not anonymity. It shifts
pitch and (partly) formants and blurs spectral detail so the voice sounds
like a different, still-intelligible speaker to a casual listener. It does
NOT guarantee protection against voice-biometric identification, speaker
recognition systems, or anyone who knows the speaker; cadence, accent,
vocabulary and background sounds are untouched. The UI and API repeat this
label (``DISCLAIMER``) wherever the toggle appears.

Method: streaming phase-vocoder pitch shift (STFT, Hann, 75% overlap,
same framing/latency pattern as ``domain/cleanup.py``) with partial
spectral-envelope preservation. The existing ``InputPitchShifter`` was
audited and not reused: it is integer-semitone WSOLA+resampling that moves
pitch and formants together (chipmunk/deep-voice effect, coarse strength
steps), which hurts intelligibility at disguise-strength shifts. Here the
harmonic series moves by the full pitch ratio while the spectral envelope
(formants) is pulled back toward its original position, so formants move
only about half as far (in semitones) as pitch — formant-preserving-ish,
not a true vocal-tract model. A strength-scaled spectral-magnitude
smoothing additionally blurs fine speaker-specific spectral detail.

Strength mapping (monotonic, extremes limited for intelligibility):
    strength 0..1 -> pitch 0..7 semitones, formant 0..4 semitones,
    smoothing blend 0..0.45 over a widening frequency window.
Direction is down by default (usually less fatiguing than up); up is
available. Defaults are off. Bypass (disabled, or strength 0) returns the
input array unchanged, bit-identical, and touches no state. When active
the stage adds exactly one STFT frame of algorithmic latency (see
``declared_latency_ms``), which the caller must add to the LatencyBudget
``effects_ms`` term.
"""

from __future__ import annotations

import math
import time
from typing import Literal

import numpy as np
from pydantic import BaseModel, Field

DISCLAIMER = (
    "Voice disguise only — not guaranteed anonymity. This shifts pitch and "
    "formants so you sound different to listeners, but it may not defeat "
    "voice-biometric identification or people who know your voice."
)

# Range tuned so the default is clearly audible as a different speaker
# (user feedback: -3 st with half-preserved formants was too subtle);
# max stays intelligible for most voices.
MAX_PITCH_SEMITONES = 7.0
MAX_FORMANT_SEMITONES = 4.0
MAX_SMOOTHING_BLEND = 0.45


def frame_size_for(sample_rate: int) -> int:
    """STFT frame: ~21 ms at 48 kHz, ~32 ms at 16 kHz (matches cleanup)."""
    return 1024 if sample_rate >= 32000 else 512


class AnonymizerParams(BaseModel):
    """Derived DSP parameters for a strength/direction pair (read-only)."""

    pitch_semitones: float
    formant_semitones: float
    pitch_ratio: float
    envelope_preservation: float  # 0 = formants move with pitch, 1 = fixed
    smoothing_blend: float
    smoothing_width_bins: int


def anonymizer_params(strength: float, direction: str = "down") -> AnonymizerParams:
    """Map strength 0..1 to DSP params; every magnitude grows monotonically."""
    s = float(min(1.0, max(0.0, strength)))
    sign = -1.0 if direction == "down" else 1.0
    pitch = sign * MAX_PITCH_SEMITONES * s
    formant = sign * MAX_FORMANT_SEMITONES * s
    preservation = 1.0 - (formant / pitch) if pitch != 0 else 0.0
    return AnonymizerParams(
        pitch_semitones=round(pitch, 4),
        formant_semitones=round(formant, 4),
        pitch_ratio=2.0 ** (pitch / 12.0),
        envelope_preservation=round(preservation, 4),
        smoothing_blend=round(MAX_SMOOTHING_BLEND * s, 4),
        smoothing_width_bins=int(round(3 + 8 * s)) | 1,  # odd, 3..11
    )


class AnonymizerSettings(BaseModel):
    """Persisted settings; default off, moderate disguise when first enabled."""

    enabled: bool = False
    strength: float = Field(default=0.75, ge=0.0, le=1.0)
    direction: Literal["down", "up"] = "down"

    @property
    def active(self) -> bool:
        return self.enabled and self.strength > 0

    @property
    def params(self) -> AnonymizerParams:
        return anonymizer_params(self.strength, self.direction)

    def declared_latency_ms(self, sample_rate: int) -> float:
        """Algorithmic delay added when active: exactly one STFT frame."""
        if not self.active or sample_rate <= 0:
            return 0.0
        return frame_size_for(sample_rate) / sample_rate * 1000.0


def _smooth_log(values: np.ndarray, width: int) -> np.ndarray:
    """Moving-average smoothing of a log-magnitude spectrum (edge-reflected)."""
    if width <= 1 or values.size == 0:
        return values
    pad = width // 2
    padded = np.pad(values, pad, mode="reflect")
    kernel = np.ones(width, dtype=np.float64) / width
    return np.convolve(padded, kernel, mode="valid")


class VoiceAnonymizer:
    """Stateful streaming processor; one per session, process() per chunk.

    Input/output are mono float32, same length per call. The first
    ``frame_size`` output samples are zeros (the declared latency). Call
    ``reset()`` on session restart, sample-rate change, or when toggling
    the preset off/on so stale phase state cannot smear the first chunk.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._sr: int | None = None
        self._frame = 0
        self._hop = 0
        self._window: np.ndarray | None = None
        self._pending = np.empty(0, dtype=np.float64)
        self._ola = np.empty(0, dtype=np.float64)
        self._ola_norm = np.empty(0, dtype=np.float64)
        self._out = np.empty(0, dtype=np.float64)
        self._prev_phase: np.ndarray | None = None
        self._synth_phase: np.ndarray | None = None

    def _configure(self, sample_rate: int) -> None:
        self.reset()
        self._sr = sample_rate
        self._frame = frame_size_for(sample_rate)
        self._hop = self._frame // 4
        self._window = np.hanning(self._frame + 1)[:-1]  # periodic Hann
        # Seed the output FIFO with one frame of zeros = declared latency.
        self._out = np.zeros(self._frame, dtype=np.float64)

    def process(self, waveform: np.ndarray, sample_rate: int, settings: AnonymizerSettings) -> np.ndarray:
        if not settings.active or waveform.size == 0 or sample_rate <= 0:
            return waveform  # bypass: bit-identical, no state touched
        if self._sr != sample_rate:
            self._configure(sample_rate)
        x = waveform.astype(np.float64, copy=False).ravel()
        self._pending = np.concatenate([self._pending, x])
        while self._pending.size >= self._frame:
            frame = self._pending[: self._frame]
            self._pending = self._pending[self._hop :]
            self._process_frame(frame, settings)
        out = self._out[: x.size]
        self._out = self._out[x.size :]
        # Soft ceiling: never emit beyond full scale, however hot the input.
        return np.clip(out, -1.0, 1.0).astype(np.float32)

    def _process_frame(self, frame: np.ndarray, settings: AnonymizerSettings) -> None:
        assert self._window is not None and self._sr is not None
        params = settings.params
        ratio = params.pitch_ratio
        spectrum = np.fft.rfft(frame * self._window)
        mag = np.abs(spectrum)
        phase = np.angle(spectrum)
        bins = mag.size
        k = np.arange(bins, dtype=np.float64)
        src = k / ratio  # source bin feeding each output bin
        valid = src <= bins - 1

        # True frequency per bin (phase-vocoder advance), interpolated to
        # the shifted grid and scaled by the ratio for synthesis.
        omega = 2.0 * math.pi * k / self._frame
        if self._prev_phase is None or self._synth_phase is None:
            self._synth_phase = np.interp(src, k, phase)
            advance = np.interp(src, k, omega) * ratio * self._hop
        else:
            delta = phase - self._prev_phase - omega * self._hop
            delta -= 2.0 * math.pi * np.round(delta / (2.0 * math.pi))
            true_omega = omega + delta / self._hop
            advance = np.interp(src, k, true_omega) * ratio * self._hop
        self._prev_phase = phase
        self._synth_phase = self._synth_phase + advance

        log_mag = np.log(mag + 1e-12)
        shifted_log = np.interp(src, k, log_mag)

        # Partial envelope preservation: pull the shifted magnitude back
        # toward the original spectral envelope so formants move only
        # `formant_semitones` while harmonics move `pitch_semitones`.
        bin_hz = self._sr / self._frame
        env_width = int(min(31, max(5, round(700.0 / bin_hz)))) | 1
        log_env = _smooth_log(log_mag, env_width)
        env_correction = params.envelope_preservation * (log_env - np.interp(src, k, log_env))
        shifted_log = shifted_log + np.clip(env_correction, -math.log(4.0), math.log(4.0))

        # Spectral smoothing disguise: blur fine spectral detail.
        if params.smoothing_blend > 0:
            smoothed = _smooth_log(shifted_log, params.smoothing_width_bins)
            shifted_log = (1.0 - params.smoothing_blend) * shifted_log + params.smoothing_blend * smoothed

        out_mag = np.where(valid, np.exp(shifted_log), 0.0)
        # Energy normalization (capped): interpolation/smoothing otherwise
        # drops level several dB; the cap prevents pumping silence/noise.
        in_energy = float(np.dot(mag, mag))
        out_energy = float(np.dot(out_mag, out_mag))
        if in_energy > 1e-12 and out_energy > 1e-12:
            out_mag = out_mag * float(np.clip(math.sqrt(in_energy / out_energy), 0.5, 2.5))
        # DC/Nyquist must stay real for a clean irfft.
        shifted = out_mag * np.exp(1j * self._synth_phase)
        shifted[0] = out_mag[0]
        shifted[-1] = out_mag[-1]

        cleaned = np.fft.irfft(shifted, n=self._frame) * self._window
        if self._ola.size < self._frame:
            pad = self._frame - self._ola.size
            self._ola = np.concatenate([self._ola, np.zeros(pad)])
            self._ola_norm = np.concatenate([self._ola_norm, np.zeros(pad)])
        self._ola[: self._frame] += cleaned
        self._ola_norm[: self._frame] += self._window**2
        norm = self._ola_norm[: self._hop]
        hop_out = np.where(norm > 0.1, self._ola[: self._hop] / np.maximum(norm, 0.1), 0.0)
        self._out = np.concatenate([self._out, hop_out])
        self._ola = np.concatenate([self._ola[self._hop :], np.zeros(self._hop)])
        self._ola_norm = np.concatenate([self._ola_norm[self._hop :], np.zeros(self._hop)])


def benchmark_anonymizer(sample_rate: int = 48000, seconds: float = 2.0) -> dict:
    """Measure CPU cost on synthetic harmonic audio (measured, not guessed)."""
    n = int(sample_rate * seconds)
    t = np.arange(n) / sample_rate
    signal = (0.3 * np.sin(2 * math.pi * 180 * t) + 0.15 * np.sin(2 * math.pi * 360 * t)).astype(np.float32)
    settings = AnonymizerSettings(enabled=True)
    proc = VoiceAnonymizer()
    chunk = max(1, sample_rate // 10)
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
