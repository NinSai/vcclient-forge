"""One-click OBS stream setup endpoints (batch6 feature 13, additive).

Parent wiring (vcserver_rest_api.py, next to RestAPIDomain):
    from vcclient.server.vcserver_rest_api_stream import RestAPIStream
    app_fastapi.include_router(RestAPIStream().router)
Frontend wiring: mount StreamSetupPanel.svelte in a LazyPanel (Controls).

Endpoints:
    GET  /api/domain/stream-setup/status[?probe=true]
         OBS settings summary (never the password), detected virtual cable,
         namespaced source names, last apply/backup. probe=true also tries
         one short OBS connection and reports connected/error.
    POST /api/domain/stream-setup/preview  {options} dry-run action list
    POST /api/domain/stream-setup/apply    {options} backup, then create/
         configure scene+sources (idempotent, own names only)
    POST /api/domain/stream-setup/undo     {scene_name?} remove own sources

Everything is an explicit user action: nothing runs on startup or during
conversion, and OBS being closed only yields a 503 with instructions.
The OBS automation ``enabled`` flag gates automatic scene/mute hooks, not
these manual endpoints. Connection host/port/password come from the
existing OBS settings (Scenes panel); the password is never returned.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from pydantic import BaseModel

from vcclient.domain import obs as _obs
from vcclient.domain import stream_setup
from vcclient.domain.stream_setup import ObsSessionClient, StreamSetupError, StreamSetupOptions
from vcclient.domain.wizard_routing import cable_mic_name, detect_virtual_cable
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiError, DomainApiRoute
from vcclient.voice_changer import voice_changer_const
from vcclient.voice_changer.settings_manager import get_settings


def _backup_dir() -> Path:
    # Derived at call time so tests isolating ConfigFile stay isolated.
    return Path(voice_changer_const.ConfigFile).parent / "obs-stream-backups"


def _output_devices() -> tuple[list[dict], str | None]:
    """Cached PortAudio outputs; empty + warning instead of raising."""
    try:
        from vcclient.voice_changer.audio_device_manager import get_audio_output_devices

        return [d.model_dump() for d in get_audio_output_devices()], None
    except Exception as exc:
        logger.warning("stream setup: audio devices unavailable: %s", exc)
        return [], f"Audio devices unavailable: {exc}"


def _client() -> ObsSessionClient:
    settings, _etag = get_settings()
    return ObsSessionClient(settings.obs, _obs.load_password())


def _raise_mapped(exc: StreamSetupError) -> None:
    status = 503 if exc.code in ("obs_unavailable", "obs_auth") else 422
    if exc.code == "backup_failed":
        status = 500
    raise DomainApiError(status, exc.code, str(exc)) from exc


class StreamSetupRequest(BaseModel):
    options: StreamSetupOptions = StreamSetupOptions()


class StreamUndoRequest(BaseModel):
    scene_name: str = stream_setup.DEFAULT_SCENE_NAME


class RestAPIStream:
    """Manual OBS stream setup; no conversion/session side effects."""

    def __init__(self) -> None:
        self.router = APIRouter(route_class=DomainApiRoute)
        r = self.router
        r.add_api_route("/api/domain/stream-setup/status", self.get_status, methods=["GET"])
        r.add_api_route("/api/domain/stream-setup/preview", self.post_preview, methods=["POST"])
        r.add_api_route("/api/domain/stream-setup/apply", self.post_apply, methods=["POST"])
        r.add_api_route("/api/domain/stream-setup/undo", self.post_undo, methods=["POST"])

    def get_status(self, probe: bool = False) -> dict:
        settings, _etag = get_settings()
        outputs, device_warning = _output_devices()
        cable = detect_virtual_cable(outputs)
        out: dict = {
            "obs": {
                "enabled": settings.obs.enabled,
                "host": settings.obs.host,
                "port": settings.obs.port,
                "has_password": bool(_obs.load_password()),
            },
            "virtual_cable": cable,
            "cable_mic_name": cable_mic_name(cable) if cable else None,
            "device_warning": device_warning,
            **stream_setup.status_snapshot(_backup_dir()),
            "connected": None,
            "connection_error": None,
        }
        if probe:
            try:
                with _client().connect() as conn:
                    state = stream_setup.read_obs_state(conn)
                out["connected"] = True
                out["scenes"] = state["scenes"]
                out["current_program_scene"] = state["current_program_scene"]
            except StreamSetupError as exc:
                out["connected"] = False
                out["connection_error"] = str(exc)
        return out

    def post_preview(self, payload: StreamSetupRequest) -> dict:
        outputs, _warning = _output_devices()
        try:
            return stream_setup.preview(_client(), payload.options, outputs)
        except StreamSetupError as exc:
            _raise_mapped(exc)
            raise  # unreachable; keeps type checkers honest

    def post_apply(self, payload: StreamSetupRequest) -> dict:
        outputs, _warning = _output_devices()
        try:
            return stream_setup.apply(_client(), payload.options, backup_dir=_backup_dir(), output_devices=outputs)
        except StreamSetupError as exc:
            _raise_mapped(exc)
            raise

    def post_undo(self, payload: StreamUndoRequest) -> dict:
        try:
            return stream_setup.undo(_client(), backup_dir=_backup_dir(), scene_name=payload.scene_name)
        except StreamSetupError as exc:
            _raise_mapped(exc)
            raise
