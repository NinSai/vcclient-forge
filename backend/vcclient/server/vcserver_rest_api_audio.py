"""Audio-features API: enhanced cleanup (6), voice morphing (8), loopback (12).

Parent wiring (one line in vcserver_rest_api.py, next to RestAPIDomain):
    from vcclient.server.vcserver_rest_api_audio import RestAPIAudio
    app_fastapi.include_router(RestAPIAudio().router)

Persistence: settings go through the existing mechanism when UserSettings
carries ``cleanup`` / ``morph`` / ``loopback_history`` fields (parent adds
them like ``output_effects``); until then they persist in a sidecar JSON
next to the settings file (same precedent as obs_password.txt), because
unknown keys written into vc_conf.json would be dropped on the next
settings write. The endpoints report ``persistence`` so the UI never claims
more than is true.

Live status is introspected, not assumed: cleanup is live only once
SessionSnapshot carries a ``cleanup`` field read by the convert loop, and
morphing only once VoiceChanger holds a second (``morph_pipeline``)
pipeline. Until the parent wires those hooks, PUTs persist settings and
say so; nothing here fakes audio.
"""

from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path

from fastapi import APIRouter, File, Form, Response, UploadFile
from pydantic import BaseModel, Field

from vcclient.domain.calibration import decode_wav
from vcclient.domain.cleanup import CleanupSettings, benchmark_cleanup
from vcclient.domain.core import compute_latency_budget, percentile
from vcclient.domain.loopback import (
    SETUP_INSTRUCTIONS,
    LoopbackHistoryEntry,
    ProbeKind,
    add_history,
    analyze_loopback,
    compare_to_budget,
    encode_wav,
    generate_probe,
    history_entry,
)
from vcclient.domain.morph import MorphModelFacts, MorphSettings, assess_morph
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiError, DomainApiRoute
from vcclient.voice_changer import voice_changer_const
from vcclient.voice_changer.session_manager import get_active_snapshot
from vcclient.voice_changer.settings_manager import get_settings, mutate_settings

_MAX_CAPTURE_BYTES = 32 * 1024 * 1024
_lock = threading.RLock()


class _AudioState(BaseModel):
    cleanup: CleanupSettings = Field(default_factory=CleanupSettings)
    morph: MorphSettings = Field(default_factory=MorphSettings)
    loopback_history: list[LoopbackHistoryEntry] = Field(default_factory=list)


def _sidecar_path() -> Path:
    return Path(voice_changer_const.ConfigFile).with_name("audio_features.json")


def _settings_have_fields() -> bool:
    settings, _etag = get_settings()
    return all(hasattr(settings, name) for name in ("cleanup", "morph", "loopback_history"))


def _load_state() -> tuple[_AudioState, str]:
    """Return (state, persistence) where persistence is 'settings'|'sidecar'."""
    with _lock:
        if _settings_have_fields():
            settings, _etag = get_settings()
            return (
                _AudioState(
                    cleanup=CleanupSettings.model_validate(settings.cleanup),
                    morph=MorphSettings.model_validate(settings.morph),
                    loopback_history=[
                        LoopbackHistoryEntry.model_validate(e) for e in settings.loopback_history
                    ],
                ),
                "settings",
            )
        path = _sidecar_path()
        if path.exists():
            try:
                return _AudioState.model_validate(json.loads(path.read_text(encoding="utf-8"))), "sidecar"
            except Exception as exc:  # corrupt sidecar must not break the API
                logger.warning("audio_features sidecar unreadable, using defaults: %s", exc)
        return _AudioState(), "sidecar"


def _save_state(state: _AudioState) -> str:
    with _lock:
        if _settings_have_fields():
            def _mutate(settings) -> None:
                settings.cleanup = state.cleanup
                settings.morph = state.morph
                settings.loopback_history = state.loopback_history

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


def _cleanup_live() -> bool:
    try:
        from vcclient.voice_changer.session_manager.data_types import SessionSnapshot

        return "cleanup" in SessionSnapshot.model_fields
    except Exception:
        return False


def _morph_live() -> bool:
    try:
        from vcclient.voice_changer.voice_change_manager.voice_changer import VoiceChanger

        vc = VoiceChanger.peek_instance()
        return vc is not None and getattr(vc, "morph_pipeline", None) is not None
    except Exception:
        return False


def _model_facts(model_id: str | None) -> MorphModelFacts | None:
    if not model_id:
        return None
    try:
        from vcclient.voice_changer.model_catalog.model_catalog_manager import list_models

        for model in list_models():
            if model.id == model_id:
                return MorphModelFacts(
                    model_id=model.id,
                    output_sample_rate=model.sample_rate,
                    is_f0=model.supports_f0,
                    embedder=str(model.embedder),
                    has_index=model.has_index,
                )
    except Exception as exc:
        logger.warning("morph model lookup failed: %s", exc)
    return None


def _provider_and_perf() -> tuple[str | None, float | None, float | None]:
    """(provider, processing_p99_ms, chunk_sec) best-effort from live state."""
    provider = None
    p99 = None
    chunk = None
    try:
        from vcclient.voice_changer.voice_change_manager.voice_changer import VoiceChanger

        vc = VoiceChanger.peek_instance()
        if vc is not None:
            times = list(getattr(vc, "conversion_times_ms", []) or [])
            p99 = percentile(times, 99)
            pipeline = getattr(vc, "vc_pipeline", None)
            device = getattr(pipeline, "device", None)
            provider = getattr(device, "provider", None)
    except Exception:
        pass
    snapshot = get_active_snapshot()
    if snapshot is not None:
        chunk = snapshot.chunk_sec
    else:
        settings, _etag = get_settings()
        chunk = settings.default_chunk_sec or 0.5
    return provider, p99, chunk


def _morph_plan(state: _AudioState, model_a_id: str | None = None, model_b_id: str | None = None) -> dict | None:
    settings, _etag = get_settings()
    snapshot = get_active_snapshot()
    a_id = model_a_id or (snapshot.model_id if snapshot is not None else settings.model_id)
    b_id = model_b_id or state.morph.model_b_id
    facts_a, facts_b = _model_facts(a_id), _model_facts(b_id)
    if facts_a is None or facts_b is None:
        return None
    provider, p99, chunk = _provider_and_perf()
    plan = assess_morph(facts_a, facts_b, provider=provider, processing_p99_ms=p99, chunk_sec=chunk)
    return {"model_a": facts_a.model_dump(), "model_b": facts_b.model_dump(), **plan.model_dump()}


class MorphMixRequest(BaseModel):
    mix: float = Field(ge=0.0, le=1.0)


class ProbeRequest(BaseModel):
    sample_rate: int = Field(default=48000, ge=8000, le=192000)
    kind: ProbeKind = "chirp"


class RestAPIAudio:
    """Endpoints under /api/domain/{cleanup,morph,loopback,audio-features}."""

    def __init__(self) -> None:
        self.router = APIRouter(route_class=DomainApiRoute)
        r = self.router.add_api_route
        r("/api/domain/audio-features", self.get_audio_features, methods=["GET"])
        r("/api/domain/cleanup", self.put_cleanup, methods=["PUT"])
        r("/api/domain/cleanup/benchmark", self.get_cleanup_benchmark, methods=["GET"])
        r("/api/domain/morph", self.put_morph, methods=["PUT"])
        r("/api/domain/morph/mix", self.put_morph_mix, methods=["PUT"])
        r("/api/domain/morph/plan", self.get_morph_plan, methods=["GET"])
        r("/api/domain/loopback/instructions", self.get_loopback_instructions, methods=["GET"])
        r("/api/domain/loopback/probe", self.post_loopback_probe, methods=["POST"])
        r("/api/domain/loopback/analyze", self.post_loopback_analyze, methods=["POST"])
        r("/api/domain/loopback/history", self.get_loopback_history, methods=["GET"])
        r("/api/domain/loopback/history", self.delete_loopback_history, methods=["DELETE"])

    def get_audio_features(self) -> dict:
        state, persistence = _load_state()
        return {
            "cleanup": state.cleanup.model_dump(),
            "cleanup_declared_latency_ms": {
                "48000": round(state.cleanup.declared_latency_ms(48000), 2),
                "16000": round(state.cleanup.declared_latency_ms(16000), 2),
            },
            "cleanup_live_in_pipeline": _cleanup_live(),
            "morph": state.morph.model_dump(),
            "morph_live_in_pipeline": _morph_live(),
            "morph_plan": _morph_plan(state),
            "loopback_history": [e.model_dump() for e in state.loopback_history],
            "persistence": persistence,
        }

    def put_cleanup(self, payload: CleanupSettings) -> dict:
        state, _p = _load_state()
        state.cleanup = payload
        persistence = _save_state(state)
        return {
            "cleanup": payload.model_dump(),
            "declared_latency_ms_at_48k": round(payload.declared_latency_ms(48000), 2),
            "live_in_pipeline": _cleanup_live(),
            "persistence": persistence,
            "note": (
                "Spectral gating + de-reverb approximation (not a neural model). "
                "Adds one STFT frame of latency when enabled; add it to the "
                "latency budget effects term."
            ),
        }

    def get_cleanup_benchmark(self, sample_rate: int = 48000) -> dict:
        if not (8000 <= sample_rate <= 192000):
            raise DomainApiError(422, "validation_error", "sample_rate out of range.")
        return benchmark_cleanup(sample_rate=sample_rate)

    def put_morph(self, payload: MorphSettings) -> dict:
        state, _p = _load_state()
        state.morph = payload
        persistence = _save_state(state)
        return {
            "morph": payload.model_dump(),
            "plan": _morph_plan(state),
            "live_in_pipeline": _morph_live(),
            "requires_restart": True,
            "persistence": persistence,
            "note": (
                "Dual-conversion crossfade (embedding blend is not possible "
                "with these RVC models). Enabling or changing voice B "
                "restarts the session for the dual model load; the mix "
                "slider is live once running. ~2x compute and model memory."
            ),
        }

    def put_morph_mix(self, payload: MorphMixRequest) -> dict:
        state, _p = _load_state()
        state.morph.mix = payload.mix
        _save_state(state)
        return {"mix": payload.mix, "live_in_pipeline": _morph_live()}

    def get_morph_plan(self, model_a: str | None = None, model_b: str | None = None) -> dict:
        state, _p = _load_state()
        plan = _morph_plan(state, model_a, model_b)
        if plan is None:
            raise DomainApiError(
                404,
                "not_found",
                "Both voices must be installed models; select voice A (current model) and voice B first.",
            )
        return plan

    def get_loopback_instructions(self) -> dict:
        return {"instructions": SETUP_INSTRUCTIONS}

    def post_loopback_probe(self, payload: ProbeRequest) -> Response:
        probe = generate_probe(payload.sample_rate, payload.kind)
        return Response(
            content=encode_wav(probe, payload.sample_rate),
            media_type="audio/wav",
            headers={
                "Content-Disposition": f'attachment; filename="loopback-probe-{payload.kind}.wav"',
                "X-Probe-Sample-Rate": str(payload.sample_rate),
                "X-Probe-Kind": payload.kind,
            },
        )

    async def post_loopback_analyze(
        self,
        audio_file: UploadFile = File(...),
        probe_kind: ProbeKind = Form("chirp"),
        probe_sample_rate: int = Form(48000),
        mode: str = Form("unknown"),
    ) -> dict:
        data = await audio_file.read(_MAX_CAPTURE_BYTES + 1)
        if len(data) > _MAX_CAPTURE_BYTES:
            raise DomainApiError(413, "too_large", "Capture exceeds 32 MiB.")
        try:
            samples, sample_rate = decode_wav(data)
        except Exception as exc:
            raise DomainApiError(422, "validation_error", f"Could not decode capture WAV: {exc}") from exc
        if sample_rate != probe_sample_rate:
            raise DomainApiError(
                422,
                "sample_rate_mismatch",
                f"Capture is {sample_rate} Hz but the probe was generated at "
                f"{probe_sample_rate} Hz; re-record at the probe rate or "
                "regenerate the probe at the capture rate.",
            )
        result = analyze_loopback(samples, sample_rate, kind=probe_kind)
        comparison = None
        if result.delay_ms is not None:
            snapshot = get_active_snapshot()
            settings, _etag = get_settings()
            chunk = snapshot.chunk_sec if snapshot is not None else (settings.default_chunk_sec or 0.5)
            extra = snapshot.extra_frame_sec if snapshot is not None else settings.extra_frame_sec
            effects_ms = (
                snapshot.output_effects.declared_latency_ms
                if snapshot is not None and snapshot.output_effects is not None
                else settings.output_effects.declared_latency_ms
            )
            state, _p = _load_state()
            effects_ms += state.cleanup.declared_latency_ms(sample_rate)
            budget = compute_latency_budget(chunk_sec=chunk, extra_frame_sec=extra, effects_ms=effects_ms)
            comparison = compare_to_budget(
                result.delay_ms, budget_avg_ms=budget.total_avg_ms, budget_worst_ms=budget.total_worst_ms
            ).model_dump()
            entry = history_entry(result, mode=mode)
            if entry is not None:
                state.loopback_history = add_history(state.loopback_history, entry)
                _save_state(state)
        return {"result": result.model_dump(), "comparison": comparison}

    def get_loopback_history(self) -> dict:
        state, persistence = _load_state()
        return {"history": [e.model_dump() for e in state.loopback_history], "persistence": persistence}

    def delete_loopback_history(self) -> dict:
        state, _p = _load_state()
        state.loopback_history = []
        _save_state(state)
        return {"history": []}
