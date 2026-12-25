"""Batch4 feature 6: live translation voice (sentence push-to-talk).

Mocked HTTP end-to-end: no real keys, no network. Asserts the key is
write-only (never echoed in responses, never in logs, never in error
messages) and that later-stage failures leave the transcript usable.
"""

import base64
import json
import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from vcclient.domain.translation import (
    HttpResponse,
    OpenAIProvider,
    ProviderNotImplemented,
    TranslationError,
    TranslationSettings,
    estimate_latency,
    make_provider,
    run_pipeline,
)
from vcclient.server.vcserver_rest_api_translation import RestAPITranslation

FAKE_KEY = "sk-test-FAKEKEY-do-not-echo-1234567890"
FAKE_WAV = b"RIFF" + b"\x00" * 100
TTS_WAV = b"RIFF-fake-tts-audio"


class FakeTransport:
    """Records requests; routes by URL suffix. fail_stage forces an error."""

    def __init__(self, fail_stage: str | None = None, detected: str | None = "ja"):
        self.calls: list[tuple[str, str, dict, bytes]] = []
        self.fail_stage = fail_stage
        self.detected = detected

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        if url.endswith("/audio/transcriptions"):
            if self.fail_stage == "stt":
                return self._error(500, "stt exploded")
            payload = {"text": "こんにちは、元気ですか？"}
            if self.detected:
                payload["language"] = self.detected
            return HttpResponse(200, json.dumps(payload).encode(), "application/json")
        if url.endswith("/chat/completions"):
            if self.fail_stage == "translate":
                return self._error(500, "translate exploded")
            payload = {"choices": [{"message": {"content": "Hello, how are you?"}}]}
            return HttpResponse(200, json.dumps(payload).encode(), "application/json")
        if url.endswith("/audio/speech"):
            if self.fail_stage == "tts":
                return self._error(500, "tts exploded")
            return HttpResponse(200, TTS_WAV, "audio/wav")
        raise AssertionError(f"unexpected URL {url}")

    @staticmethod
    def _error(status, message):
        return HttpResponse(status, json.dumps({"error": {"message": message}}).encode(), "application/json")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_TRANSLATION_SETTINGS_PATH", str(tmp_path / "translation.json"))
    monkeypatch.setenv("FORGE_TRANSLATION_KEY_PATH", str(tmp_path / "translation_api_key.txt"))
    transport = FakeTransport()
    app = FastAPI()
    app.include_router(RestAPITranslation(transport=transport).router)
    return TestClient(app), transport


def _enable(client: TestClient, **overrides):
    settings = {"enabled": True, "source_language": "ja", "target_language": "en", **overrides}
    res = client.put("/api/domain/translation/settings", json=settings)
    assert res.status_code == 200, res.text
    return res


# --- domain ------------------------------------------------------------------


def test_defaults_off_and_validation():
    settings = TranslationSettings()
    assert settings.enabled is False
    assert settings.provider == "openai"
    with pytest.raises(ValidationError):
        TranslationSettings(target_language="auto")
    with pytest.raises(ValidationError):
        TranslationSettings(source_language="xx")
    with pytest.raises(ValidationError):
        TranslationSettings(tts_voice="not-a-voice")


def test_latency_estimate_is_honest_sentence_mode():
    est = estimate_latency(utterance_seconds=5.0)
    assert est["realtime_simultaneous"] is False
    assert est["mode"] == "sentence_push_to_talk"
    lo, hi = est["pipeline_after_release_ms"]
    assert 1000 <= lo < hi <= 5000
    assert est["total_from_speech_start_ms"][0] == 5000 + lo


def test_pipeline_end_to_end_mocked():
    transport = FakeTransport()
    settings = TranslationSettings(enabled=True, source_language="ja", target_language="en")
    provider = OpenAIProvider(FAKE_KEY, settings, transport=transport)
    result = run_pipeline(provider, FAKE_WAV, settings)
    assert result.ok
    assert result.transcript == "こんにちは、元気ですか？"
    assert result.detected_language == "ja"
    assert result.translation == "Hello, how are you?"
    assert result.audio_wav == TTS_WAV
    assert result.rvc_routing == "unavailable_bulk_bound_to_live_session"
    assert set(result.timings_ms) == {"stt", "translate", "tts"}
    # Key travels only in the Authorization header, to the provider.
    for _method, _url, headers, body in transport.calls:
        assert headers["Authorization"] == f"Bearer {FAKE_KEY}"
        assert FAKE_KEY.encode() not in body
    # STT request is multipart with the WAV and language hint.
    stt_body = transport.calls[0][3]
    assert FAKE_WAV in stt_body and b'name="language"' in stt_body


def test_same_language_skips_translation_call():
    transport = FakeTransport(detected="en")
    settings = TranslationSettings(enabled=True, source_language="auto", target_language="en")
    result = run_pipeline(OpenAIProvider(FAKE_KEY, settings, transport=transport), FAKE_WAV, settings)
    assert result.translation == result.transcript
    assert not any(url.endswith("/chat/completions") for _m, url, _h, _b in transport.calls)
    assert result.audio_wav == TTS_WAV


@pytest.mark.parametrize("fail_stage,kept", [("translate", "transcript"), ("tts", "translation")])
def test_later_stage_failure_keeps_text_usable(fail_stage, kept):
    transport = FakeTransport(fail_stage=fail_stage)
    settings = TranslationSettings(enabled=True, source_language="ja", target_language="en")
    result = run_pipeline(OpenAIProvider(FAKE_KEY, settings, transport=transport), FAKE_WAV, settings)
    assert result.transcript
    assert fail_stage in result.stage_errors
    assert result.audio_wav is None
    if kept == "translation":
        assert result.translation == "Hello, how are you?"


def test_stt_failure_raises_and_missing_key_and_unimplemented_provider():
    settings = TranslationSettings(enabled=True)
    with pytest.raises(TranslationError) as exc:
        run_pipeline(OpenAIProvider(FAKE_KEY, settings, transport=FakeTransport("stt")), FAKE_WAV, settings)
    assert exc.value.stage == "stt"
    with pytest.raises(TranslationError) as exc:
        make_provider(settings, "")
    assert exc.value.status_code == 409
    with pytest.raises(ProviderNotImplemented):
        make_provider(TranslationSettings(provider="gemini"), FAKE_KEY)
    with pytest.raises(ProviderNotImplemented):
        make_provider(TranslationSettings(provider="local"), "")


def test_provider_error_never_contains_key():
    def leaky_transport(method, url, headers, body):
        # Even if a provider echoed the key back, we scrub it.
        return HttpResponse(401, json.dumps({"error": {"message": f"bad key {FAKE_KEY}"}}).encode())

    settings = TranslationSettings(enabled=True)
    provider = OpenAIProvider(FAKE_KEY, settings, transport=leaky_transport)
    with pytest.raises(TranslationError) as exc:
        provider.transcribe(FAKE_WAV, "ja")
    assert FAKE_KEY not in str(exc.value)
    assert exc.value.status_code == 401


# --- router ------------------------------------------------------------------


def test_status_shape_and_privacy_cost_notes(client):
    http, _transport = client
    res = http.get("/api/domain/translation")
    assert res.status_code == 200
    data = res.json()
    assert data["settings"]["enabled"] is False
    assert data["has_key"] is False
    assert data["latency_estimate"]["realtime_simultaneous"] is False
    assert "sent to OpenAI" in data["privacy"]
    assert "Billed to your OpenAI account" in data["cost"]
    implemented = {p["id"]: p["implemented"] for p in data["providers"]}
    assert implemented == {"openai": True, "gemini": False, "local": False}
    assert any(lang["code"] == "ja" for lang in data["languages"])


def test_key_is_write_only_never_echoed_or_logged(client, caplog):
    http, _transport = client
    with caplog.at_level(logging.DEBUG):
        res = http.put("/api/domain/translation/key", json={"api_key": FAKE_KEY})
        assert res.status_code == 200
        assert res.json() == {"has_key": True}
        assert FAKE_KEY not in res.text
        status = http.get("/api/domain/translation/status")
        assert status.json()["has_key"] is True
        assert FAKE_KEY not in status.text
        _enable(http)
        done = http.post(
            "/api/domain/translation/translate",
            files={"audio_file": ("utterance.wav", FAKE_WAV, "audio/wav")},
        )
        assert done.status_code == 200, done.text
        assert FAKE_KEY not in done.text
    assert FAKE_KEY not in caplog.text
    # Delete clears it.
    assert http.delete("/api/domain/translation/key").json() == {"has_key": False}
    assert http.get("/api/domain/translation").json()["has_key"] is False


def test_translate_end_to_end_via_router(client):
    http, transport = client
    http.put("/api/domain/translation/key", json={"api_key": FAKE_KEY})
    _enable(http)
    res = http.post(
        "/api/domain/translation/translate",
        files={"audio_file": ("utterance.wav", FAKE_WAV, "audio/wav")},
        data={"target_language": "en", "tts_voice": "nova"},
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["transcript"] == "こんにちは、元気ですか？"
    assert data["translation"] == "Hello, how are you?"
    assert base64.b64decode(data["audio_base64"]) == TTS_WAV
    assert data["stage_errors"] == {}
    assert data["tts_voice"] == "nova"
    # Voice override reached the TTS request.
    tts_body = json.loads(transport.calls[-1][3])
    assert tts_body["voice"] == "nova" and tts_body["response_format"] == "wav"


def test_translate_disabled_and_no_key_and_empty(client):
    http, _transport = client
    files = {"audio_file": ("utterance.wav", FAKE_WAV, "audio/wav")}
    res = http.post("/api/domain/translation/translate", files=files)
    assert res.status_code == 409
    assert res.json()["code"] == "translation_disabled"
    _enable(http)
    res = http.post("/api/domain/translation/translate", files=files)
    assert res.status_code == 409  # no key saved
    assert "No OpenAI API key" in res.json()["message"]
    http.put("/api/domain/translation/key", json={"api_key": FAKE_KEY})
    res = http.post(
        "/api/domain/translation/translate",
        files={"audio_file": ("utterance.wav", b"", "audio/wav")},
    )
    assert res.status_code == 422


def test_translate_tts_failure_returns_transcript(client, monkeypatch, tmp_path):
    http, _transport = client
    http.put("/api/domain/translation/key", json={"api_key": FAKE_KEY})
    _enable(http)
    # Swap in a transport whose TTS stage fails.
    app = FastAPI()
    app.include_router(RestAPITranslation(transport=FakeTransport(fail_stage="tts")).router)
    failing = TestClient(app)
    res = failing.post(
        "/api/domain/translation/translate",
        files={"audio_file": ("utterance.wav", FAKE_WAV, "audio/wav")},
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["transcript"] and data["translation"]
    assert data["audio_base64"] is None
    assert "tts" in data["stage_errors"]
