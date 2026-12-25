"""Model warm-up + audio thread priority settings/policy (features 3 + 6).

Warm-up: when a model is selected (or at UI startup) the backend builds the
ONNX pipeline -- embedder, pitch estimator and RVC sessions plus the dummy
inference in ``RVCPipeline.warmup()`` -- on a background thread and parks it
in the session pipeline cache, so pressing Start reuses it instead of paying
model load + first-inference latency. The state machine itself lives in
``session_manager`` (it owns the pipeline cache); this module holds the
persisted settings, the status shape and the pure VRAM-guard policy.

Trade-offs, honestly:

- Warm-up holds the model's VRAM/RAM while idle. That is the point (instant
  Start), but on a small GPU it can starve a game/other app, so the guard
  below skips warm-up when known free memory cannot cover the estimate plus
  a reserve, and the whole feature can be turned off.
- Cancellation is cooperative: ONNX Runtime session creation cannot be
  interrupted, so switching models mid-warm lets the in-flight load finish
  and then discards it. Only one warm pipeline is ever retained.
- Audio thread priority (Windows MMCSS "Pro Audio" + ``SetThreadPriority``)
  reduces scheduling jitter/dropouts under load, but an over-prioritised
  audio thread can starve the UI/other apps; we therefore cap at
  ``THREAD_PRIORITY_HIGHEST`` (never ``TIME_CRITICAL``) and offer an
  ``above_normal`` level. It is a no-op off Windows (macOS keeps its
  existing User-Interactive QoS) and every failure is fail-safe: audio
  keeps running at normal priority.
"""

from __future__ import annotations

import threading
from typing import Literal

from pydantic import BaseModel, Field

_MIB = 1024**2

WarmupState = Literal["cold", "warming", "ready", "skipped", "error", "disabled"]
AudioPriorityLevel = Literal["above_normal", "highest"]


class WarmupAudioSettings(BaseModel):
    """Persisted settings; defaults preserve prior behaviour + enable warm-up.

    ``audio_thread_priority_enabled`` defaults on because the conversion
    thread already ran under MMCSS "Pro Audio" unconditionally before this
    setting existed; the toggle now lets the user turn it off. Warm-up
    defaults on because it is VRAM-guarded and cancellable.
    """

    model_warmup_enabled: bool = True
    audio_thread_priority_enabled: bool = True
    audio_priority_level: AudioPriorityLevel = "highest"
    # Free memory that must remain after the estimated warm-up footprint.
    vram_reserve_bytes: int = Field(default=512 * _MIB, ge=0, le=16 * 1024 * _MIB)


class WarmupStatus(BaseModel):
    """Snapshot returned by the warm-up status endpoint / UI indicator."""

    state: WarmupState = "cold"
    model_id: str | None = None
    compute_device_id: int | None = None
    message: str = ""
    warning: str | None = None
    estimated_bytes: int | None = None
    free_bytes: int | None = None
    total_bytes: int | None = None
    duration_ms: float | None = None
    settings: WarmupAudioSettings = Field(default_factory=WarmupAudioSettings)


# --- in-process settings singleton -------------------------------------------
# The REST router loads the persisted JSON into here at construction; the
# audio threads read it (cheap, lock-guarded) when they start. Until the
# router is wired the defaults above apply, which match prior behaviour.

_settings_lock = threading.Lock()
_settings = WarmupAudioSettings()


def get_warmup_audio_settings() -> WarmupAudioSettings:
    with _settings_lock:
        return _settings.model_copy()


def apply_warmup_audio_settings(settings: WarmupAudioSettings) -> WarmupAudioSettings:
    global _settings
    with _settings_lock:
        _settings = settings.model_copy()
        return _settings.model_copy()


# --- VRAM guard (pure) --------------------------------------------------------

# ORT session allocations (weights + arenas + embedder/pitch sessions, which
# are shared module files not counted in the model/index sizes) exceed the
# on-disk model size; this heuristic is deliberately conservative.
_FIXED_OVERHEAD_BYTES = 384 * _MIB
_MIN_ESTIMATE_BYTES = 512 * _MIB


def estimate_warmup_bytes(model_file_bytes: int, index_file_bytes: int = 0) -> int:
    """Rough resident footprint of a warmed pipeline, from file sizes."""
    files = max(0, model_file_bytes) + max(0, index_file_bytes)
    return max(_MIN_ESTIMATE_BYTES, files * 2 + _FIXED_OVERHEAD_BYTES)


def assess_warmup_memory(
    *,
    estimated_bytes: int,
    free_bytes: int | None,
    total_bytes: int | None,
    reserve_bytes: int,
) -> tuple[bool, str | None]:
    """Decide whether warm-up may proceed. Returns ``(allowed, warning)``.

    Known free memory must cover estimate + reserve. When live usage is
    unknown (DirectML/WebGPU/OpenVINO expose no live VRAM API -- see
    ``gpu_monitor``) we proceed but say so, unless the estimate alone would
    exceed 90% of the known total.
    """
    if free_bytes is not None:
        needed = estimated_bytes + reserve_bytes
        if free_bytes < needed:
            return False, (
                f"Skipped warm-up: {_gib(free_bytes)} free, need about "
                f"{_gib(estimated_bytes)} for the model plus {_gib(reserve_bytes)} reserve. "
                "Start will load the model normally."
            )
        return True, None
    if total_bytes:
        if estimated_bytes > total_bytes * 0.9:
            return False, (
                f"Skipped warm-up: estimated {_gib(estimated_bytes)} is over 90% of the "
                f"{_gib(total_bytes)} device memory (live usage unavailable on this backend). "
                "Start will load the model normally."
            )
        return True, "Live VRAM usage is unavailable on this backend; warm-up proceeded on total memory only."
    return True, "Device memory is unknown on this backend; warm-up proceeded without a VRAM check."


def _gib(num_bytes: int) -> str:
    return f"{num_bytes / 1024**3:.1f} GiB"
