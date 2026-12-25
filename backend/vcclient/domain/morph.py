"""Voice morphing: blend two installed voices with a live mix slider.

Feasibility audit (feature 8), against the actual Forge engine:

- Embedding blend is NOT possible honestly. The RVC ONNX generator is
  conditioned on content features + pitch + an integer speaker id
  (``_sid_buf = [0]`` in rvc_pipeline.py); there is no speaker-embedding
  input to interpolate, models are single-speaker, and averaging two
  different generators' weights is meaningless. The FAISS index is also
  per-model. Anyone claiming an "embedding morph" here would be faking it.
- Dual conversion crossfade IS the honest method: run the same input chunk
  through two independent RVCPipeline instances (PipelineManager.get_pipeline
  constructs a fresh pipeline with its own embedder/pitch/RVC ONNX sessions,
  FAISS index and rolling buffers) and crossfade the two converted outputs
  with the mix slider. That is exactly what ``MorphMixer`` below does to the
  two converted waveforms; the parent wiring runs the second pipeline.

Costs and constraints, stated plainly:
- ~2x conversion compute and ~2x model memory (two full ONNX session sets).
  If one conversion already fills the chunk, morphing will drop out; the
  plan assessment below estimates this from measured p99 processing time.
- Enabling morphing or changing voice B requires a session restart (dual
  model load at startup, like changing the primary model). The mix slider
  itself is live: ``MorphMixer`` ramps per-sample toward the target.
- Both models must share the output sample rate; otherwise the two outputs
  cannot be sample-aligned without an extra resampler in the hot path, so
  the plan reports infeasible instead of silently degrading.
- WebGPU is infeasible: its context is a per-process singleton and
  session_manager explicitly releases the active WebGPU pipeline before
  building a replacement, so two live pipelines cannot coexist there.
- Algorithmic latency added by mixing is 0 ms (both conversions cover the
  same chunk); the cost shows up as processing headroom, not fixed delay.
"""

from __future__ import annotations

import math

import numpy as np
from pydantic import BaseModel, Field


class MorphSettings(BaseModel):
    """Persisted settings; default off. ``mix``: 0 = voice A, 1 = voice B."""

    enabled: bool = False
    model_b_id: str | None = None
    mix: float = Field(default=0.5, ge=0.0, le=1.0)
    equal_power: bool = True

    @property
    def declared_latency_ms(self) -> float:
        return 0.0  # see module docstring: cost is headroom, not delay


def mix_gains(mix: float, *, equal_power: bool = True) -> tuple[float, float]:
    """(gain_a, gain_b) for a mix position. Equal-power keeps perceived
    loudness roughly constant mid-blend for uncorrelated voices; linear
    keeps amplitude exact for correlated signals."""
    m = min(1.0, max(0.0, mix))
    if equal_power:
        return math.cos(m * math.pi / 2.0), math.sin(m * math.pi / 2.0)
    return 1.0 - m, m


class MorphMixer:
    """Stateful crossfade of two converted waveforms with a smoothed slider.

    ``process(a, b, target_mix)`` ramps the mix per-sample toward the target
    over ``ramp_ms`` so live slider moves do not zipper/click. At a settled
    mix of exactly 0 or 1 the corresponding input is returned unchanged
    (bit-identical), so A/B comparison against single-voice is exact.
    Length mismatch (should not happen when the plan is feasible) is handled
    by zero-padding the shorter side, preserving timing alignment.
    """

    def __init__(self, ramp_ms: float = 50.0) -> None:
        self.ramp_ms = ramp_ms
        self._mix: float | None = None  # None = snap to first target

    def reset(self) -> None:
        self._mix = None

    @property
    def current_mix(self) -> float | None:
        return self._mix

    def process(
        self,
        voice_a: np.ndarray,
        voice_b: np.ndarray,
        target_mix: float,
        sample_rate: int,
        *,
        equal_power: bool = True,
    ) -> np.ndarray:
        target = min(1.0, max(0.0, target_mix))
        if self._mix is None:
            self._mix = target
        n = max(voice_a.size, voice_b.size)
        if n == 0:
            return voice_a
        if self._mix == target == 0.0:
            return voice_a
        if self._mix == target == 1.0:
            return voice_b
        ramp_samples = max(1, int(self.ramp_ms / 1000.0 * sample_rate)) if sample_rate > 0 else 1
        step = (target - self._mix) / ramp_samples
        mixes = self._mix + step * np.arange(1, n + 1, dtype=np.float64)
        # Clamp the ramp at the target once reached within this chunk.
        mixes = np.clip(mixes, min(self._mix, target), max(self._mix, target))
        self._mix = float(mixes[-1])
        if equal_power:
            gain_a = np.cos(mixes * math.pi / 2.0)
            gain_b = np.sin(mixes * math.pi / 2.0)
        else:
            gain_a = 1.0 - mixes
            gain_b = mixes
        a = np.zeros(n, dtype=np.float64)
        b = np.zeros(n, dtype=np.float64)
        a[: voice_a.size] = voice_a.astype(np.float64, copy=False).ravel()
        b[: voice_b.size] = voice_b.astype(np.float64, copy=False).ravel()
        return np.clip(a * gain_a + b * gain_b, -1.0, 1.0).astype(np.float32)


class MorphModelFacts(BaseModel):
    """Stored facts about an installed model, from the model catalog."""

    model_id: str
    output_sample_rate: int
    is_f0: bool = True
    embedder: str = "auto"
    has_index: bool = False


class MorphPlan(BaseModel):
    feasible: bool
    requires_restart: bool = True  # dual load; only the mix slider is live
    declared_latency_ms: float = 0.0
    estimated_processing_p99_ms: float | None = None
    headroom_ratio: float | None = None
    verdict: str  # "ok" | "tight" | "over" | "unknown" | "infeasible"
    warnings: list[str] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)


def assess_morph(
    voice_a: MorphModelFacts,
    voice_b: MorphModelFacts,
    *,
    provider: str | None = None,
    processing_p99_ms: float | None = None,
    chunk_sec: float | None = None,
) -> MorphPlan:
    """Decide whether dual-conversion morphing can run, and at what cost.

    ``processing_p99_ms`` is the measured single-voice conversion p99; dual
    conversion is estimated at 2x plus a small mixing allowance. This is an
    estimate, labeled as such — the second model's size may differ.
    """
    warnings: list[str] = []
    blockers: list[str] = []
    if voice_a.model_id == voice_b.model_id:
        blockers.append("Voice B is the same model as voice A; pick a different installed voice.")
    if voice_a.output_sample_rate != voice_b.output_sample_rate:
        blockers.append(
            f"Output sample rates differ ({voice_a.output_sample_rate} vs "
            f"{voice_b.output_sample_rate} Hz); the two conversions cannot be "
            "sample-aligned without an extra resampler, so morphing is blocked."
        )
    if provider is not None and provider.lower() == "webgpu":
        blockers.append(
            "WebGPU uses a per-process singleton context; two live pipelines "
            "cannot coexist. Switch compute device to use morphing."
        )
    if voice_a.is_f0 != voice_b.is_f0:
        warnings.append(
            "Only one voice has F0: pitch shift applies to that voice only, "
            "so the blend's pitch character will shift across the slider."
        )
    if voice_a.embedder != voice_b.embedder:
        warnings.append(
            "Voices use different embedders; each pipeline runs its own, "
            "which adds memory but is supported."
        )
    warnings.append(
        "Morphing runs two full conversions: roughly 2x CPU/GPU load and 2x "
        "model memory. Enabling it or changing voice B restarts the session; "
        "the mix slider itself is live."
    )

    estimated = round(2.0 * processing_p99_ms + 1.0, 1) if processing_p99_ms is not None else None
    headroom = None
    if blockers:
        verdict = "infeasible"
    elif estimated is None or not chunk_sec:
        verdict = "unknown"
        warnings.append("No measured conversion time yet; start single-voice conversion to estimate headroom.")
    else:
        chunk_ms = chunk_sec * 1000.0
        headroom = round((chunk_ms - estimated) / chunk_ms, 3)
        if estimated >= chunk_ms:
            verdict = "over"
            warnings.append(
                "Estimated dual conversion exceeds the chunk: expect dropouts. "
                "Increase chunk size or use a faster compute device."
            )
        elif headroom < 0.25:
            verdict = "tight"
            warnings.append("Less than 25% headroom estimated for dual conversion; dropouts likely under load.")
        else:
            verdict = "ok"
    return MorphPlan(
        feasible=not blockers,
        estimated_processing_p99_ms=estimated,
        headroom_ratio=headroom,
        verdict=verdict,
        warnings=warnings,
        blockers=blockers,
    )
