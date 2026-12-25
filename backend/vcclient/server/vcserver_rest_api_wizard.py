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

Apply/complete only persist user settings (via mutate_settings). If a
conversion session is running, the response sets restart_required=true:
device/chunk changes take effect on the next conversion start. Nothing here
starts/stops conversion or touches audio devices directly.
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter
from pydantic import BaseModel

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
