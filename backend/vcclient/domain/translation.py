"""Live translation voice (batch4 feature 6): sentence-based push-to-talk.

Speak one language, hear the selected output voice speak another. This is
NOT realtime-simultaneous interpretation: the user records one utterance,
releases push-to-talk, and only then does the pipeline run
STT -> machine translation -> TTS. Honest latency is therefore
``utterance length + pipeline time`` (typically ~1.5-4 s of pipeline time
after release for a short sentence on a cloud provider, plus network RTT);
see :func:`estimate_latency`.

Provider choice: OpenAI is the one fully implemented path because a single
API key covers all three stages (transcription, chat translation, TTS),
which keeps setup to one write-only key field. Other providers are listed
in :data:`PROVIDERS` as architecture-only entries with their privacy/cost
shape so the UI can label them honestly; they raise
:class:`ProviderNotImplemented` if selected.

Privacy: with the OpenAI provider the recorded utterance audio, its
transcript, and the translated text all leave this PC and are sent to
OpenAI's API over HTTPS. Nothing is sent until the user presses/releases
push-to-talk (or uploads a WAV) with the feature enabled. A local-models
provider would keep everything on-device but is not implemented (no
lightweight STT+MT+TTS bundle ships with the app today); it is listed as
architecture-only rather than faked.

Costs (OpenAI, approximate, checked 2026-12; verify current pricing and
model deprecation dates with the provider): transcription
``gpt-4o-mini-transcribe`` ~$0.003/min of audio, translation
``gpt-4o-mini`` $0.15/$0.60 per 1M input/output tokens (a sentence is a
fraction of a cent), TTS ``gpt-4o-mini-tts`` ~$0.015/min of speech. A
10-second utterance costs roughly $0.003-0.005 all-in. Model names are
settings so a deprecated model can be swapped without a code change.

RVC routing audit: the existing bulk conversion API
(``VoiceChanger.convert_chunk_bulk``) is a chunk queue bound to the live
conversion session (started/stopped with it, fed by the mic/client stream).
Feeding TTS audio into it would interleave with live mic audio and corrupt
both, and there is no offline file-conversion entry point that runs a
loaded model over a WAV independently. So this feature plays the TTS audio
back in the browser with a selectable provider voice ("voice-matched
output playback") and reports ``rvc_routing="unavailable"`` honestly until
a dedicated offline conversion path exists.

Failure policy: stages fail independently. If translation or TTS fails
after transcription succeeded, the result still carries the transcript (and
translation, if that stage succeeded) plus a per-stage error, so the text
stays usable. Only an STT failure (or missing key / disabled feature)
produces no transcript.

The API key is never logged and never appears in results or error
messages; provider HTTP errors are reduced to status + a sanitized
message with the key scrubbed defensively.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Protocol

from pydantic import BaseModel, field_validator

# --- languages ---------------------------------------------------------------

# ISO 639-1 codes understood by both Whisper-family STT and the TTS voices.
# "auto" is valid for the source only (STT detects it).
LANGUAGES: list[dict[str, str]] = [
    {"code": "auto", "name": "Auto-detect (source only)"},
    {"code": "en", "name": "English"},
    {"code": "ja", "name": "Japanese"},
    {"code": "ko", "name": "Korean"},
    {"code": "zh", "name": "Chinese (Mandarin)"},
    {"code": "es", "name": "Spanish"},
    {"code": "fr", "name": "French"},
    {"code": "de", "name": "German"},
    {"code": "it", "name": "Italian"},
    {"code": "pt", "name": "Portuguese"},
    {"code": "ru", "name": "Russian"},
    {"code": "ar", "name": "Arabic"},
    {"code": "hi", "name": "Hindi"},
    {"code": "id", "name": "Indonesian"},
    {"code": "vi", "name": "Vietnamese"},
    {"code": "th", "name": "Thai"},
    {"code": "tr", "name": "Turkish"},
    {"code": "pl", "name": "Polish"},
    {"code": "nl", "name": "Dutch"},
    {"code": "sv", "name": "Swedish"},
    {"code": "uk", "name": "Ukrainian"},
]

_LANGUAGE_CODES = {lang["code"] for lang in LANGUAGES}
_LANGUAGE_NAMES = {lang["code"]: lang["name"] for lang in LANGUAGES}


def language_name(code: str) -> str:
    return _LANGUAGE_NAMES.get(code, code)


# --- providers ---------------------------------------------------------------

ProviderId = Literal["openai", "gemini", "local"]

PROVIDERS: list[dict[str, Any]] = [
    {
        "id": "openai",
        "name": "OpenAI (Whisper-family STT + GPT translation + TTS)",
        "implemented": True,
        "needs_api_key": True,
        "privacy": (
            "Your recorded utterance audio, its transcript, and the translated "
            "text are sent to OpenAI's API over HTTPS when you release "
            "push-to-talk. Nothing is sent while idle or when disabled."
        ),
        "cost": (
            "Billed to your OpenAI account per use: transcription ~$0.003/min, "
            "translation a fraction of a cent per sentence, TTS ~$0.015/min of "
            "speech (approx., checked 2026-12 — verify current pricing and "
            "model deprecation dates). A 10 s utterance is roughly $0.003-0.005."
        ),
    },
    {
        "id": "gemini",
        "name": "Google Gemini (architecture only — not implemented)",
        "implemented": False,
        "needs_api_key": True,
        "privacy": "Would send utterance audio and text to Google's API. Not implemented.",
        "cost": "Would be billed to your Google account per use. Not implemented.",
    },
    {
        "id": "local",
        "name": "Local models (architecture only — not implemented)",
        "implemented": False,
        "needs_api_key": False,
        "privacy": "Would keep audio and text on this PC. No lightweight local STT+MT+TTS bundle ships yet.",
        "cost": "No per-use cost; needs local model downloads and CPU/GPU time. Not implemented.",
    },
]

TTS_VOICES = ["alloy", "ash", "ballad", "coral", "echo", "fable", "nova", "onyx", "sage", "shimmer", "verse"]


class TranslationSettings(BaseModel):
    """Persisted settings. The API key is deliberately NOT part of this
    model; it lives in its own sidecar file (see the REST router) and is
    write-only through the API."""

    enabled: bool = False
    provider: ProviderId = "openai"
    source_language: str = "auto"
    target_language: str = "en"
    tts_voice: str = "alloy"
    stt_model: str = "gpt-4o-mini-transcribe"
    translate_model: str = "gpt-4o-mini"
    tts_model: str = "gpt-4o-mini-tts"
    # Play the TTS output automatically when it arrives.
    autoplay: bool = True

    @field_validator("source_language", "target_language")
    @classmethod
    def _known_language(cls, value: str) -> str:
        if value not in _LANGUAGE_CODES:
            raise ValueError(f"unknown language code: {value}")
        return value

    @field_validator("target_language")
    @classmethod
    def _target_not_auto(cls, value: str) -> str:
        if value == "auto":
            raise ValueError("target_language cannot be 'auto'")
        return value

    @field_validator("tts_voice")
    @classmethod
    def _known_voice(cls, value: str) -> str:
        if value not in TTS_VOICES:
            raise ValueError(f"unknown TTS voice: {value}")
        return value

    @field_validator("stt_model", "translate_model", "tts_model")
    @classmethod
    def _model_name(cls, value: str) -> str:
        value = value.strip()
        if not value or len(value) > 100:
            raise ValueError("model name must be 1-100 characters")
        return value


# --- latency estimate --------------------------------------------------------


def estimate_latency(utterance_seconds: float = 5.0) -> dict[str, Any]:
    """Honest latency budget for sentence-based push-to-talk.

    The dominant term is the utterance itself: nothing can be translated
    until the user finishes speaking. Pipeline figures are typical cloud
    round-trips for a short sentence, not guarantees.
    """
    utterance_ms = max(0.0, utterance_seconds) * 1000.0
    stages = {
        "stt_ms": [400, 1200],
        "translate_ms": [300, 1000],
        "tts_ms": [600, 1800],
    }
    pipeline = [sum(v[i] for v in stages.values()) for i in (0, 1)]
    return {
        "mode": "sentence_push_to_talk",
        "realtime_simultaneous": False,
        "utterance_ms": round(utterance_ms),
        "pipeline_after_release_ms": pipeline,
        "total_from_speech_start_ms": [round(utterance_ms + pipeline[0]), round(utterance_ms + pipeline[1])],
        "stages_ms": stages,
        "note": (
            "Sentence-based push-to-talk, not realtime simultaneous "
            "interpretation: translation starts only after you release the "
            "button, then typically takes ~1.3-4.0 s (network dependent) "
            "before the translated voice plays."
        ),
    }


# --- provider abstraction ----------------------------------------------------


class TranslationError(Exception):
    """Pipeline failure. ``stage`` is 'config'|'stt'|'translate'|'tts'."""

    def __init__(self, stage: str, message: str, status_code: int = 502) -> None:
        self.stage = stage
        self.status_code = status_code
        super().__init__(message)


class ProviderNotImplemented(TranslationError):
    def __init__(self, provider: str) -> None:
        super().__init__("config", f"Provider '{provider}' is not implemented yet.", status_code=501)


@dataclass
class HttpResponse:
    status: int
    body: bytes
    content_type: str = ""


# Transport seam for tests: (method, url, headers, body) -> HttpResponse.
# Tests inject a fake; production uses urllib. The API key only ever
# travels inside the Authorization header built by the provider.
Transport = Callable[[str, str, dict[str, str], bytes], HttpResponse]


def urllib_transport(method: str, url: str, headers: dict[str, str], body: bytes) -> HttpResponse:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return HttpResponse(
                status=response.status,
                body=response.read(),
                content_type=response.headers.get_content_type(),
            )
    except urllib.error.HTTPError as exc:
        return HttpResponse(status=exc.code, body=exc.read(), content_type="application/json")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TranslationError("config", f"Network error contacting provider: {exc.__class__.__name__}") from exc


class TranslationProvider(Protocol):
    id: str

    def transcribe(self, wav_bytes: bytes, source_language: str) -> tuple[str, str | None]:
        """Return (transcript, detected_language_or_None)."""
        ...

    def translate(self, text: str, source_language: str, target_language: str) -> str: ...

    def synthesize(self, text: str, voice: str) -> bytes:
        """Return WAV bytes of the spoken translation."""
        ...


def _scrub(message: str, secret: str) -> str:
    if secret and secret in message:
        message = message.replace(secret, "[redacted]")
    return message[:300]


class OpenAIProvider:
    """One key, three stages: transcriptions, chat completions, speech."""

    id = "openai"
    BASE_URL = "https://api.openai.com/v1"

    def __init__(
        self,
        api_key: str,
        settings: TranslationSettings,
        transport: Transport = urllib_transport,
        base_url: str = BASE_URL,
    ) -> None:
        self._api_key = api_key
        self._settings = settings
        self._transport = transport
        self._base_url = base_url.rstrip("/")

    def _headers(self, content_type: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}", "Content-Type": content_type}

    def _check(self, stage: str, response: HttpResponse) -> None:
        if 200 <= response.status < 300:
            return
        detail = ""
        try:
            parsed = json.loads(response.body.decode("utf-8", "replace"))
            detail = str((parsed.get("error") or {}).get("message") or "")
        except ValueError, AttributeError:
            detail = ""
        message = f"OpenAI {stage} request failed (HTTP {response.status})"
        if detail:
            message += f": {_scrub(detail, self._api_key)}"
        # 401/403 = bad key: surface as a config problem, not a 502.
        status = 401 if response.status in (401, 403) else 502
        raise TranslationError(stage, message, status_code=status)

    def transcribe(self, wav_bytes: bytes, source_language: str) -> tuple[str, str | None]:
        boundary = f"----vcclient-{uuid.uuid4().hex}"
        parts: list[bytes] = []

        def field_part(name: str, value: str) -> None:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())

        field_part("model", self._settings.stt_model)
        field_part("response_format", "json")
        if source_language != "auto":
            field_part("language", source_language)
        parts.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                f'filename="utterance.wav"\r\nContent-Type: audio/wav\r\n\r\n'
            ).encode()
            + wav_bytes
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode())
        response = self._transport(
            "POST",
            f"{self._base_url}/audio/transcriptions",
            self._headers(f"multipart/form-data; boundary={boundary}"),
            b"".join(parts),
        )
        self._check("stt", response)
        try:
            parsed = json.loads(response.body.decode("utf-8"))
        except ValueError as exc:
            raise TranslationError("stt", "OpenAI transcription returned invalid JSON.") from exc
        text = str(parsed.get("text") or "").strip()
        detected = parsed.get("language")
        return text, str(detected) if detected else None

    def translate(self, text: str, source_language: str, target_language: str) -> str:
        source = "the detected source language" if source_language == "auto" else language_name(source_language)
        payload = {
            "model": self._settings.translate_model,
            "temperature": 0,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        f"You are a translator. Translate the user's text from {source} "
                        f"into {language_name(target_language)}. Output only the "
                        "translation, with no quotes, notes, or explanation. Preserve "
                        "names, numbers, and tone."
                    ),
                },
                {"role": "user", "content": text},
            ],
        }
        response = self._transport(
            "POST",
            f"{self._base_url}/chat/completions",
            self._headers("application/json"),
            json.dumps(payload).encode(),
        )
        self._check("translate", response)
        try:
            parsed = json.loads(response.body.decode("utf-8"))
            content = parsed["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise TranslationError("translate", "OpenAI translation returned an unexpected response.") from exc
        return str(content).strip()

    def synthesize(self, text: str, voice: str) -> bytes:
        payload = {
            "model": self._settings.tts_model,
            "voice": voice,
            "input": text,
            "response_format": "wav",
        }
        response = self._transport(
            "POST",
            f"{self._base_url}/audio/speech",
            self._headers("application/json"),
            json.dumps(payload).encode(),
        )
        self._check("tts", response)
        if not response.body:
            raise TranslationError("tts", "OpenAI TTS returned empty audio.")
        return response.body


def make_provider(
    settings: TranslationSettings,
    api_key: str,
    transport: Transport = urllib_transport,
) -> TranslationProvider:
    if settings.provider == "openai":
        if not api_key:
            raise TranslationError(
                "config",
                "No OpenAI API key saved. Enter one in the translation panel settings.",
                status_code=409,
            )
        return OpenAIProvider(api_key, settings, transport=transport)
    raise ProviderNotImplemented(settings.provider)


# --- pipeline ----------------------------------------------------------------


@dataclass
class TranslationResult:
    transcript: str = ""
    detected_language: str | None = None
    translation: str = ""
    audio_wav: bytes | None = None
    stage_errors: dict[str, str] = field(default_factory=dict)
    timings_ms: dict[str, float] = field(default_factory=dict)
    provider: str = "openai"
    source_language: str = "auto"
    target_language: str = "en"
    tts_voice: str = "alloy"
    # See module docstring: bulk conversion is bound to the live session,
    # so output is voice-matched TTS playback, not RVC-converted audio.
    rvc_routing: str = "unavailable_bulk_bound_to_live_session"

    @property
    def ok(self) -> bool:
        return bool(self.transcript) and not self.stage_errors


def run_pipeline(
    provider: TranslationProvider,
    wav_bytes: bytes,
    settings: TranslationSettings,
    *,
    source_language: str | None = None,
    target_language: str | None = None,
    tts_voice: str | None = None,
    clock: Callable[[], float] = time.perf_counter,
) -> TranslationResult:
    """STT -> MT -> TTS with per-stage failure isolation.

    Raises TranslationError only when transcription itself fails (nothing
    usable to return). Later-stage failures land in ``stage_errors`` and
    the transcript/translation already obtained is preserved.
    """
    source = source_language or settings.source_language
    target = target_language or settings.target_language
    voice = tts_voice or settings.tts_voice
    if source not in _LANGUAGE_CODES or target not in _LANGUAGE_CODES or target == "auto":
        raise TranslationError("config", "Unknown source or target language.", status_code=422)
    if voice not in TTS_VOICES:
        raise TranslationError("config", f"Unknown TTS voice: {voice}", status_code=422)

    result = TranslationResult(
        provider=getattr(provider, "id", settings.provider),
        source_language=source,
        target_language=target,
        tts_voice=voice,
    )

    start = clock()
    transcript, detected = provider.transcribe(wav_bytes, source)
    result.timings_ms["stt"] = round((clock() - start) * 1000.0, 1)
    result.transcript = transcript
    result.detected_language = detected
    if not transcript:
        result.stage_errors["stt"] = "No speech detected in the recording."
        return result

    effective_source = detected or source
    if effective_source == target:
        # Already in the target language: skip MT (and its cost), still speak it.
        result.translation = transcript
    else:
        start = clock()
        try:
            result.translation = provider.translate(transcript, effective_source, target)
        except TranslationError as exc:
            result.stage_errors["translate"] = str(exc)
            return result
        finally:
            result.timings_ms["translate"] = round((clock() - start) * 1000.0, 1)

    start = clock()
    try:
        result.audio_wav = provider.synthesize(result.translation, voice)
    except TranslationError as exc:
        result.stage_errors["tts"] = str(exc)
    finally:
        result.timings_ms["tts"] = round((clock() - start) * 1000.0, 1)
    return result
