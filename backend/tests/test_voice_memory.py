"""Batch2 1+7: auto pitch matching + per-voice settings memory."""

import io
import math
import wave
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from vcclient.domain.voice_memory import (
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
from vcclient.server import vcserver_rest_api_voice_memory as api


def tone(freq: float, sr: int = 16000, sec: float = 1.0) -> np.ndarray:
    t = np.arange(int(sr * sec)) / sr
    # Harmonic stack reads as voiced to the autocorrelation F0 estimator.
    return (0.5 * np.sin(2 * math.pi * freq * t) + 0.25 * np.sin(4 * math.pi * freq * t)).astype(np.float32)


def wav_bytes(samples: np.ndarray, sr: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sr)
        wav.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
    return buf.getvalue()


FEMALE = TargetVoice(median_f0_hz=200, low_f0_hz=165, high_f0_hz=255, source="manual", confidence="medium")


def test_suggest_pitch_shift_semitone_math():
    match = suggest_pitch_shift(100.0, FEMALE)
    assert match.suggested_pitch_shift == 12  # one octave up
    assert match.resulting_median_f0_hz == pytest.approx(200.0, abs=0.5)
    assert match.within_target_range and not match.clamped
    assert suggest_pitch_shift(200.0, FEMALE).suggested_pitch_shift == 0
    assert suggest_pitch_shift(400.0, FEMALE).suggested_pitch_shift == -12


def test_suggest_pitch_shift_clamps_and_non_f0():
    deep = TargetVoice(median_f0_hz=55, low_f0_hz=50, high_f0_hz=70, source="manual", confidence="medium")
    match = suggest_pitch_shift(600.0, deep)  # raw ≈ -41 semitones
    assert match.suggested_pitch_shift == -24 and match.clamped
    assert not match.within_target_range
    no_f0 = suggest_pitch_shift(100.0, FEMALE, supports_f0=False)
    assert no_f0.suggested_pitch_shift is None
    assert no_f0.alternative_input_pitch_shift == 12
    assert any("no F0" in w for w in no_f0.warnings)
    with pytest.raises(ValueError):
        suggest_pitch_shift(10.0, FEMALE)


def test_estimate_target_labeled_heuristics():
    female = estimate_target("Anime Female Voice v2")
    assert female and female.source == "name_heuristic" and female.confidence == "low"
    assert "not measured" in female.label
    # Word boundaries: "female"/"woman" must not read as male/man.
    assert estimate_target("woman").median_f0_hz == 200
    assert estimate_target("Deep Male").median_f0_hz == 115  # gender token before deep in list order? male wins
    assert estimate_target("plain-voice", ["bass"]).source == "tags_heuristic"
    assert estimate_target("plain-voice") is None
    assert estimate_target("Sakura") is None  # no gender guessing from names


def test_f0_profile_and_target_from_sample():
    profile = f0_profile(tone(120.0), 16000)
    assert profile.median_f0_hz == pytest.approx(120.0, abs=6)
    assert profile.p10_f0_hz <= profile.median_f0_hz <= profile.p90_f0_hz
    target = target_from_sample(tone(220.0), 16000)
    assert target.source == "sample_audio" and target.confidence == "high"
    assert target.median_f0_hz == pytest.approx(220.0, abs=10)
    with pytest.raises(ValueError):
        f0_profile(np.zeros(16000, dtype=np.float32), 16000)


def test_voice_settings_validation_and_defaults():
    assert VoiceSettings().pitch_shift == 0
    assert VoiceSettings().output_effects.enabled is False
    with pytest.raises(ValueError):
        VoiceSettings(pitch_shift=25)
    with pytest.raises(ValueError):
        VoiceSettings(index_ratio=1.5)
    with pytest.raises(ValueError):
        TargetVoice(median_f0_hz=100, low_f0_hz=150, high_f0_hz=200, source="manual", confidence="medium")


def test_store_roundtrip_reset_and_corrupt(tmp_path):
    path = tmp_path / "voice_memory.json"
    store = VoiceMemoryStore(path)
    assert store.get("m1") is None
    store.put("m1", VoiceMemory(settings=VoiceSettings(pitch_shift=5, index_ratio=0.7)))
    fresh = VoiceMemoryStore(path)
    assert fresh.get("m1").settings.pitch_shift == 5
    payload = apply_payload("m1", fresh.get("m1"))
    assert payload["has_memory"] and payload["model_update"]["index_ratio"] == 0.7
    fresh.reset("m1")
    defaults = apply_payload("m1", VoiceMemoryStore(path).get("m1"))
    assert defaults["has_memory"] is False
    assert defaults["model_update"] == {
        "pitch_shift": 0,
        "formant_shift": 0.0,
        "index_ratio": 0.0,
        "input_pitch_shift": 0,
    }
    assert defaults["output_effects"]["enabled"] is False
    path.write_text("{not json", encoding="utf-8")
    corrupt = VoiceMemoryStore(path)
    assert corrupt.load().models == {} and corrupt.load_error


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_store", VoiceMemoryStore(tmp_path / "vm.json"))
    models = {
        "m1": SimpleNamespace(
            id="m1",
            name="Anime Female",
            supports_f0=True,
            has_index=True,
            sample_rate=40000,
            embedder="auto",
            metadata_embedder=None,
            pitch_shift=3,
            formant_shift=0.5,
            index_ratio=0.6,
            input_pitch_shift=0,
            capabilities=None,
        ),
        "m2": SimpleNamespace(
            id="m2",
            name="Plain",
            supports_f0=False,
            has_index=False,
            sample_rate=40000,
            embedder="auto",
            metadata_embedder=None,
            pitch_shift=0,
            formant_shift=0.0,
            index_ratio=0.0,
            input_pitch_shift=0,
            capabilities=None,
        ),
    }
    monkeypatch.setattr(api, "_catalog", lambda: models)
    monkeypatch.setattr(api, "_tags", lambda model_id: [])
    app = FastAPI()
    app.include_router(api.RestAPIVoiceMemory().router)
    return TestClient(app)


def test_api_memory_lifecycle(client):
    detail = client.get("/api/domain/voice-memory/m1").json()
    assert detail["has_memory"] is False
    assert detail["target_estimate"]["source"] == "name_heuristic"
    remembered = client.post("/api/domain/voice-memory/m1/remember-current").json()
    assert remembered["has_memory"] and remembered["settings"]["pitch_shift"] == 3
    applied = client.get("/api/domain/voice-memory/m1/apply").json()
    assert applied["model_update"]["index_ratio"] == 0.6
    assert applied["output_effects"]["enabled"] is False
    reset = client.delete("/api/domain/voice-memory/m1").json()
    assert reset["has_memory"] is False and reset["settings"]["pitch_shift"] == 0
    assert client.get("/api/domain/voice-memory/nope").status_code == 404


def test_api_pitch_match_flow(client):
    # No user profile yet -> honest 422.
    assert client.post("/api/domain/voice-memory/m1/pitch-match", json={}).status_code == 422
    profile = client.post(
        "/api/domain/voice-memory/user-voice/sample",
        files={"audio_file": ("me.wav", wav_bytes(tone(100.0)), "audio/wav")},
    ).json()
    assert profile["median_f0_hz"] == pytest.approx(100.0, abs=6)
    match = client.post("/api/domain/voice-memory/m1/pitch-match", json={"apply": True}).json()
    assert match["suggested_pitch_shift"] == pytest.approx(12, abs=1)  # 100 -> ~200 Hz estimate
    assert match["target"]["confidence"] == "low"
    detail = client.get("/api/domain/voice-memory/m1").json()
    assert detail["settings"]["pitch_shift"] == match["suggested_pitch_shift"]
    assert detail["pitch_match"]["suggested_pitch_shift"] == match["suggested_pitch_shift"]
    # Non-F0 model with manual target: input-pitch alternative, stored.
    client.put("/api/domain/voice-memory/user-voice", json={"median_f0_hz": 100})
    no_f0 = client.post(
        "/api/domain/voice-memory/m2/pitch-match",
        json={
            "target": {
                "median_f0_hz": 200,
                "low_f0_hz": 165,
                "high_f0_hz": 255,
                "source": "manual",
                "confidence": "medium",
            }
        },
    ).json()
    assert no_f0["suggested_pitch_shift"] is None
    assert no_f0["alternative_input_pitch_shift"] == 12
    # Plain model, no target anywhere -> honest 422 asking for sample/manual.
    client.delete("/api/domain/voice-memory/m2")
    assert client.post("/api/domain/voice-memory/m2/pitch-match", json={}).status_code == 422


def test_api_target_sample_and_manual_settings(client):
    target = client.post(
        "/api/domain/voice-memory/m2/target-sample",
        files={"audio_file": ("target.wav", wav_bytes(tone(220.0)), "audio/wav")},
    ).json()
    assert target["source"] == "sample_audio"
    assert target["median_f0_hz"] == pytest.approx(220.0, abs=10)
    updated = client.put(
        "/api/domain/voice-memory/m2",
        json={
            "settings": {
                "pitch_shift": -2,
                "formant_shift": -0.5,
                "index_ratio": 0.3,
                "input_pitch_shift": 1,
                "output_effects": {"enabled": True, "eq_low_db": 3.0},
            }
        },
    ).json()
    assert updated["settings"]["output_effects"]["enabled"] is True
    assert updated["target"]["source"] == "sample_audio"  # partial merge keeps target
    bad = client.put("/api/domain/voice-memory/m2", json={"settings": {"pitch_shift": 99}})
    assert bad.status_code == 422
    all_data = client.get("/api/domain/voice-memory").json()
    assert {m["model_id"] for m in all_data["models"]} == {"m1", "m2"}
