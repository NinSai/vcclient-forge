"""Accent-flavor preset API (batch 5, feature 8).

Parent wiring (one line in vcserver_rest_api.py, next to RestAPIAnonymizer):
    from vcclient.server.vcserver_rest_api_accent import RestAPIAccent
    app_fastapi.include_router(RestAPIAccent().router)

Session hook (parent, in the convert loop): hold one
``AccentFlavorProcessor`` per session, call ``process(chunk, sr, settings)``
on the converted (or passthrough) chunk, add
``settings.declared_latency_ms(sr)`` to the LatencyBudget effects term, and
reset the processor on session restart / toggle. On the RVC path also run
the pitch track through ``domain.accent.scale_pitch_contour`` when
``prosody_hints`` is on. If ``blend_model_id`` is set, blend toward that
installed voice with the existing morph dual conversion at
``params.effective_blend_mix`` (see domain/morph.py assess_morph for cost).

Persistence follows the anonymizer precedent: settings go through the
existing mechanism once UserSettings carries an ``accent`` field (parent
adds it like ``anonymizer``); until then they persist in a sidecar JSON next
to the settings file, because unknown keys written into vc_conf.json would
be dropped on the next settings write. Responses report ``persistence`` so
the UI never claims more than is true.

Live status is introspected, not assumed: the preset is live only once
SessionSnapshot carries an ``accent`` field read by the convert loop. Until
the parent wires that hook, PUTs persist settings and say so.

Honest labeling: every response carries the flavor-not-conversion
disclaimer from the domain module.
"""

from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path

from fastapi import APIRouter
from pydantic import BaseModel

from vcclient.domain.accent import DISCLAIMER, AccentSettings, benchmark_accent, list_profiles
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiError, DomainApiRoute
from vcclient.voice_changer import voice_changer_const
from vcclient.voice_changer.settings_manager import get_settings, mutate_settings

_lock = threading.RLock()


class _AccentState(BaseModel):
    accent: AccentSettings = AccentSettings()


def _sidecar_path() -> Path:
    return Path(voice_changer_const.ConfigFile).with_name("accent.json")


def _settings_have_field() -> bool:
    settings, _etag = get_settings()
    return hasattr(settings, "accent")


def _load_state() -> tuple[_AccentState, str]:
    """Return (state, persistence) where persistence is 'settings'|'sidecar'."""
    with _lock:
        if _settings_have_field():
            settings, _etag = get_settings()
            return _AccentState(accent=AccentSettings.model_validate(getattr(settings, "accent"))), "settings"
        path = _sidecar_path()
        if path.exists():
            try:
                return _AccentState.model_validate(json.loads(path.read_text(encoding="utf-8"))), "sidecar"
            except Exception as exc:  # corrupt sidecar must not break the API
                logger.warning("accent sidecar unreadable, using defaults: %s", exc)
        return _AccentState(), "sidecar"


def _save_state(state: _AccentState) -> str:
    with _lock:
        if _settings_have_field():

            def _mutate(settings) -> None:
                setattr(settings, "accent", state.accent)  # field added by parent wiring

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

        return "accent" in SessionSnapshot.model_fields
    except Exception:
        return False


def _payload(settings: AccentSettings, persistence: str) -> dict:
    params = settings.params
    return {
        "accent": settings.model_dump(),
        "params": params.model_dump(),
        "profiles": [p.model_dump() for p in list_profiles()],
        "active": settings.active,
        "declared_latency_ms": {
            "48000": round(settings.declared_latency_ms(48000), 2),
            "16000": round(settings.declared_latency_ms(16000), 2),
        },
        "live_in_pipeline": _live_in_pipeline(),
        "persistence": persistence,
        "disclaimer": DISCLAIMER,
        "rvc_blend": {
            "blend_model_id": settings.blend_model_id,
            "effective_blend_mix": params.effective_blend_mix,
            "note": (
                "Optional: blend toward an installed voice that already carries "
                "the flavor, via morph dual conversion (~2x compute). "
                "effective_blend_mix = strength * blend_mix."
            ),
        },
        "note": (
            "Formant/prosody flavor coloring; pitch and timing are preserved "
            "by the DSP stage, speaking-rate hint is metadata only. Adds one "
            "STFT frame of latency when enabled; add it to the latency "
            "budget effects term."
        ),
    }


class RestAPIAccent:
    """Endpoints under /api/domain/accent."""

    def __init__(self) -> None:
        self.router = APIRouter(route_class=DomainApiRoute)
        r = self.router.add_api_route
        r("/api/domain/accent", self.get_accent, methods=["GET"])
        r("/api/domain/accent", self.put_accent, methods=["PUT"])
        r("/api/domain/accent/toggle", self.post_toggle, methods=["POST"])
        r("/api/domain/accent/profiles", self.get_profiles, methods=["GET"])
        r("/api/domain/accent/benchmark", self.get_benchmark, methods=["GET"])

    def get_accent(self) -> dict:
        state, persistence = _load_state()
        return _payload(state.accent, persistence)

    def put_accent(self, payload: AccentSettings) -> dict:
        persistence = _save_state(_AccentState(accent=payload))
        return _payload(payload, persistence)

    def post_toggle(self) -> dict:
        """One-click on/off; keeps the stored profile/strength/blend."""
        state, _p = _load_state()
        state.accent.enabled = not state.accent.enabled
        persistence = _save_state(state)
        return _payload(state.accent, persistence)

    def get_profiles(self) -> dict:
        return {"profiles": [p.model_dump() for p in list_profiles()], "disclaimer": DISCLAIMER}

    def get_benchmark(self, sample_rate: int = 48000) -> dict:
        if not (8000 <= sample_rate <= 192000):
            raise DomainApiError(422, "validation_error", "sample_rate out of range.")
        return benchmark_accent(sample_rate=sample_rate)
