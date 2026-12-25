"""Batch 5 feature 8: accent-flavor presets (formant/prosody coloring).

Synthetic-signal tests: bypass bit-identical, formant-envelope shift
measurable and monotonic in strength, pitch preserved, no clipping blowup,
declared latency, prosody F0 hook, router persistence/toggle/profiles.
"""

import math

import numpy as np
import pytest
from pydantic import ValidationError

from vcclient.domain.accent import (
    DISCLAIMER,
    PROFILES,
    AccentFlavorProcessor,
    AccentSettings,
    accent_params,
    benchmark_accent,
    list_profiles,
    scale_pitch_contour,
)

SR = 48000


def _vowel(seconds: float = 2.0, f0: float = 120.0, formant_hz: float = 900.0) -> np.ndarray:
    """Harmonic stack whose spectral envelope peaks at ``formant_hz``."""
    t = np.arange(int(SR * seconds)) / SR
    x = np.zeros_like(t)
    for n in range(1, 40):
        freq = f0 * n
        amp = math.exp(-0.5 * (math.log2(freq / formant_hz) / 0.35) ** 2) / n**0.3
        x += amp * np.sin(2 * math.pi * freq * t)
    return (0.5 * x / np.abs(x).max()).astype(np.float32)


def _run(x: np.ndarray, settings: AccentSettings, chunk: int = 4800) -> np.ndarray:
    proc = AccentFlavorProcessor()
    return np.concatenate([proc.process(x[i : i + chunk], SR, settings) for i in range(0, x.size, chunk)])


def _formant_centroid(y: np.ndarray) -> float:
    """Power-weighted spectral centroid in the formant band (300–2500 Hz)."""
    seg = y[SR // 2 :]  # skip declared latency + gain settle
    power = np.abs(np.fft.rfft(seg * np.hanning(seg.size))) ** 2
    freqs = np.fft.rfftfreq(seg.size, 1 / SR)
    band = (freqs >= 300) & (freqs <= 2500)
    return float((freqs[band] * power[band]).sum() / power[band].sum())


def test_defaults_off_and_bypass_bit_identical():
    x = np.random.default_rng(0).standard_normal(10000).astype(np.float32) * 0.1
    proc = AccentFlavorProcessor()
    assert AccentSettings().enabled is False
    assert proc.process(x, SR, AccentSettings()) is x
    assert proc.process(x, SR, AccentSettings(enabled=True, strength=0.0)) is x


def test_settings_validation_bounds():
    with pytest.raises(ValidationError):
        AccentSettings(strength=1.5)
    with pytest.raises(ValidationError):
        AccentSettings(profile="pirate")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        AccentSettings(blend_mix=-0.1)


def test_profile_catalog_is_flavor_labeled():
    profiles = list_profiles()
    assert {p.id for p in profiles} == {
        "general_american",
        "british_rp",
        "australian",
        "indian_english",
        "french_accented_english",
    }
    for profile in profiles:
        assert profile.label.endswith("flavor")  # respectful, honest labeling
        assert profile.description
    assert "not guaranteed accent conversion" in DISCLAIMER
    assert "flavor" in DISCLAIMER


def test_strength_mapping_monotonic():
    for profile_id in PROFILES:
        params = [
            accent_params(AccentSettings(enabled=True, profile=profile_id, strength=s))  # type: ignore[arg-type]
            for s in (0.0, 0.25, 0.5, 0.75, 1.0)
        ]
        for field in (
            "formant_shift_low_semitones",
            "formant_shift_mid_semitones",
            "formant_shift_high_semitones",
            "pitch_mean_shift_semitones",
        ):
            magnitudes = [abs(getattr(p, field)) for p in params]
            assert magnitudes == sorted(magnitudes), (profile_id, field)
        for band_index in range(len(params[0].eq_bands)):
            magnitudes = [abs(p.eq_bands[band_index].gain_db) for p in params]
            assert magnitudes == sorted(magnitudes), (profile_id, band_index)
        # Prosody hints interpolate from neutral (1.0) toward the profile.
        assert params[0].pitch_range_scale == 1.0
        assert params[0].rate_hint == 1.0


def test_formant_shift_measurable_and_monotonic_in_strength():
    x = _vowel()
    base = _formant_centroid(x)
    # Australian shifts formants up; General American shifts them down.
    up = [
        _formant_centroid(_run(x, AccentSettings(enabled=True, profile="australian", strength=s)))
        for s in (0.25, 0.5, 1.0)
    ]
    down = [
        _formant_centroid(_run(x, AccentSettings(enabled=True, profile="general_american", strength=s)))
        for s in (0.25, 0.5, 1.0)
    ]
    assert up[0] < up[1] < up[2]
    assert down[0] > down[1] > down[2]
    assert up[2] > base + 40.0  # clearly measurable at full strength
    assert down[2] < base - 25.0


def test_pitch_preserved_phase_untouched():
    # A pure tone stays at the same frequency: the stage is a real-valued
    # spectral gain, so F0/timing cannot move.
    t = np.arange(SR * 2) / SR
    x = (0.4 * np.sin(2 * math.pi * 200 * t)).astype(np.float32)
    y = _run(x, AccentSettings(enabled=True, profile="australian", strength=1.0))
    seg = y[SR // 2 :]
    spectrum = np.abs(np.fft.rfft(seg * np.hanning(seg.size)))
    freqs = np.fft.rfftfreq(seg.size, 1 / SR)
    assert float(freqs[np.argmax(spectrum)]) == pytest.approx(200.0, abs=2.0)


def test_no_clipping_blowup_on_loud_input():
    rng = np.random.default_rng(1)
    t = np.arange(SR * 2) / SR
    loud = (0.99 * np.sin(2 * math.pi * 220 * t) + 0.3 * rng.standard_normal(t.size)).astype(np.float32)
    for profile_id in PROFILES:
        y = _run(loud, AccentSettings(enabled=True, profile=profile_id, strength=1.0))  # type: ignore[arg-type]
        assert np.all(np.isfinite(y))
        assert float(np.abs(y).max()) <= 1.0
        assert float(np.sqrt(np.mean(y**2))) <= 1.5 * float(np.sqrt(np.mean(loud**2)))


def test_level_roughly_preserved_and_silence_stays_silent():
    x = _vowel()
    y = _run(x, AccentSettings(enabled=True, profile="british_rp", strength=1.0))
    ratio = float(np.sqrt(np.mean(y[SR // 2 :] ** 2)) / np.sqrt(np.mean(x**2)))
    assert 0.5 < ratio < 1.5
    silent = _run(np.zeros(SR, dtype=np.float32), AccentSettings(enabled=True, strength=1.0))
    assert float(np.abs(silent).max()) < 1e-6


def test_declared_latency_and_leading_zeros():
    assert AccentSettings().declared_latency_ms(SR) == 0.0
    on = AccentSettings(enabled=True)
    assert on.declared_latency_ms(SR) == pytest.approx(1024 / 48.0)
    assert on.declared_latency_ms(16000) == pytest.approx(512 / 16.0)
    y = _run(_vowel(), on)
    assert np.all(y[:1024] == 0.0)  # exactly the declared frame


def test_length_preserved_for_odd_chunks():
    x = _vowel(seconds=1.0)
    proc = AccentFlavorProcessor()
    settings = AccentSettings(enabled=True)
    total = 0
    for size in (1, 17, 1000, 12345, 999, x.size - 14362):
        out = proc.process(x[total : total + size], SR, settings)
        assert out.shape == (size,)
        total += size
    assert total == x.size


def test_pitch_contour_hook_scales_range_and_keeps_unvoiced():
    f0 = np.array([0.0, 100.0, 150.0, 200.0, 0.0, 300.0], dtype=np.float32)
    # Bypass paths return the input unchanged.
    assert scale_pitch_contour(f0, AccentSettings()) is f0
    assert scale_pitch_contour(f0, AccentSettings(enabled=True, prosody_hints=False)) is f0
    # RP widens pitch movement (range scale > 1 at full strength).
    widened = scale_pitch_contour(f0, AccentSettings(enabled=True, profile="british_rp", strength=1.0))
    assert widened[0] == 0.0 and widened[4] == 0.0  # unvoiced preserved
    assert widened[5] / widened[1] > f0[5] / f0[1]
    # Indian English narrows it.
    narrowed = scale_pitch_contour(f0, AccentSettings(enabled=True, profile="indian_english", strength=1.0))
    assert narrowed[5] / narrowed[1] < f0[5] / f0[1]


def test_rvc_blend_hook_effective_mix():
    no_voice = AccentSettings(enabled=True, strength=1.0, blend_mix=0.8)
    assert no_voice.params.effective_blend_mix == 0.0  # no model, no blend
    with_voice = AccentSettings(enabled=True, strength=0.5, blend_model_id="voice-b", blend_mix=0.8)
    assert with_voice.params.effective_blend_mix == pytest.approx(0.4)


def test_benchmark_reports_latency():
    result = benchmark_accent(seconds=0.5)
    assert result["declared_latency_ms"] == pytest.approx(1024 / 48.0, abs=0.01)
    assert result["realtime_factor"] > 1.0


def test_router_endpoints_toggle_profiles_and_persistence():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from vcclient.server.vcserver_rest_api_accent import RestAPIAccent

    app = FastAPI()
    app.include_router(RestAPIAccent().router)
    client = TestClient(app)

    initial = client.get("/api/domain/accent").json()
    assert initial["accent"]["enabled"] is False  # default off
    assert "not guaranteed accent conversion" in initial["disclaimer"]
    assert len(initial["profiles"]) == 5

    profiles = client.get("/api/domain/accent/profiles").json()
    assert all(p["label"].endswith("flavor") for p in profiles["profiles"])

    saved = client.put(
        "/api/domain/accent",
        json={"enabled": True, "profile": "australian", "strength": 0.8},
    ).json()
    assert saved["accent"]["profile"] == "australian"
    assert saved["params"]["formant_shift_mid_semitones"] == pytest.approx(1.2)
    assert saved["declared_latency_ms"]["48000"] == pytest.approx(1024 / 48.0, abs=0.01)
    # Persisted across a fresh read (sidecar next to isolated test config,
    # or the settings mechanism once the parent adds the field).
    assert client.get("/api/domain/accent").json()["accent"]["enabled"] is True

    toggled = client.post("/api/domain/accent/toggle").json()
    assert toggled["accent"]["enabled"] is False
    assert toggled["accent"]["strength"] == 0.8  # strength/profile kept
    assert toggled["declared_latency_ms"]["48000"] == 0.0
    assert client.post("/api/domain/accent/toggle").json()["accent"]["enabled"] is True

    assert client.put("/api/domain/accent", json={"strength": 2.0}).status_code == 422
    assert client.put("/api/domain/accent", json={"profile": "pirate"}).status_code == 422
    # Leave the shared test config in the default-off state.
    client.put("/api/domain/accent", json={"enabled": False, "profile": "general_american", "strength": 0.5})
