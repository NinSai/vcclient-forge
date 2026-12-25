"""Auto pitch matching + per-voice settings memory API (batch2 1+7).

Parent wiring (vcserver_rest_api.py, next to RestAPIDomain):
    from vcclient.server.vcserver_rest_api_voice_memory import RestAPIVoiceMemory
    app_fastapi.include_router(RestAPIVoiceMemory().router)

Frontend wiring: mount VoiceMemoryPanel.svelte in a LazyPanel (Controls).
Auto-apply on model switch (parent/frontend, in session.selectModel or a
catalog currentModelId effect): GET /api/domain/voice-memory/{id}/apply;
if has_memory, push model_update via the existing model-settings PUT
(session.setModelValue for pitch/formantShift/indexRatio when it is the
current model) and output_effects via the settings PUT (DomainPanel
pattern). Note pitch/formant/index/input-pitch already persist per model
in params.json, so the new value on switch is mainly output_effects +
the stored pitch-match suggestion; applying the full payload is idempotent.

Endpoints:
  GET    /api/domain/voice-memory                     user voice + per-model summary
  PUT    /api/domain/voice-memory/user-voice          manual user F0 profile
  POST   /api/domain/voice-memory/user-voice/sample   multipart WAV -> measured profile
  GET    /api/domain/voice-memory/{model_id}          memory (or defaults) + target estimate
  PUT    /api/domain/voice-memory/{model_id}          partial {settings?, target?} merge
  DELETE /api/domain/voice-memory/{model_id}          reset to defaults (forget voice)
  POST   /api/domain/voice-memory/{model_id}/remember-current
                                                      capture catalog settings + global effects
  GET    /api/domain/voice-memory/{model_id}/apply    switch-time apply payload
  POST   /api/domain/voice-memory/{model_id}/pitch-match
                                                      {user_f0_hz?, target?, apply?} -> suggestion,
                                                      stored per model; apply=true also writes it
                                                      into remembered settings (not live session)
  POST   /api/domain/voice-memory/{model_id}/target-sample
                                                      multipart WAV of target voice -> measured target

Persistence: sidecar voice_memory.json next to vc_conf.json
(FORGE_VOICE_MEMORY_PATH overrides; tests use it). Defaults safe: no
memory = all-zero settings, effects off, nothing auto-applied.
"""

from __future__ import annotations

from fastapi import APIRouter, File, UploadFile
from pydantic import BaseModel

from vcclient.domain.calibration import decode_wav
from vcclient.domain.core import VoiceCapabilities
from vcclient.domain.voice_memory import (
    F0Profile,
    PitchMatch,
    TargetVoice,
    VoiceMemory,
    VoiceMemoryStore,
    VoiceSettings,
    apply_payload,
    estimate_target,
    f0_profile,
    suggest_pitch_shift,
    target_from_sample,
)
from vcclient.server.api_common import DomainApiError, DomainApiRoute

_MAX_SAMPLE_BYTES = 32 * 1024 * 1024
_store: VoiceMemoryStore | None = None


def get_store() -> VoiceMemoryStore:
    global _store
    if _store is None:
        _store = VoiceMemoryStore()
    return _store


def _catalog() -> dict[str, object]:
    """model_id -> Model, empty if catalog unavailable (never blocks memory)."""
    try:
        from vcclient.voice_changer.model_catalog.model_catalog_manager import list_models

        return {m.id: m for m in list_models()}
    except Exception:
        return {}


def _tags(model_id: str) -> list[str]:
    try:
        from vcclient.voice_changer.settings_manager import get_settings

        settings, _etag = get_settings()
        meta = settings.model_meta.get(model_id)
        return list(meta.tags) if meta else []
    except Exception:
        return []


def _capabilities(model: object | None) -> VoiceCapabilities | None:
    if model is None:
        return None
    caps = getattr(model, "capabilities", None)
    if isinstance(caps, VoiceCapabilities):
        return caps
    return VoiceCapabilities.from_facts(
        is_f0=bool(getattr(model, "supports_f0", True)),
        has_index=bool(getattr(model, "has_index", False)),
        sample_rate=int(getattr(model, "sample_rate", -1) or -1),
        embedder=str(getattr(model, "embedder", "auto")),
        metadata_embedder=getattr(model, "metadata_embedder", None),
    )


def _require_model(model_id: str) -> object | None:
    """404 only when the catalog is readable and the model is absent.

    If the catalog itself fails, memory ops still work by id (the record
    is keyed by id and harmless for a deleted model).
    """
    catalog = _catalog()
    if catalog and model_id not in catalog:
        raise DomainApiError(404, "not_found", f"Model {model_id} not found.")
    return catalog.get(model_id)


def _detail(model_id: str, model: object | None) -> dict:
    store = get_store()
    memory = store.get(model_id)
    name = str(getattr(model, "name", "") or "")
    estimate = None if (memory and memory.target) else estimate_target(name, _tags(model_id))
    payload = apply_payload(model_id, memory, capabilities=_capabilities(model))
    return {
        **payload,
        "name": name,
        "supports_f0": bool(getattr(model, "supports_f0", True)) if model else None,
        "settings": (memory.settings if memory else VoiceSettings()).model_dump(),
        "target_estimate": estimate.model_dump() if estimate else None,
        "updated_at": memory.updated_at if memory else None,
    }


class UserVoiceUpdate(BaseModel):
    median_f0_hz: float
    p10_f0_hz: float | None = None
    p90_f0_hz: float | None = None


class MemoryUpdate(BaseModel):
    settings: VoiceSettings | None = None
    target: TargetVoice | None = None
    clear_target: bool = False


class PitchMatchRequest(BaseModel):
    user_f0_hz: float | None = None  # omit to use stored user voice profile
    target: TargetVoice | None = None  # omit to use stored target / estimate
    apply: bool = False  # also write suggestion into remembered settings


async def _read_wav(audio_file: UploadFile) -> tuple:
    data = await audio_file.read(_MAX_SAMPLE_BYTES + 1)
    if len(data) > _MAX_SAMPLE_BYTES:
        raise DomainApiError(413, "too_large", "Sample audio exceeds 32 MiB.")
    try:
        return decode_wav(data)
    except Exception as exc:
        raise DomainApiError(422, "validation_error", f"Could not decode WAV: {exc}") from exc


class RestAPIVoiceMemory:
    """Per-voice memory + pitch matching; see module docstring."""

    def __init__(self) -> None:
        self.router = APIRouter(route_class=DomainApiRoute)
        r = self.router.add_api_route
        r("/api/domain/voice-memory", self.get_all, methods=["GET"])
        r("/api/domain/voice-memory/user-voice", self.put_user_voice, methods=["PUT"])
        r("/api/domain/voice-memory/user-voice/sample", self.post_user_sample, methods=["POST"])
        r("/api/domain/voice-memory/{model_id}", self.get_one, methods=["GET"])
        r("/api/domain/voice-memory/{model_id}", self.put_one, methods=["PUT"])
        r("/api/domain/voice-memory/{model_id}", self.delete_one, methods=["DELETE"])
        r("/api/domain/voice-memory/{model_id}/remember-current", self.remember_current, methods=["POST"])
        r("/api/domain/voice-memory/{model_id}/apply", self.get_apply, methods=["GET"])
        r("/api/domain/voice-memory/{model_id}/pitch-match", self.post_pitch_match, methods=["POST"])
        r("/api/domain/voice-memory/{model_id}/target-sample", self.post_target_sample, methods=["POST"])

    def get_all(self) -> dict:
        store = get_store()
        data = store.load()
        catalog = _catalog()
        ids = sorted(set(catalog) | set(data.models))
        return {
            "user_voice": data.user_voice.model_dump() if data.user_voice else None,
            "load_error": store.load_error,
            "models": [_detail(mid, catalog.get(mid)) for mid in ids],
        }

    def put_user_voice(self, payload: UserVoiceUpdate) -> F0Profile:
        try:
            profile = F0Profile(**payload.model_dump(), source="manual")
        except ValueError as exc:
            raise DomainApiError(422, "validation_error", str(exc)) from exc
        return get_store().set_user_voice(profile)

    async def post_user_sample(self, audio_file: UploadFile = File(...)) -> F0Profile:
        samples, sample_rate = await _read_wav(audio_file)
        try:
            profile = f0_profile(samples, sample_rate)
        except ValueError as exc:
            raise DomainApiError(422, "validation_error", str(exc)) from exc
        return get_store().set_user_voice(profile)

    def get_one(self, model_id: str) -> dict:
        return _detail(model_id, _require_model(model_id))

    def put_one(self, model_id: str, payload: MemoryUpdate) -> dict:
        model = _require_model(model_id)
        store = get_store()
        memory = store.get(model_id) or VoiceMemory()
        if payload.settings is not None:
            memory.settings = payload.settings
        if payload.clear_target:
            memory.target = None
            memory.pitch_match = None
        elif payload.target is not None:
            memory.target = payload.target
        store.put(model_id, memory)
        return _detail(model_id, model)

    def delete_one(self, model_id: str) -> dict:
        model = _require_model(model_id)
        get_store().reset(model_id)
        return _detail(model_id, model)  # defaults, has_memory=false

    def remember_current(self, model_id: str) -> dict:
        model = _require_model(model_id)
        if model is None:
            raise DomainApiError(404, "not_found", f"Model {model_id} not found in catalog.")
        effects = None
        try:
            from vcclient.voice_changer.settings_manager import get_settings

            settings, _etag = get_settings()
            effects = settings.output_effects
        except Exception:
            effects = None
        store = get_store()
        memory = store.get(model_id) or VoiceMemory()
        memory.settings = VoiceSettings(
            pitch_shift=int(getattr(model, "pitch_shift", 0) or 0),
            formant_shift=float(getattr(model, "formant_shift", 0.0) or 0.0),
            index_ratio=float(getattr(model, "index_ratio", 0.0) or 0.0),
            input_pitch_shift=int(getattr(model, "input_pitch_shift", 0) or 0),
            **({"output_effects": effects} if effects is not None else {}),
        )
        store.put(model_id, memory)
        return _detail(model_id, model)

    def get_apply(self, model_id: str) -> dict:
        model = _require_model(model_id)
        return apply_payload(model_id, get_store().get(model_id), capabilities=_capabilities(model))

    def post_pitch_match(self, model_id: str, payload: PitchMatchRequest) -> PitchMatch:
        model = _require_model(model_id)
        store = get_store()
        data = store.load()
        memory = data.models.get(model_id) or VoiceMemory()
        user_f0 = payload.user_f0_hz or (data.user_voice.median_f0_hz if data.user_voice else None)
        if user_f0 is None:
            raise DomainApiError(
                422,
                "validation_error",
                "No user voice profile yet: upload a sample, set user F0 manually, or send user_f0_hz.",
            )
        target = payload.target or memory.target
        if target is None and model is not None:
            target = estimate_target(str(getattr(model, "name", "") or ""), _tags(model_id))
        if target is None:
            raise DomainApiError(
                422,
                "validation_error",
                "No target voice range known for this model (catalog has no pitch metadata): "
                "upload a target sample or send a manual target range.",
            )
        supports_f0 = bool(getattr(model, "supports_f0", True)) if model else True
        try:
            match = suggest_pitch_shift(user_f0, target, supports_f0=supports_f0)
        except ValueError as exc:
            raise DomainApiError(422, "validation_error", str(exc)) from exc
        memory.target = target
        memory.pitch_match = match
        if payload.apply:
            if match.suggested_pitch_shift is not None:
                memory.settings.pitch_shift = match.suggested_pitch_shift
            elif match.alternative_input_pitch_shift is not None:
                memory.settings.input_pitch_shift = match.alternative_input_pitch_shift
        store.put(model_id, memory)
        return match

    async def post_target_sample(self, model_id: str, audio_file: UploadFile = File(...)) -> TargetVoice:
        _require_model(model_id)
        samples, sample_rate = await _read_wav(audio_file)
        try:
            target = target_from_sample(samples, sample_rate)
        except ValueError as exc:
            raise DomainApiError(422, "validation_error", str(exc)) from exc
        store = get_store()
        memory = store.get(model_id) or VoiceMemory()
        memory.target = target
        memory.pitch_match = None  # stale against the new target
        store.put(model_id, memory)
        return target
