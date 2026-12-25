"""GPU/VRAM monitor + auto-fallback + echo/feedback guard API (9 + 13).

Parent wiring (all additive; defaults safe -- recommend-only fallback,
feedback guard off, both bit-identical/no-op until enabled):

1. Router (vcserver_rest_api.py, next to RestAPIDomain)::

       from vcclient.server.vcserver_rest_api_gpu import RestAPIGpu
       app_fastapi.include_router(RestAPIGpu().router)

   Constructing it loads persisted settings from ``gpu_feedback.json``
   next to ConfigFile and applies them to the module singletons.

2. Feedback hook (voice_changer.py ``_convert_chunk``), mirroring the
   transmit gate so recording/monitor inherit the ducked signal::

       from vcclient.domain.feedback_guard import apply_feedback_guard
       # passthrough branch, right after the apply_transmit_gate line:
       waveform_out = apply_feedback_guard(
           waveform_out, input_sr,
           input_samples=filtered_waveform, input_sample_rate=input_sr)
       # converted branch, right after the apply_transmit_gate block
       # (crossfaded_waveform, before _exec_resample_out):
       crossfaded_waveform = apply_feedback_guard(
           crossfaded_waveform, self.vc_info.vc_output_sample_rate,
           input_samples=filtered_waveform, input_sample_rate=input_sr)

   Order vs transmit gate: feedback last (it must see/hear what actually
   leaves; a PTT-muted output cannot howl, and ducking after the gate
   never un-mutes). Note the passthrough monitor branch resamples
   ``passthrough_input`` separately, so the monitor can still howl in
   passthrough -- pre-existing transmit-gate behaviour, unchanged here.

3. Fallback hook (session_manager ``_run_startup`` pipeline creation).
   Replace the bare ``PipelineManager.get_pipeline(...)`` else-branch with::

       from vcclient.device.device_manager import format_compute_device_key
       from vcclient.domain.gpu_monitor import attempt_with_fallback, get_gpu_monitor
       current = catalog[snapshot.compute_device_id]
       pipeline, used_device, decision = attempt_with_fallback(
           lambda dev: PipelineManager.get_pipeline(
               launch_slot, device=dev.id,
               extra_frame_sec=snapshot.extra_frame_sec,
               snapshot_getter=get_active_snapshot),
           current, catalog, monitor=get_gpu_monitor())
       if used_device.id != snapshot.compute_device_id:
           # Keep session/UI truthful about where conversion actually runs,
           # and drop the pre-built cache key (it names the old device).
           snapshot = snapshot.model_copy(update={
               "compute_device_id": used_device.id,
               "compute_device_key": format_compute_device_key(used_device)})
           pipeline_key = None

   With auto-fallback off (default) this re-raises the original error
   after recording a panel-visible recommendation; unknown (non-OOM /
   non-device) failures are never retried or masked either way. The morph
   second-pipeline creation can use the same wrapper if desired.

4. Panel (Controls.svelte, lazy like the other forge panels)::

       <LazyPanel title="GPU / feedback guard"
                  loader={() => import('./GpuMonitorPanel.svelte')} />

Endpoints:
  GET  /api/domain/gpu-feedback            monitor snapshot + guard status
                                           (single 1 s panel poll; server
                                           probes at most once per TTL)
  GET  /api/domain/gpu-monitor             snapshot only (?force=true)
  GET  /api/domain/gpu-monitor/settings    GpuMonitorSettings
  PUT  /api/domain/gpu-monitor/settings    replace (persisted)
  POST /api/domain/gpu-monitor/fallback-check
                                           {device_id?, error_text?} ->
                                           FallbackDecision (no side effect
                                           beyond recording the notice)
  POST /api/domain/gpu-monitor/fallback-notice/dismiss
  GET  /api/domain/feedback-guard          settings + live warning state
  PUT  /api/domain/feedback-guard          replace FeedbackGuardSettings
  POST /api/domain/feedback-guard/reset    clear duck/history immediately
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel

from vcclient.domain.feedback_guard import (
    FeedbackGuard,
    FeedbackGuardSettings,
    get_feedback_guard,
)
from vcclient.domain.gpu_monitor import (
    DeviceLike,
    FallbackDecision,
    GpuMonitor,
    GpuMonitorSettings,
    GpuMonitorSnapshot,
    get_gpu_monitor,
    recommend_fallback,
)
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiError, DomainApiRoute
from vcclient.voice_changer import voice_changer_const


def _settings_path() -> Path:
    # Derived at call time so tests isolating ConfigFile stay isolated.
    return Path(voice_changer_const.ConfigFile).parent / "gpu_feedback.json"


class _Persisted(BaseModel):
    gpu: GpuMonitorSettings = GpuMonitorSettings()
    feedback: FeedbackGuardSettings = FeedbackGuardSettings()


def _load_persisted(path: Path) -> _Persisted:
    try:
        if path.exists():
            return _Persisted.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except Exception as exc:
        logger.warning("gpu/feedback settings unreadable, using safe defaults: %s", exc)
    return _Persisted()


def _save_persisted(path: Path, persisted: _Persisted) -> None:
    from vcclient.domain.recovery_session import _atomic_write_json

    _atomic_write_json(path, persisted.model_dump())


def _default_catalog() -> Sequence[DeviceLike]:
    from vcclient.device.device_manager import get_device_catalog

    return get_device_catalog()


def _default_active_device_id() -> int | None:
    try:
        from vcclient.voice_changer.settings_manager import get_settings

        settings, _etag = get_settings()
        return int(settings.compute_device_id)
    except Exception:
        return None


class FallbackCheckRequest(BaseModel):
    device_id: int | None = None  # default: active/selected device
    error_text: str | None = None  # default: pressure-only check


class RestAPIGpu:
    """GPU monitor/fallback + feedback guard endpoints (features 9 + 13)."""

    def __init__(
        self,
        *,
        monitor: GpuMonitor | None = None,
        guard: FeedbackGuard | None = None,
        settings_path: Path | None = None,
        catalog_provider: Callable[[], Sequence[DeviceLike]] | None = None,
        active_device_id_provider: Callable[[], int | None] | None = None,
        load_persisted: bool = True,
    ) -> None:
        self.monitor = monitor if monitor is not None else get_gpu_monitor()
        self.guard = guard if guard is not None else get_feedback_guard()
        self._path = settings_path or _settings_path()
        self._catalog_provider = catalog_provider or _default_catalog
        self._active_provider = active_device_id_provider or _default_active_device_id
        self._save_lock = threading.Lock()
        if load_persisted:
            persisted = _load_persisted(self._path)
            self.monitor.apply_settings(persisted.gpu)
            self.guard.apply_settings(persisted.feedback)

        self.router = APIRouter(route_class=DomainApiRoute)
        self.router.add_api_route("/api/domain/gpu-feedback", self.get_combined, methods=["GET"])
        self.router.add_api_route("/api/domain/gpu-monitor", self.get_monitor, methods=["GET"])
        self.router.add_api_route("/api/domain/gpu-monitor/settings", self.get_gpu_settings, methods=["GET"])
        self.router.add_api_route("/api/domain/gpu-monitor/settings", self.put_gpu_settings, methods=["PUT"])
        self.router.add_api_route("/api/domain/gpu-monitor/fallback-check", self.post_fallback_check, methods=["POST"])
        self.router.add_api_route(
            "/api/domain/gpu-monitor/fallback-notice/dismiss",
            self.post_dismiss_notice,
            methods=["POST"],
        )
        self.router.add_api_route("/api/domain/feedback-guard", self.get_guard, methods=["GET"])
        self.router.add_api_route("/api/domain/feedback-guard", self.put_guard, methods=["PUT"])
        self.router.add_api_route("/api/domain/feedback-guard/reset", self.post_guard_reset, methods=["POST"])

    # -- helpers -------------------------------------------------------------

    def _snapshot(self, force: bool = False) -> GpuMonitorSnapshot:
        return self.monitor.snapshot(
            self._catalog_provider(),
            active_device_id=self._active_provider(),
            force=force,
        )

    def _persist(self) -> None:
        with self._save_lock:
            try:
                _save_persisted(
                    self._path,
                    _Persisted(gpu=self.monitor.settings, feedback=self.guard.settings),
                )
            except Exception as exc:  # settings still apply for this run
                logger.warning("gpu/feedback settings persist failed: %s", exc)

    # -- endpoints -------------------------------------------------------------

    def get_combined(self) -> dict[str, Any]:
        return {
            "monitor": self._snapshot().model_dump(),
            "feedback_guard": self.guard.status(),
        }

    def get_monitor(self, force: bool = False) -> GpuMonitorSnapshot:
        return self._snapshot(force=force)

    def get_gpu_settings(self) -> GpuMonitorSettings:
        return self.monitor.settings

    def put_gpu_settings(self, payload: GpuMonitorSettings) -> GpuMonitorSettings:
        self.monitor.apply_settings(payload)
        self._persist()
        return self.monitor.settings

    def post_fallback_check(self, payload: FallbackCheckRequest) -> FallbackDecision:
        catalog = list(self._catalog_provider())
        if not catalog:
            raise DomainApiError(503, "no_devices", "Device catalog is empty.")
        device_id = payload.device_id if payload.device_id is not None else self._active_provider()
        current = next((d for d in catalog if d.id == device_id), catalog[0])
        snapshot = self._snapshot()
        decision = recommend_fallback(
            current,
            catalog,
            failure=payload.error_text,
            snapshot=snapshot,
            settings=self.monitor.settings,
        )
        if decision.action != "none":
            self.monitor.record_notice(decision)
        return decision

    def post_dismiss_notice(self) -> dict[str, Any]:
        self.monitor.dismiss_notice()
        return {"dismissed": True}

    def get_guard(self) -> dict[str, Any]:
        return self.guard.status()

    def put_guard(self, payload: FeedbackGuardSettings) -> dict[str, Any]:
        status = self.guard.apply_settings(payload)
        self._persist()
        return status

    def post_guard_reset(self) -> dict[str, Any]:
        self.guard.reset()
        return self.guard.status()
