"""Auto pitch matching + per-voice settings memory (batch2 features 1+7).

Audit notes (why this shape):
- The model catalog carries NO target-voice pitch facts: ``Model`` /
  ``StoredModelParams`` have name, is_f0, has_index, sample_rate, embedder,
  version — no F0 range, gender, or sample audio. ``VoiceCapabilities``
  likewise has no pitch-range field. So a target range can only come from
  (a) a sample recording of the target voice, (b) a manual range the user
  enters, or (c) a clearly-labeled name/tags heuristic. Heuristics are
  never presented as measured fact (``source`` + ``confidence`` say so).
- Per-model pitch/formant/index/input-pitch already persist in each model's
  ``params.json`` and are auto-applied on switch by the frontend session
  payload builder. What was missing: output effects per voice, an explicit
  remember/reset/apply record, the pitch-match target+suggestion per model,
  and the user's own voice profile. Those live here in a sidecar JSON next
  to the config file (same pattern as ``obs_password.txt``), because
  ``model_meta`` in settings is tags/favourite/provenance only.

Nothing here applies settings by itself: the API returns an apply payload
and the frontend/parent pushes it through the existing model-settings and
settings PUTs. Defaults are safe (all-zero voice settings, effects off).
"""

from __future__ import annotations

import math
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import BaseModel, Field, field_validator, model_validator

from vcclient.domain.calibration import _frame_f0, analyze
from vcclient.domain.core import RANGES, VoiceCapabilities
from vcclient.domain.effects import OutputEffectsSettings

F0_MIN_HZ, F0_MAX_HZ = 50.0, 600.0
TargetSource = Literal["sample_audio", "manual", "name_heuristic", "tags_heuristic"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _check_f0(value: float) -> float:
    if not math.isfinite(value) or not (F0_MIN_HZ <= value <= F0_MAX_HZ):
        raise ValueError(f"F0 must be between {F0_MIN_HZ} and {F0_MAX_HZ} Hz.")
    return round(float(value), 1)


class F0Profile(BaseModel):
    """Measured (or manually entered) speaking-F0 summary."""

    median_f0_hz: float
    p10_f0_hz: float | None = None
    p90_f0_hz: float | None = None
    voiced_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    source: Literal["sample_audio", "manual"] = "sample_audio"
    updated_at: str = Field(default_factory=_now)

    @field_validator("median_f0_hz", "p10_f0_hz", "p90_f0_hz", mode="before")
    @classmethod
    def _f0_sane(cls, v: object) -> object:
        return None if v is None else _check_f0(float(v))  # type: ignore[arg-type]


class TargetVoice(BaseModel):
    """Typical F0 range of the target voice, with honest provenance."""

    median_f0_hz: float
    low_f0_hz: float
    high_f0_hz: float
    source: TargetSource
    confidence: Literal["high", "medium", "low"]
    label: str = ""  # human explanation, e.g. "estimated from model name"
    updated_at: str = Field(default_factory=_now)

    @field_validator("median_f0_hz", "low_f0_hz", "high_f0_hz", mode="before")
    @classmethod
    def _f0_sane(cls, v: object) -> object:
        return _check_f0(float(v))  # type: ignore[arg-type]

    @model_validator(mode="after")
    def _ordered(self) -> TargetVoice:
        if not (self.low_f0_hz <= self.median_f0_hz <= self.high_f0_hz):
            raise ValueError("target F0 must satisfy low <= median <= high.")
        return self


# Typical adult speaking ranges; used ONLY for labeled heuristics.
_HEURISTICS: list[tuple[re.Pattern[str], tuple[float, float, float], str]] = [
    (re.compile(r"\b(child|kid|toddler|shota|loli)\b"), (300.0, 250.0, 400.0), "child-like"),
    (re.compile(r"\b(female|woman|girl|lady|feminine|she|her|女|女性|少女)\b"), (200.0, 165.0, 255.0), "female"),
    (re.compile(r"\b(male|man|boy|guy|masculine|he|him|男|男性|少年)\b"), (115.0, 85.0, 155.0), "male"),
    (re.compile(r"\b(deep|bass|baritone|gravelly|低音)\b"), (90.0, 70.0, 115.0), "deep"),
    (re.compile(r"\b(high|soprano|falsetto|高音)\b"), (260.0, 210.0, 330.0), "high"),
]


def estimate_target(name: str, tags: list[str] | None = None) -> TargetVoice | None:
    """Labeled heuristic from explicit name/tag tokens; None if no signal.

    Word-boundary matching so "female" never matches "male" and "woman"
    never matches "man". Child/deep/high tokens win over gender tokens
    only when they appear in the same field checked first (name, then tags).
    """
    for text, source in ((name or "", "name_heuristic"), (" ".join(tags or []), "tags_heuristic")):
        lowered = text.lower().replace("_", " ").replace("-", " ")
        for pattern, (median, low, high), kind in _HEURISTICS:
            if pattern.search(lowered):
                where = "model name" if source == "name_heuristic" else "model tags"
                return TargetVoice(
                    median_f0_hz=median,
                    low_f0_hz=low,
                    high_f0_hz=high,
                    source=source,
                    confidence="low",
                    label=f"Estimated ({kind} range) from {where} — not measured; "
                    "record a sample or set the range manually to confirm.",
                )
    return None


def f0_profile(samples: np.ndarray, sample_rate: int) -> F0Profile:
    """User/target voice profile reusing calibration F0 estimation."""
    result = analyze(samples, sample_rate)  # raises on empty audio
    if result.median_f0_hz is None:
        raise ValueError("No voiced frames detected; speak closer to the microphone and retry.")
    x = samples.astype(np.float32)
    frame_len = max(256, int(0.04 * sample_rate))
    f0s = [
        f
        for f in (
            _frame_f0(x[i : i + frame_len], sample_rate)
            for i in range(0, max(1, x.size - frame_len + 1), frame_len // 2)
        )
        if f
    ]
    p10 = float(np.percentile(f0s, 10)) if f0s else None
    p90 = float(np.percentile(f0s, 90)) if f0s else None
    return F0Profile(
        median_f0_hz=result.median_f0_hz,
        p10_f0_hz=p10,
        p90_f0_hz=p90,
        voiced_ratio=result.voiced_ratio,
        source="sample_audio",
    )


def target_from_sample(samples: np.ndarray, sample_rate: int) -> TargetVoice:
    profile = f0_profile(samples, sample_rate)
    low = profile.p10_f0_hz or profile.median_f0_hz * 0.85
    high = profile.p90_f0_hz or profile.median_f0_hz * 1.18
    return TargetVoice(
        median_f0_hz=profile.median_f0_hz,
        low_f0_hz=min(low, profile.median_f0_hz),
        high_f0_hz=max(high, profile.median_f0_hz),
        source="sample_audio",
        confidence="high",
        label="Measured from a sample recording of the target voice.",
    )


class PitchMatch(BaseModel):
    user_median_f0_hz: float
    target: TargetVoice
    suggested_pitch_shift: int | None  # None when the model has no F0
    raw_semitones: float
    clamped: bool
    resulting_median_f0_hz: float | None
    within_target_range: bool
    alternative_input_pitch_shift: int | None = None  # when pitch_shift is inert
    warnings: list[str] = Field(default_factory=list)
    computed_at: str = Field(default_factory=_now)


def suggest_pitch_shift(user_median_f0_hz: float, target: TargetVoice, *, supports_f0: bool = True) -> PitchMatch:
    """Semitone shift moving the user's median F0 onto the target median.

    Clamped to the supported pitch_shift range (-24..+24, core.RANGES).
    Non-F0 models: pitch_shift is inert, so suggest input_pitch_shift
    (always supported, -12..+12) instead and say so.
    """
    user = _check_f0(user_median_f0_hz)
    raw = 12.0 * math.log2(target.median_f0_hz / user)
    warnings: list[str] = []
    if target.confidence == "low":
        warnings.append("Target range is a name/tags estimate, not measured; treat the suggestion as a starting point.")
    if not supports_f0:
        alt = int(np.clip(round(raw), *RANGES["input_pitch_shift"]))
        warnings.append("Model has no F0: pitch_shift has no effect; input_pitch_shift is suggested instead.")
        resulting = user * 2.0 ** (alt / 12.0)
        return PitchMatch(
            user_median_f0_hz=user,
            target=target,
            suggested_pitch_shift=None,
            raw_semitones=round(raw, 2),
            clamped=alt != round(raw),
            resulting_median_f0_hz=round(resulting, 1),
            within_target_range=target.low_f0_hz <= resulting <= target.high_f0_hz,
            alternative_input_pitch_shift=alt,
            warnings=warnings,
        )
    shift = int(np.clip(round(raw), *RANGES["pitch_shift"]))
    resulting = user * 2.0 ** (shift / 12.0)
    return PitchMatch(
        user_median_f0_hz=user,
        target=target,
        suggested_pitch_shift=shift,
        raw_semitones=round(raw, 2),
        clamped=shift != round(raw),
        resulting_median_f0_hz=round(resulting, 1),
        within_target_range=target.low_f0_hz <= resulting <= target.high_f0_hz,
        warnings=warnings,
    )


class VoiceSettings(BaseModel):
    """Per-voice remembered settings. Defaults = reset-to-defaults state."""

    pitch_shift: int = Field(default=0, ge=-24, le=24)
    formant_shift: float = Field(default=0.0, ge=-3.0, le=3.0)
    index_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    input_pitch_shift: int = Field(default=0, ge=-12, le=12)
    output_effects: OutputEffectsSettings = Field(default_factory=OutputEffectsSettings)

    @field_validator("formant_shift", "index_ratio", mode="before")
    @classmethod
    def _finite(cls, v: object) -> object:
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError("value must be finite")
        return v


DEFAULT_SETTINGS = VoiceSettings()


class VoiceMemory(BaseModel):
    settings: VoiceSettings = Field(default_factory=VoiceSettings)
    target: TargetVoice | None = None
    pitch_match: PitchMatch | None = None
    updated_at: str = Field(default_factory=_now)


class VoiceMemoryFile(BaseModel):
    version: int = 1
    user_voice: F0Profile | None = None
    models: dict[str, VoiceMemory] = Field(default_factory=dict)


def apply_payload(
    model_id: str,
    memory: VoiceMemory | None,
    *,
    capabilities: VoiceCapabilities | None = None,
) -> dict:
    """What the frontend/parent applies on model switch (or on demand).

    ``model_update`` maps 1:1 onto ``PUT /api/models/{id}`` (ModelUpdate)
    and the live session fields; ``output_effects`` maps onto the
    ``output_effects`` key of ``PUT /api/settings``. No memory -> factory
    defaults with ``has_memory: false`` so callers can skip applying.
    """
    settings = memory.settings if memory else DEFAULT_SETTINGS
    warnings = (
        capabilities.warnings_for(pitch_shift=settings.pitch_shift, index_ratio=settings.index_ratio)
        if capabilities
        else []
    )
    return {
        "model_id": model_id,
        "has_memory": memory is not None,
        "model_update": {
            "pitch_shift": settings.pitch_shift,
            "formant_shift": settings.formant_shift,
            "index_ratio": settings.index_ratio,
            "input_pitch_shift": settings.input_pitch_shift,
        },
        "output_effects": settings.output_effects.model_dump(),
        "target": memory.target.model_dump() if memory and memory.target else None,
        "pitch_match": memory.pitch_match.model_dump() if memory and memory.pitch_match else None,
        "warnings": warnings,
    }


def default_store_path() -> Path:
    override = os.environ.get("FORGE_VOICE_MEMORY_PATH")
    if override:
        return Path(override)
    from vcclient.voice_changer import voice_changer_const

    return Path(voice_changer_const.ConfigFile).with_name("voice_memory.json")


class VoiceMemoryStore:
    """Thread-safe sidecar persistence; corrupt file -> empty, never raises on load."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_store_path()
        self._lock = threading.Lock()
        self._data: VoiceMemoryFile | None = None
        self.load_error: str | None = None

    def load(self) -> VoiceMemoryFile:
        with self._lock:
            if self._data is None:
                try:
                    self._data = VoiceMemoryFile.model_validate_json(self.path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    self._data = VoiceMemoryFile()
                except Exception as exc:  # corrupt/foreign file: start empty, keep evidence
                    self.load_error = str(exc)
                    self._data = VoiceMemoryFile()
            return self._data.model_copy(deep=True)

    def _save_locked(self) -> None:
        assert self._data is not None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(self._data.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(self.path)  # atomic on Windows + POSIX

    def update(self, mutate) -> VoiceMemoryFile:
        with self._lock:
            if self._data is None:
                self._data = VoiceMemoryFile()
                try:
                    self._data = VoiceMemoryFile.model_validate_json(self.path.read_text(encoding="utf-8"))
                except Exception:
                    pass
            mutate(self._data)
            self._save_locked()
            return self._data.model_copy(deep=True)

    def set_user_voice(self, profile: F0Profile) -> F0Profile:
        self.update(lambda d: setattr(d, "user_voice", profile))
        return profile

    def get(self, model_id: str) -> VoiceMemory | None:
        return self.load().models.get(model_id)

    def put(self, model_id: str, memory: VoiceMemory) -> VoiceMemory:
        memory.updated_at = _now()
        self.update(lambda d: d.models.__setitem__(model_id, memory))
        return memory

    def reset(self, model_id: str) -> None:
        """Forget a voice entirely; apply_payload then yields defaults."""
        self.update(lambda d: d.models.pop(model_id, None))
