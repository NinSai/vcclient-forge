"""First-run wizard + per-app routing preset endpoints (additive).

Parent wiring (vcserver_rest_api.py, next to RestAPIDomain):
    from vcclient.server.vcserver_rest_api_wizard import RestAPIWizard
    app_fastapi.include_router(RestAPIWizard().router)

Endpoints:
    GET  /api/domain/wizard                     status, steps, devices, cable, current routing
    POST /api/domain/wizard/progress            {step, choices?} persist partial progress
    POST /api/domain/wizard/complete            {choices} persist devices (+routing preset), mark done
    POST /api/domain/wizard/skip                mark skipped (re-runnable later)
    POST /api/domain/wizard/reset               clear completed/skipped so it runs again
    GET  /api/domain/routing/presets            presets, detected cable, active preset, can_undo
    GET  /api/domain/routing/presets/{id}/plan  dry-run plan (no mutation)
    POST /api/domain/routing/presets/{id}/apply {monitor_device_index?, apply_chunk?}
    POST /api/domain/routing/undo               restore snapshot taken before last apply
    GET  /api/domain/vbcable/status             cable detection + setup job + pending (reboot) state
    POST /api/domain/vbcable/install            {accept_terms} download+verify+launch official setup
    POST /api/domain/vbcable/cancel             stop waiting / clear pending state
    POST /api/domain/vbcable/configure          {preset} apply routing preset once cable present
    POST /api/domain/vbcable/verify             test tone CABLE Input -> CABLE Output level check

Apply/complete only persist user settings (via mutate_settings). If a
conversion session is running, the response sets restart_required=true:
device/chunk changes take effect on the next conversion start. Nothing here
starts/stops conversion or touches audio devices directly.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime

from fastapi import APIRouter
from pydantic import BaseModel

from vcclient.domain import vbcable
from vcclient.domain.wizard_routing import (
    PRESETS,
    ROUTING_FIELDS,
    RoutingState,
    WizardChoices,
    detect_virtual_cable,
    echo_warning,
    plan_routing,
    snapshot_from_settings,
    valid_step,
    wizard_status,
)
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiError, DomainApiRoute
from vcclient.voice_changer.settings_manager import get_settings, mutate_settings


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _devices() -> tuple[list[dict], list[dict], str | None]:
    """Cached PortAudio lists; empty + warning instead of raising."""
    try:
        from vcclient.voice_changer.audio_device_manager import (
            get_audio_input_devices,
            get_audio_output_devices,
        )

        inputs = [d.model_dump() for d in get_audio_input_devices()]
        outputs = [d.model_dump() for d in get_audio_output_devices()]
        return inputs, outputs, None
    except Exception as exc:  # device cache not ready / no audio backend
        logger.warning("wizard/routing: audio devices unavailable: %s", exc)
        return [], [], f"Audio devices unavailable: {exc}"


def _model_count() -> int:
    try:
        from vcclient.voice_changer.model_catalog.model_catalog_manager import list_models

        return len(list_models())
    except Exception as exc:
        logger.warning("wizard: model list unavailable: %s", exc)
        return 0


def _session_running() -> bool:
    try:
        from vcclient.voice_changer.session_manager import get_session_state

        state, _etag = get_session_state()
        return state.status == "running"
    except Exception:
        return False


def _current_snapshot(settings) -> object:
    return snapshot_from_settings({f: getattr(settings, f) for f in ROUTING_FIELDS})


def _apply_preset(settings, preset_id: str, outputs: list[dict], *, monitor_override=None, apply_chunk=True) -> dict:
    """Mutate a settings object in place; caller persists via mutate_settings."""
    plan = plan_routing(
        preset_id,
        outputs=outputs,
        current=_current_snapshot(settings),
        monitor_override=monitor_override,
        apply_chunk=apply_chunk,
    )
    if not plan["can_apply"]:
        raise DomainApiError(409, "no_virtual_cable", plan["warnings"][0] if plan["warnings"] else "No virtual cable.")
    previous = _current_snapshot(settings)
    for field, value in plan["updates"].items():
        setattr(settings, field, value)
    settings.routing = RoutingState(active_preset=preset_id, applied_at=_now(), previous=previous)
    return plan


class WizardProgress(BaseModel):
    step: str = "welcome"
    choices: WizardChoices | None = None


class WizardComplete(BaseModel):
    choices: WizardChoices = WizardChoices()


class RoutingApply(BaseModel):
    monitor_device_index: int | None = None
    apply_chunk: bool = True


_vbcable_lock = threading.Lock()
_vbcable_job: dict = {"state": "idle", "progress": None, "message": "", "error": None, "launched_at": None}


def _vbcable_set(**kw) -> None:
    with _vbcable_lock:
        _vbcable_job.update(kw)


def _vbcable_get() -> dict:
    with _vbcable_lock:
        return dict(_vbcable_job)


def _devices_fresh() -> tuple[list[dict], list[dict], str | None]:
    """Reload PortAudio device list (new driver devices appear), cached fallback."""
    if _session_running():
        return _devices()
    try:
        from vcclient.voice_changer.audio_device_manager import reload_audio_devices

        inputs, outputs = reload_audio_devices()
        return [d.model_dump() for d in inputs], [d.model_dump() for d in outputs], None
    except Exception as exc:
        logger.warning("vbcable: device reload failed: %s", exc)
        return _devices()


class VbCableInstall(BaseModel):
    accept_terms: bool = False


class VbCableConfigure(BaseModel):
    preset: str = "discord"


class RestAPIWizard:
    """Wizard + routing presets; safe defaults, no audio/session side effects."""

    def __init__(self) -> None:
        self.router = APIRouter(route_class=DomainApiRoute)
        r = self.router
        r.add_api_route("/api/domain/wizard", self.get_wizard, methods=["GET"])
        r.add_api_route("/api/domain/wizard/progress", self.post_progress, methods=["POST"])
        r.add_api_route("/api/domain/wizard/complete", self.post_complete, methods=["POST"])
        r.add_api_route("/api/domain/wizard/skip", self.post_skip, methods=["POST"])
        r.add_api_route("/api/domain/wizard/reset", self.post_reset, methods=["POST"])
        r.add_api_route("/api/domain/routing/presets", self.get_presets, methods=["GET"])
        r.add_api_route("/api/domain/routing/presets/{preset_id}/plan", self.get_plan, methods=["GET"])
        r.add_api_route("/api/domain/routing/presets/{preset_id}/apply", self.post_apply, methods=["POST"])
        r.add_api_route("/api/domain/routing/undo", self.post_undo, methods=["POST"])
        r.add_api_route("/api/domain/vbcable/status", self.get_vbcable_status, methods=["GET"])
        r.add_api_route("/api/domain/vbcable/install", self.post_vbcable_install, methods=["POST"])
        r.add_api_route("/api/domain/vbcable/cancel", self.post_vbcable_cancel, methods=["POST"])
        r.add_api_route("/api/domain/vbcable/configure", self.post_vbcable_configure, methods=["POST"])
        r.add_api_route("/api/domain/vbcable/verify", self.post_vbcable_verify, methods=["POST"])

    # --- wizard ---------------------------------------------------------
    def get_wizard(self) -> dict:
        settings, _etag = get_settings()
        inputs, outputs, device_warning = _devices()
        model_count = _model_count()
        status = wizard_status(
            settings.wizard,
            model_count=model_count,
            has_selected_model=bool(settings.model_id),
        )
        return {
            **status,
            "model_count": model_count,
            "devices": {"inputs": inputs, "outputs": outputs},
            "device_warning": device_warning,
            "virtual_cable": detect_virtual_cable(outputs),
            "current": {
                "input_device_index": settings.audio_input_device_index,
                "output_device_index": settings.audio_output_device_index,
                "monitor_device_index": settings.audio_monitor_device_index,
                "model_id": settings.model_id,
            },
            "routing": settings.routing.model_dump(),
            "presets": [p.model_dump() for p in PRESETS.values()],
        }

    def post_progress(self, payload: WizardProgress) -> dict:
        def _mutate(settings) -> None:
            settings.wizard.last_step = valid_step(payload.step)
            if payload.choices is not None:
                settings.wizard.choices = payload.choices

        settings = mutate_settings(_mutate)
        return {"state": settings.wizard.model_dump()}

    def post_complete(self, payload: WizardComplete) -> dict:
        choices = payload.choices
        inputs, outputs, _warning = _devices()
        for role, index, devices in (
            ("input", choices.input_device_index, inputs),
            ("monitor", choices.monitor_device_index, outputs),
        ):
            if index >= 0 and devices and index not in {d.get("index") for d in devices}:
                raise DomainApiError(422, "invalid_audio_device", f"{role} device {index} is not in the device list.")
        monitor_device = next((d for d in outputs if d.get("index") == choices.monitor_device_index), None)
        warning = echo_warning(choices.listening, monitor_device)
        if warning and choices.listening == "speakers" and not choices.echo_warning_acknowledged:
            raise DomainApiError(422, "echo_warning_unacknowledged", warning)
        plan = None

        def _mutate(settings) -> None:
            nonlocal plan
            if choices.input_device_index >= 0:
                settings.audio_input_device_index = choices.input_device_index
            if choices.monitor_device_index >= 0:
                settings.audio_monitor_device_index = choices.monitor_device_index
            if choices.routing_preset:
                plan = _apply_preset(
                    settings,
                    choices.routing_preset,
                    outputs,
                    monitor_override=choices.monitor_device_index if choices.monitor_device_index >= 0 else None,
                )
            settings.wizard.choices = choices
            settings.wizard.completed = True
            settings.wizard.skipped = False
            settings.wizard.completed_at = _now()
            settings.wizard.last_step = "finish"

        settings = mutate_settings(_mutate)
        return {
            "state": settings.wizard.model_dump(),
            "routing": settings.routing.model_dump(),
            "plan": plan,
            "echo_warning": warning,
            "restart_required": _session_running(),
        }

    def post_skip(self) -> dict:
        def _mutate(settings) -> None:
            settings.wizard.skipped = True
            settings.wizard.completed = False

        return {"state": mutate_settings(_mutate).wizard.model_dump()}

    def post_reset(self) -> dict:
        def _mutate(settings) -> None:
            settings.wizard.completed = False
            settings.wizard.skipped = False
            settings.wizard.completed_at = None
            settings.wizard.last_step = "welcome"

        return {"state": mutate_settings(_mutate).wizard.model_dump()}

    # --- routing --------------------------------------------------------
    def get_presets(self) -> dict:
        settings, _etag = get_settings()
        _inputs, outputs, device_warning = _devices()
        return {
            "presets": [p.model_dump() for p in PRESETS.values()],
            "virtual_cable": detect_virtual_cable(outputs),
            "device_warning": device_warning,
            "outputs": outputs,
            "current": _current_snapshot(settings).model_dump(),
            "active_preset": settings.routing.active_preset,
            "applied_at": settings.routing.applied_at,
            "can_undo": settings.routing.previous is not None,
        }

    def get_plan(self, preset_id: str) -> dict:
        settings, _etag = get_settings()
        _inputs, outputs, _warning = _devices()
        try:
            return plan_routing(preset_id, outputs=outputs, current=_current_snapshot(settings))
        except ValueError as exc:
            raise DomainApiError(404, "not_found", str(exc)) from exc

    def post_apply(self, preset_id: str, payload: RoutingApply) -> dict:
        if preset_id not in PRESETS:
            raise DomainApiError(404, "not_found", f"Unknown routing preset: {preset_id}")
        _inputs, outputs, _warning = _devices()
        holder: dict = {}

        def _mutate(settings) -> None:
            holder["plan"] = _apply_preset(
                settings,
                preset_id,
                outputs,
                monitor_override=payload.monitor_device_index,
                apply_chunk=payload.apply_chunk,
            )

        settings = mutate_settings(_mutate)
        return {
            "applied": preset_id,
            "plan": holder["plan"],
            "routing": settings.routing.model_dump(),
            "can_undo": True,
            "restart_required": _session_running(),
        }

    def post_undo(self) -> dict:
        holder: dict = {}

        def _mutate(settings) -> None:
            previous = settings.routing.previous
            if previous is None:
                raise DomainApiError(409, "nothing_to_undo", "No routing preset snapshot to undo.")
            for field in ROUTING_FIELDS:
                setattr(settings, field, getattr(previous, field))
            holder["restored"] = previous.model_dump()
            settings.routing = RoutingState()

        settings = mutate_settings(_mutate)
        return {
            "restored": holder["restored"],
            "routing": settings.routing.model_dump(),
            "can_undo": False,
            "restart_required": _session_running(),
        }


    # --- VB-CABLE one-click setup ---------------------------------------
    def get_vbcable_status(self, refresh: bool = False) -> dict:
        job = _vbcable_get()
        # While waiting for the installer/reboot, each status poll re-detects.
        waiting = job["state"] in ("installer_launched", "waiting_for_device", "reboot_required")
        inputs, outputs, warning = _devices_fresh() if (refresh or waiting) else _devices()
        detection = vbcable.cable_devices(inputs, outputs)
        pending = vbcable.load_pending()
        if detection["installed"]:
            if waiting:
                _vbcable_set(state="installed", message="Virtual cable detected.", error=None)
                job = _vbcable_get()
            if pending:
                vbcable.clear_pending()
                pending = None
        elif waiting and job.get("launched_at") and time.time() - job["launched_at"] > 180:
            _vbcable_set(state="reboot_required",
                         message="Cable not detected yet. If setup finished, reboot Windows — VB-CABLE "
                                 "usually needs it — then reopen VCClient; setup resumes here automatically.")
            job = _vbcable_get()
        elif waiting and job["state"] == "installer_launched":
            _vbcable_set(state="waiting_for_device",
                         message="Finish the VB-CABLE setup window (Install Driver), then this page detects the cable.")
            job = _vbcable_get()
        return {
            "platform_windows": vbcable.is_windows(),
            "package": {k: vbcable.PACKAGE[k] for k in ("name", "version", "homepage", "license", "size")},
            "detection": detection,
            "job": job,
            "pending": pending,
            "device_warning": warning,
            "session_running": _session_running(),
        }

    def post_vbcable_install(self, payload: VbCableInstall) -> dict:
        if not vbcable.is_windows():
            raise DomainApiError(409, "windows_only", "VB-CABLE setup here is for Windows; on macOS install VB-CABLE from vb-audio.com/Cable.")
        if not payload.accept_terms:
            raise DomainApiError(422, "terms_not_accepted",
                                 "Confirm you accept VB-Audio's donationware terms before downloading.")
        inputs, outputs, _w = _devices()
        if vbcable.cable_devices(inputs, outputs)["installed"]:
            return {"state": "installed", "message": "A virtual cable is already installed — no download needed."}
        if _vbcable_get()["state"] in ("downloading", "extracting"):
            raise DomainApiError(409, "already_running", "VB-CABLE download already in progress.")

        def _run() -> None:
            try:
                _vbcable_set(state="downloading", progress=0, error=None,
                             message="Downloading VB-CABLE from vb-audio.com…")
                def _progress(done: int, total: int | None) -> None:
                    _vbcable_set(progress=round(100 * done / total) if total else None)
                info = vbcable.fetch_and_launch(progress=_progress)
                vbcable.save_pending("installer_launched", **info)
                _vbcable_set(state="installer_launched", progress=100, launched_at=time.time(),
                             message="Setup launched: approve the admin prompt, click Install Driver, "
                                     "then reboot if Windows asks. This page will detect the cable.")
            except vbcable.VbCableError as exc:
                _vbcable_set(state="cancelled" if exc.code == "cancelled" else "error",
                             error={"code": exc.code, "message": str(exc)}, message=str(exc))
            except Exception as exc:  # never leave the job spinning
                logger.exception("vbcable install failed")
                _vbcable_set(state="error", error={"code": "install_failed", "message": str(exc)}, message=str(exc))

        threading.Thread(target=_run, name="vbcable-setup", daemon=True).start()
        return {"state": "downloading", "message": "Downloading VB-CABLE from vb-audio.com…"}

    def post_vbcable_cancel(self) -> dict:
        job = _vbcable_get()
        if job["state"] in ("downloading", "extracting"):
            raise DomainApiError(409, "download_in_progress",
                                 "Download is finishing (1.3 MB); cancel after the setup window appears by closing it.")
        vbcable.clear_pending()
        _vbcable_set(state="idle", progress=None, error=None, message="Setup cancelled. Nothing was changed.")
        return {"state": "idle"}

    def post_vbcable_configure(self, payload: VbCableConfigure) -> dict:
        """Auto-configure routing once the cable exists (preset apply + undo)."""
        if payload.preset not in PRESETS:
            raise DomainApiError(404, "not_found", f"Unknown routing preset: {payload.preset}")
        _inputs, outputs, _w = _devices_fresh()
        holder: dict = {}
        def _mutate(settings) -> None:
            holder["plan"] = _apply_preset(settings, payload.preset, outputs)
        settings = mutate_settings(_mutate)
        vbcable.clear_pending()
        _vbcable_set(state="configured", message="Routing configured.")
        plan = holder["plan"]
        return {
            "configured": True,
            "preset": payload.preset,
            "plan": plan,
            "routing": settings.routing.model_dump(),
            "instructions": plan["instructions"],
            "restart_required": _session_running(),
        }

    def post_vbcable_verify(self) -> dict:
        if _session_running():
            raise DomainApiError(409, "session_running", "Stop conversion first, then run the cable test.")
        inputs, outputs, _w = _devices_fresh()
        detection = vbcable.cable_devices(inputs, outputs)
        cable_in, cable_out = detection["cable_input"], detection["cable_output"]
        if not cable_in or not cable_out:
            raise DomainApiError(409, "no_virtual_cable",
                                 "CABLE Input/Output pair not found yet. Finish setup and reboot if asked, then re-detect.")
        try:
            result = vbcable.verify_cable(int(cable_in["index"]), int(cable_out["index"]))
        except Exception as exc:
            raise DomainApiError(502, "verify_failed", f"Cable test failed: {exc}") from exc
        return {**result, "cable_input": cable_in, "cable_output": cable_out}
