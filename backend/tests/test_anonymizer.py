"""Feature 9: voice anonymizer preset (pitch/formant disguise, no model).

Synthetic-signal tests: bypass bit-identical, pitch-shift direction and
magnitude measurable, strength mapping monotonic, no clipping blowup,
declared latency, router persistence/toggle.
"""

import numpy as np
import pytest
from pydantic import ValidationError

from vcclient.domain.anonymizer import (
    DISCLAIMER,
    AnonymizerSettings,
    VoiceAnonymizer,
    anonymizer_params,
    benchmark_anonymizer,
)

SR = 48000


def _harmonic(seconds: float = 2.0, f0: float = 200.0, amp: float = 0.4) -> np.ndarray:
    t = np.arange(int(SR * seconds)) / SR
    x = sum((amp / n) * np.sin(2 * np.pi * f0 * n * t) for n in (1, 2, 3, 4))
    return x.astype(np.float32)


def _run(x: np.ndarray, settings: AnonymizerSettings, chunk: int = 4800) -> np.ndarray:
    proc = VoiceAnonymizer()
    return np.concatenate([proc.process(x[i : i + chunk], SR, settings) for i in range(0, x.size, chunk)])


def _peak_freq(y: np.ndarray, lo: float = 80.0, hi: float = 500.0) -> float:
    seg = y[SR // 2 :]  # skip declared latency + phase-vocoder settle
    spectrum = np.abs(np.fft.rfft(seg * np.hanning(seg.size)))
    freqs = np.fft.rfftfreq(seg.size, 1 / SR)
    band = (freqs >= lo) & (freqs <= hi)
    return float(freqs[band][np.argmax(spectrum[band])])


def test_defaults_off_and_bypass_bit_identical():
    x = np.random.default_rng(0).standard_normal(10000).astype(np.float32) * 0.1
    proc = VoiceAnonymizer()
    assert AnonymizerSettings().enabled is False
    assert proc.process(x, SR, AnonymizerSettings()) is x
    assert proc.process(x, SR, AnonymizerSettings(enabled=True, strength=0.0)) is x


def test_settings_validation_bounds():
    with pytest.raises(ValidationError):
        AnonymizerSettings(strength=1.5)
    with pytest.raises(ValidationError):
        AnonymizerSettings(direction="sideways")  # type: ignore[arg-type]


def test_strength_mapping_monotonic_and_capped():
    strengths = [0.0, 0.25, 0.5, 0.75, 1.0]
    down = [anonymizer_params(s, "down") for s in strengths]
    assert [abs(p.pitch_semitones) for p in down] == sorted(abs(p.pitch_semitones) for p in down)
    assert [abs(p.formant_semitones) for p in down] == sorted(abs(p.formant_semitones) for p in down)
    assert [p.smoothing_blend for p in down] == sorted(p.smoothing_blend for p in down)
    assert [p.smoothing_width_bins for p in down] == sorted(p.smoothing_width_bins for p in down)
    # Intelligibility caps; formants move half as far as pitch.
    assert down[-1].pitch_semitones == -7.0
    assert down[-1].formant_semitones == -4.0
    assert anonymizer_params(1.0, "up").pitch_semitones == 7.0
    assert down[-1].envelope_preservation == pytest.approx(1 - 4/7, abs=1e-3)


def test_pitch_shift_direction_and_magnitude_measurable():
    x = _harmonic()
    for direction, expected in (("down", 200 * 2 ** (-7 / 12)), ("up", 200 * 2 ** (7 / 12))):
        y = _run(x, AnonymizerSettings(enabled=True, strength=1.0, direction=direction))
        assert _peak_freq(y) == pytest.approx(expected, abs=6.0)
    # Default preset (0.75 down = -5.25 st) is clearly audible.
    y = _run(x, AnonymizerSettings(enabled=True))
    assert _peak_freq(y) == pytest.approx(200 * 2 ** (-5.25 / 12), abs=6.0)


def test_measured_pitch_monotonic_in_strength():
    x = _harmonic()
    peaks = [
        _peak_freq(_run(x, AnonymizerSettings(enabled=True, strength=s, direction="down"))) for s in (0.25, 0.5, 1.0)
    ]
    assert peaks[0] > peaks[1] > peaks[2]
    assert all(p < 200.0 for p in peaks)


def test_no_clipping_blowup_on_loud_input():
    rng = np.random.default_rng(1)
    t = np.arange(SR * 2) / SR
    loud = (0.99 * np.sin(2 * np.pi * 220 * t) + 0.3 * rng.standard_normal(t.size)).astype(np.float32)
    for direction in ("down", "up"):
        y = _run(loud, AnonymizerSettings(enabled=True, strength=1.0, direction=direction))
        assert np.all(np.isfinite(y))
        assert float(np.abs(y).max()) <= 1.0
        assert float(np.sqrt(np.mean(y**2))) <= 1.5 * float(np.sqrt(np.mean(loud**2)))


def test_level_roughly_preserved_and_silence_stays_silent():
    x = _harmonic()
    y = _run(x, AnonymizerSettings(enabled=True))
    ratio = float(np.sqrt(np.mean(y[SR // 2 :] ** 2)) / np.sqrt(np.mean(x**2)))
    assert 0.5 < ratio < 1.5
    silent = _run(np.zeros(SR, dtype=np.float32), AnonymizerSettings(enabled=True, strength=1.0))
    assert float(np.abs(silent).max()) < 1e-6


def test_declared_latency_and_leading_zeros():
    assert AnonymizerSettings().declared_latency_ms(SR) == 0.0
    on = AnonymizerSettings(enabled=True)
    assert on.declared_latency_ms(SR) == pytest.approx(1024 / 48.0)
    assert on.declared_latency_ms(16000) == pytest.approx(512 / 16.0)
    y = _run(_harmonic(), on)
    assert np.all(y[:1024] == 0.0)  # exactly the declared frame


def test_length_preserved_for_odd_chunks():
    x = _harmonic(seconds=1.0)
    proc = VoiceAnonymizer()
    settings = AnonymizerSettings(enabled=True)
    total = 0
    for size in (1, 17, 1000, 12345, 999, x.size - 14362):
        out = proc.process(x[total : total + size], SR, settings)
        assert out.shape == (size,)
        total += size
    assert total == x.size


def test_benchmark_reports_latency():
    result = benchmark_anonymizer(seconds=0.5)
    assert result["declared_latency_ms"] == pytest.approx(1024 / 48.0, abs=0.01)
    assert result["realtime_factor"] > 1.0


def test_disclaimer_is_honest():
    assert "not guaranteed anonymity" in DISCLAIMER
    assert "voice-biometric" in DISCLAIMER


def test_router_endpoints_toggle_and_persistence():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from vcclient.server.vcserver_rest_api_anonymizer import RestAPIAnonymizer

    app = FastAPI()
    app.include_router(RestAPIAnonymizer().router)
    client = TestClient(app)

    initial = client.get("/api/domain/anonymizer").json()
    assert initial["anonymizer"]["enabled"] is False  # default off
    assert "not guaranteed anonymity" in initial["disclaimer"]

    saved = client.put(
        "/api/domain/anonymizer",
        json={"enabled": True, "strength": 0.8, "direction": "up"},
    ).json()
    assert saved["anonymizer"]["strength"] == 0.8
    assert saved["params"]["pitch_semitones"] == pytest.approx(5.6)
    assert saved["declared_latency_ms"]["48000"] == pytest.approx(1024 / 48.0, abs=0.01)
    # Persisted across a fresh read (sidecar next to isolated test config,
    # or the settings mechanism once the parent adds the field).
    assert client.get("/api/domain/anonymizer").json()["anonymizer"]["enabled"] is True

    toggled = client.post("/api/domain/anonymizer/toggle").json()
    assert toggled["anonymizer"]["enabled"] is False
    assert toggled["anonymizer"]["strength"] == 0.8  # strength kept
    assert toggled["declared_latency_ms"]["48000"] == 0.0
    assert client.post("/api/domain/anonymizer/toggle").json()["anonymizer"]["enabled"] is True

    assert client.put("/api/domain/anonymizer", json={"strength": 2.0}).status_code == 422
    # Leave the shared test config in the default-off state.
    client.put("/api/domain/anonymizer", json={"enabled": False, "strength": 0.6, "direction": "down"})


def test_default_strength_clearly_audible():
    params = AnonymizerSettings(enabled=True).params
    assert abs(params.pitch_semitones) >= 5.0
    assert abs(params.formant_semitones) >= 2.5


def test_live_apply_updates_running_snapshot(monkeypatch):
    from vcclient.voice_changer.session_manager import session_manager as sm

    class FakeSnapshot:
        anonymizer = None

        def model_copy(self, update):
            clone = FakeSnapshot()
            clone.anonymizer = update["anonymizer"]
            return clone

    monkeypatch.setattr(sm, "_status", "running")
    monkeypatch.setattr(sm, "_active_snapshot", FakeSnapshot())
    monkeypatch.setattr(sm.VoiceChanger, "peek_instance", staticmethod(lambda: None))
    settings = AnonymizerSettings(enabled=True, strength=0.9)
    assert sm.update_live_anonymizer(settings) is True
    assert sm._active_snapshot.anonymizer is settings
    monkeypatch.setattr(sm, "_status", "stopped")
    assert sm.update_live_anonymizer(settings) is False
