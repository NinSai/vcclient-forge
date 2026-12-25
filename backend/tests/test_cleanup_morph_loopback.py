"""Features 6+8+12: enhanced cleanup, voice morphing, loopback measurement.

Synthetic-signal tests: bypass bit-identical, denoise SNR improvement,
de-reverb tail suppression, morph mix math, loopback delay recovery.
"""

import io
import time
import wave

import numpy as np
import pytest

from vcclient.domain.cleanup import CleanupSettings, EnhancedCleanup, benchmark_cleanup
from vcclient.domain.loopback import (
    add_history,
    analyze_loopback,
    compare_to_budget,
    encode_wav,
    generate_probe,
    history_entry,
)
from vcclient.domain.morph import MorphMixer, MorphModelFacts, MorphSettings, assess_morph, mix_gains

SR = 48000


def _run_cleanup(x: np.ndarray, settings: CleanupSettings, sr: int = SR, chunk: int = 4800) -> np.ndarray:
    proc = EnhancedCleanup()
    return np.concatenate([proc.process(x[i : i + chunk], sr, settings) for i in range(0, x.size, chunk)])


def _voice_plus_noise(seconds: int = 3, seed: int = 1) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    t = np.arange(SR * seconds) / SR
    voice = (
        0.25 * np.sin(2 * np.pi * 180 * t) + 0.12 * np.sin(2 * np.pi * 360 * t) + 0.06 * np.sin(2 * np.pi * 540 * t)
    ) * ((t % 1.0) < 0.6)  # speech-like bursts with pauses
    return voice, (voice + 0.08 * rng.standard_normal(t.size)).astype(np.float32)


def _snr_db(reference: np.ndarray, signal: np.ndarray) -> float:
    return 10.0 * np.log10(np.mean(reference**2) / np.mean((signal - reference) ** 2))


# --- 6: cleanup ---------------------------------------------------------------


def test_cleanup_bypass_bit_identical():
    x = np.random.default_rng(0).standard_normal(10000).astype(np.float32) * 0.1
    proc = EnhancedCleanup()
    assert proc.process(x, SR, CleanupSettings()) is x  # default off
    assert proc.process(x, SR, CleanupSettings(enabled=True, denoise_strength=0, dereverb_strength=0)) is x


def test_cleanup_declared_latency():
    off = CleanupSettings()
    on = CleanupSettings(enabled=True)
    assert off.declared_latency_ms(SR) == 0.0
    assert on.declared_latency_ms(SR) == pytest.approx(1024 / 48.0)
    assert on.declared_latency_ms(16000) == pytest.approx(512 / 16.0)


def test_cleanup_denoise_improves_snr():
    voice, noisy = _voice_plus_noise()
    out = _run_cleanup(noisy, CleanupSettings(enabled=True)).astype(np.float64)
    delay = 1024  # one frame, declared
    # Judge the last second: the noise estimate needs a pause to adapt.
    ref = voice[2 * SR : 3 * SR - delay]
    snr_in = _snr_db(ref, noisy[2 * SR + delay : 3 * SR].astype(np.float64))
    snr_out = _snr_db(ref, out[2 * SR + delay : 3 * SR])
    assert snr_out > snr_in + 3.0, f"SNR {snr_in:.1f} -> {snr_out:.1f} dB"


def test_cleanup_dereverb_suppresses_tail():
    y = np.zeros(SR * 2)
    burst_len = int(SR * 0.3)
    y[:burst_len] = 0.4 * np.sin(2 * np.pi * 300 * np.arange(burst_len) / SR)
    tail_t = np.arange(y.size - burst_len) / SR
    y[burst_len:] = 0.4 * np.sin(2 * np.pi * 300 * (0.3 + tail_t)) * 10 ** (-3 * tail_t / 0.6)  # RT60 0.6 s
    settings = CleanupSettings(enabled=True, denoise_strength=0.0, dereverb_strength=1.0)
    out = _run_cleanup(y.astype(np.float32), settings)
    delay = 1024
    tail_in = y[int(SR * 0.5) : int(SR * 1.2)]
    tail_out = out[int(SR * 0.5) + delay : int(SR * 1.2) + delay]
    assert np.mean(tail_out**2) < 0.25 * np.mean(tail_in**2)  # >6 dB tail cut
    # Direct burst is not destroyed (within ~6 dB energy).
    burst_out = out[delay : burst_len + delay]
    assert np.mean(burst_out**2) > 0.25 * np.mean(y[:burst_len] ** 2)


def test_cleanup_streaming_chunk_sizes_and_length():
    voice, noisy = _voice_plus_noise(seconds=1)
    for chunk in (1, 333, 1024, 24000):
        out = _run_cleanup(noisy, CleanupSettings(enabled=True), chunk=chunk)
        assert out.size == noisy.size
        assert np.all(np.isfinite(out))


def test_cleanup_cpu_cost():
    result = benchmark_cleanup(sample_rate=SR, seconds=1.0)
    # Generous bound for shared CI; typical local is >50x realtime.
    assert result["realtime_factor"] > 10, result
    assert result["declared_latency_ms"] == pytest.approx(1024 / 48.0, abs=0.01)


# --- 8: morph -----------------------------------------------------------------


def test_morph_mix_gains_math():
    assert mix_gains(0.0) == (1.0, 0.0)
    assert mix_gains(1.0) == pytest.approx((0.0, 1.0))
    ga, gb = mix_gains(0.5)  # equal power
    assert ga == pytest.approx(gb) == pytest.approx(np.sqrt(0.5))
    assert ga**2 + gb**2 == pytest.approx(1.0)
    assert mix_gains(0.25, equal_power=False) == (0.75, 0.25)
    assert mix_gains(-1.0) == (1.0, 0.0) and mix_gains(2.0)[1] == pytest.approx(1.0)


def test_morph_mixer_endpoints_bit_identical_and_midpoint():
    a = (0.3 * np.sin(np.arange(4800) / 10)).astype(np.float32)
    b = (0.3 * np.cos(np.arange(4800) / 10)).astype(np.float32)
    mixer = MorphMixer()
    assert mixer.process(a, b, 0.0, SR) is a
    mixer.reset()
    assert mixer.process(a, b, 1.0, SR) is b
    mixer.reset()
    mid = mixer.process(a, b, 0.5, SR)
    expected = np.clip((a.astype(np.float64) + b) * np.sqrt(0.5), -1, 1).astype(np.float32)
    assert np.allclose(mid, expected, atol=1e-6)


def test_morph_mixer_ramps_without_clicks():
    a = np.ones(4800, dtype=np.float32) * 0.5
    b = np.ones(4800, dtype=np.float32) * -0.5
    mixer = MorphMixer(ramp_ms=50.0)
    mixer.process(a, b, 0.0, SR)
    out = mixer.process(a, b, 1.0, SR)  # full swing within one 100 ms chunk
    assert np.max(np.abs(np.diff(out))) < 0.01  # no step discontinuity
    assert mixer.current_mix == pytest.approx(1.0)


def test_morph_plan_feasibility_and_cost():
    a = MorphModelFacts(model_id="a", output_sample_rate=40000)
    b = MorphModelFacts(model_id="b", output_sample_rate=40000)
    plan = assess_morph(a, b, provider="cuda", processing_p99_ms=50, chunk_sec=0.5)
    assert plan.feasible and plan.verdict == "ok" and plan.requires_restart
    assert plan.estimated_processing_p99_ms == pytest.approx(101.0)
    assert plan.declared_latency_ms == 0.0

    over = assess_morph(a, b, processing_p99_ms=300, chunk_sec=0.5)
    assert over.verdict == "over" and over.headroom_ratio < 0

    mismatch = assess_morph(a, MorphModelFacts(model_id="c", output_sample_rate=48000))
    assert not mismatch.feasible and mismatch.verdict == "infeasible"

    webgpu = assess_morph(a, b, provider="webgpu")
    assert not webgpu.feasible

    same = assess_morph(a, a)
    assert not same.feasible

    unknown = assess_morph(a, b)
    assert unknown.feasible and unknown.verdict == "unknown"


def test_morph_settings_defaults_off():
    settings = MorphSettings()
    assert settings.enabled is False and settings.model_b_id is None
    assert settings.declared_latency_ms == 0.0


# --- 12: loopback -------------------------------------------------------------


@pytest.mark.parametrize("kind", ["chirp", "clicks"])
@pytest.mark.parametrize("delay_ms", [0.0, 37.5, 123.4, 800.0])
def test_loopback_delay_recovery(kind, delay_ms):
    probe = generate_probe(SR, kind)
    delay = int(delay_ms / 1000 * SR)
    captured = np.zeros(delay + probe.size + SR)
    captured[delay : delay + probe.size] += probe * 0.8
    captured += np.random.default_rng(2).standard_normal(captured.size) * 0.005
    result = analyze_loopback(captured.astype(np.float32), SR, kind=kind)
    assert result.status == "ok", result
    assert result.delay_ms == pytest.approx(delay_ms, abs=1.0)
    assert result.correlation is not None and result.correlation > 0.8


def test_loopback_failure_modes_are_honest():
    rng = np.random.default_rng(3)
    silence = np.zeros(SR * 2, dtype=np.float32)
    assert analyze_loopback(silence, SR).status == "too_quiet"
    noise_only = (rng.standard_normal(SR * 2) * 0.2).astype(np.float32)
    result = analyze_loopback(noise_only, SR)
    assert result.status == "no_signal_detected" and result.delay_ms is None
    assert analyze_loopback(np.zeros(100, dtype=np.float32), SR).status == "too_short"


def test_loopback_echo_flagged():
    probe = generate_probe(SR, "chirp")
    captured = np.zeros(probe.size + SR)
    captured[: probe.size] += probe * 0.7
    echo_delay = int(0.08 * SR)
    captured[echo_delay : echo_delay + probe.size] += probe * 0.6
    result = analyze_loopback(captured.astype(np.float32), SR)
    assert result.status == "ok" and result.echo_suspected


def test_loopback_wav_roundtrip_and_budget_comparison():
    probe = generate_probe(SR, "chirp")
    data = encode_wav(probe, SR)
    with wave.open(io.BytesIO(data), "rb") as wav:
        assert wav.getframerate() == SR and wav.getnframes() == probe.size
    within = compare_to_budget(100, budget_avg_ms=150, budget_worst_ms=400)
    assert within.verdict == "within_budget" and within.delta_vs_avg_ms == -50
    above = compare_to_budget(500, budget_avg_ms=150, budget_worst_ms=400)
    assert above.verdict == "above_worst" and above.delta_vs_worst_ms == 100


def test_loopback_history_capped():
    probe = generate_probe(SR, "chirp")
    captured = np.concatenate([np.zeros(4800), probe, np.zeros(SR)]).astype(np.float32)
    entry = history_entry(analyze_loopback(captured, SR), mode="cable")
    assert entry is not None and entry.delay_ms == pytest.approx(100.0, abs=1.0)
    history: list = []
    for _ in range(60):
        history = add_history(history, entry, cap=50)
    assert len(history) == 50


def test_loopback_analysis_is_fast():
    probe = generate_probe(SR, "chirp")
    captured = np.concatenate([np.zeros(SR), probe, np.zeros(SR)]).astype(np.float32)
    start = time.perf_counter()
    analyze_loopback(captured, SR)
    assert time.perf_counter() - start < 1.0


# --- API router (standalone; parent wires it into the app) --------------------


def test_audio_router_endpoints_and_persistence():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from vcclient.server.vcserver_rest_api_audio import RestAPIAudio

    app = FastAPI()
    app.include_router(RestAPIAudio().router)
    client = TestClient(app)

    features = client.get("/api/domain/audio-features").json()
    assert features["cleanup"]["enabled"] is False  # defaults safe/off
    assert features["morph"]["enabled"] is False
    assert features["loopback_history"] == []

    saved = client.put(
        "/api/domain/cleanup",
        json={"enabled": True, "denoise_strength": 0.8, "dereverb_strength": 0.4, "max_attenuation_db": 18},
    ).json()
    assert saved["cleanup"]["denoise_strength"] == 0.8
    assert saved["declared_latency_ms_at_48k"] == pytest.approx(1024 / 48.0, abs=0.01)
    # Persisted across a fresh read (sidecar next to isolated test config).
    assert client.get("/api/domain/audio-features").json()["cleanup"]["enabled"] is True

    mix = client.put("/api/domain/morph/mix", json={"mix": 0.25}).json()
    assert mix["mix"] == 0.25
    # No installed models in the test env: plan must 404, not fabricate.
    assert client.get("/api/domain/morph/plan").status_code == 404

    probe_res = client.post("/api/domain/loopback/probe", json={"sample_rate": SR, "kind": "chirp"})
    assert probe_res.status_code == 200 and probe_res.headers["content-type"].startswith("audio/wav")

    probe = generate_probe(SR, "chirp")
    captured = np.concatenate([np.zeros(int(0.15 * SR)), probe * 0.8, np.zeros(SR)]).astype(np.float32)
    analyzed = client.post(
        "/api/domain/loopback/analyze",
        files={"audio_file": ("capture.wav", encode_wav(captured, SR), "audio/wav")},
        data={"probe_kind": "chirp", "probe_sample_rate": str(SR), "mode": "cable"},
    ).json()
    assert analyzed["result"]["status"] == "ok"
    assert analyzed["result"]["delay_ms"] == pytest.approx(150.0, abs=1.0)
    assert analyzed["comparison"]["verdict"] in ("within_budget", "above_average", "above_worst")
    history = client.get("/api/domain/loopback/history").json()["history"]
    assert len(history) == 1 and history[0]["mode"] == "cable"
    assert client.delete("/api/domain/loopback/history").json()["history"] == []

    mismatch = client.post(
        "/api/domain/loopback/analyze",
        files={"audio_file": ("capture.wav", encode_wav(captured, SR), "audio/wav")},
        data={"probe_kind": "chirp", "probe_sample_rate": "16000"},
    )
    assert mismatch.status_code == 422
