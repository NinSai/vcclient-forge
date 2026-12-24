"""Explicit domain concepts for Forge: value validation, voice capabilities,
conversion-session lifecycle, latency budget, auto-tune and adaptive quality.

Pure logic only (no audio, network or filesystem), so it is unit-testable with
synthetic inputs. Existing settings/session validation keeps its error shape;
these helpers share the same ranges.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field

# Ranges mirror session_manager._validate_live_scalars / validate_session_snapshot.
RANGES: dict[str, tuple[float, float]] = {
    "input_pitch_shift": (-12, 12),
    "pitch_shift": (-24, 24),
    "index_ratio": (0.0, 1.0),
    "formant_shift": (-3.0, 3.0),
    "chunk_sec": (0.05, 5.0),
    "extra_frame_sec": (0.01, 2.0),
    "noise_gate": (-100.0, 0.0),
    "gain": (0.0, 16.0),
}


def validate_value(name: str, value: float) -> float:
    """Return value if finite and in range, else raise ValueError."""
    low, high = RANGES[name]
    if not math.isfinite(value) or not (low <= value <= high):
        raise ValueError(f"{name} must be between {low} and {high}.")
    return value


class VoiceCapabilities(BaseModel):
    """What a voice model can actually do, derived from its stored facts.

    Forge has no protect/speaker/vocoder settings today; those flags are
    reported honestly as unsupported/unknown rather than invented.
    """

    pitch_shift: bool
    input_pitch_shift: bool = True
    formant_shift: bool = True
    index_search: bool
    protect: bool = False
    multi_speaker: bool = False
    n_speakers: int | None = None
    sample_rate: int
    embedder: str
    metadata_embedder: str | None = None
    vocoder: str | None = None
    has_f0: bool
    has_index: bool
    pitch_estimators: list[str] = Field(default_factory=lambda: ["rmvpe", "fcpe"])

    @classmethod
    def from_facts(
        cls,
        *,
        is_f0: bool,
        has_index: bool,
        sample_rate: int,
        embedder: str,
        metadata_embedder: str | None = None,
    ) -> VoiceCapabilities:
        return cls(
            pitch_shift=is_f0,
            index_search=has_index,
            sample_rate=sample_rate,
            embedder=embedder,
            metadata_embedder=metadata_embedder,
            has_f0=is_f0,
            has_index=has_index,
        )

    def warnings_for(self, *, pitch_shift: float, index_ratio: float) -> list[str]:
        """Non-fatal mismatches: settings that will silently do nothing."""
        warnings = []
        if pitch_shift != 0 and not self.pitch_shift:
            warnings.append("pitch_shift has no effect: model has no F0.")
        if index_ratio > 0 and not self.index_search:
            warnings.append("index_ratio has no effect: model has no index file.")
        return warnings


class SessionEvent(str, Enum):
    STARTED = "started"
    REBUILT = "rebuilt"
    DEGRADED = "degraded"
    RECOVERED = "recovered"
    STOPPED = "stopped"
    DEVICE_LOST = "device_lost"
    BACKLOG_DROPPED = "backlog_dropped"
    ADAPTED = "adapted"


# Forge wire status is stopped/starting/running; degraded is a domain overlay
# when running but processing cannot keep up with the chunk.
SessionPhase = Literal["stopped", "starting", "running", "degraded", "stopping"]

_LEGAL: dict[str, set[str]] = {
    "stopped": {"starting"},
    "starting": {"running", "stopped"},
    "running": {"degraded", "stopping", "stopped"},
    "degraded": {"running", "stopping", "stopped"},
    "stopping": {"stopped"},
}


@dataclass
class ConversionSession:
    """State machine with legal transitions and an event log (domain only;
    session_manager remains authoritative for the wire status)."""

    phase: SessionPhase = "stopped"
    events: list[SessionEvent] = field(default_factory=list)

    def transition(self, target: SessionPhase) -> SessionEvent | None:
        if target == self.phase:
            return None
        if target not in _LEGAL[self.phase]:
            raise ValueError(f"illegal session transition {self.phase} -> {target}")
        self.phase = target
        event = {
            "running": SessionEvent.STARTED,
            "degraded": SessionEvent.DEGRADED,
            "stopped": SessionEvent.STOPPED,
        }.get(target)
        if event is SessionEvent.STARTED and SessionEvent.DEGRADED in self.events[-1:]:
            event = SessionEvent.RECOVERED
        if event is not None:
            self.events.append(event)
        return event


class LatencyBudget(BaseModel):
    """End-to-end delay estimate. Processing is pipelined inside the chunk
    wait, so it is reported as headroom, not added to the total."""

    chunk_ms: float
    chunk_fill_avg_ms: float
    chunk_fill_worst_ms: float
    extra_context_ms: float
    crossfade_ms: float
    sola_ms: float
    processing_p50_ms: float | None = None
    processing_p99_ms: float | None = None
    headroom_p99_ms: float | None = None
    headroom_ratio: float | None = None
    device_ms: float | None = None
    effects_ms: float = 0.0
    total_avg_ms: float
    total_worst_ms: float
    verdict: Literal["unknown", "ok", "tight", "over"]
    remedy_codes: list[str] = Field(default_factory=list)
    remedies: list[str] = Field(default_factory=list)


def compute_latency_budget(
    *,
    chunk_sec: float,
    extra_frame_sec: float = 0.0,
    crossfade_sec: float = 0.03,
    sola_sec: float = 0.012,
    processing_p50_ms: float | None = None,
    processing_p99_ms: float | None = None,
    device_ms: float | None = None,
    effects_ms: float = 0.0,
) -> LatencyBudget:
    chunk_ms = chunk_sec * 1000.0
    # Extra context is look-back, not added delay; crossfade+SOLA holdback is.
    holdback_ms = (min(crossfade_sec, chunk_sec) + sola_sec) * 1000.0
    fixed = holdback_ms + (device_ms or 0.0) + effects_ms
    headroom = chunk_ms - processing_p99_ms if processing_p99_ms is not None else None
    ratio = headroom / chunk_ms if headroom is not None and chunk_ms > 0 else None
    codes: list[str] = []
    remedies: list[str] = []
    if processing_p99_ms is None:
        verdict: Literal["unknown", "ok", "tight", "over"] = "unknown"
    elif processing_p99_ms >= chunk_ms:
        verdict = "over"
        codes += ["increase_chunk", "faster_device", "reduce_extra"]
        remedies += [
            "Conversion cannot keep up: increase chunk size.",
            "Or switch to a faster compute device (auto-select in Settings).",
            "Or reduce extra/context frames.",
        ]
    elif ratio is not None and ratio < 0.25:
        verdict = "tight"
        codes += ["increase_chunk", "faster_device"]
        remedies += [
            "Less than 25% headroom: dropouts are likely under load.",
            "Increase chunk size slightly or use a faster compute device.",
        ]
    else:
        verdict = "ok"
    return LatencyBudget(
        chunk_ms=round(chunk_ms, 1),
        chunk_fill_avg_ms=round(chunk_ms / 2, 1),
        chunk_fill_worst_ms=round(chunk_ms, 1),
        extra_context_ms=round(extra_frame_sec * 1000.0, 1),
        crossfade_ms=round(min(crossfade_sec, chunk_sec) * 1000.0, 1),
        sola_ms=round(sola_sec * 1000.0, 1),
        processing_p50_ms=processing_p50_ms,
        processing_p99_ms=processing_p99_ms,
        headroom_p99_ms=round(headroom, 1) if headroom is not None else None,
        headroom_ratio=round(ratio, 3) if ratio is not None else None,
        device_ms=device_ms,
        effects_ms=effects_ms,
        total_avg_ms=round(chunk_ms / 2 + fixed, 1),
        total_worst_ms=round(chunk_ms + fixed, 1),
        verdict=verdict,
        remedy_codes=codes,
        remedies=remedies,
    )


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = min(len(ordered) - 1, max(0, math.ceil(pct / 100.0 * len(ordered)) - 1))
    return ordered[rank]


LatencyTarget = Literal["streaming", "conversational", "quality"]
TARGET_TOTAL_MS: dict[str, float] = {"streaming": 300.0, "conversational": 600.0, "quality": 1200.0}


class AutoTuneProposal(BaseModel):
    target: LatencyTarget
    chunk_sec: float
    extra_frame_sec: float
    predicted: LatencyBudget
    rationale_codes: list[str]
    meets_target: bool


def autotune(
    *,
    target: LatencyTarget,
    processing_p99_ms: float | None,
    current_chunk_sec: float = 0.5,
    current_extra_sec: float = 0.5,
    device_ms: float | None = None,
    effects_ms: float = 0.0,
) -> AutoTuneProposal:
    """Propose chunk/extra for a latency target. Proposal only, never applied.

    Chunk must leave >=25% headroom over measured p99 processing; without a
    measurement we keep the current chunk and say so.
    """
    codes: list[str] = []
    if processing_p99_ms is None or processing_p99_ms <= 0:
        chunk = current_chunk_sec
        codes.append("no_measurement_keep_current")
    else:
        needed_ms = processing_p99_ms / 0.75
        # Snap up to 10 ms steps, clamp to valid range.
        chunk = min(5.0, max(0.05, math.ceil(needed_ms / 10.0) * 0.01))
        codes.append("chunk_from_p99_headroom")
        if target == "quality":
            chunk = min(1.0, max(chunk, 0.5))
            codes.append("quality_larger_chunk")
    extra = {"streaming": 0.1, "conversational": 0.25, "quality": 0.5}[target]
    if extra != current_extra_sec:
        codes.append("extra_for_target")
    predicted = compute_latency_budget(
        chunk_sec=chunk,
        extra_frame_sec=extra,
        processing_p99_ms=processing_p99_ms,
        device_ms=device_ms,
        effects_ms=effects_ms,
    )
    meets = predicted.total_worst_ms <= TARGET_TOTAL_MS[target] and predicted.verdict in ("ok", "unknown")
    if not meets:
        codes.append("target_not_met_with_current_device")
    return AutoTuneProposal(
        target=target,
        chunk_sec=round(chunk, 2),
        extra_frame_sec=extra,
        predicted=predicted,
        rationale_codes=codes,
        meets_target=meets,
    )


@dataclass
class AdaptivePolicy:
    """Opt-in adaptive quality: step chunk down/up on sustained headroom.

    Chunk/extra are locked while running in Forge, so a step is a proposal
    the caller applies by restarting the session. Cooldown + manual-change
    pause prevent fighting the user.
    """

    enabled: bool = False
    cooldown_sec: float = 30.0
    manual_pause_sec: float = 120.0
    _last_step_at: float = -1e18
    _manual_at: float = -1e18
    _tight_since: float | None = None
    _roomy_since: float | None = None

    def note_manual_change(self, now: float) -> None:
        self._manual_at = now

    def evaluate(
        self, *, now: float, chunk_sec: float, processing_p99_ms: float | None, sustain_sec: float = 10.0
    ) -> dict | None:
        if not self.enabled or processing_p99_ms is None:
            return None
        if now - self._last_step_at < self.cooldown_sec or now - self._manual_at < self.manual_pause_sec:
            return None
        ratio = processing_p99_ms / (chunk_sec * 1000.0)
        if ratio >= 0.9:
            self._roomy_since = None
            self._tight_since = self._tight_since if self._tight_since is not None else now
            if now - self._tight_since >= sustain_sec:
                return self._step(now, chunk_sec, factor=1.5, reason="headroom_low")
        elif ratio <= 0.4 and chunk_sec > 0.1:
            self._tight_since = None
            self._roomy_since = self._roomy_since if self._roomy_since is not None else now
            if now - self._roomy_since >= sustain_sec:
                return self._step(now, chunk_sec, factor=0.75, reason="headroom_high")
        else:
            self._tight_since = self._roomy_since = None
        return None

    def _step(self, now: float, chunk_sec: float, *, factor: float, reason: str) -> dict:
        self._last_step_at = now
        self._tight_since = self._roomy_since = None
        new_chunk = round(min(5.0, max(0.05, chunk_sec * factor)), 2)
        return {"event": SessionEvent.ADAPTED.value, "reason": reason, "chunk_sec": new_chunk}
