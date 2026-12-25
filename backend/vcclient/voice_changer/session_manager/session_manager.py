from __future__ import annotations

import gc
import math
import threading
import time
import weakref
from typing import Any

from vcclient.device import DeviceConfig, format_compute_device_key, get_device_catalog
from vcclient.domain.adaptive_chunk import AdaptiveChunkController
from vcclient.domain.core import AdaptivePolicy, compute_latency_budget, percentile
from vcclient.domain.model_warmup import (
    WarmupStatus,
    assess_warmup_memory,
    estimate_warmup_bytes,
    get_warmup_audio_settings,
)
from vcclient.exception import VCClientError
from vcclient.logger import logger
from vcclient.server.api_common import (
    ApiErrorResponse,
    DomainApiError,
    compute_etag,
    ensure_session_stopped,
    verify_if_match,
)

from ..audio_device_manager import (
    get_audio_input_device,
    get_audio_output_device,
    probe_input_formats,
    probe_output_rates,
)
from ..data_types.data_types import AudioDevice, AudioInputFormat
from ..data_types.slot_manager_data_types import RVCSlotInfo
from ..model_catalog import get_slot_info_by_model_id
from ..voice_change_manager.local_voice_changer_interface import LocalVoiceChangerInterface
from ..voice_change_manager.vc_pipelines.pipeline_manager import PipelineManager
from ..voice_change_manager.vc_pipelines.vc_pipeline import VCPipeline
from ..voice_change_manager.voice_changer import VoiceChanger
from ..voice_changer_const import CLIENT_AUDIO_SAMPLE_RATE
from .data_types import LOCKED_SESSION_FIELDS, SessionSnapshot, SessionState, SessionStatus

_lock = threading.RLock()


def session_lifecycle_lock() -> threading.RLock:
    """Return the session lifecycle lock.

    Lock ordering invariant across managers:
    ``session_manager._lock`` -> ``model_catalog_manager._lock`` -> ``settings_manager._lock``.
    """
    return _lock


_status: SessionStatus = "stopped"
_active_snapshot: SessionSnapshot | None = None
_input_sample_rate: int | None = None
_output_sample_rate: int | None = None
_monitor_sample_rate: int | None = None
_last_error: ApiErrorResponse | None = None
_generation: int = 0
_startup_thread: threading.Thread | None = None
_ws_hub: Any = None
_pipeline_cache_key: tuple[Any, ...] | None = None
_pipeline_cache_ref: weakref.ref[VCPipeline] | None = None
# Model warm-up (feature 3): a pipeline built ahead of Start, parked in the
# cache above so _run_startup reuses it. Strong ref keeps ORT sessions (and
# their VRAM) resident while idle; only one is ever retained.
_warm_status = WarmupStatus()
_warm_generation: int = 0
_warm_thread: threading.Thread | None = None
_warm_pipeline: VCPipeline | None = None
_warm_key: tuple[Any, ...] | None = None
_adaptive_policy = AdaptivePolicy()
_adaptive_event: dict | None = None
_adaptive_chunk = AdaptiveChunkController()


def adaptive_chunk_status() -> dict:
    chunk = _active_snapshot.chunk_sec if _active_snapshot else None
    return _adaptive_chunk.status(chunk)


def consume_adaptive_chunk_pending() -> dict | None:
    return _adaptive_chunk.consume_pending()


def note_manual_chunk_change() -> None:
    _adaptive_chunk.note_manual_change(time.monotonic())


def set_websocket_hub(hub: Any) -> None:
    """Register WebSocketHub so DELETE /api/session can cleanly close active audio sockets."""
    global _ws_hub
    _ws_hub = hub


def get_active_snapshot() -> SessionSnapshot | None:
    """Return the immutable active SessionSnapshot without acquiring locks on the audio thread."""
    return _active_snapshot


def update_live_anonymizer(anonymizer: Any) -> bool:
    """Apply voice-disguise settings to the running session immediately.

    The convert loop reads the active snapshot per chunk, so swapping it
    here makes toggle/strength changes audible without a restart (the
    anonymizer API previously only persisted settings, so enabling the
    disguise while running had no audible effect). Returns True when a
    session is starting/running and the update was applied live.
    """
    global _active_snapshot
    with _lock:
        if _status not in ("starting", "running") or _active_snapshot is None:
            return False
        _active_snapshot = _active_snapshot.model_copy(update={"anonymizer": anonymizer})
        vc = VoiceChanger.peek_instance()
        if vc is not None:
            vc.apply_live_snapshot(_active_snapshot)
        return True


def is_session_starting_or_running() -> bool:
    with _lock:
        return _status in ("starting", "running")


def is_client_session_running() -> bool:
    with _lock:
        return _status == "running" and _active_snapshot is not None and _active_snapshot.input_mode == "client"


def get_active_session_model_id() -> str | None:
    with _lock:
        if _status in ("starting", "running") and _active_snapshot is not None:
            return _active_snapshot.model_id
        return None


def get_starting_session_model_id() -> str | None:
    with _lock:
        if _status == "starting" and _active_snapshot is not None:
            return _active_snapshot.model_id
        return None


def is_session_recording_active() -> bool:
    with _lock:
        if _status in ("starting", "running") and _active_snapshot is not None and _active_snapshot.recording:
            return True
    vc = VoiceChanger.peek_instance()
    return vc is not None and vc.vc_info.recording_start_flag


def _perf_percentiles() -> tuple[float | None, float | None]:
    vc = VoiceChanger.peek_instance()
    times = list(getattr(vc, "conversion_times_ms", []) or []) if vc is not None else []
    return percentile(times, 50), percentile(times, 99)


def _build_state_locked() -> SessionState:
    global _adaptive_event
    locked_fields = list(LOCKED_SESSION_FIELDS)
    latency_budget = None
    if _active_snapshot is not None:
        p50, p99 = _perf_percentiles()
        latency_budget = compute_latency_budget(
            chunk_sec=_active_snapshot.chunk_sec,
            extra_frame_sec=_active_snapshot.extra_frame_sec,
            processing_p50_ms=round(p50, 1) if p50 is not None else None,
            processing_p99_ms=round(p99, 1) if p99 is not None else None,
            effects_ms=_active_snapshot.output_effects.declared_latency_ms
            + (
                _active_snapshot.cleanup.declared_latency_ms(_input_sample_rate or 48000)
                if _active_snapshot.cleanup
                else 0.0
            )
            + (
                _active_snapshot.anonymizer.declared_latency_ms(_input_sample_rate or 48000)
                if _active_snapshot.anonymizer
                else 0.0
            ),
        )
        _adaptive_policy.enabled = _active_snapshot.adaptive_quality
        _adaptive_chunk.enabled = _active_snapshot.adaptive_quality
        if _status == "running":
            event = _adaptive_policy.evaluate(
                now=time.monotonic(), chunk_sec=_active_snapshot.chunk_sec, processing_p99_ms=p99
            )
            if event is not None:
                _adaptive_event = event
            vc = VoiceChanger.peek_instance()
            times = list(getattr(vc, "conversion_times_ms", []) or []) if vc is not None else []
            _adaptive_chunk.evaluate(now=time.monotonic(), chunk_sec=_active_snapshot.chunk_sec, times_ms=times)
    if _status in ("starting", "running") and _active_snapshot is not None and _active_snapshot.boost_mode:
        locked_fields.append("formant_shift")
    return SessionState(
        status=_status,
        snapshot=_active_snapshot,
        locked_fields=locked_fields,
        input_sample_rate=_input_sample_rate,
        output_sample_rate=_output_sample_rate,
        monitor_sample_rate=_monitor_sample_rate,
        last_error=_last_error,
        latency_budget=latency_budget,
        adaptive_event=_adaptive_event,
        adaptive_chunk=_adaptive_chunk.status(_active_snapshot.chunk_sec if _active_snapshot else None),
    )


def _validate_live_scalars(snapshot: SessionSnapshot, input_sr: int | None) -> None:
    if not (-12 <= snapshot.input_pitch_shift <= 12):
        raise DomainApiError(
            422,
            "validation_error",
            "input_pitch_shift must be between -12 and 12.",
            {"field": "input_pitch_shift"},
        )
    if not (-24 <= snapshot.pitch_shift <= 24):
        raise DomainApiError(
            422,
            "validation_error",
            "pitch_shift must be between -24 and 24.",
            {"field": "pitch_shift"},
        )
    if not math.isfinite(snapshot.index_ratio) or not (0.0 <= snapshot.index_ratio <= 1.0):
        raise DomainApiError(
            422,
            "validation_error",
            "index_ratio must be between 0.0 and 1.0.",
            {"field": "index_ratio"},
        )
    if not math.isfinite(snapshot.formant_shift) or not (-3.0 <= snapshot.formant_shift <= 3.0):
        raise DomainApiError(
            422,
            "validation_error",
            "formant_shift must be between -3.0 and 3.0.",
            {"field": "formant_shift"},
        )
    if not math.isfinite(snapshot.input_gain) or snapshot.input_gain < 0.0:
        raise DomainApiError(
            422,
            "validation_error",
            "input_gain must be non-negative.",
            {"field": "input_gain"},
        )
    if not math.isfinite(snapshot.output_gain) or snapshot.output_gain < 0.0:
        raise DomainApiError(
            422,
            "validation_error",
            "output_gain must be non-negative.",
            {"field": "output_gain"},
        )
    if not math.isfinite(snapshot.noise_gate) or not (-100.0 <= snapshot.noise_gate <= 0.0):
        raise DomainApiError(
            422,
            "validation_error",
            "noise_gate must be between -100.0 and 0.0.",
            {"field": "noise_gate"},
        )
    if not math.isfinite(snapshot.high_pass_filter_cutoff) or not (1.0 <= snapshot.high_pass_filter_cutoff <= 24000.0):
        raise DomainApiError(
            422,
            "invalid_filter_cutoff",
            "high_pass_filter_cutoff must be between 1 and 24000 Hz.",
            {"field": "high_pass_filter_cutoff"},
        )
    if not math.isfinite(snapshot.low_pass_filter_cutoff) or not (1.0 <= snapshot.low_pass_filter_cutoff <= 24000.0):
        raise DomainApiError(
            422,
            "invalid_filter_cutoff",
            "low_pass_filter_cutoff must be between 1 and 24000 Hz.",
            {"field": "low_pass_filter_cutoff"},
        )
    if snapshot.high_pass_filter_cutoff >= snapshot.low_pass_filter_cutoff:
        raise DomainApiError(
            422,
            "invalid_filter_cutoff",
            "high_pass_filter_cutoff must be strictly less than low_pass_filter_cutoff.",
        )
    if input_sr is not None and input_sr > 0:
        nyquist = input_sr / 2.0
        if snapshot.enable_high_pass_filter and snapshot.high_pass_filter_cutoff >= nyquist:
            raise DomainApiError(
                422,
                "invalid_filter_cutoff",
                f"high_pass_filter_cutoff must be below Nyquist frequency ({nyquist} Hz).",
                {"field": "high_pass_filter_cutoff", "nyquist": nyquist},
            )
        if snapshot.enable_low_pass_filter and snapshot.low_pass_filter_cutoff >= nyquist:
            raise DomainApiError(
                422,
                "invalid_filter_cutoff",
                f"low_pass_filter_cutoff must be below Nyquist frequency ({nyquist} Hz).",
                {"field": "low_pass_filter_cutoff", "nyquist": nyquist},
            )


def _resolve_output_sample_rate(device: AudioDevice, requested: int, role: str, *, exclusive: bool) -> int:
    rates = probe_output_rates(
        device, requested if requested != -1 else None, exclusive=exclusive, first_supported=True
    )
    if not rates:
        raise DomainApiError(
            422,
            "invalid_audio_device",
            f"No supported rate for {role} device {device.index} with the selected settings.",
            {"role": role, "device_index": device.index, "sample_rate": requested},
        )
    return rates[0]


def _require_input_device(device_index: int) -> AudioDevice:
    input_device = get_audio_input_device(device_index)
    if device_index < 0 or input_device is None:
        raise DomainApiError(
            422,
            "invalid_audio_device",
            f"Audio input device {device_index} is invalid or unavailable.",
            {"role": "input", "device_index": device_index},
        )
    return input_device


def list_input_formats(device_index: int, sample_rate: int | None, *, exclusive: bool) -> list[AudioInputFormat]:
    with _lock:
        ensure_session_stopped("Cannot probe audio formats while a conversion session is active.")
        return probe_input_formats(_require_input_device(device_index), sample_rate, exclusive=exclusive)


def list_output_rates(device_index: int, sample_rate: int | None, *, exclusive: bool) -> list[int]:
    with _lock:
        ensure_session_stopped("Cannot probe audio formats while a conversion session is active.")
        return probe_output_rates(_require_output_device(device_index, "output"), sample_rate, exclusive=exclusive)


def _require_output_device(device_index: int, role: str) -> AudioDevice:
    device = get_audio_output_device(device_index)
    if device_index < 0 or device is None:
        raise DomainApiError(
            422,
            "invalid_audio_device",
            f"Audio {role} device {device_index} is invalid or unavailable.",
            {"role": role, "device_index": device_index},
        )
    return device


def validate_session_snapshot(snapshot: SessionSnapshot) -> tuple[RVCSlotInfo, int, int, int | None, int | None]:
    """Validate snapshot references, compute/audio devices, rates, and DSP cutoffs before startup."""
    slot_info = get_slot_info_by_model_id(snapshot.model_id)
    if slot_info is None:
        raise DomainApiError(
            404,
            "model_not_found",
            f"Model '{snapshot.model_id}' not found.",
            {"model_id": snapshot.model_id},
        )

    if not math.isfinite(snapshot.chunk_sec) or not (0.05 <= snapshot.chunk_sec <= 5.0):
        raise DomainApiError(
            422,
            "validation_error",
            "chunk_sec must be between 0.05 and 5.0.",
            {"field": "chunk_sec"},
        )

    catalog = get_device_catalog()
    if not (0 <= snapshot.compute_device_id < len(catalog)):
        raise DomainApiError(
            422,
            "invalid_compute_device",
            f"Compute device ID {snapshot.compute_device_id} does not exist in catalog.",
            {"compute_device_id": snapshot.compute_device_id},
        )

    if not math.isfinite(snapshot.extra_frame_sec) or not (0.01 <= snapshot.extra_frame_sec <= 2.0):
        raise DomainApiError(
            422,
            "validation_error",
            "extra_frame_sec must be between 0.01 and 2.0.",
            {"field": "extra_frame_sec"},
        )

    input_channels = None
    if snapshot.input_mode == "server":
        input_device = _require_input_device(snapshot.audio_input_device_index)
        if snapshot.audio_input_device_channel > input_device.max_input_channels:
            raise DomainApiError(
                422,
                "invalid_audio_device",
                f"Input channel {snapshot.audio_input_device_channel} is unavailable on device {input_device.index}.",
                {"role": "input", "device_index": input_device.index, "channel": snapshot.audio_input_device_channel},
            )
        output_device = _require_output_device(snapshot.audio_output_device_index, "output")
        requested_rate = snapshot.audio_input_device_sample_rate
        formats = probe_input_formats(
            input_device,
            requested_rate if requested_rate != -1 else None,
            exclusive=snapshot.audio_input_wasapi_exclusive,
            first_supported=True,
        )
        if not formats or snapshot.audio_input_device_channel > formats[0].channels:
            raise DomainApiError(
                422,
                "invalid_audio_device",
                f"Input device {input_device.index} does not support the selected sample rate and channel.",
                {
                    "role": "input",
                    "device_index": input_device.index,
                    "sample_rate": requested_rate,
                    "channel": snapshot.audio_input_device_channel,
                },
            )
        input_sr, input_channels = formats[0].sample_rate, formats[0].channels
        output_sr = _resolve_output_sample_rate(
            output_device,
            snapshot.audio_output_device_sample_rate,
            "output",
            exclusive=snapshot.audio_output_wasapi_exclusive,
        )
        monitor_sr: int | None = None
        if snapshot.audio_monitor_device_index != -1:
            monitor_device = _require_output_device(snapshot.audio_monitor_device_index, "monitor")
            monitor_sr = _resolve_output_sample_rate(
                monitor_device,
                snapshot.audio_monitor_device_sample_rate,
                "monitor",
                exclusive=snapshot.audio_monitor_wasapi_exclusive,
            )
    else:
        input_sr = output_sr = CLIENT_AUDIO_SAMPLE_RATE
        monitor_sr = None

    _validate_live_scalars(snapshot, input_sr)
    return (slot_info, input_sr, output_sr, monitor_sr, input_channels)


def _error_from_exception(exc: Exception) -> ApiErrorResponse:
    try:
        from vcclient.domain.error_fixes import notify_error

        notify_error("Session error", str(exc) or type(exc).__name__, code=type(exc).__name__)
    except Exception:
        pass
    if isinstance(exc, DomainApiError):
        return ApiErrorResponse(code=exc.code, message=exc.message, details=exc.details)
    if isinstance(exc, VCClientError):
        return ApiErrorResponse(code="vcclient_error", message=exc.info.reason, details=exc.info.model_dump())
    return ApiErrorResponse(
        code="session_start_failed",
        message=str(exc) or type(exc).__name__,
        details={"error_type": type(exc).__name__},
    )


def _build_pipeline_cache_key(
    snapshot: SessionSnapshot,
    slot_info: RVCSlotInfo,
    device: DeviceConfig,
) -> tuple[Any, ...]:
    """Return a cache key covering all inputs that shape the constructed VCPipeline."""
    return (
        snapshot.model_id,
        slot_info.voice_changer_type,
        str(slot_info.model_file) if slot_info.model_file is not None else None,
        str(slot_info.index_file) if slot_info.index_file is not None else None,
        slot_info.name,
        slot_info.sample_rate,
        slot_info.inferencer_type,
        slot_info.version,
        slot_info.embedder,
        slot_info.metadata_embedder,
        slot_info.emb_channels,
        slot_info.is_f0,
        float(snapshot.chunk_sec),
        float(snapshot.extra_frame_sec),
        bool(snapshot.boost_mode),
        round(float(snapshot.formant_shift), 4) if (snapshot.boost_mode and slot_info.is_f0) else None,
        snapshot.pitch_estimator,
        (snapshot.morph.model_b_id if snapshot.morph and snapshot.morph.enabled else None),
        device.id,
        device.canonical_id,
        device.provider,
        device.device_index,
        tuple(sorted(device.metadata.items())),
    )


def _clear_pipeline_cache_locked() -> None:
    global _pipeline_cache_key, _pipeline_cache_ref
    _pipeline_cache_key = None
    _pipeline_cache_ref = None


def _drop_warm_pipeline_locked() -> bool:
    """Release the retained warm pipeline. Returns True if a WebGPU pipeline
    was dropped (caller should gc.collect() outside the lock)."""
    global _warm_pipeline, _warm_key
    pipeline, _warm_pipeline, _warm_key = _warm_pipeline, None, None
    if pipeline is None:
        return False
    vc = VoiceChanger.peek_instance()
    if vc is not None and vc.vc_pipeline is pipeline and _status == "stopped":
        vc.vc_pipeline = None
        _clear_pipeline_cache_locked()
    return getattr(getattr(pipeline, "device", None), "provider", None) == "webgpu"


def get_warmup_status() -> WarmupStatus:
    """Current warm-up state (cold/warming/ready/skipped/error/disabled)."""
    with _lock:
        status = _warm_status.model_copy(update={"settings": get_warmup_audio_settings()})
        if status.state == "ready" and _status == "stopped":
            vc = VoiceChanger.peek_instance()
            if _warm_pipeline is None or vc is None or vc.vc_pipeline is not _warm_pipeline:
                # Pipeline was replaced/cleared by another path; don't lie.
                status = status.model_copy(update={"state": "cold", "message": "Model is not warmed up."})
        return status


def cancel_model_warmup(reason: str = "Warm-up cancelled.") -> WarmupStatus:
    """Cancel in-flight warm-up and release any retained warm pipeline.

    Cooperative: an ONNX load already in progress finishes in the
    background and is then discarded (ORT session creation cannot be
    interrupted). Never disturbs a starting/running session's pipeline.
    """
    global _warm_generation, _warm_status
    with _lock:
        _warm_generation += 1
        collect = _drop_warm_pipeline_locked() if _status == "stopped" else False
        if _warm_status.state in ("warming", "ready"):
            _warm_status = WarmupStatus(state="cold", message=reason)
    if collect:
        gc.collect()
    return get_warmup_status()


def _file_size(path: Any) -> int:
    try:
        return int(path.stat().st_size) if path is not None else 0
    except OSError, AttributeError:
        return 0


def request_model_warmup(
    model_id: str | None = None,
    compute_device_id: int | None = None,
) -> WarmupStatus:
    """Warm the selected model in the background; never blocks the caller.

    Defaults resolve from persisted settings (selected model / compute
    device / extra frame) and the model's stored chunk/pitch/boost params,
    matching what Start will request, so the parked pipeline's cache key
    hits in ``_run_startup``. A new request supersedes (cancels) any
    in-flight or retained warm-up for a different model/device.
    """
    global _warm_generation, _warm_status, _warm_thread, _warm_pipeline, _warm_key
    settings = get_warmup_audio_settings()
    if not settings.model_warmup_enabled:
        with _lock:
            _warm_generation += 1
            collect = _drop_warm_pipeline_locked() if _status == "stopped" else False
            _warm_status = WarmupStatus(state="disabled", message="Model warm-up is turned off.")
        if collect:
            gc.collect()
        return get_warmup_status()

    from ..settings_manager import get_settings

    persisted, _etag = get_settings()
    model_id = model_id or persisted.model_id
    if not model_id:
        with _lock:
            _warm_status = WarmupStatus(state="cold", message="No model is selected yet.")
        return get_warmup_status()
    slot_info = get_slot_info_by_model_id(model_id)
    if slot_info is None or getattr(slot_info, "voice_changer_type", None) != "RVC":
        with _lock:
            _warm_status = WarmupStatus(
                state="skipped", model_id=model_id, message="Selected model cannot be warmed up."
            )
        return get_warmup_status()
    catalog = get_device_catalog()
    device_id = persisted.compute_device_id if compute_device_id is None else compute_device_id
    if not (0 <= device_id < len(catalog)):
        with _lock:
            _warm_status = WarmupStatus(
                state="error", model_id=model_id, message=f"Compute device {device_id} does not exist."
            )
        return get_warmup_status()

    snapshot = SessionSnapshot(
        model_id=model_id,
        chunk_sec=slot_info.chunk_sec,
        pitch_estimator=slot_info.pitch_estimator,
        extra_frame_sec=persisted.extra_frame_sec,
        boost_mode=slot_info.boost_mode,
        formant_shift=slot_info.formant_shift,
        compute_device_id=device_id,
        morph=persisted.morph,
    )
    key = _build_pipeline_cache_key(snapshot, slot_info, catalog[device_id])
    estimated = estimate_warmup_bytes(_file_size(slot_info.model_file), _file_size(slot_info.index_file))

    collect = False
    with _lock:
        if _status in ("starting", "running"):
            active = _active_snapshot.model_id if _active_snapshot is not None else None
            return WarmupStatus(
                state="ready" if active == model_id else "skipped",
                model_id=model_id,
                compute_device_id=device_id,
                message="Session is running; its model is already loaded."
                if active == model_id
                else "Session is active; warm-up will resume after it stops.",
                settings=settings,
            )
        if _warm_key == key and _warm_status.state in ("warming", "ready"):
            return get_warmup_status()
        vc_existing = VoiceChanger.peek_instance()
        if (
            vc_existing is not None
            and vc_existing.vc_pipeline is not None
            and _pipeline_cache_key == key
            and _pipeline_cache_ref is not None
            and _pipeline_cache_ref() is vc_existing.vc_pipeline
        ):
            _warm_pipeline = vc_existing.vc_pipeline
            _warm_key = key
            _warm_status = WarmupStatus(
                state="ready",
                model_id=model_id,
                compute_device_id=device_id,
                message="Model is already loaded; Start will be instant.",
                estimated_bytes=estimated,
            )
            return get_warmup_status()
        # Supersede any previous warm-up (model/device switch cancels it).
        _warm_generation += 1
        gen = _warm_generation
        collect = _drop_warm_pipeline_locked()
        _warm_key = key
        _warm_status = WarmupStatus(
            state="warming",
            model_id=model_id,
            compute_device_id=device_id,
            message="Loading model in the background…",
            estimated_bytes=estimated,
        )
        worker = threading.Thread(
            target=_run_warmup,
            args=(gen, snapshot, slot_info, key, estimated),
            daemon=True,
            name=f"model-warmup-{gen}",
        )
        _warm_thread = worker
    if collect:
        gc.collect()
    worker.start()
    return get_warmup_status()


def _run_warmup(
    gen: int,
    snapshot: SessionSnapshot,
    slot_info: RVCSlotInfo,
    key: tuple[Any, ...],
    estimated: int,
) -> None:
    global _warm_status, _warm_pipeline, _pipeline_cache_key, _pipeline_cache_ref
    started = time.monotonic()
    settings = get_warmup_audio_settings()

    # VRAM guard, inside the worker so the request/UI never waits on probes.
    warning: str | None = None
    free_bytes: int | None = None
    total_bytes: int | None = None
    try:
        from vcclient.domain.gpu_monitor import get_gpu_monitor

        monitor_snapshot = get_gpu_monitor().snapshot(get_device_catalog(), active_device_id=snapshot.compute_device_id)
        usage = next((d for d in monitor_snapshot.devices if d.device_id == snapshot.compute_device_id), None)
        if usage is not None:
            free_bytes, total_bytes = usage.free_bytes, usage.total_bytes
    except Exception as exc:  # guard must never break warm-up outright
        logger.debug("Warm-up VRAM probe failed: %s", exc)
        warning = "VRAM check unavailable; warm-up proceeded without it."
    allowed, guard_warning = assess_warmup_memory(
        estimated_bytes=estimated,
        free_bytes=free_bytes,
        total_bytes=total_bytes,
        reserve_bytes=settings.vram_reserve_bytes,
    )
    warning = guard_warning or warning
    if not allowed:
        with _lock:
            if _warm_generation == gen:
                _warm_status = WarmupStatus(
                    state="skipped",
                    model_id=snapshot.model_id,
                    compute_device_id=snapshot.compute_device_id,
                    message="Warm-up skipped to protect free GPU memory.",
                    warning=warning,
                    estimated_bytes=estimated,
                    free_bytes=free_bytes,
                    total_bytes=total_bytes,
                )
        logger.info("Model warm-up skipped for '%s': %s", snapshot.model_id, warning)
        return

    launch_slot = slot_info.model_copy(
        update={
            "chunk_sec": snapshot.chunk_sec,
            "pitch_estimator": snapshot.pitch_estimator,
            "input_pitch_shift": snapshot.input_pitch_shift,
            "pitch_shift": snapshot.pitch_shift,
            "index_ratio": snapshot.index_ratio,
            "formant_shift": snapshot.formant_shift,
            "boost_mode": snapshot.boost_mode,
        }
    )
    try:
        # No device fallback here: a fallback pipeline would not match the
        # Start cache key. Start itself keeps its fallback behaviour.
        pipeline = PipelineManager.get_pipeline(
            launch_slot,
            device=snapshot.compute_device_id,
            extra_frame_sec=snapshot.extra_frame_sec,
            snapshot_getter=get_active_snapshot,
        )
    except Exception as exc:
        logger.warning("Model warm-up failed for '%s': %s", snapshot.model_id, exc)
        with _lock:
            if _warm_generation == gen:
                _warm_status = WarmupStatus(
                    state="error",
                    model_id=snapshot.model_id,
                    compute_device_id=snapshot.compute_device_id,
                    message="Warm-up failed; Start will load the model normally.",
                    warning=str(exc) or type(exc).__name__,
                    estimated_bytes=estimated,
                    free_bytes=free_bytes,
                    total_bytes=total_bytes,
                )
        return

    collect = False
    with _lock:
        if _warm_generation != gen or _status == "running":
            logger.info("Discarding superseded warm-up pipeline for '%s'.", snapshot.model_id)
            collect = getattr(getattr(pipeline, "device", None), "provider", None) == "webgpu"
        else:
            vc = VoiceChanger.get_instance()
            if vc.vc_pipeline is not None and vc.vc_pipeline is not pipeline and _status == "stopped":
                collect = getattr(getattr(vc.vc_pipeline, "device", None), "provider", None) == "webgpu"
            vc.vc_pipeline = pipeline
            _warm_pipeline = pipeline
            _pipeline_cache_key = key
            _pipeline_cache_ref = weakref.ref(pipeline)
            _warm_status = WarmupStatus(
                state="ready",
                model_id=snapshot.model_id,
                compute_device_id=snapshot.compute_device_id,
                message="Model is loaded; Start will be instant.",
                warning=warning,
                estimated_bytes=estimated,
                free_bytes=free_bytes,
                total_bytes=total_bytes,
                duration_ms=round((time.monotonic() - started) * 1000.0, 1),
            )
            logger.info(
                "Model '%s' warmed up on compute device %s in %.0f ms.",
                snapshot.model_id,
                snapshot.compute_device_id,
                _warm_status.duration_ms or 0.0,
            )
    if collect:
        gc.collect()


def _await_warmup_for_startup(pipeline_key: tuple[Any, ...] | None) -> None:
    """Reconcile warm-up with a starting session (called off the lock).

    Same key: wait for the in-flight load so Start reuses it instead of
    building a second pipeline. Different key: cancel (discard on finish).
    """
    global _warm_generation, _warm_status
    with _lock:
        thread, warm_key = _warm_thread, _warm_key
        if thread is None or not thread.is_alive() or _warm_status.state != "warming":
            return
        if warm_key != pipeline_key:
            _warm_generation += 1
            _warm_status = WarmupStatus(state="cold", message="Warm-up cancelled by session start.")
            return
    thread.join(timeout=180.0)


def _run_startup(
    gen: int,
    snapshot: SessionSnapshot,
    slot_info: RVCSlotInfo,
    input_sr: int,
    output_sr: int,
    monitor_sr: int | None,
    input_channels: int | None,
) -> None:
    global _status, _active_snapshot, _input_sample_rate, _output_sample_rate, _monitor_sample_rate, _last_error
    global _pipeline_cache_key, _pipeline_cache_ref, _warm_pipeline, _warm_key, _warm_status

    launch_slot = slot_info.model_copy(
        update={
            "chunk_sec": snapshot.chunk_sec,
            "pitch_estimator": snapshot.pitch_estimator,
            "input_pitch_shift": snapshot.input_pitch_shift,
            "pitch_shift": snapshot.pitch_shift,
            "index_ratio": snapshot.index_ratio,
            "formant_shift": snapshot.formant_shift,
            "boost_mode": snapshot.boost_mode,
        }
    )

    catalog = get_device_catalog()
    pipeline_key: tuple[Any, ...] | None = None
    if 0 <= snapshot.compute_device_id < len(catalog):
        pipeline_key = _build_pipeline_cache_key(snapshot, slot_info, catalog[snapshot.compute_device_id])

    # Reuse an in-flight warm-up for this exact pipeline instead of loading
    # a second copy; cancel a warm-up for anything else.
    _await_warmup_for_startup(pipeline_key)

    cached_pipeline: VCPipeline | None = None
    release_webgpu_before_rebuild = False
    with _lock:
        if _generation != gen or _status != "starting":
            return
        vc_existing = VoiceChanger.peek_instance()
        if (
            pipeline_key is not None
            and vc_existing is not None
            and vc_existing.vc_pipeline is not None
            and _pipeline_cache_key == pipeline_key
            and _pipeline_cache_ref is not None
            and _pipeline_cache_ref() is vc_existing.vc_pipeline
        ):
            cached_pipeline = vc_existing.vc_pipeline
        elif (
            vc_existing is not None
            and vc_existing.vc_pipeline is not None
            and getattr(getattr(vc_existing.vc_pipeline, "device", None), "provider", None) == "webgpu"
        ):
            # Release any active WebGPU pipeline before creating a replacement because WebGpuContext
            # is a per-process singleton tied to live sessions.
            vc_existing.vc_pipeline = None
            _clear_pipeline_cache_locked()
            release_webgpu_before_rebuild = True
    if release_webgpu_before_rebuild:
        gc.collect()

    try:
        if cached_pipeline is not None:
            logger.info(
                "Reusing existing VC pipeline for model '%s' on compute device %s.",
                snapshot.model_id,
                snapshot.compute_device_id,
            )
            cached_pipeline.reset_buffers()
            pipeline = cached_pipeline
        else:
            from vcclient.domain.gpu_monitor import attempt_with_fallback, get_gpu_monitor

            pipeline, used_device, _decision = attempt_with_fallback(
                lambda dev: PipelineManager.get_pipeline(
                    launch_slot,
                    device=dev.id,
                    extra_frame_sec=snapshot.extra_frame_sec,
                    snapshot_getter=get_active_snapshot,
                ),
                catalog[snapshot.compute_device_id],
                catalog,
                monitor=get_gpu_monitor(),
            )
            if used_device.id != snapshot.compute_device_id:
                snapshot = snapshot.model_copy(
                    update={
                        "compute_device_id": used_device.id,
                        "compute_device_key": format_compute_device_key(used_device),
                    }
                )
                pipeline_key = None
    except Exception as exc:
        logger.error("Session startup failed during pipeline creation: %s", exc, exc_info=True)
        with _lock:
            if _generation == gen and _status == "starting":
                vc_existing = VoiceChanger.peek_instance()
                if vc_existing is not None:
                    vc_existing.clear_session_snapshot()
                    vc_existing.vc_pipeline = None
                _clear_pipeline_cache_locked()
                _status = "stopped"
                _active_snapshot = None
                _input_sample_rate = None
                _output_sample_rate = None
                _monitor_sample_rate = None
                _last_error = _error_from_exception(exc)
        return

    # Voice morphing: build second pipeline (dual conversion) if enabled.
    morph_pipeline = None
    morph_error = None
    if snapshot.morph is not None and snapshot.morph.enabled and snapshot.morph.model_b_id:
        try:
            from vcclient.domain.morph import MorphModelFacts, assess_morph

            slot_b = get_slot_info_by_model_id(snapshot.morph.model_b_id)
            if slot_b is None:
                raise ValueError(f"Morph voice B model '{snapshot.morph.model_b_id}' not found")
            provider = None
            if 0 <= snapshot.compute_device_id < len(catalog):
                provider = catalog[snapshot.compute_device_id].provider
            plan = assess_morph(
                MorphModelFacts(
                    model_id=snapshot.model_id,
                    output_sample_rate=pipeline.get_output_sample_rate(),
                    is_f0=bool(slot_info.is_f0),
                    embedder=str(slot_info.embedder),
                ),
                MorphModelFacts(
                    model_id=snapshot.morph.model_b_id,
                    output_sample_rate=int(slot_b.sample_rate),
                    is_f0=bool(slot_b.is_f0),
                    embedder=str(slot_b.embedder),
                ),
                provider=provider,
                chunk_sec=snapshot.chunk_sec,
            )
            if not plan.feasible:
                raise ValueError("; ".join(plan.blockers))
            launch_b = slot_b.model_copy(
                update={
                    "chunk_sec": snapshot.chunk_sec,
                    "pitch_estimator": snapshot.pitch_estimator,
                    "input_pitch_shift": snapshot.input_pitch_shift,
                    "pitch_shift": snapshot.pitch_shift,
                    "index_ratio": snapshot.index_ratio,
                    "formant_shift": snapshot.formant_shift,
                    "boost_mode": snapshot.boost_mode,
                }
            )
            morph_pipeline = PipelineManager.get_pipeline(
                launch_b,
                device=snapshot.compute_device_id,
                extra_frame_sec=snapshot.extra_frame_sec,
                snapshot_getter=get_active_snapshot,
            )
            if morph_pipeline.get_output_sample_rate() != pipeline.get_output_sample_rate():
                morph_pipeline = None
                raise ValueError("Morph voice output sample rates differ after load")
        except Exception as exc:
            morph_error = str(exc)
            logger.warning("Morph disabled for this session: %s", exc)
            morph_pipeline = None

    with _lock:
        if _generation != gen or _status != "starting":
            return

        vc = VoiceChanger.get_instance()
        vc.morph_pipeline = morph_pipeline
        vc.morph_error = morph_error
        native_started = False
        bulk_started = False
        try:
            vc.configure_for_session(
                snapshot,
                pipeline,
                input_sample_rate=input_sr,
                output_sample_rate=output_sr,
                monitor_sample_rate=monitor_sr,
            )
            if snapshot.recording:
                vc.start_recording()
            vc.start_convert_chunk_bulk()
            bulk_started = True
            if snapshot.input_mode == "server":
                local = LocalVoiceChangerInterface.get_instance()
                local.vc = vc
                local.start(input_channels=input_channels)
                native_started = True
        except Exception as exc:
            logger.error("Session startup failed while launching workers: %s", exc, exc_info=True)
            if native_started:
                try:
                    LocalVoiceChangerInterface.get_instance().stop()
                except Exception:
                    pass
            if bulk_started:
                try:
                    vc.stop_convert_chunk_bulk()
                except Exception:
                    pass
            vc.vc_info.recording_start_flag = False
            vc.output_record = []
            vc.clear_session_snapshot()
            vc.vc_pipeline = None
            _clear_pipeline_cache_locked()
            vc.vc_info.model_id = None
            vc.vc_info.slot_index = -1
            vc.vc_info.pipeline_info = None
            _status = "stopped"
            _active_snapshot = None
            _input_sample_rate = None
            _output_sample_rate = None
            _monitor_sample_rate = None
            _last_error = _error_from_exception(exc)
            return

        _pipeline_cache_key = pipeline_key
        _pipeline_cache_ref = weakref.ref(pipeline)
        # Keep warm-up status truthful: this pipeline stays resident after
        # Stop, so the next Start is instant too.
        _warm_pipeline = pipeline
        _warm_key = pipeline_key
        _warm_status = WarmupStatus(
            state="ready",
            model_id=snapshot.model_id,
            compute_device_id=snapshot.compute_device_id,
            message="Model is loaded; Start will be instant.",
        )

        if snapshot.input_mode == "server":
            # The main audio loop reports readiness once all streams are open.
            return

        _status = "running"
        _active_snapshot = snapshot
        _input_sample_rate = input_sr
        _output_sample_rate = output_sr
        _monitor_sample_rate = monitor_sr if snapshot.input_mode == "server" else None
        _last_error = None


def notify_audio_started() -> None:
    """Publish server readiness after the input, output and monitor streams open."""
    global _status, _input_sample_rate, _output_sample_rate, _monitor_sample_rate, _last_error
    with _lock:
        if _status != "starting" or _active_snapshot is None or _active_snapshot.input_mode != "server":
            return
        vc = VoiceChanger.peek_instance()
        if vc is None:
            return
        _input_sample_rate = vc.vc_info.input_sample_rate
        _output_sample_rate = vc.vc_info.output_sample_rate
        _monitor_sample_rate = vc.vc_info.monitor_sample_rate if vc.vc_info.monitor_enabled else None
        _last_error = None
        _status = "running"


def report_audio_failure(exc: Exception) -> None:
    """Expose server audio failures through the session resource."""
    global _status, _active_snapshot, _input_sample_rate, _output_sample_rate, _monitor_sample_rate, _last_error
    with _lock:
        if (
            _status not in ("starting", "running")
            or _active_snapshot is None
            or _active_snapshot.input_mode != "server"
        ):
            return
        vc = VoiceChanger.peek_instance()
        if vc is not None:
            if vc.vc_info.recording_start_flag:
                if _status == "running":
                    vc.stop_recording()
                else:
                    vc.vc_info.recording_start_flag = False
                    vc.output_record = []
            vc.clear_session_snapshot()
            vc.vc_pipeline = None
            _clear_pipeline_cache_locked()
            vc.vc_info.model_id = None
            vc.vc_info.slot_index = -1
            vc.vc_info.pipeline_info = None
        _status = "stopped"
        _active_snapshot = None
        _input_sample_rate = None
        _output_sample_rate = None
        _monitor_sample_rate = None
        _last_error = _error_from_exception(exc)


def get_session_state() -> tuple[SessionState, str]:
    """Return current SessionState and ETag without modifying pipelines or audio."""
    with _lock:
        state = _build_state_locked()
        return (state, compute_etag(state.model_dump()))


def put_session(
    snapshot: SessionSnapshot,
    *,
    if_match: str | None = None,
) -> tuple[SessionState, str, int]:
    """Start a session from stopped (202) or atomically apply live updates while running (200)."""
    global _status, _active_snapshot, _input_sample_rate, _output_sample_rate, _monitor_sample_rate
    global _last_error, _generation, _startup_thread

    if (
        snapshot.output_effects is None
        or snapshot.adaptive_quality is None
        or snapshot.cleanup is None
        or snapshot.morph is None
        or snapshot.anonymizer is None
        or snapshot.accent is None
    ):
        from ..settings_manager import get_settings

        persisted, _etag = get_settings()
        snapshot = snapshot.model_copy(
            update={
                "output_effects": snapshot.output_effects or persisted.output_effects,
                "adaptive_quality": (
                    snapshot.adaptive_quality if snapshot.adaptive_quality is not None else persisted.adaptive_quality
                ),
                "cleanup": snapshot.cleanup or persisted.cleanup,
                "morph": snapshot.morph or persisted.morph,
                "anonymizer": snapshot.anonymizer or persisted.anonymizer,
                "accent": snapshot.accent or persisted.accent,
            }
        )

    with _lock:
        current_state = _build_state_locked()
        verify_if_match(if_match, compute_etag(current_state.model_dump()))

        if _status == "starting":
            raise DomainApiError(
                409,
                "session_starting",
                "Session startup is in progress; wait for startup to complete.",
            )

        if _status == "stopped":
            slot_info, input_sr, output_sr, monitor_sr, input_channels = validate_session_snapshot(snapshot)
            _generation += 1
            gen = _generation
            _status = "starting"
            _active_snapshot = snapshot
            _input_sample_rate = None
            _output_sample_rate = None
            _monitor_sample_rate = None
            _last_error = None

            state = _build_state_locked()
            etag = compute_etag(state.model_dump())
            worker = threading.Thread(
                target=_run_startup,
                args=(gen, snapshot, slot_info, input_sr, output_sr, monitor_sr, input_channels),
                daemon=True,
                name=f"session-startup-{gen}",
            )
            _startup_thread = worker
            worker.start()
            # Convert start: stamp last-used for the storage manager (never raises).
            from vcclient.domain.storage import record_last_used

            record_last_used(snapshot.model_id)
            if snapshot.morph is not None and snapshot.morph.enabled:
                record_last_used(snapshot.morph.model_b_id)
            return (state, etag, 202)

        assert _active_snapshot is not None
        conflicting = [
            field for field in LOCKED_SESSION_FIELDS if getattr(snapshot, field) != getattr(_active_snapshot, field)
        ]
        _m_new, _m_old = snapshot.morph, _active_snapshot.morph
        if (_m_new is None) != (_m_old is None) or (
            _m_new is not None
            and _m_old is not None
            and (_m_new.enabled != _m_old.enabled or _m_new.model_b_id != _m_old.model_b_id)
        ):
            conflicting.append("morph")
        if _active_snapshot.boost_mode and not math.isclose(
            snapshot.formant_shift,
            _active_snapshot.formant_shift,
            rel_tol=0.0,
            abs_tol=1e-6,
        ):
            conflicting.append("formant_shift")
        if conflicting:
            raise DomainApiError(
                409,
                "session_rebuild_required",
                "Session must be stopped before changing rebuild-required fields.",
                {"conflicting_fields": conflicting},
            )

        _validate_live_scalars(snapshot, _input_sample_rate)
        _adaptive_policy.note_manual_change(time.monotonic())
        vc = VoiceChanger.get_instance()
        _active_snapshot = snapshot
        vc.apply_live_snapshot(snapshot)
        state = _build_state_locked()
        return (state, compute_etag(state.model_dump()), 200)


def delete_session(*, if_match: str | None = None) -> tuple[SessionState, str]:
    """Stop an active session and finalize any active recording cleanly."""
    global _status, _active_snapshot, _input_sample_rate, _output_sample_rate, _monitor_sample_rate, _generation

    with _lock:
        current_state = _build_state_locked()
        verify_if_match(if_match, compute_etag(current_state.model_dump()))

        if _status == "starting":
            raise DomainApiError(
                409,
                "session_starting",
                "Cannot stop session while startup is in progress.",
            )

        if _status == "stopped":
            return (current_state, compute_etag(current_state.model_dump()))

        if _ws_hub is not None:
            _ws_hub.close_audio_clients(code=1000, reason="")

        vc = VoiceChanger.peek_instance()
        local = LocalVoiceChangerInterface._instance
        if local is not None:
            local.stop()
        elif vc is not None:
            vc.stop_convert_chunk_bulk()

        if vc is not None:
            if vc.vc_info.recording_start_flag:
                vc.stop_recording()
            vc.clear_session_snapshot()

        _generation += 1
        _status = "stopped"
        _active_snapshot = None
        _input_sample_rate = None
        _output_sample_rate = None
        _monitor_sample_rate = None
        state = _build_state_locked()
        return (state, compute_etag(state.model_dump()))


def reset_session_state() -> None:
    """Reset session state cleanly for test isolation."""
    global _status, _active_snapshot, _input_sample_rate, _output_sample_rate, _monitor_sample_rate
    global _last_error, _generation, _startup_thread

    thread: threading.Thread | None
    cancel_model_warmup("Warm-up reset.")
    with _lock:
        _generation += 1
        thread = _startup_thread
        _startup_thread = None
        _status = "stopped"
        _active_snapshot = None
        _input_sample_rate = None
        _output_sample_rate = None
        _monitor_sample_rate = None
        _last_error = None
        _clear_pipeline_cache_locked()

    if thread is not None and thread.is_alive():
        thread.join(timeout=2.0)

    vc = VoiceChanger.peek_instance()
    if vc is not None:
        vc.stop_convert_chunk_bulk()
        vc.vc_info.recording_start_flag = False
        vc.output_record = []
        vc.clear_session_snapshot()
