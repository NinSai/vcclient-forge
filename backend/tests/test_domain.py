"""Domain layer tests: values, capabilities, session machine, latency budget,
auto-tune, adaptive policy, output effects, calibration, latency gate."""

import io
import math
import time
import wave

import numpy as np
import pytest

from vcclient.domain import (
    AdaptivePolicy,
    ConversionSession,
    OutputEffects,
    OutputEffectsSettings,
    VoiceCapabilities,
    analyze,
    autotune,
    compute_latency_budget,
    decode_wav,
    validate_value,
)

SR = 48000


def test_validate_value_ranges():
    assert validate_value("pitch_shift", 12) == 12
    with pytest.raises(ValueError):
        validate_value("pitch_shift", 25)
    with pytest.raises(ValueError):
        validate_value("index_ratio", float("nan"))


def test_capabilities_and_warnings():
    caps = VoiceCapabilities.from_facts(is_f0=False, has_index=False, sample_rate=40000, embedder="auto")
    assert caps.pitch_shift is False and caps.index_search is False
    assert caps.protect is False and caps.n_speakers is None
    assert len(caps.warnings_for(pitch_shift=12, index_ratio=0.5)) == 2
    assert caps.warnings_for(pitch_shift=0, index_ratio=0) == []


def test_session_machine():
    session = ConversionSession()
    with pytest.raises(ValueError):
        session.transition("running")
    session.transition("starting")
    assert session.transition("running").value == "started"
    assert session.transition("degraded").value == "degraded"
    assert session.transition("running").value == "recovered"
    assert session.transition("running") is None
    session.transition("stopping")
    assert session.transition("stopped").value == "stopped"


def test_latency_budget_verdicts():
    ok = compute_latency_budget(chunk_sec=0.5, extra_frame_sec=0.5, processing_p99_ms=100)
    assert ok.verdict == "ok" and ok.headroom_ratio == pytest.approx(0.8)
    assert ok.total_worst_ms == pytest.approx(500 + 30 + 12)
    tight = compute_latency_budget(chunk_sec=0.1, processing_p99_ms=85)
    assert tight.verdict == "tight" and tight.remedy_codes
    over = compute_latency_budget(chunk_sec=0.1, processing_p99_ms=120)
    assert over.verdict == "over"
    unknown = compute_latency_budget(chunk_sec=0.1)
    assert unknown.verdict == "unknown" and unknown.headroom_p99_ms is None


def test_autotune_proposal():
    proposal = autotune(target="conversational", processing_p99_ms=60)
    assert proposal.chunk_sec == pytest.approx(0.08)
    assert proposal.predicted.verdict == "ok"
    no_measure = autotune(target="streaming", processing_p99_ms=None, current_chunk_sec=0.5)
    assert no_measure.chunk_sec == 0.5
    assert "no_measurement_keep_current" in no_measure.rationale_codes


def test_adaptive_policy_cooldown_and_manual_pause():
    policy = AdaptivePolicy(enabled=True, cooldown_sec=30, manual_pause_sec=120)
    assert policy.evaluate(now=0, chunk_sec=0.1, processing_p99_ms=95, sustain_sec=10) is None
    step = policy.evaluate(now=11, chunk_sec=0.1, processing_p99_ms=95, sustain_sec=10)
    assert step == {"event": "adapted", "reason": "headroom_low", "chunk_sec": 0.15}
    # Cooldown blocks the next step.
    policy.evaluate(now=20, chunk_sec=0.15, processing_p99_ms=140, sustain_sec=0)
    assert policy.evaluate(now=25, chunk_sec=0.15, processing_p99_ms=140, sustain_sec=0) is None
    policy.note_manual_change(100)
    assert policy.evaluate(now=150, chunk_sec=0.15, processing_p99_ms=140, sustain_sec=0) is None
    disabled = AdaptivePolicy(enabled=False)
    assert disabled.evaluate(now=0, chunk_sec=0.1, processing_p99_ms=999, sustain_sec=0) is None


def test_effects_bypass_bit_identical():
    x = np.random.default_rng(1).standard_normal(4096).astype(np.float32) * 0.1
    out = OutputEffects().process(x, SR, OutputEffectsSettings())
    assert out is x
    out2 = OutputEffects().process(x, SR, OutputEffectsSettings(enabled=True))
    assert np.allclose(out2, np.clip(x, -1, 1))


def test_effects_eq_compressor_limiter_loudness():
    t = np.arange(SR) / SR
    loud = (0.9 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32)
    settings = OutputEffectsSettings(
        enabled=True,
        eq_mid_db=-12,
        compressor_enabled=True,
        compressor_threshold_db=-20,
        limiter_enabled=True,
        limiter_ceiling_db=-6,
    )
    fx = OutputEffects()
    out = np.concatenate([fx.process(loud[i : i + 4800], SR, settings) for i in range(0, SR, 4800)])
    ceiling = 10 ** (-6 / 20)
    assert np.max(np.abs(out[4800:])) <= ceiling + 1e-6
    assert settings.declared_latency_ms == 5.0

    quiet = (0.01 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    loud_settings = OutputEffectsSettings(enabled=True, loudness_enabled=True, loudness_target_db=-16)
    fx2 = OutputEffects()
    out2 = np.concatenate([fx2.process(quiet[i : i + 4800], SR, loud_settings) for i in range(0, SR, 4800)])
    rms_before = float(np.sqrt(np.mean(quiet**2)))
    rms_after = float(np.sqrt(np.mean(out2[-4800:] ** 2)))
    assert rms_after > rms_before * 2


def _wav_bytes(samples: np.ndarray, sr: int = SR) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sr)
        wav.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
    return buf.getvalue()


def test_calibration_sine_and_noise():
    t = np.arange(SR * 2) / SR
    rng = np.random.default_rng(2)
    voice = 0.2 * np.sin(2 * np.pi * 120 * t) + 0.001 * rng.standard_normal(t.size)
    samples, sr = decode_wav(_wav_bytes(voice.astype(np.float32)))
    result = analyze(samples, sr, target_f0_hz=240)
    assert result.median_f0_hz == pytest.approx(120, abs=6)
    assert result.suggested_pitch_shift == 12
    assert result.noise_floor_db < result.rms_db
    assert 0.1 <= result.suggested_input_gain <= 16
    assert -100 <= result.suggested_noise_gate_db <= -10


def test_latency_gate_effects_chain_fast_enough():
    """Woys-style gate: full output chain must cost far less than a 50 ms chunk."""
    x = np.random.default_rng(3).standard_normal(2400).astype(np.float32) * 0.2  # 50 ms @48k
    settings = OutputEffectsSettings(
        enabled=True,
        eq_low_db=3,
        eq_mid_db=-2,
        eq_high_db=2,
        compressor_enabled=True,
        limiter_enabled=True,
        loudness_enabled=True,
    )
    fx = OutputEffects()
    fx.process(x, SR, settings)  # warmup
    start = time.perf_counter()
    for _ in range(20):
        fx.process(x, SR, settings)
    per_chunk_ms = (time.perf_counter() - start) / 20 * 1000
    assert per_chunk_ms < 25.0, f"effects chain too slow: {per_chunk_ms:.1f} ms per 50 ms chunk"
    assert math.isfinite(per_chunk_ms)
