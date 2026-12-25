"""Live translation voice API (batch4 feature 6).

Parent wiring (one line in vcserver_rest_api.py, next to the other domain
routers):
    from vcclient.server.vcserver_rest_api_translation import RestAPITranslation
    app_fastapi.include_router(RestAPITranslation().router)

Sentence-based push-to-talk, NOT realtime-simultaneous interpretation:
the browser records one utterance (or the user uploads a WAV), releases,
and this endpoint runs STT -> translation -> TTS and returns transcript,
translation, and TTS WAV audio (base64) for playback. See
vcclient/domain/translation.py for provider/privacy/cost facts and the
RVC-routing audit (bulk conversion is bound to the live session queue, so
output is selectable-voice TTS playback, not RVC-converted audio).

Key handling: the provider API key is entered only in the app settings UI,
sent once to PUT /key, stored in its own sidecar file next to the settings
file (same precedent as obs_password.txt, chmod 0600 best-effort), and is
write-only: no endpoint ever returns it, only ``has_key``. It is never
logged. DELETE /key removes it. Settings (no key) persist in a sidecar
JSON like the other batch features, since unknown keys in vc_conf.json
would be dropped on the next settings write.
"""

from __future__ import annotations

import base64
import json
import os
import threading
import uuid
from pathlib import Path

from fastapi import APIRouter, File, Form, UploadFile
from pydantic import BaseModel, Field

from vcclient.domain.translation import (
    LANGUAGES,
    PROVIDERS,
    TTS_VOICES,
    TranslationError,
    TranslationSettings,
    Transport,
    estimate_latency,
    make_provider,
    run_pipeline,
    urllib_transport,
)
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiError, DomainApiRoute
from vcclient.voice_changer import voice_changer_const

_lock = threading.RLock()
_MAX_AUDIO_BYTES = 25 * 1024 * 1024  # provider upload limit for transcription


def _settings_path() -> Path:
    override = os.environ.get("FORGE_TRANSLATION_SETTINGS_PATH")
    if override:
        return Path(override)
    return Path(voice_changer_const.ConfigFile).with_name("translation.json")


def _key_path() -> Path:
    override = os.environ.get("FORGE_TRANSLATION_KEY_PATH")
    if override:
        return Path(override)
    return Path(voice_changer_const.ConfigFile).with_name("translation_api_key.txt")


def _load_settings() -> TranslationSettings:
    with _lock:
        path = _settings_path()
        if path.exists():
            try:
                return TranslationSettings.model_validate(json.loads(path.read_text(encoding="utf-8")))
            except Exception as exc:  # corrupt sidecar must not break the API
                logger.warning("translation sidecar unreadable, using defaults: %s", exc)
        return TranslationSettings()


def _save_settings(settings: TranslationSettings) -> None:
    with _lock:
        path = _settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(settings.model_dump_json(indent=4), encoding="utf-8")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _load_key() -> str:
    try:
        return _key_path().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _save_key(api_key: str) -> None:
    with _lock:
        path = _key_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(api_key, encoding="utf-8")
        try:
            path.chmod(0o600)  # best effort; Windows ACLs are the user's responsibility
        except OSError:
            pass


def _clear_key() -> None:
    with _lock:
        _key_path().unlink(missing_ok=True)


class _KeyPayload(BaseModel):
    api_key: str = Field(min_length=1, max_length=512)


def _status_payload(settings: TranslationSettings) -> dict:
    provider = next((p for p in PROVIDERS if p["id"] == settings.provider), None)
    return {
        "settings": settings.model_dump(),
        "has_key": bool(_load_key()),
        "providers": PROVIDERS,
        "languages": LANGUAGES,
        "tts_voices": TTS_VOICES,
        "latency_estimate": estimate_latency(),
        "rvc_routing": "unavailable_bulk_bound_to_live_session",
        "note": (
            "Sentence-based push-to-talk, not realtime simultaneous "
            "interpretation. Output is the provider TTS voice played in the "
            "browser; it is not routed through the RVC model because bulk "
            "conversion is bound to the live session queue."
        ),
        "privacy": provider["privacy"] if provider else "",
        "cost": provider["cost"] if provider else "",
    }


class RestAPITranslation:
    """Endpoints under /api/domain/translation."""

    def __init__(self, transport: Transport = urllib_transport) -> None:
        # Transport seam: tests inject a fake HTTP transport; production
        # uses urllib against the provider API.
        self._transport = transport
        self.router = APIRouter(route_class=DomainApiRoute)
        r = self.router.add_api_route
        r("/api/domain/translation", self.get_translation, methods=["GET"])
        r("/api/domain/translation/status", self.get_translation, methods=["GET"])
        r("/api/domain/translation/settings", self.put_settings, methods=["PUT"])
        r("/api/domain/translation/key", self.put_key, methods=["PUT"])
        r("/api/domain/translation/key", self.delete_key, methods=["DELETE"])
        r("/api/domain/translation/translate", self.post_translate, methods=["POST"])

    def get_translation(self) -> dict:
        return _status_payload(_load_settings())

    def put_settings(self, payload: TranslationSettings) -> dict:
        _save_settings(payload)
        return _status_payload(payload)

    def put_key(self, payload: _KeyPayload) -> dict:
        # Write-only: the key is stored and never echoed back or logged.
        _save_key(payload.api_key.strip())
        return {"has_key": True}

    def delete_key(self) -> dict:
        _clear_key()
        return {"has_key": False}

    async def post_translate(
        self,
        audio_file: UploadFile = File(...),
        source_language: str | None = Form(None),
        target_language: str | None = Form(None),
        tts_voice: str | None = Form(None),
    ) -> dict:
        settings = _load_settings()
        if not settings.enabled:
            raise DomainApiError(409, "translation_disabled", "Translation voice is disabled in settings.")
        data = await audio_file.read(_MAX_AUDIO_BYTES + 1)
        if len(data) > _MAX_AUDIO_BYTES:
            raise DomainApiError(413, "too_large", "Recording exceeds 25 MiB.")
        if not data:
            raise DomainApiError(422, "validation_error", "Recording is empty.")
        try:
            provider = make_provider(settings, _load_key(), transport=self._transport)
            result = run_pipeline(
                provider,
                data,
                settings,
                source_language=source_language,
                target_language=target_language,
                tts_voice=tts_voice,
            )
        except TranslationError as exc:
            # STT/config failures: nothing usable. Message never contains the key.
            raise DomainApiError(
                exc.status_code,
                f"translation_{exc.stage}_failed",
                str(exc),
                {"stage": exc.stage},
            ) from exc
        return {
            "transcript": result.transcript,
            "detected_language": result.detected_language,
            "translation": result.translation,
            "audio_base64": base64.b64encode(result.audio_wav).decode() if result.audio_wav else None,
            "audio_media_type": "audio/wav" if result.audio_wav else None,
            "stage_errors": result.stage_errors,
            "timings_ms": result.timings_ms,
            "provider": result.provider,
            "source_language": result.source_language,
            "target_language": result.target_language,
            "tts_voice": result.tts_voice,
            "rvc_routing": result.rvc_routing,
        }
