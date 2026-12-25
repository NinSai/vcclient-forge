"""VST3 plugin hosting API (feature 12). Default off; plugin runs only in
the isolated worker (domain/vst_host.py), never in this process.

Parent wiring (one line in vcserver_rest_api.py):
    from vcclient.server.vcserver_rest_api_vst import RestAPIVst
    app_fastapi.include_router(RestAPIVst().router)
Plus main.py ``--vst-worker`` dispatch and the convert-loop hook — see
domain/vst_host.py module docstring. ``live_in_pipeline`` is introspected
(SessionSnapshot ``vst`` field), so until that hook lands the API says
settings/host are ready but not yet in the audio path. Settings persist
in a sidecar JSON next to the settings file (anonymizer precedent).
"""

from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path

from fastapi import APIRouter
from pydantic import BaseModel, Field

from vcclient.domain.engines import discover_plugins
from vcclient.domain.vst_host import VstHost, VstSettings, pedalboard_available
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiError, DomainApiRoute
from vcclient.voice_changer import voice_changer_const

_lock = threading.RLock()
_host = VstHost()


def get_vst_host() -> VstHost:
    """The shared host the convert loop should call ``process`` on."""
    return _host


class _State(BaseModel):
    vst: VstSettings = Field(default_factory=VstSettings)


class _LoadRequest(BaseModel):
    plugin_path: str
    sample_rate: int = Field(default=48000, ge=8000, le=192000)


class _ParamRequest(BaseModel):
    name: str
    value: float | bool | str


def _sidecar() -> Path:
    return Path(voice_changer_const.ConfigFile).with_name("vst.json")


def _load_state() -> VstSettings:
    with _lock:
        path = _sidecar()
        if path.exists():
            try:
                return _State.model_validate(json.loads(path.read_text(encoding="utf-8"))).vst
            except Exception as exc:
                logger.warning("vst sidecar unreadable, using defaults: %s", exc)
        return VstSettings()


def _save_state(settings: VstSettings) -> None:
    with _lock:
        path = _sidecar()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(_State(vst=settings).model_dump_json(indent=4), encoding="utf-8")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _live_in_pipeline() -> bool:
    try:
        from vcclient.voice_changer.session_manager.data_types import SessionSnapshot

        return "vst" in SessionSnapshot.model_fields
    except Exception:
        return False


def _payload() -> dict:
    settings = _load_state()
    status = _host.status
    return {
        "settings": settings.model_dump(),
        "status": status.model_dump(),
        "pedalboard_available": pedalboard_available(),
        "live_in_pipeline": _live_in_pipeline(),
        "persistence": "sidecar",
        "note": (
            "Plugin runs in an isolated worker process; a crash or hang bypasses it "
            "and conversion continues. Declared latency is the measured round trip; "
            "pedalboard does not report plugin-internal (lookahead) latency."
        ),
    }


class RestAPIVst:
    """Endpoints under /api/domain/vst."""

    def __init__(self) -> None:
        self.router = APIRouter(route_class=DomainApiRoute)
        r = self.router.add_api_route
        r("/api/domain/vst", self.get_vst, methods=["GET"])
        r("/api/domain/vst/plugins", self.get_plugins, methods=["GET"])
        r("/api/domain/vst/settings", self.put_settings, methods=["PUT"])
        r("/api/domain/vst/load", self.post_load, methods=["POST"])
        r("/api/domain/vst/unload", self.post_unload, methods=["POST"])
        r("/api/domain/vst/param", self.post_param, methods=["POST"])

    def get_vst(self) -> dict:
        return _payload()

    def get_plugins(self) -> dict:
        """Picker source: existing discovery, VST3 only (CLAP cannot be hosted)."""
        plugins = [p.model_dump() for p in discover_plugins() if p.format == "vst3"]
        return {"plugins": plugins, "pedalboard_available": pedalboard_available()}

    def put_settings(self, payload: VstSettings) -> dict:
        _save_state(payload)
        _host.settings.params = dict(payload.params)
        _host.set_enabled(payload.enabled)
        if payload.enabled and payload.plugin_path and _host.status.plugin_path != payload.plugin_path:
            _host.load(payload.plugin_path, payload.sample_rate)
        elif not payload.enabled:
            _host.unload()
        return _payload()

    def post_load(self, payload: _LoadRequest) -> dict:
        if not payload.plugin_path.strip():
            raise DomainApiError(422, "validation_error", "plugin_path is required.")
        settings = _load_state()
        settings.plugin_path = payload.plugin_path
        settings.sample_rate = payload.sample_rate
        settings.enabled = True
        _save_state(settings)
        _host.settings.params = dict(settings.params)
        _host.set_enabled(True)
        _host.load(payload.plugin_path, payload.sample_rate)
        return _payload()

    def post_unload(self) -> dict:
        settings = _load_state()
        settings.enabled = False
        _save_state(settings)
        _host.set_enabled(False)
        _host.unload()
        return _payload()

    def post_param(self, payload: _ParamRequest) -> dict:
        settings = _load_state()
        settings.params[payload.name] = payload.value
        _save_state(settings)
        _host.set_param(payload.name, payload.value)
        return _payload()
