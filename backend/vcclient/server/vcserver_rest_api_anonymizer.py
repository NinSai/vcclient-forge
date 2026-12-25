"""Voice anonymizer preset API (feature 9).

Parent wiring (one line in vcserver_rest_api.py, next to RestAPIAudio):
    from vcclient.server.vcserver_rest_api_anonymizer import RestAPIAnonymizer
    app_fastapi.include_router(RestAPIAnonymizer().router)

Persistence follows the audio-features precedent: settings go through the
existing mechanism once UserSettings carries an ``anonymizer`` field
(parent adds it like ``cleanup``); until then they persist in a sidecar
JSON next to the settings file, because unknown keys written into
vc_conf.json would be dropped on the next settings write. Responses report
``persistence`` so the UI never claims more than is true.

Live status is introspected, not assumed: the preset is live only once
SessionSnapshot carries an ``anonymizer`` field read by the convert loop.
Until the parent wires that hook, PUTs persist settings and say so.

Honest labeling: every response carries the disguise-not-anonymity
disclaimer from the domain module.
"""

from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path

from fastapi import APIRouter
from pydantic import BaseModel

from vcclient.domain.anonymizer import DISCLAIMER, AnonymizerSettings, benchmark_anonymizer
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiError, DomainApiRoute
from vcclient.voice_changer import voice_changer_const
from vcclient.voice_changer.settings_manager import get_settings, mutate_settings

_lock = threading.RLock()


class _AnonymizerState(BaseModel):
    anonymizer: AnonymizerSettings = AnonymizerSettings()


def _sidecar_path() -> Path:
    return Path(voice_changer_const.ConfigFile).with_name("anonymizer.json")


def _settings_have_field() -> bool:
    settings, _etag = get_settings()
    return hasattr(settings, "anonymizer")


def _load_state() -> tuple[_AnonymizerState, str]:
    """Return (state, persistence) where persistence is 'settings'|'sidecar'."""
    with _lock:
        if _settings_have_field():
            settings, _etag = get_settings()
            return _AnonymizerState(anonymizer=AnonymizerSettings.model_validate(settings.anonymizer)), "settings"
        path = _sidecar_path()
        if path.exists():
            try:
                return _AnonymizerState.model_validate(json.loads(path.read_text(encoding="utf-8"))), "sidecar"
            except Exception as exc:  # corrupt sidecar must not break the API
                logger.warning("anonymizer sidecar unreadable, using defaults: %s", exc)
        return _AnonymizerState(), "sidecar"


def _save_state(state: _AnonymizerState) -> str:
    with _lock:
        if _settings_have_field():

            def _mutate(settings) -> None:
                settings.anonymizer = state.anonymizer

            mutate_settings(_mutate)
            return "settings"
        path = _sidecar_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(state.model_dump_json(indent=4), encoding="utf-8")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
        return "sidecar"


def _live_in_pipeline() -> bool:
    try:
        from vcclient.voice_changer.session_manager.data_types import SessionSnapshot

        return "anonymizer" in SessionSnapshot.model_fields
    except Exception:
        return False


def _apply_live(settings: AnonymizerSettings) -> bool:
    try:
        from vcclient.voice_changer.session_manager.session_manager import update_live_anonymizer

        return update_live_anonymizer(settings)
    except Exception as exc:  # live-apply must never break saving settings
        logger.warning("anonymizer live-apply failed: %s", exc)
        return False


def _session_running() -> bool:
    try:
        from vcclient.voice_changer.session_manager.session_manager import is_session_starting_or_running

        return is_session_starting_or_running()
    except Exception:
        return False


def _payload(settings: AnonymizerSettings, persistence: str, applied_live: bool = False) -> dict:
    return {
        "anonymizer": settings.model_dump(),
        "params": settings.params.model_dump(),
        "active": settings.active,
        "declared_latency_ms": {
            "48000": round(settings.declared_latency_ms(48000), 2),
            "16000": round(settings.declared_latency_ms(16000), 2),
        },
        "live_in_pipeline": _live_in_pipeline(),
        "applied_live": applied_live,
        "session_running": applied_live or _session_running(),
        "persistence": persistence,
        "disclaimer": DISCLAIMER,
        "note": (
            "Pitch/formant disguise without an RVC model; works in "
            "passthrough. Adds one STFT frame of latency when enabled; "
            "add it to the latency budget effects term."
        ),
    }


class RestAPIAnonymizer:
    """Endpoints under /api/domain/anonymizer."""

    def __init__(self) -> None:
        self.router = APIRouter(route_class=DomainApiRoute)
        r = self.router.add_api_route
        r("/api/domain/anonymizer", self.get_anonymizer, methods=["GET"])
        r("/api/domain/anonymizer", self.put_anonymizer, methods=["PUT"])
        r("/api/domain/anonymizer/toggle", self.post_toggle, methods=["POST"])
        r("/api/domain/anonymizer/benchmark", self.get_benchmark, methods=["GET"])

    def get_anonymizer(self) -> dict:
        state, persistence = _load_state()
        return _payload(state.anonymizer, persistence)

    def put_anonymizer(self, payload: AnonymizerSettings) -> dict:
        persistence = _save_state(_AnonymizerState(anonymizer=payload))
        return _payload(payload, persistence, applied_live=_apply_live(payload))

    def post_toggle(self) -> dict:
        """One-click on/off; keeps the stored strength/direction."""
        state, _p = _load_state()
        state.anonymizer.enabled = not state.anonymizer.enabled
        persistence = _save_state(state)
        return _payload(state.anonymizer, persistence, applied_live=_apply_live(state.anonymizer))

    def get_benchmark(self, sample_rate: int = 48000) -> dict:
        if not (8000 <= sample_rate <= 192000):
            raise DomainApiError(422, "validation_error", "sample_rate out of range.")
        return benchmark_anonymizer(sample_rate=sample_rate)
