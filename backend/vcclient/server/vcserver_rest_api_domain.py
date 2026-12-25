from __future__ import annotations

from fastapi import APIRouter, File, Form, UploadFile
from pydantic import BaseModel

from vcclient.domain import (
    AutoTuneProposal,
    CalibrationResult,
    LatencyBudget,
    LatencyTarget,
    analyze,
    autotune,
    compute_latency_budget,
    decode_wav,
    percentile,
)
from vcclient.server.api_common import DomainApiError, DomainApiRoute
from vcclient.voice_changer.session_manager import get_active_snapshot
from vcclient.voice_changer.settings_manager import get_settings
from vcclient.voice_changer.voice_change_manager.voice_changer import VoiceChanger

_MAX_CALIBRATION_BYTES = 32 * 1024 * 1024


class AutoTuneRequest(BaseModel):
    target: LatencyTarget = "conversational"


def _perf() -> tuple[float | None, float | None]:
    vc = VoiceChanger.peek_instance()
    times = list(getattr(vc, "conversion_times_ms", []) or []) if vc is not None else []
    return percentile(times, 50), percentile(times, 99)


def _current_chunk_extra() -> tuple[float, float, float]:
    snapshot = get_active_snapshot()
    if snapshot is not None:
        return snapshot.chunk_sec, snapshot.extra_frame_sec, snapshot.output_effects.declared_latency_ms
    settings, _etag = get_settings()
    return settings.default_chunk_sec or 0.5, settings.extra_frame_sec, settings.output_effects.declared_latency_ms


class RestAPIDomain:
    """Domain API: latency budget, auto-tune proposal, calibration suggestions."""

    def __init__(self) -> None:
        self.router = APIRouter(route_class=DomainApiRoute)
        self.router.add_api_route("/api/domain/latency-budget", self.get_latency_budget, methods=["GET"])
        self.router.add_api_route("/api/domain/autotune", self.post_autotune, methods=["POST"])
        self.router.add_api_route("/api/domain/calibration", self.post_calibration, methods=["POST"])
        self.router.add_api_route("/api/domain/adaptive-chunk", self.get_adaptive_chunk, methods=["GET"])
        self.router.add_api_route("/api/domain/adaptive-chunk/apply", self.post_adaptive_chunk_apply, methods=["POST"])
        self.router.add_api_route("/api/domain/adaptive-chunk/manual", self.post_adaptive_chunk_manual, methods=["POST"])
        self.router.add_api_route("/api/domain/error-fix", self.post_error_fix, methods=["POST"])
        _register_phase3(self.router)
        _register_phase4(self.router)
        _register_voice_models(self.router)
        try:
            refresh_hotkeys()
        except Exception:  # hotkeys must never block server startup
            pass

    def get_adaptive_chunk(self) -> dict:
        from vcclient.voice_changer.session_manager.session_manager import adaptive_chunk_status

        return adaptive_chunk_status()

    def post_adaptive_chunk_apply(self) -> dict:
        """Apply pending adaptive chunk step by restarting the session."""
        from vcclient.voice_changer.session_manager import get_session_state
        from vcclient.voice_changer.session_manager.session_manager import consume_adaptive_chunk_pending

        pending = consume_adaptive_chunk_pending()
        if not pending:
            return {"applied": False, "reason": "no pending adjustment"}
        state, _etag = get_session_state()
        if state.snapshot is None or state.status != "running":
            return {"applied": False, "reason": "session not running", "pending": pending}
        snapshot = state.snapshot.model_copy(update={"chunk_sec": pending["chunk_sec"]})
        result = apply_snapshot(snapshot)
        return {"applied": True, "chunk_sec": pending["chunk_sec"], "reason": pending["reason"], **result}

    def post_adaptive_chunk_manual(self) -> dict:
        from vcclient.voice_changer.session_manager.session_manager import adaptive_chunk_status, note_manual_chunk_change

        note_manual_chunk_change()
        return adaptive_chunk_status()

    def post_error_fix(self, payload: dict) -> dict:
        from vcclient.domain.error_fixes import classify_error

        return {"fix": classify_error(payload.get("code"), payload.get("message"))}

    def get_latency_budget(self) -> LatencyBudget:
        chunk, extra, effects_ms = _current_chunk_extra()
        p50, p99 = _perf()
        return compute_latency_budget(
            chunk_sec=chunk,
            extra_frame_sec=extra,
            processing_p50_ms=round(p50, 1) if p50 is not None else None,
            processing_p99_ms=round(p99, 1) if p99 is not None else None,
            effects_ms=effects_ms,
        )

    def post_autotune(self, payload: AutoTuneRequest) -> AutoTuneProposal:
        chunk, extra, effects_ms = _current_chunk_extra()
        _p50, p99 = _perf()
        return autotune(
            target=payload.target,
            processing_p99_ms=p99,
            current_chunk_sec=chunk,
            current_extra_sec=extra,
            effects_ms=effects_ms,
        )

    async def post_calibration(
        self,
        audio_file: UploadFile = File(...),
        target_f0_hz: float | None = Form(None),
    ) -> CalibrationResult:
        data = await audio_file.read(_MAX_CALIBRATION_BYTES + 1)
        if len(data) > _MAX_CALIBRATION_BYTES:
            raise DomainApiError(413, "too_large", "Calibration audio exceeds 32 MiB.")
        try:
            samples, sample_rate = decode_wav(data)
            return analyze(samples, sample_rate, target_f0_hz=target_f0_hz)
        except Exception as exc:
            raise DomainApiError(422, "validation_error", f"Could not analyze audio: {exc}") from exc


# --- Phase 3: scenes, hotkeys, OBS, model tags ------------------------------
# Imported here to keep the Phase 1/2 section above untouched.
import copy as _copy  # noqa: E402

from vcclient.domain import obs as _obs  # noqa: E402
from vcclient.domain.hotkeys import HotkeyManager  # noqa: E402
from vcclient.domain.scenes import (  # noqa: E402
    HotkeyBinding,
    ModelMeta,
    ObsSettings,
    Scene,
    hotkey_conflicts,
)
from vcclient.logger import logger as _logger  # noqa: E402
from vcclient.voice_changer.session_manager import (  # noqa: E402
    LOCKED_SESSION_FIELDS,
    SessionSnapshot,
    delete_session,
    get_session_state,
    put_session,
)
from vcclient.voice_changer.settings_manager import mutate_settings  # noqa: E402

_last_snapshot: SessionSnapshot | None = None


def _obs_notify(requests: list[dict]) -> None:
    settings, _etag = get_settings()
    _obs.fire_and_forget(settings.obs, _obs.load_password(), requests)


def obs_conversion_started() -> None:
    """Opt-in OBS automation on conversion start; never blocks/raises."""
    try:
        settings, _etag = get_settings()
        cfg = settings.obs
        if not cfg.enabled or not cfg.input_name:
            return
        requests = []
        if cfg.unmute_on_start:
            requests.append(_obs.input_mute_request(cfg.input_name, False))
        if cfg.volume_db_on_start is not None:
            requests.append(_obs.input_volume_request(cfg.input_name, cfg.volume_db_on_start))
        _obs.fire_and_forget(cfg, _obs.load_password(), requests)
    except Exception as exc:
        _logger.warning("OBS start automation skipped: %s", exc)


def obs_conversion_stopped() -> None:
    try:
        settings, _etag = get_settings()
        cfg = settings.obs
        if cfg.enabled and cfg.mute_on_stop and cfg.input_name:
            _obs.fire_and_forget(cfg, _obs.load_password(), [_obs.input_mute_request(cfg.input_name, True)])
    except Exception as exc:
        _logger.warning("OBS stop automation skipped: %s", exc)


def apply_snapshot(snapshot: SessionSnapshot) -> dict:
    """Apply a snapshot honestly: live-update if possible, else restart."""
    global _last_snapshot
    state, _etag = get_session_state()
    restarted = False
    if state.status == "running" and state.snapshot is not None:
        locked_changed = any(
            getattr(snapshot, field) != getattr(state.snapshot, field) for field in LOCKED_SESSION_FIELDS
        )
        if locked_changed:
            delete_session()
            obs_conversion_stopped()
            restarted = True
    new_state, _etag2, code = put_session(snapshot)
    _last_snapshot = snapshot
    if code == 202 or restarted:
        obs_conversion_started()
    mutate_settings(lambda s: setattr(s, "model_id", snapshot.model_id))
    return {"status": new_state.status, "restarted": restarted, "model_id": snapshot.model_id}


def apply_scene(scene: Scene) -> dict:
    try:
        snapshot = SessionSnapshot.model_validate(scene.snapshot)
    except Exception as exc:
        raise DomainApiError(422, "validation_error", f"Scene snapshot is invalid: {exc}") from exc
    result = apply_snapshot(snapshot)
    result["scene_id"] = scene.id
    result["scene_name"] = scene.name
    if scene.obs_scene:
        _obs_notify([_obs.scene_request(scene.obs_scene)])
        result["obs_scene"] = scene.obs_scene
    return result


def _dispatch_hotkey(action: str) -> None:
    from vcclient.server.vcserver_rest_api_cast import dispatch_cast_action

    if dispatch_cast_action(action):
        return
    settings, _etag = get_settings()
    if action.startswith("scene:"):
        scene = next((s for s in settings.scenes if s.id == action[6:]), None)
        if scene is not None:
            apply_scene(scene)
        return
    state, _etag2 = get_session_state()
    if action == "toggle_conversion":
        if state.status == "running":
            delete_session()
            obs_conversion_stopped()
        elif _last_snapshot is not None:
            apply_snapshot(_last_snapshot)
        elif settings.scenes:
            apply_scene(settings.scenes[0])
        else:
            _logger.warning("hotkey toggle_conversion: nothing to start (no scene applied yet)")
    elif action == "toggle_passthrough" and state.snapshot is not None:
        put_session(state.snapshot.model_copy(update={"pass_through": not state.snapshot.pass_through}))
    elif action in ("next_voice", "prev_voice") and state.snapshot is not None:
        from vcclient.voice_changer.model_catalog.model_catalog_manager import list_models

        ids = [m.id for m in list_models()]
        if not ids:
            return
        step = 1 if action == "next_voice" else -1
        index = ids.index(state.snapshot.model_id) if state.snapshot.model_id in ids else -step
        apply_snapshot(state.snapshot.model_copy(update={"model_id": ids[(index + step) % len(ids)]}))


_hotkey_manager = HotkeyManager(_dispatch_hotkey)


def refresh_hotkeys() -> dict:
    settings, _etag = get_settings()
    bindings = [(s.hotkey, f"scene:{s.id}") for s in settings.scenes if s.hotkey]
    bindings += [(b.hotkey, b.action) for b in settings.hotkey_bindings]
    from vcclient.server.vcserver_rest_api_cast import cast_hotkey_bindings

    bindings += cast_hotkey_bindings()
    return _hotkey_manager.apply(bindings)


class SceneCreate(BaseModel):
    name: str
    snapshot: dict | None = None  # omit to capture the active session
    hotkey: str | None = None
    obs_scene: str | None = None


class ScenePatch(BaseModel):
    name: str | None = None
    hotkey: str | None = None
    obs_scene: str | None = None
    snapshot: dict | None = None


class ObsConfigUpdate(BaseModel):
    settings: ObsSettings
    password: str | None = None  # write-only; omit to keep, "" to clear


def _find_scene(settings, scene_id: str) -> Scene:
    scene = next((s for s in settings.scenes if s.id == scene_id), None)
    if scene is None:
        raise DomainApiError(404, "not_found", f"Scene {scene_id} not found.")
    return scene


def _register_phase3(router: APIRouter) -> None:
    router.add_api_route("/api/domain/scenes", list_scenes, methods=["GET"])
    router.add_api_route("/api/domain/scenes", create_scene, methods=["POST"], status_code=201)
    router.add_api_route("/api/domain/scenes/{scene_id}", patch_scene, methods=["PATCH"])
    router.add_api_route("/api/domain/scenes/{scene_id}", delete_scene, methods=["DELETE"])
    router.add_api_route("/api/domain/scenes/{scene_id}/apply", apply_scene_endpoint, methods=["POST"])
    router.add_api_route("/api/domain/scenes/{scene_id}/duplicate", duplicate_scene, methods=["POST"], status_code=201)
    router.add_api_route("/api/domain/hotkeys", get_hotkeys, methods=["GET"])
    router.add_api_route("/api/domain/hotkeys", put_hotkeys, methods=["PUT"])
    router.add_api_route("/api/domain/obs", get_obs, methods=["GET"])
    router.add_api_route("/api/domain/obs", put_obs, methods=["PUT"])
    router.add_api_route("/api/domain/obs/test", test_obs, methods=["POST"])
    router.add_api_route("/api/domain/model-meta", get_model_meta, methods=["GET"])
    router.add_api_route("/api/domain/model-meta/{model_id}", put_model_meta, methods=["PUT"])


def list_scenes() -> dict:
    settings, _etag = get_settings()
    return {
        "scenes": [s.model_dump() for s in settings.scenes],
        "conflicts": hotkey_conflicts(settings.scenes, settings.hotkey_bindings),
    }


def create_scene(payload: SceneCreate) -> Scene:
    snapshot = payload.snapshot
    if snapshot is None:
        active = get_active_snapshot()
        if active is None:
            raise DomainApiError(409, "conflict", "No active session to capture; start conversion or send a snapshot.")
        snapshot = active.model_dump()
    SessionSnapshot.model_validate(snapshot)  # validate before persisting
    scene = Scene(name=payload.name, snapshot=snapshot, hotkey=payload.hotkey, obs_scene=payload.obs_scene)
    mutate_settings(lambda s: s.scenes.append(scene))
    refresh_hotkeys()
    return scene


def patch_scene(scene_id: str, payload: ScenePatch) -> Scene:
    if payload.snapshot is not None:
        SessionSnapshot.model_validate(payload.snapshot)

    def _mutate(settings) -> None:
        scene = _find_scene(settings, scene_id)
        updates = payload.model_dump(exclude_unset=True)
        settings.scenes[settings.scenes.index(scene)] = Scene.model_validate({**scene.model_dump(), **updates})

    settings = mutate_settings(_mutate)
    refresh_hotkeys()
    return _find_scene(settings, scene_id)


def delete_scene(scene_id: str) -> dict:
    def _mutate(settings) -> None:
        settings.scenes.remove(_find_scene(settings, scene_id))

    mutate_settings(_mutate)
    refresh_hotkeys()
    return {"deleted": scene_id}


def duplicate_scene(scene_id: str) -> Scene:
    settings, _etag = get_settings()
    original = _find_scene(settings, scene_id)
    clone = Scene(
        name=f"{original.name} copy",
        snapshot=_copy.deepcopy(original.snapshot),
        hotkey=None,
        obs_scene=original.obs_scene,
    )
    mutate_settings(lambda s: s.scenes.append(clone))
    return clone


def apply_scene_endpoint(scene_id: str) -> dict:
    settings, _etag = get_settings()
    return apply_scene(_find_scene(settings, scene_id))


def get_hotkeys() -> dict:
    settings, _etag = get_settings()
    return {
        "bindings": [b.model_dump() for b in settings.hotkey_bindings],
        "conflicts": hotkey_conflicts(settings.scenes, settings.hotkey_bindings),
        "status": _hotkey_manager.status,
    }


def put_hotkeys(payload: list[HotkeyBinding]) -> dict:
    mutate_settings(lambda s: setattr(s, "hotkey_bindings", payload))
    return {"bindings": [b.model_dump() for b in payload], "status": refresh_hotkeys()}


def get_obs() -> dict:
    settings, _etag = get_settings()
    return {"settings": settings.obs.model_dump(), "has_password": bool(_obs.load_password())}


def put_obs(payload: ObsConfigUpdate) -> dict:
    mutate_settings(lambda s: setattr(s, "obs", payload.settings))
    if payload.password is not None:
        _obs.save_password(payload.password)
    return get_obs()


def test_obs() -> dict:
    settings, _etag = get_settings()
    try:
        results = _obs.run_requests(
            settings.obs,
            _obs.load_password(),
            [_obs.build_request("GetVersion", "test"), _obs.build_request("GetSceneList", "scenes")],
        )
        return {"ok": True, "results": results}
    except _obs.ObsError as exc:
        from vcclient.domain.error_fixes import notify_error

        notify_error("OBS disconnected", f"OBS connection failed: {exc}", code="obs_disconnected")
        return {"ok": False, "error": str(exc)}


def get_model_meta() -> dict:
    settings, _etag = get_settings()
    return {model_id: meta.model_dump() for model_id, meta in settings.model_meta.items()}


def put_model_meta(model_id: str, payload: ModelMeta) -> ModelMeta:
    mutate_settings(lambda s: s.model_meta.__setitem__(model_id, payload))
    return payload


# --- Phase 4: engines, recovery, export/import, plugins, telemetry ----------
import threading as _threading  # noqa: E402

from vcclient.domain import engines as _eng  # noqa: E402

_recovery_event: dict | None = None
_recovery_thread_started = False


def _backends() -> list[str]:
    try:
        from vcclient.device import get_device_catalog

        return sorted({d.provider for d in get_device_catalog()})
    except Exception:
        return ["cpu"]


def _recovery_tick() -> dict | None:
    """One device-loss check; returns event dict if recovery acted. Never raises."""
    global _recovery_event
    try:
        settings, _etag = get_settings()
        state, _etag2 = get_session_state()
        if state.status != "running" or state.snapshot is None:
            return None
        from vcclient.voice_changer.audio_device_manager import reload_audio_devices

        inputs, outputs = reload_audio_devices()
        snap = state.snapshot
        decision = _eng.device_loss_decision(
            running=True,
            enabled=settings.device_recovery_enabled,
            wanted={
                "input": snap.audio_input_device_index,
                "output": snap.audio_output_device_index,
                "monitor": snap.audio_monitor_device_index,
            },
            input_indices={d.index for d in inputs},
            output_indices={d.index for d in outputs},
        )
        if decision.action != "fallback_default":
            return None
        updates = {f"audio_{role}_device_index": -1 for role in decision.lost_roles}
        apply_snapshot(snap.model_copy(update=updates))
        _recovery_event = {"lost_roles": decision.lost_roles, "detail": decision.detail}
        _logger.warning("device recovery: %s", decision.detail)
        return _recovery_event
    except Exception as exc:  # recovery must never crash conversion
        _logger.warning("device recovery check skipped: %s", exc)
        return None


def _start_recovery_watcher() -> None:
    global _recovery_thread_started
    if _recovery_thread_started:
        return
    _recovery_thread_started = True

    def _loop() -> None:
        import time as _time

        while True:
            _time.sleep(5.0)
            _recovery_tick()

    _threading.Thread(target=_loop, name="device-recovery", daemon=True).start()


class EngineValidateRequest(BaseModel):
    path: str


class ImportRequest(BaseModel):
    payload: dict
    dry_run: bool = True


def _register_phase4(router: APIRouter) -> None:
    router.add_api_route("/api/domain/engines", list_engines, methods=["GET"])
    router.add_api_route("/api/domain/engines/{engine_id}/validate", validate_engine, methods=["POST"])
    router.add_api_route("/api/domain/recovery", get_recovery, methods=["GET"])
    router.add_api_route("/api/domain/settings/export", export_settings, methods=["GET"])
    router.add_api_route("/api/domain/settings/import", import_settings, methods=["POST"])
    router.add_api_route("/api/domain/plugins", list_plugins, methods=["GET"])
    router.add_api_route("/api/domain/telemetry", get_telemetry, methods=["GET"])
    _start_recovery_watcher()


def list_engines() -> dict:
    return {"engines": [e.model_dump() for e in _eng.engine_registry(_backends())]}


def validate_engine(engine_id: str, payload: EngineValidateRequest) -> dict:
    try:
        return _eng.validate_onnx_slot(engine_id, payload.path).model_dump()
    except ValueError as exc:
        raise DomainApiError(404, "not_found", str(exc)) from exc


def get_recovery() -> dict:
    settings, _etag = get_settings()
    return {"enabled": settings.device_recovery_enabled, "last_event": _recovery_event}


def export_settings() -> dict:
    settings, _etag = get_settings()
    return _eng.build_export(settings.model_dump())


def import_settings(payload: ImportRequest) -> dict:
    settings, _etag = get_settings()
    try:
        plan = _eng.plan_import(payload.payload, settings.model_dump())
    except ValueError as exc:
        raise DomainApiError(422, "validation_error", str(exc)) from exc
    summary = {k: plan[k] for k in ("schema_version", "changes", "unknown_keys_ignored", "scene_count")}
    if payload.dry_run:
        return {"dry_run": True, **summary}
    incoming = plan["settings"]

    def _mutate(s) -> None:
        for key, value in incoming.items():
            setattr(s, key, value)

    # Validate through the settings model before persisting anything.
    merged = settings.model_dump()
    merged.update(incoming)
    type(settings).model_validate(merged)
    mutate_settings(_mutate)
    refresh_hotkeys()
    return {"dry_run": False, "applied": True, **summary}


def list_plugins() -> dict:
    return {
        "plugins": [p.model_dump() for p in _eng.discover_plugins()],
        "hosting": "discovery-only; plugin binaries are never loaded",
    }


def get_telemetry() -> dict:
    settings, _etag = get_settings()
    if not settings.telemetry_enabled:
        return {"enabled": False, "note": "Telemetry is opt-in and local-only; enable it in settings."}
    vc = VoiceChanger.peek_instance()
    times = list(getattr(vc, "conversion_times_ms", []) or []) if vc is not None else []
    chunk, _extra, _fx = _current_chunk_extra()
    return {
        "enabled": True,
        "endpoint_configured": bool(settings.telemetry_endpoint),
        "aggregate": _eng.aggregate_telemetry(times, backend=",".join(_backends()), chunk_sec=chunk),
    }


# --- voice-models.com search + downloader -----------------------------------
import uuid as _uuid  # noqa: E402

from vcclient.domain import voice_models as _vm  # noqa: E402

_install_jobs: dict[str, dict] = {}


class VoiceModelInstallRequest(BaseModel):
    download_url: str
    name: str
    rights_confirmed: bool = False
    page_url: str | None = None
    tags: list[str] = []


def _register_voice_models(router: APIRouter) -> None:
    router.add_api_route("/api/domain/voice-models/search", search_voice_models_endpoint, methods=["GET"])
    router.add_api_route(
        "/api/domain/voice-models/install", install_voice_model_endpoint, methods=["POST"], status_code=202
    )
    router.add_api_route("/api/domain/voice-models/install/{job_id}", install_job_endpoint, methods=["GET"])


def search_voice_models_endpoint(q: str = "", page: int = 1, mode: str = "search") -> dict:
    try:
        return _vm.search_voice_models(q, page, mode=mode).model_dump()
    except _vm.VoiceModelsError as exc:
        raise DomainApiError(exc.status, exc.code, str(exc)) from exc


def install_voice_model_endpoint(payload: VoiceModelInstallRequest) -> dict:
    if not payload.rights_confirmed:
        raise DomainApiError(
            403,
            "rights_not_confirmed",
            "Confirm you have the rights to use this voice and have checked the source terms.",
        )
    try:
        _vm.validate_download_url(payload.download_url)
    except _vm.VoiceModelsError as exc:
        raise DomainApiError(exc.status, exc.code, str(exc)) from exc
    if _vm.host_of(payload.download_url) == "drive":
        return {"status": "browser_required", "url": payload.download_url, "host": "drive"}
    job_id = _uuid.uuid4().hex
    job: dict = {"job_id": job_id, "status": "downloading", "downloaded": 0, "total": None}
    _install_jobs[job_id] = job

    def _run() -> None:
        try:
            result = _vm.install_voice_model(
                download_url=payload.download_url,
                name=payload.name,
                rights_confirmed=True,
                page_url=payload.page_url,
                tags=payload.tags,
                progress=lambda done, total: job.update(downloaded=done, total=total),
            )
            if result.get("status") == "installed":
                meta = ModelMeta(tags=result["tags"], provenance=result["provenance"])
                mutate_settings(lambda s: s.model_meta.__setitem__(result["model_id"], meta))
            job.update(result)
        except _vm.VoiceModelsError as exc:
            job.update(status="failed", error=str(exc), code=exc.code)
        except Exception as exc:  # create_model validation etc.
            job.update(status="failed", error=str(exc), code="install_failed")

    _threading.Thread(target=_run, name=f"voice-install-{job_id[:8]}", daemon=True).start()
    return job


def install_job_endpoint(job_id: str) -> dict:
    job = _install_jobs.get(job_id)
    if job is None:
        raise DomainApiError(404, "not_found", "Install job not found.")
    return job
