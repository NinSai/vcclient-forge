"""Performance profiles (feature 12): Low latency / Balanced / Quality.

One-click bundles over settings that already exist; nothing here invents a
new knob. Audited homes for each bundled field:

===========================  ==============================================
field                        persisted home
===========================  ==============================================
compute device               ``UserSettings.compute_device_id/_key``
chunk size                   ``UserSettings.default_chunk_sec`` *and* the
                             selected model's stored ``chunk_sec`` (the
                             session snapshot is built from the model)
extra frame (context)        ``UserSettings.extra_frame_sec``
RNNoise denoise              ``UserSettings.enable_noise_suppression``
enhanced cleanup             ``UserSettings.cleanup`` (CleanupSettings)
output effects               ``UserSettings.output_effects``
adaptive quality             ``UserSettings.adaptive_quality``
pitch estimator, boost mode  selected model's stored params only (there is
                             no global setting; session-locked fields)
===========================  ==============================================

Device preference mirrors the tiers in
``vcclient.device.device_selector._initial_device_candidates``
(tensorrt_rtx > cuda > mlx > discrete openvino/directml/webgpu >
integrated > cpu; OpenVINO NPU excluded -- the RVC vocoder falls back to
CPU there). Only devices present in the catalog are ever picked, so an
unavailable backend is never forced. Within a tier, larger
``adapter_ram`` wins, then lower catalog id (deterministic).

Pitch estimator: FCPE measured faster than RMVPE in boost mode on every
GPU EP in ``okf/boost-mode-architecture-and-ep-dispatch-rationale.md``;
RMVPE is the long-standing default. Low latency therefore bundles FCPE,
Balanced/Quality keep RMVPE. Boost mode fuses inference (faster) but
disables index rate and locks formant shift while running, so Quality
turns it off and the preview says why.

Cleanup / output-effects sub-settings the user tuned (EQ gains,
thresholds, strengths where the profile does not dictate them) are
preserved: a profile flips ``enabled`` and the stages it names, it does
not reset the whole nested object. Undo (router sidecar) still restores
the exact previous nested objects.

This module is pure: catalog entries are duck-typed, GPU pressure is an
optional plain dict (from ``gpu_monitor`` when present), and no settings
or session state is touched here.
"""

from __future__ import annotations

from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from vcclient.domain.cleanup import CleanupSettings
from vcclient.domain.effects import OutputEffectsSettings

ProfileId = Literal["low_latency", "balanced", "quality"]
PitchEstimator = Literal["rmvpe", "fcpe"]


class DeviceLike(Protocol):
    """Structural subset of ``vcclient.device.data_types.DeviceConfig``.

    Read-only properties so the pydantic ``DeviceConfig`` (Literal-typed
    provider/device_type) satisfies the protocol (cf. gpu_monitor).
    """

    @property
    def id(self) -> int: ...
    @property
    def canonical_id(self) -> str: ...
    @property
    def provider(self) -> str: ...
    @property
    def device_index(self) -> int: ...
    @property
    def device_type(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def adapter_ram(self) -> int: ...
    @property
    def metadata(self) -> dict[str, Any]: ...


class PerfProfile(BaseModel):
    id: ProfileId
    label: str
    description: str
    chunk_sec: float
    extra_frame_sec: float
    pitch_estimator: PitchEstimator
    boost_mode: bool
    enable_noise_suppression: bool
    cleanup_enabled: bool
    cleanup_denoise_strength: float | None = None  # None = preserve current
    cleanup_dereverb_strength: float | None = None
    output_effects_enabled: bool
    effects_compressor: bool | None = None  # None = preserve current
    effects_limiter: bool | None = None
    effects_loudness: bool | None = None
    adaptive_quality: bool
    tradeoffs: list[str]


PROFILES: dict[str, PerfProfile] = {
    p.id: p
    for p in (
        PerfProfile(
            id="low_latency",
            label="Low latency",
            description="Smallest chunk/context, fastest pitch estimator and fused inference; extras off.",
            chunk_sec=0.20,
            extra_frame_sec=0.30,
            pitch_estimator="fcpe",
            boost_mode=True,
            enable_noise_suppression=True,
            cleanup_enabled=False,
            output_effects_enabled=False,
            adaptive_quality=True,
            tradeoffs=[
                "Less context can make pitch/conversion less stable on difficult voices.",
                "Boost mode disables Index Rate and locks Formant Shift while running.",
                "Enhanced cleanup and output effects are switched off (their settings are kept).",
                "Adaptive quality stays on so sustained overload steps the chunk back up.",
            ],
        ),
        PerfProfile(
            id="balanced",
            label="Balanced",
            description="Moderate chunk/context with light cleanup and a limiter; adaptive safety net on.",
            chunk_sec=0.35,
            extra_frame_sec=0.50,
            pitch_estimator="rmvpe",
            boost_mode=True,
            enable_noise_suppression=True,
            cleanup_enabled=True,
            cleanup_denoise_strength=0.5,
            cleanup_dereverb_strength=0.3,
            output_effects_enabled=True,
            effects_compressor=False,
            effects_limiter=True,
            effects_loudness=False,
            adaptive_quality=True,
            tradeoffs=[
                "Boost mode disables Index Rate and locks Formant Shift while running.",
                "Cleanup adds about one STFT frame (~21 ms at 48 kHz) of latency.",
            ],
        ),
        PerfProfile(
            id="quality",
            label="Quality",
            description="Largest chunk/context, full cleanup and effects, index/formant kept live.",
            chunk_sec=0.50,
            extra_frame_sec=1.00,
            pitch_estimator="rmvpe",
            boost_mode=False,
            enable_noise_suppression=True,
            cleanup_enabled=True,
            cleanup_denoise_strength=0.7,
            cleanup_dereverb_strength=0.5,
            output_effects_enabled=True,
            effects_compressor=True,
            effects_limiter=True,
            effects_loudness=True,
            adaptive_quality=False,
            tradeoffs=[
                "Highest latency of the three profiles (chunk + 1.0 s context).",
                "Boost mode off: Index Rate and live Formant Shift work, inference is slower.",
                "Adaptive quality off: the chunk will not shrink itself under load.",
            ],
        ),
    )
}

# Fields a running session accepts live (not in LOCKED_SESSION_FIELDS);
# everything else in the bundle needs a conversion restart to take effect.
LIVE_FIELDS: tuple[str, ...] = (
    "enable_noise_suppression",
    "cleanup",
    "output_effects",
    "adaptive_quality",
)
LOCKED_FIELDS: tuple[str, ...] = (
    "compute_device_id",
    "chunk_sec",
    "extra_frame_sec",
    "pitch_estimator",
    "boost_mode",
)

_FIELD_META: tuple[tuple[str, str, str], ...] = (
    # (key, label, scope) -- scope: where the value is persisted
    ("compute_device_id", "Compute device", "settings"),
    ("chunk_sec", "Chunk size", "model+settings"),
    ("extra_frame_sec", "Extra frame (context)", "settings"),
    ("pitch_estimator", "Pitch estimator", "model"),
    ("boost_mode", "Boost mode", "model"),
    ("enable_noise_suppression", "RNNoise denoise", "settings"),
    ("cleanup", "Enhanced cleanup", "settings"),
    ("output_effects", "Output effects", "settings"),
    ("adaptive_quality", "Adaptive quality", "settings"),
)


class PerfState(BaseModel):
    """Flat current/target values for every bundled field."""

    compute_device_id: int = 0
    compute_device_key: str | None = None
    compute_device_name: str | None = None
    chunk_sec: float = 0.5
    extra_frame_sec: float = 0.5
    pitch_estimator: PitchEstimator | None = None  # None = no model selected
    boost_mode: bool | None = None
    enable_noise_suppression: bool = True
    cleanup: CleanupSettings = Field(default_factory=CleanupSettings)
    output_effects: OutputEffectsSettings = Field(default_factory=OutputEffectsSettings)
    adaptive_quality: bool = False


class PerfSnapshot(BaseModel):
    """Undo target: exact previous values, incl. nested objects and model."""

    state: PerfState
    model_id: str | None = None
    default_chunk_sec: float | None = None  # raw settings value (may be None)


class PerfProfileState(BaseModel):
    """Sidecar-persisted profile bookkeeping (not a UserSettings field)."""

    active_profile: ProfileId | None = None
    applied_at: str | None = None
    previous: PerfSnapshot | None = None  # undo target; None = nothing to undo


# --- device ranking ----------------------------------------------------------

_GPU_RANK = {"openvino": 0, "directml": 1, "webgpu": 2}


def device_tier(device: DeviceLike) -> int | None:
    """Preference tier (lower is better); None = never auto-pick (e.g. NPU)."""
    provider = str(getattr(device, "provider", ""))
    device_type = str(getattr(device, "device_type", ""))
    if device_type == "GPU" and provider == "tensorrt_rtx":
        return 0
    if device_type == "GPU" and provider == "cuda":
        return 1
    if device_type == "GPU" and provider == "mlx":
        return 2
    if device_type == "GPU" and provider in _GPU_RANK:
        metadata = getattr(device, "metadata", None) or {}
        return 3 if metadata.get("discrete") else 4
    if provider == "cpu" or device_type == "CPU":
        return 5
    return None


def rank_devices(catalog: list[DeviceLike]) -> list[DeviceLike]:
    """Catalog devices in profile preference order (unpickable ones dropped)."""

    def key(device: DeviceLike) -> tuple[int, int, int, int]:
        tier = device_tier(device)
        assert tier is not None
        return (tier, _GPU_RANK.get(str(device.provider), 0), -int(device.adapter_ram or 0), int(device.id))

    return sorted((d for d in catalog if device_tier(d) is not None), key=key)


def pick_best_device(catalog: list[DeviceLike]) -> DeviceLike | None:
    """Best *available* device, or None for an empty/unpickable catalog."""
    ranked = rank_devices(catalog)
    return ranked[0] if ranked else None


def device_key(device: DeviceLike) -> str:
    """Mirror ``device_manager.format_compute_device_key`` without importing it."""
    return f"{device.canonical_id}|{device.name}"


# --- target / diff -----------------------------------------------------------


def build_target(
    profile: PerfProfile,
    current: PerfState,
    catalog: list[DeviceLike],
) -> tuple[PerfState, list[str]]:
    """Exact values applying ``profile`` would persist, plus honest warnings."""
    warnings: list[str] = []
    best = pick_best_device(catalog)
    if best is None:
        warnings.append("Device catalog is empty; the compute device will be left unchanged.")
        device_id, key, name = current.compute_device_id, current.compute_device_key, current.compute_device_name
    else:
        device_id, key, name = int(best.id), device_key(best), str(best.name)
        if device_tier(best) == 5:
            warnings.append(
                "No accelerator in the device catalog: profiles run on CPU, so small chunks may drop out under load."
            )
    if current.pitch_estimator is None:
        warnings.append(
            "No model is selected, so pitch estimator / boost mode have nowhere to persist yet; "
            "chunk size is still saved as the default for the next model/session."
        )

    cleanup = current.cleanup.model_copy(
        update={
            "enabled": profile.cleanup_enabled,
            **(
                {"denoise_strength": profile.cleanup_denoise_strength}
                if profile.cleanup_denoise_strength is not None
                else {}
            ),
            **(
                {"dereverb_strength": profile.cleanup_dereverb_strength}
                if profile.cleanup_dereverb_strength is not None
                else {}
            ),
        }
    )
    effects_update: dict[str, Any] = {"enabled": profile.output_effects_enabled}
    for attr, value in (
        ("compressor_enabled", profile.effects_compressor),
        ("limiter_enabled", profile.effects_limiter),
        ("loudness_enabled", profile.effects_loudness),
    ):
        if value is not None:
            effects_update[attr] = value
    effects = current.output_effects.model_copy(update=effects_update)

    target = PerfState(
        compute_device_id=device_id,
        compute_device_key=key,
        compute_device_name=name,
        chunk_sec=profile.chunk_sec,
        extra_frame_sec=profile.extra_frame_sec,
        pitch_estimator=profile.pitch_estimator,
        boost_mode=profile.boost_mode,
        enable_noise_suppression=profile.enable_noise_suppression,
        cleanup=cleanup,
        output_effects=effects,
        adaptive_quality=profile.adaptive_quality,
    )
    return target, warnings


def _display(key: str, value: Any, state: PerfState) -> str:
    if value is None:
        return "—"
    if key == "compute_device_id":
        return state.compute_device_name or f"device {value}"
    if key in ("chunk_sec", "extra_frame_sec"):
        return f"{float(value):.2f} s"
    if key == "cleanup":
        c: CleanupSettings = value
        return f"on (denoise {c.denoise_strength:.1f}, de-reverb {c.dereverb_strength:.1f})" if c.enabled else "off"
    if key == "output_effects":
        e: OutputEffectsSettings = value
        if not e.enabled:
            return "off"
        stages = [
            name
            for name, on in (
                ("compressor", e.compressor_enabled),
                ("limiter", e.limiter_enabled),
                ("loudness", e.loudness_enabled),
            )
            if on
        ]
        return "on" + (f" ({', '.join(stages)})" if stages else " (EQ only)")
    if isinstance(value, bool):
        return "on" if value else "off"
    return str(value)


def _jsonable(value: Any) -> Any:
    return value.model_dump() if isinstance(value, BaseModel) else value


def diff_states(current: PerfState, target: PerfState) -> list[dict[str, Any]]:
    """Preview rows: exact current -> target per bundled field."""
    rows: list[dict[str, Any]] = []
    for key, label, scope in _FIELD_META:
        cur, tgt = getattr(current, key), getattr(target, key)
        rows.append(
            {
                "field": key,
                "label": label,
                "scope": scope,
                "current": _jsonable(cur),
                "target": _jsonable(tgt),
                "current_display": _display(key, cur, current),
                "target_display": _display(key, tgt, target),
                "changed": _jsonable(cur) != _jsonable(tgt),
                "effect": "live" if key in LIVE_FIELDS else "restart_required",
            }
        )
    return rows


def locked_changes_vs_session(target: PerfState, session: dict[str, Any] | None) -> list[str]:
    """Locked fields whose target differs from the running session snapshot."""
    if not session:
        return []
    changed = []
    for key in LOCKED_FIELDS:
        if key in session and _jsonable(getattr(target, key)) != session[key]:
            changed.append(key)
    return changed


# --- hardware-aware suggestion ----------------------------------------------


def suggest_profile(
    catalog: list[DeviceLike],
    gpu: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Recommend a profile from the catalog, refined by GPU pressure if known.

    ``gpu`` is the optional gpu_monitor summary the router builds
    (``{"warning": ..., "used_percent": ..., "source": ...}`` for the best
    device); absent/unavailable data simply falls back to catalog-only.
    """
    best = pick_best_device(catalog)
    if best is None:
        return {
            "profile": "balanced",
            "reasons": ["No devices in the catalog; Balanced is the safe default."],
            "basis": "catalog",
            "device": None,
        }
    tier = device_tier(best)
    device = {"id": int(best.id), "canonical_id": best.canonical_id, "name": best.name, "provider": best.provider}
    warning = str((gpu or {}).get("warning") or "")
    if warning in ("warn", "critical"):
        pct = (gpu or {}).get("used_percent")
        detail = f" ({float(pct):.0f}% VRAM used)" if isinstance(pct, (int, float)) else ""
        return {
            "profile": "balanced",
            "reasons": [
                f"{best.name} is under memory pressure{detail}; Balanced keeps headroom "
                "instead of the smallest chunk / fused cache."
            ],
            "basis": "gpu_monitor",
            "device": device,
        }
    if tier == 5:
        return {
            "profile": "balanced",
            "reasons": [
                "CPU-only catalog: a 0.20 s Low-latency chunk is likely to drop out; "
                "Balanced (0.35 s, adaptive on) is the safer starting point."
            ],
            "basis": "catalog",
            "device": device,
        }
    if tier == 4:
        return {
            "profile": "balanced",
            "reasons": [
                f"Best device is an integrated GPU ({best.name}); Balanced should hold "
                "real time, Low latency may crackle under load."
            ],
            "basis": "catalog",
            "device": device,
        }
    return {
        "profile": "low_latency",
        "reasons": [
            f"{best.name} ({best.provider}) is a discrete-class accelerator; it should "
            "hold a 0.20 s chunk, so Low latency is viable. Pick Quality instead if "
            "you need Index Rate / live Formant Shift."
        ],
        "basis": "gpu_monitor" if gpu else "catalog",
        "device": device,
    }
