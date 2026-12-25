"""Model warm-up + audio thread priority API (features 3 + 6).

Parent wiring (one line in ``vcserver_rest_api.py`` next to the other
domain routers)::

    from vcclient.server.vcserver_rest_api_warmup import RestAPIWarmup
    app_fastapi.include_router(RestAPIWarmup().router)

Constructing the router loads persisted settings from
``warmup_audio.json`` (beside the main config, like ``gpu_feedback.json``)
into the in-process singleton the audio threads read. It does *not* start
a warm-up by itself: the UI panel triggers one on mount (startup) and on
model/device selection, so test/server processes never load a model
unasked. ``POST /api/domain/model-warmup`` with no body warms the
persisted selection and is the startup/selection trigger.

Endpoints:
  GET    /api/domain/model-warmup            status (cold/warming/ready/…)
  POST   /api/domain/model-warmup            start/refresh warm-up (async)
  DELETE /api/domain/model-warmup            cancel + release warm pipeline
  GET    /api/domain/model-warmup/settings   WarmupAudioSettings
  PUT    /api/domain/model-warmup/settings   replace (persisted)
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from fastapi import APIRouter
from pydantic import BaseModel

from vcclient.domain.model_warmup import (
    WarmupAudioSettings,
    WarmupStatus,
    apply_warmup_audio_settings,
    get_warmup_audio_settings,
)
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiRoute
from vcclient.voice_changer import voice_changer_const


def _settings_path() -> Path:
    # Derived at call time so tests isolating ConfigFile stay isolated.
    return Path(voice_changer_const.ConfigFile).parent / "warmup_audio.json"


def _load_persisted(path: Path) -> WarmupAudioSettings:
    try:
        if path.exists():
            return WarmupAudioSettings.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except Exception as exc:
        logger.warning("warm-up/audio settings unreadable, using safe defaults: %s", exc)
    return WarmupAudioSettings()


class WarmupRequest(BaseModel):
    model_id: str | None = None  # default: persisted selection
    compute_device_id: int | None = None  # default: persisted device


class RestAPIWarmup:
    """Warm-up status/trigger + settings endpoints."""

    def __init__(self, *, settings_path: Path | None = None, load_persisted: bool = True) -> None:
        self._path = settings_path or _settings_path()
        self._save_lock = threading.Lock()
        if load_persisted:
            apply_warmup_audio_settings(_load_persisted(self._path))

        self.router = APIRouter(route_class=DomainApiRoute)
        self.router.add_api_route("/api/domain/model-warmup", self.get_status, methods=["GET"])
        self.router.add_api_route("/api/domain/model-warmup", self.post_warmup, methods=["POST"])
        self.router.add_api_route("/api/domain/model-warmup", self.delete_warmup, methods=["DELETE"])
        self.router.add_api_route("/api/domain/model-warmup/settings", self.get_settings, methods=["GET"])
        self.router.add_api_route("/api/domain/model-warmup/settings", self.put_settings, methods=["PUT"])

    # -- endpoints ---------------------------------------------------------

    def get_status(self) -> WarmupStatus:
        from vcclient.voice_changer.session_manager.session_manager import get_warmup_status

        return get_warmup_status()

    def post_warmup(self, payload: WarmupRequest | None = None) -> WarmupStatus:
        from vcclient.voice_changer.session_manager.session_manager import request_model_warmup

        payload = payload or WarmupRequest()
        return request_model_warmup(model_id=payload.model_id, compute_device_id=payload.compute_device_id)

    def delete_warmup(self) -> WarmupStatus:
        from vcclient.voice_changer.session_manager.session_manager import cancel_model_warmup

        return cancel_model_warmup()

    def get_settings(self) -> WarmupAudioSettings:
        return get_warmup_audio_settings()

    def put_settings(self, payload: WarmupAudioSettings) -> WarmupAudioSettings:
        apply_warmup_audio_settings(payload)
        with self._save_lock:
            try:
                from vcclient.domain.recovery_session import _atomic_write_json

                _atomic_write_json(self._path, payload.model_dump())
            except Exception as exc:  # settings still apply for this run
                logger.warning("warm-up/audio settings persist failed: %s", exc)
        if not payload.model_warmup_enabled:
            from vcclient.voice_changer.session_manager.session_manager import cancel_model_warmup

            cancel_model_warmup("Model warm-up is turned off.")
        else:
            # Turning warm-up on warms the current selection right away.
            from vcclient.voice_changer.session_manager.session_manager import request_model_warmup

            request_model_warmup()
        return get_warmup_audio_settings()
