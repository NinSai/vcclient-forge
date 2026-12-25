"""Performance profile endpoints (feature 12): preview / apply / undo.

Parent wiring (vcserver_rest_api.py, next to RestAPIDomain; additive,
nothing changes until a profile is applied):

    from vcclient.server.vcserver_rest_api_perf import RestAPIPerf
    app_fastapi.include_router(RestAPIPerf().router)

Panel (Controls.svelte, lazy like the other forge panels):

    <LazyPanel title="Performance profiles"
               loader={() => import('./PerfProfilesPanel.svelte')} />

Endpoints:
    GET  /api/domain/perf-profiles                 cards + current + suggestion
    GET  /api/domain/perf-profiles/{id}/preview    exact diff, no mutation
    POST /api/domain/perf-profiles/{id}/apply      persist (+ live subset)
    POST /api/domain/perf-profiles/undo            restore pre-apply snapshot

Apply persists through the existing homes only: ``mutate_settings`` for
device/chunk-default/extra/denoise/cleanup/effects/adaptive, and the
selected model's stored params (``update_model``) for chunk/pitch/boost,
which have no global setting. Active profile + undo snapshot live in a
``perf_profiles.json`` sidecar next to ConfigFile (same pattern as
``gpu_feedback.json``), so no settings schema change is needed.

While a session runs, non-locked fields (RNNoise, cleanup, output
effects, adaptive) are pushed live via ``put_session``; locked fields
(device, chunk, extra frame, pitch estimator, boost) only persist and
the response sets ``restart_required=true`` naming them. Nothing here
starts/stops conversion. GPU pressure for the suggestion comes from
``gpu_monitor`` when importable/available and degrades to catalog-only.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter

from vcclient.domain.perf_profiles import (
    LIVE_FIELDS,
    PROFILES,
    DeviceLike,
    PerfProfileState,
    PerfSnapshot,
    PerfState,
    build_target,
    diff_states,
    locked_changes_vs_session,
    pick_best_device,
    suggest_profile,
)
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiError, DomainApiRoute
from vcclient.voice_changer import voice_changer_const
from vcclient.voice_changer.settings_manager import get_settings, mutate_settings

# Model/session values are plain dicts at this boundary so tests (and a
# missing model/session) never need the real managers.
ModelValues = dict[str, Any]  # {model_id, chunk_sec, pitch_estimator, boost_mode, supports_f0}
SessionValues = dict[str, Any]  # {status, snapshot: dict | None}


def _state_path() -> Path:
    # Derived at call time so tests isolating ConfigFile stay isolated.
    return Path(voice_changer_const.ConfigFile).parent / "perf_profiles.json"


def _default_catalog() -> Sequence[DeviceLike]:
    from vcclient.device.device_manager import get_device_catalog

    return get_device_catalog()


def _default_model(model_id: str | None) -> ModelValues | None:
    if not model_id:
        return None
    try:
        from vcclient.voice_changer.model_catalog.model_catalog_manager import get_model

        model, _etag = get_model(model_id)
        return {
            "model_id": model.id,
            "chunk_sec": model.chunk_sec,
            "pitch_estimator": model.pitch_estimator,
            "boost_mode": model.boost_mode,
            "supports_f0": model.supports_f0,
        }
    except Exception as exc:  # selected model deleted/unreadable
        logger.warning("perf profiles: selected model %s unreadable: %s", model_id, exc)
        return None


def _default_model_update(model_id: str, values: dict[str, Any]) -> None:
    from vcclient.voice_changer.model_catalog.data_types import ModelUpdate
    from vcclient.voice_changer.model_catalog.model_catalog_manager import update_model

    update_model(model_id, ModelUpdate(**values))


def _default_session() -> SessionValues:
    try:
        from vcclient.voice_changer.session_manager import get_session_state

        state, _etag = get_session_state()
        return {
            "status": state.status,
            "snapshot": state.snapshot.model_dump() if state.snapshot is not None else None,
        }
    except Exception as exc:
        logger.warning("perf profiles: session state unavailable: %s", exc)
        return {"status": "stopped", "snapshot": None}


def _default_session_live_update(values: dict[str, Any]) -> None:
    """Push live-safe fields into the running session snapshot."""
    from vcclient.voice_changer.session_manager import get_session_state, put_session
    from vcclient.voice_changer.session_manager.data_types import SessionSnapshot

    state, _etag = get_session_state()
    if state.status != "running" or state.snapshot is None:
        raise RuntimeError("session is not running")
    put_session(SessionSnapshot.model_validate({**state.snapshot.model_dump(), **values}))


def _default_gpu(catalog: Sequence[DeviceLike], active_device_id: int) -> dict[str, Any] | None:
    """gpu_monitor pressure for the best device, or None when unavailable."""
    try:
        from vcclient.domain.gpu_monitor import get_gpu_monitor

        best = pick_best_device(list(catalog))
        if best is None:
            return None
        snapshot = get_gpu_monitor().snapshot(list(catalog), active_device_id=active_device_id)
        usage = next((d for d in snapshot.devices if d.device_id == best.id), None)
        if usage is None:
            return None
        return {
            "device_id": usage.device_id,
            "warning": usage.warning,
            "used_percent": usage.used_percent,
            "utilization_percent": usage.utilization_percent,
            "source": usage.source,
            "available": usage.available,
        }
    except Exception as exc:  # monitor is advisory; catalog-only fallback
        logger.warning("perf profiles: gpu monitor unavailable: %s", exc)
        return None


class RestAPIPerf:
    """Low latency / Balanced / Quality bundles with preview, apply, undo."""

    def __init__(
        self,
        *,
        state_path: Path | None = None,
        catalog_provider: Callable[[], Sequence[DeviceLike]] | None = None,
        model_provider: Callable[[str | None], ModelValues | None] | None = None,
        model_updater: Callable[[str, dict[str, Any]], None] | None = None,
        session_provider: Callable[[], SessionValues] | None = None,
        session_live_updater: Callable[[dict[str, Any]], None] | None = None,
        gpu_provider: Callable[[Sequence[DeviceLike], int], dict[str, Any] | None] | None = None,
    ) -> None:
        self._path = state_path  # None = derive per call (test isolation)
        self._catalog_provider = catalog_provider or _default_catalog
        self._model_provider = model_provider or _default_model
        self._model_updater = model_updater or _default_model_update
        self._session_provider = session_provider or _default_session
        self._session_live_updater = session_live_updater or _default_session_live_update
        self._gpu_provider = gpu_provider or _default_gpu
        self._lock = threading.Lock()

        self.router = APIRouter(route_class=DomainApiRoute)
        r = self.router
        r.add_api_route("/api/domain/perf-profiles", self.get_profiles, methods=["GET"])
        r.add_api_route("/api/domain/perf-profiles/{profile_id}/preview", self.get_preview, methods=["GET"])
        r.add_api_route("/api/domain/perf-profiles/{profile_id}/apply", self.post_apply, methods=["POST"])
        r.add_api_route("/api/domain/perf-profiles/undo", self.post_undo, methods=["POST"])

    # -- state sidecar --------------------------------------------------------

    def _load_state(self) -> PerfProfileState:
        path = self._path or _state_path()
        try:
            if path.exists():
                return PerfProfileState.model_validate(json.loads(path.read_text(encoding="utf-8")))
        except Exception as exc:
            logger.warning("perf profile state unreadable, using defaults: %s", exc)
        return PerfProfileState()

    def _save_state(self, state: PerfProfileState) -> None:
        path = self._path or _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(state.model_dump_json(indent=2), encoding="utf-8")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)

    # -- current values ---------------------------------------------------------

    def _current(self) -> tuple[PerfState, ModelValues | None, float | None, list[DeviceLike]]:
        settings, _etag = get_settings()
        catalog = list(self._catalog_provider())
        model = self._model_provider(settings.model_id)
        device = next((d for d in catalog if int(d.id) == settings.compute_device_id), None)
        current = PerfState(
            compute_device_id=settings.compute_device_id,
            compute_device_key=settings.compute_device_key,
            compute_device_name=str(device.name) if device is not None else None,
            chunk_sec=float(model["chunk_sec"]) if model else (settings.default_chunk_sec or 0.5),
            extra_frame_sec=settings.extra_frame_sec,
            pitch_estimator=model["pitch_estimator"] if model else None,
            boost_mode=model["boost_mode"] if model else None,
            enable_noise_suppression=settings.enable_noise_suppression,
            cleanup=settings.cleanup,
            output_effects=settings.output_effects,
            adaptive_quality=settings.adaptive_quality,
        )
        return current, model, settings.default_chunk_sec, catalog

    def _preview(self, profile_id: str) -> dict[str, Any]:
        profile = PROFILES.get(profile_id)
        if profile is None:
            raise DomainApiError(404, "not_found", f"Unknown performance profile: {profile_id}")
        current, model, _default_chunk, catalog = self._current()
        target, warnings = build_target(profile, current, catalog)
        if model is not None and not model.get("supports_f0", True):
            warnings.append("Selected model has no F0 track; the pitch estimator is stored but unused.")
        session = self._session_provider()
        running = session.get("status") == "running"
        locked = locked_changes_vs_session(target, session.get("snapshot")) if running else []
        rows = diff_states(current, target)
        return {
            "profile": profile.model_dump(),
            "current": current.model_dump(),
            "target": target.model_dump(),
            "diff": rows,
            "changed_fields": [row["field"] for row in rows if row["changed"]],
            "warnings": warnings,
            "model_id": model["model_id"] if model else None,
            "session_status": session.get("status", "stopped"),
            "restart_required": bool(locked),
            "restart_fields": locked,
            "live_fields": [f for f in LIVE_FIELDS if any(r["field"] == f and r["changed"] for r in rows)],
        }

    # -- endpoints --------------------------------------------------------------

    def get_profiles(self) -> dict[str, Any]:
        current, model, _default_chunk, catalog = self._current()
        state = self._load_state()
        gpu = self._gpu_provider(catalog, current.compute_device_id)
        session = self._session_provider()
        cards = []
        for profile in PROFILES.values():
            target, _warnings = build_target(profile, current, catalog)
            cards.append(
                {
                    **profile.model_dump(),
                    "target_device": {
                        "id": target.compute_device_id,
                        "name": target.compute_device_name,
                    },
                    "active": state.active_profile == profile.id,
                }
            )
        return {
            "profiles": cards,
            "current": current.model_dump(),
            "model_id": model["model_id"] if model else None,
            "active_profile": state.active_profile,
            "applied_at": state.applied_at,
            "can_undo": state.previous is not None,
            "session_status": session.get("status", "stopped"),
            "suggestion": suggest_profile(catalog, gpu),
            "gpu": gpu,
            "devices": [
                {
                    "id": int(d.id),
                    "canonical_id": d.canonical_id,
                    "provider": d.provider,
                    "device_type": d.device_type,
                    "name": d.name,
                    "adapter_ram": int(d.adapter_ram or 0),
                }
                for d in catalog
            ],
        }

    def get_preview(self, profile_id: str) -> dict[str, Any]:
        return self._preview(profile_id)

    def _persist(self, target: PerfState, model: ModelValues | None, *, default_chunk_sec: float | None) -> list[str]:
        """Write settings + model params; returns warnings (partial failures)."""
        warnings: list[str] = []
        # Model first: it is the likelier failure (deleted/locked model), and
        # settings can then simply not be touched.
        model_done = False
        if model is not None:
            self._model_updater(
                model["model_id"],
                {
                    "chunk_sec": target.chunk_sec,
                    "pitch_estimator": target.pitch_estimator,
                    "boost_mode": target.boost_mode,
                },
            )
            model_done = True

        def _mutate(settings: Any) -> None:
            settings.compute_device_id = target.compute_device_id
            settings.compute_device_key = target.compute_device_key
            settings.default_chunk_sec = default_chunk_sec
            settings.extra_frame_sec = target.extra_frame_sec
            settings.enable_noise_suppression = target.enable_noise_suppression
            settings.cleanup = target.cleanup
            settings.output_effects = target.output_effects
            settings.adaptive_quality = target.adaptive_quality

        try:
            mutate_settings(_mutate)
        except Exception:
            if model_done and model is not None:
                try:  # best-effort rollback so apply is not half-done
                    self._model_updater(
                        model["model_id"],
                        {
                            "chunk_sec": model["chunk_sec"],
                            "pitch_estimator": model["pitch_estimator"],
                            "boost_mode": model["boost_mode"],
                        },
                    )
                except Exception as exc:
                    warnings.append(f"Model params changed but settings failed and rollback failed: {exc}")
            raise
        return warnings

    def _live_apply(self, target: PerfState, session: SessionValues) -> tuple[bool, list[str]]:
        """Push live-safe fields to a running session; (applied, warnings)."""
        if session.get("status") != "running":
            return False, []
        values = {
            "enable_noise_suppression": target.enable_noise_suppression,
            "cleanup": target.cleanup.model_dump(),
            "output_effects": target.output_effects.model_dump(),
            "adaptive_quality": target.adaptive_quality,
        }
        try:
            self._session_live_updater(values)
            return True, []
        except Exception as exc:
            logger.warning("perf profiles: live apply failed: %s", exc)
            return False, [f"Live update failed ({exc}); restart conversion to apply everything."]

    def post_apply(self, profile_id: str) -> dict[str, Any]:
        with self._lock:
            preview = self._preview(profile_id)  # 404s on unknown profile
            current, model, default_chunk, _catalog = self._current()
            target = PerfState.model_validate(preview["target"])
            previous = PerfSnapshot(
                state=current,
                model_id=model["model_id"] if model else None,
                default_chunk_sec=default_chunk,
            )
            warnings = list(preview["warnings"])
            warnings += self._persist(target, model, default_chunk_sec=target.chunk_sec)
            self._save_state(
                PerfProfileState(
                    active_profile=profile_id,  # type: ignore[arg-type]
                    applied_at=datetime.now(UTC).isoformat(),
                    previous=previous,
                )
            )
            session = self._session_provider()
            live_applied, live_warnings = self._live_apply(target, session)
            warnings += live_warnings
            locked = preview["restart_fields"]
            return {
                "applied": profile_id,
                "diff": preview["diff"],
                "changed_fields": preview["changed_fields"],
                "warnings": warnings,
                "can_undo": True,
                "active_profile": profile_id,
                "live_applied": live_applied,
                "live_fields": preview["live_fields"] if live_applied else [],
                "restart_required": bool(locked) or bool(live_warnings),
                "restart_fields": locked,
                "session_status": session.get("status", "stopped"),
            }

    def post_undo(self) -> dict[str, Any]:
        with self._lock:
            state = self._load_state()
            if state.previous is None:
                raise DomainApiError(409, "nothing_to_undo", "No performance profile snapshot to undo.")
            snapshot = state.previous
            target = snapshot.state
            model = self._model_provider(snapshot.model_id) if snapshot.model_id else None
            warnings: list[str] = []
            if snapshot.model_id and model is None:
                warnings.append(
                    "The model the profile was applied to is no longer available; only global settings were restored."
                )
            # Restore model params only if that model is still the selected
            # one reachable through the provider; settings always restore.
            try:
                warnings += self._persist(target, model, default_chunk_sec=snapshot.default_chunk_sec)
            except Exception as exc:
                if model is None:
                    raise
                warnings.append(f"Model params could not be restored ({exc}); settings restored only.")
                self._persist(target, None, default_chunk_sec=snapshot.default_chunk_sec)
            self._save_state(PerfProfileState())
            session = self._session_provider()
            live_applied, live_warnings = self._live_apply(target, session)
            warnings += live_warnings
            locked = (
                locked_changes_vs_session(target, session.get("snapshot")) if session.get("status") == "running" else []
            )
            return {
                "restored": target.model_dump(),
                "warnings": warnings,
                "can_undo": False,
                "active_profile": None,
                "live_applied": live_applied,
                "restart_required": bool(locked) or bool(live_warnings),
                "restart_fields": locked,
                "session_status": session.get("status", "stopped"),
            }
