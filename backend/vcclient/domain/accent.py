"""Accent-flavor presets: formant/prosody coloring, NOT accent conversion.

Honest scope (batch 5, feature 8): true accent conversion — changing
phonemes, rhoticity, vowel quality per-word, rhythm and intonation the way
a speaker of another variety would — is research-grade and needs a trained
model conditioned on the target accent. Nothing here does that, and the UI
and API must never claim it does (see ``DISCLAIMER``). What is feasible in a
streaming DSP stage, and what this module implements, is an *accent-flavor*
preset: a stylized recipe inspired by broad acoustic tendencies associated
with a variety, applied uniformly to whatever you say:

- Spectral-envelope (formant) warp: the smoothed log-magnitude envelope is
  resampled along a frequency-dependent warp (separate low/mid/high formant
  shifts, interpolated in log-frequency), and the difference is applied as
  a real-valued spectral gain. Phase is untouched, so pitch (F0) and timing
  are preserved exactly; only vowel color moves.
- A few broad EQ bands per profile (warmth, nasal-region emphasis,
  presence, rhotic-region dip, ...). These are hints, not phoneme edits:
  e.g. dipping the ~1.7 kHz region does not create or remove /r/.
- Prosody hints for the RVC path: ``scale_pitch_contour`` compresses or
  expands F0 movement around its median (and optionally nudges mean pitch)
  for profiles with characteristically wider/narrower pitch range. The
  parent applies it to the pitch track before synthesis. Speaking-rate
  hints are exposed as metadata only — time-stretching a live stream would
  accumulate drift against the chunk clock, so rate is NOT applied.
- Optional RVC blend hook: if the user has an installed voice that already
  carries the target flavor, ``blend_model_id``/``blend_mix`` let the parent
  run the existing dual-conversion morph (``domain/morph.py``) toward that
  voice, scaled by strength. That is the closest honest route to a real
  accent change available in Forge today, at morph's ~2x compute cost.

Labels say "flavor" on purpose: accents vary enormously by region, age and
individual, and these presets are broad-brush colorings, not imitations of
any group of speakers. Strength scales every term monotonically. Defaults
are off; bypass (disabled, or strength 0) returns the input array
unchanged, bit-identical, and touches no state. When active the stage adds
exactly one STFT frame of algorithmic latency (see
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
    "Accent-flavor preset only — not guaranteed accent conversion. This "
    "colors formants and prosody toward a broad stylized flavor; it does "
    "not change your phonemes, rhythm or pronunciation the way a speaker "
    "of that variety would."
)

ProfileId = Literal[
    "general_american",
    "british_rp",
    "australian",
    "indian_english",
    "french_accented_english",
]

# Anchor frequencies (Hz) for the low/mid/high formant shifts; the shift at
# any frequency is log-interpolated between anchors and clamped outside.
_ANCHORS_HZ = (500.0, 1500.0, 3500.0)
# Envelope correction cap (~9.5 dB): beyond this the warp turns vowels into
# ringing artifacts instead of color.
_MAX_CORRECTION_LN = math.log(3.0)
_MAX_EQ_DB = 9.0


def frame_size_for(sample_rate: int) -> int:
    """STFT frame: ~21 ms at 48 kHz, ~32 ms at 16 kHz (matches cleanup)."""
    return 1024 if sample_rate >= 32000 else 512


class EqBand(BaseModel):
    center_hz: float
    gain_db: float  # at strength 1; scaled linearly by strength
    width_octaves: float = 0.7
    purpose: str = ""


class AccentProfile(BaseModel):
    """One stylized flavor recipe; all magnitudes are at strength 1."""

    id: ProfileId
    label: str
    description: str
    # Formant-envelope shift in semitones at the low/mid/high anchors.
    formant_shift_low: float
    formant_shift_mid: float
    formant_shift_high: float
    eq_bands: list[EqBand] = Field(default_factory=list)
    # Prosody hints (RVC F0 hook / metadata; see module docstring).
    pitch_mean_shift_semitones: float = 0.0
    pitch_range_scale: float = 1.0  # >1 wider intonation, <1 narrower
    rate_hint: float = 1.0  # metadata only, never applied to the stream


PROFILES: dict[str, AccentProfile] = {
    p.id: p
    for p in [
        AccentProfile(
            id="general_american",
            label="General American flavor",
            description=(
                "Slightly lowered formants with a dip in the rhotic F3 region "
                "and a touch of low warmth. Does not add rhotic /r/ or flapping."
            ),
            formant_shift_low=-0.5,
            formant_shift_mid=-1.0,
            formant_shift_high=-0.5,
            eq_bands=[
                EqBand(center_hz=250, gain_db=1.5, width_octaves=0.8, purpose="low warmth"),
                EqBand(center_hz=1700, gain_db=-2.0, width_octaves=0.5, purpose="rhotic-region dip (hint only)"),
                EqBand(center_hz=3000, gain_db=1.0, width_octaves=0.7, purpose="presence"),
            ],
            pitch_range_scale=1.05,
            rate_hint=1.0,
        ),
        AccentProfile(
            id="british_rp",
            label="British RP flavor",
            description=(
                "Formants nudged up and forward with crisper presence and wider "
                "pitch movement. Does not remove rhotic /r/ or change vowels per-word."
            ),
            formant_shift_low=0.3,
            formant_shift_mid=0.8,
            formant_shift_high=1.0,
            eq_bands=[
                EqBand(center_hz=250, gain_db=-1.5, width_octaves=0.8, purpose="leaner low end"),
                EqBand(center_hz=3500, gain_db=2.0, width_octaves=0.7, purpose="crisp presence"),
            ],
            pitch_mean_shift_semitones=0.3,
            pitch_range_scale=1.15,
            rate_hint=0.98,
        ),
        AccentProfile(
            id="australian",
            label="Australian flavor",
            description=(
                "Vowel color shifted up/front (the strongest formant move of the "
                "presets) with a brighter midrange. No diphthong or intonation changes."
            ),
            formant_shift_low=1.2,
            formant_shift_mid=1.5,
            formant_shift_high=0.8,
            eq_bands=[
                EqBand(center_hz=1000, gain_db=1.5, width_octaves=0.7, purpose="fronted midrange"),
                EqBand(center_hz=250, gain_db=-1.0, width_octaves=0.8, purpose="leaner low end"),
            ],
            pitch_range_scale=1.1,
            rate_hint=1.02,
        ),
        AccentProfile(
            id="indian_english",
            label="Indian English flavor",
            description=(
                "Mild formant coloring with narrower pitch movement, hinting at a "
                "more syllable-timed delivery. No retroflex or rhythm changes."
            ),
            formant_shift_low=-0.3,
            formant_shift_mid=0.6,
            formant_shift_high=0.3,
            eq_bands=[
                EqBand(center_hz=800, gain_db=1.5, width_octaves=0.7, purpose="midrange body"),
                EqBand(center_hz=4000, gain_db=-1.0, width_octaves=0.7, purpose="softer top"),
            ],
            pitch_range_scale=0.85,
            rate_hint=0.95,
        ),
        AccentProfile(
            id="french_accented_english",
            label="French-accented English flavor",
            description=(
                "Nasal-region emphasis and fronted upper formants with narrower "
                "pitch movement. Does not nasalize vowels or move word stress."
            ),
            formant_shift_low=-0.8,
            formant_shift_mid=0.5,
            formant_shift_high=0.8,
            eq_bands=[
                EqBand(center_hz=300, gain_db=2.5, width_octaves=0.6, purpose="nasal-region emphasis (hint only)"),
                EqBand(center_hz=600, gain_db=-1.5, width_octaves=0.6, purpose="hollowed low-mid"),
                EqBand(center_hz=3000, gain_db=1.0, width_octaves=0.7, purpose="fronted presence"),
            ],
            pitch_mean_shift_semitones=0.2,
            pitch_range_scale=0.9,
            rate_hint=0.97,
        ),
    ]
}


def list_profiles() -> list[AccentProfile]:
    return list(PROFILES.values())


class AccentParams(BaseModel):
    """Derived DSP parameters for a profile/strength pair (read-only)."""

    profile_id: str
    label: str
    strength: float
    formant_shift_low_semitones: float
    formant_shift_mid_semitones: float
    formant_shift_high_semitones: float
    eq_bands: list[EqBand]  # gains already scaled by strength
    pitch_mean_shift_semitones: float
    pitch_range_scale: float  # effective, interpolated toward 1 by strength
    rate_hint: float  # effective; metadata only, not applied
    effective_blend_mix: float  # strength * blend_mix when a blend voice is set


def accent_params(settings: "AccentSettings") -> AccentParams:
    """Scale a profile recipe by strength; every magnitude is monotonic."""
    profile = PROFILES[settings.profile]
    s = float(min(1.0, max(0.0, settings.strength)))
    return AccentParams(
        profile_id=profile.id,
        label=profile.label,
        strength=s,
        formant_shift_low_semitones=round(profile.formant_shift_low * s, 4),
        formant_shift_mid_semitones=round(profile.formant_shift_mid * s, 4),
        formant_shift_high_semitones=round(profile.formant_shift_high * s, 4),
        eq_bands=[
            EqBand(
                center_hz=b.center_hz,
                gain_db=round(b.gain_db * s, 4),
                width_octaves=b.width_octaves,
                purpose=b.purpose,
            )
            for b in profile.eq_bands
        ],
        pitch_mean_shift_semitones=round(profile.pitch_mean_shift_semitones * s, 4),
        pitch_range_scale=round(1.0 + s * (profile.pitch_range_scale - 1.0), 4),
        rate_hint=round(1.0 + s * (profile.rate_hint - 1.0), 4),
        effective_blend_mix=round(s * settings.blend_mix, 4) if settings.blend_model_id else 0.0,
    )


class AccentSettings(BaseModel):
    """Persisted settings; default off, moderate flavor when first enabled."""

    enabled: bool = False
    profile: ProfileId = "general_american"
    strength: float = Field(default=0.5, ge=0.0, le=1.0)
    # Apply the F0-contour hint on the RVC path (scale_pitch_contour).
    prosody_hints: bool = True
    # Optional RVC blend hook: installed voice already carrying the flavor,
    # blended via domain/morph.py dual conversion. Off unless a model is set.
    blend_model_id: str | None = None
    blend_mix: float = Field(default=0.0, ge=0.0, le=1.0)

    @property
    def active(self) -> bool:
        return self.enabled and self.strength > 0

    @property
    def params(self) -> AccentParams:
        return accent_params(self)

    def declared_latency_ms(self, sample_rate: int) -> float:
        """Algorithmic delay added when active: exactly one STFT frame."""
        if not self.active or sample_rate <= 0:
            return 0.0
        return frame_size_for(sample_rate) / sample_rate * 1000.0


def scale_pitch_contour(f0_hz: np.ndarray, settings: AccentSettings) -> np.ndarray:
    """Prosody hint for the RVC path: scale F0 movement around its median.

    Voiced frames (f0 > 0) get ``median * (f0/median)**range_scale`` plus the
    profile's mean shift; unvoiced frames stay 0. Bypass (inactive or hints
    off) returns the input unchanged. The parent calls this on the pitch
    track before synthesis; the streaming DSP itself never moves pitch.
    """
    if not settings.active or not settings.prosody_hints or f0_hz.size == 0:
        return f0_hz
    params = settings.params
    if params.pitch_range_scale == 1.0 and params.pitch_mean_shift_semitones == 0.0:
        return f0_hz
    f0 = f0_hz.astype(np.float64, copy=True)
    voiced = f0 > 0
    if not voiced.any():
        return f0_hz
    median = float(np.median(f0[voiced]))
    if median <= 0:
        return f0_hz
    mean_ratio = 2.0 ** (params.pitch_mean_shift_semitones / 12.0)
    f0[voiced] = median * mean_ratio * (f0[voiced] / median) ** params.pitch_range_scale
    return f0.astype(f0_hz.dtype, copy=False)


def _smooth_log(values: np.ndarray, width: int) -> np.ndarray:
    """Moving-average smoothing of a log-magnitude spectrum (edge-reflected)."""
    if width <= 1 or values.size == 0:
        return values
    pad = width // 2
    padded = np.pad(values, pad, mode="reflect")
    kernel = np.ones(width, dtype=np.float64) / width
    return np.convolve(padded, kernel, mode="valid")


class AccentFlavorProcessor:
    """Stateful streaming processor; one per session, process() per chunk.

    Input/output are mono float32, same length per call. The first
    ``frame_size`` output samples are zeros (the declared latency). Call
    ``reset()`` on session restart, sample-rate change, or when toggling
    the preset off/on so stale gain state cannot smear the first chunk.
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
        self._prev_log_gain: np.ndarray | None = None

    def _configure(self, sample_rate: int) -> None:
        self.reset()
        self._sr = sample_rate
        self._frame = frame_size_for(sample_rate)
        self._hop = self._frame // 4  # 75% overlap, like the anonymizer
        self._window = np.hanning(self._frame + 1)[:-1]  # periodic Hann
        # Seed the output FIFO with one frame of zeros = declared latency.
        self._out = np.zeros(self._frame, dtype=np.float64)

    def process(self, waveform: np.ndarray, sample_rate: int, settings: AccentSettings) -> np.ndarray:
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

    def _log_gain(self, mag: np.ndarray, settings: AccentSettings) -> np.ndarray:
        assert self._sr is not None
        params = settings.params
        bins = mag.size
        freqs = np.fft.rfftfreq(self._frame, 1.0 / self._sr)
        bin_hz = self._sr / self._frame

        # Formant warp: resample the smoothed spectral envelope along a
        # frequency-dependent shift; the log difference is the gain that
        # moves formant peaks while leaving harmonics/phase in place.
        log_mag = np.log(mag + 1e-12)
        env_width = int(min(21, max(5, round(350.0 / bin_hz)))) | 1
        log_env = _smooth_log(log_mag, env_width)
        shifts = np.interp(
            np.log(np.maximum(freqs, 1.0)),
            np.log(np.array(_ANCHORS_HZ)),
            np.array(
                [
                    params.formant_shift_low_semitones,
                    params.formant_shift_mid_semitones,
                    params.formant_shift_high_semitones,
                ]
            ),
        )
        warp = 2.0 ** (shifts / 12.0)
        src_freqs = freqs / warp  # envelope source feeding each output bin
        warped_env = np.interp(src_freqs, freqs, log_env)
        correction = np.clip(warped_env - log_env, -_MAX_CORRECTION_LN, _MAX_CORRECTION_LN)

        # Broad EQ bands (Gaussian in log-frequency), capped in total.
        eq_db = np.zeros(bins, dtype=np.float64)
        log_freqs = np.log2(np.maximum(freqs, 1.0))
        for band in params.eq_bands:
            if band.gain_db == 0.0:
                continue
            distance = (log_freqs - math.log2(band.center_hz)) / max(band.width_octaves, 0.05)
            eq_db += band.gain_db * np.exp(-0.5 * distance**2)
        eq_db = np.clip(eq_db, -_MAX_EQ_DB, _MAX_EQ_DB)
        eq_db[0] = 0.0  # never boost DC
        return correction + eq_db * (math.log(10.0) / 20.0)

    def _process_frame(self, frame: np.ndarray, settings: AccentSettings) -> None:
        assert self._window is not None
        spectrum = np.fft.rfft(frame * self._window)
        mag = np.abs(spectrum)
        log_gain = self._log_gain(mag, settings)
        if self._prev_log_gain is not None and self._prev_log_gain.shape == log_gain.shape:
            # Smooth gain moves (live slider/profile changes) to avoid clicks.
            log_gain = 0.5 * self._prev_log_gain + 0.5 * log_gain
        self._prev_log_gain = log_gain
        gain = np.exp(log_gain)

        # Energy normalization (capped): warping/EQ otherwise shifts level
        # several dB; the cap prevents pumping silence/noise.
        in_energy = float(np.dot(mag, mag))
        out_mag = mag * gain
        out_energy = float(np.dot(out_mag, out_mag))
        if in_energy > 1e-12 and out_energy > 1e-12:
            gain = gain * float(np.clip(math.sqrt(in_energy / out_energy), 0.7, 1.4))

        cleaned = np.fft.irfft(spectrum * gain, n=self._frame) * self._window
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


# Alias matching the feature name; the class above is the canonical name.
AccentTransfer = AccentFlavorProcessor


def benchmark_accent(sample_rate: int = 48000, seconds: float = 2.0) -> dict:
    """Measure CPU cost on synthetic harmonic audio (measured, not guessed)."""
    n = int(sample_rate * seconds)
    t = np.arange(n) / sample_rate
    signal = (0.3 * np.sin(2 * math.pi * 180 * t) + 0.15 * np.sin(2 * math.pi * 360 * t)).astype(np.float32)
    settings = AccentSettings(enabled=True, strength=1.0)
    proc = AccentFlavorProcessor()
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
