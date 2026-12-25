"""Features 9+13: GPU/VRAM monitor + fallback policy, echo/feedback guard.

Synthetic tests: fake catalog/probes (no real GPU), growing-sine loop
ducked + recovered, speech-like signal untouched, bypass bit-identical.
"""

import numpy as np
import pytest

from vcclient.device.data_types import DeviceConfig
from vcclient.domain.feedback_guard import (
    FeedbackGuard,
    FeedbackGuardSettings,
    analyze_chunk,
    apply_feedback_guard,
    get_feedback_guard,
)
from vcclient.domain.gpu_monitor import (
    GpuMonitor,
    GpuMonitorSettings,
    SystemMemory,
    attempt_with_fallback,
    classify_failure,
    parse_nvidia_smi_csv,
    parse_proc_meminfo,
    recommend_fallback,
    warning_level,
)

GIB = 1024**3
SR = 48000
CHUNK = 4800  # 100 ms


def _catalog() -> list[DeviceConfig]:
    return [
        DeviceConfig(id=0, canonical_id="cpu", provider="cpu", device_type="CPU", name="CPU"),
        DeviceConfig(
            id=1,
            canonical_id="cuda:0",
            provider="cuda",
            device_index=0,
            name="[CUDA] RTX",
            adapter_ram=12 * GIB,
        ),
        DeviceConfig(
            id=2,
            canonical_id="dml:0",
            provider="directml",
            device_index=0,
            name="[DirectML] RTX",
            adapter_ram=12 * GIB,
            metadata={"discrete": True},
        ),
        DeviceConfig(
            id=3,
            canonical_id="openvino:gpu:0",
            provider="openvino",
            device_index=0,
            name="[OpenVINO] iGPU",
            adapter_ram=0,
            metadata={"ov_device": "GPU.0"},
        ),
        DeviceConfig(
            id=4,
            canonical_id="webgpu:0",
            provider="webgpu",
            device_index=0,
            name="[WebGPU] GPU",
            adapter_ram=8 * GIB,
        ),
    ]


def _ram() -> SystemMemory:
    return SystemMemory(
        available=True,
        source="fake",
        total_bytes=32 * GIB,
        used_bytes=16 * GIB,
        used_percent=50.0,
        process_rss_bytes=GIB,
    )


def _monitor(nvidia=None, clock=None) -> GpuMonitor:
    return GpuMonitor(
        nvidia_smi=nvidia
        or (lambda: {0: {"name": "RTX", "used_bytes": 11 * GIB, "total_bytes": 12 * GIB, "utilization_percent": 70.0}}),
        torch_probe=lambda: {},
        ram_probe=_ram,
        clock=clock or (lambda: 1000.0),
    )


# --- 9: parsing / thresholds ---------------------------------------------------


def test_parse_nvidia_smi_csv():
    text = "0, NVIDIA GeForce RTX 4070, 8192, 12282, 63\n1, NVIDIA T400, 100, 4096, [N/A]\nbad line\n"
    parsed = parse_nvidia_smi_csv(text)
    assert parsed[0]["used_bytes"] == 8192 * 1024 * 1024
    assert parsed[0]["total_bytes"] == 12282 * 1024 * 1024
    assert parsed[0]["utilization_percent"] == 63.0
    assert parsed[1]["utilization_percent"] is None
    assert 2 not in parsed


def test_parse_proc_meminfo():
    total, used = parse_proc_meminfo(
        "MemTotal:       32768000 kB\nMemFree:         1024000 kB\nMemAvailable:   16384000 kB\n"
    )
    assert total == 32768000 * 1024
    assert used == (32768000 - 16384000) * 1024
    assert parse_proc_meminfo("nothing") == (None, None)


def test_warning_level_thresholds():
    s = GpuMonitorSettings()
    assert warning_level(4 * GIB, 12 * GIB, s) == "ok"
    assert warning_level(int(10.5 * GIB), 12 * GIB, s) == "warn"  # 87.5%
    assert warning_level(int(11.6 * GIB), 12 * GIB, s) == "critical"  # 96.7%
    assert warning_level(int(3.7 * GIB), 4 * GIB, s) == "critical"  # headroom < 512 MiB
    assert warning_level(None, 12 * GIB, s) == "unknown"
    assert warning_level(1 * GIB, None, s) == "unknown"


def test_classify_failure():
    assert classify_failure(RuntimeError("CUDA error: out of memory")) == "oom"
    assert classify_failure("Failed to allocate memory for requested buffer") == "oom"
    assert classify_failure("DML error 0x8007000E") == "oom"
    assert classify_failure("DXGI_ERROR_DEVICE_REMOVED") == "device_unavailable"
    assert classify_failure("no CUDA-capable device is detected") == "device_unavailable"
    assert classify_failure("DmlExecutionProvider: execution provider not available") == "provider_unavailable"
    assert classify_failure(ValueError("model file corrupt")) == "unknown"


# --- 9: snapshot honesty + caching ----------------------------------------------


def test_snapshot_per_backend_honesty():
    snap = _monitor().snapshot(_catalog(), active_device_id=1)
    by_id = {d.canonical_id: d for d in snap.devices}
    assert by_id["cpu"].available and by_id["cpu"].source == "system-ram"
    cuda = by_id["cuda:0"]
    assert cuda.available and cuda.source == "nvidia-smi" and cuda.active
    assert cuda.used_percent == pytest.approx(91.7, abs=0.1)
    assert cuda.warning == "warn"  # >=85%, headroom 1 GiB boundary
    for canonical in ("dml:0", "openvino:gpu:0", "webgpu:0"):
        dev = by_id[canonical]
        assert not dev.available and dev.used_bytes is None and dev.used_percent is None
        assert dev.unavailable_reason and "no" in dev.unavailable_reason.lower()
    assert by_id["dml:0"].total_bytes == 12 * GIB  # catalog total still shown
    assert by_id["openvino:gpu:0"].total_bytes is None  # shared memory: unknown, not 0
    assert snap.warnings  # CUDA pressure surfaced


def test_snapshot_nvidia_smi_missing_is_unavailable_not_zero():
    def boom():
        raise FileNotFoundError("nvidia-smi")

    snap = _monitor(nvidia=boom).snapshot(_catalog())
    cuda = next(d for d in snap.devices if d.provider == "cuda")
    assert not cuda.available and cuda.used_bytes is None
    assert cuda.total_bytes == 12 * GIB
    assert "nvidia-smi unavailable" in (cuda.unavailable_reason or "")


def test_snapshot_cache_rate_limits_probes():
    calls = {"n": 0}
    now = {"t": 0.0}

    def counting():
        calls["n"] += 1
        return {0: {"name": "RTX", "used_bytes": GIB, "total_bytes": 12 * GIB, "utilization_percent": 1.0}}

    monitor = _monitor(nvidia=counting, clock=lambda: now["t"])
    first = monitor.snapshot(_catalog())
    for _ in range(10):  # panel polling hard must not spawn probes
        again = monitor.snapshot(_catalog())
    assert calls["n"] == 1 and again.cached and not first.cached
    now["t"] += 2.1  # past default TTL
    monitor.snapshot(_catalog())
    assert calls["n"] == 2
    monitor.snapshot(_catalog(), force=True)
    assert calls["n"] == 3


# --- 9: fallback policy ----------------------------------------------------------


def test_recommend_only_by_default_and_pressure_never_triggers():
    catalog = _catalog()
    cuda = catalog[1]
    decision = recommend_fallback(cuda, catalog, failure=RuntimeError("out of memory"))
    assert decision.action == "recommend"
    assert decision.to_canonical_id == "dml:0"  # DirectML before CPU
    assert "out of GPU memory" in decision.notice

    auto = GpuMonitorSettings(auto_fallback_enabled=True)
    assert recommend_fallback(cuda, catalog, failure="out of memory", settings=auto).action == "trigger"

    # Critical pressure, no failure: recommend even with auto on.
    monitor = _monitor(
        nvidia=lambda: {
            0: {"name": "RTX", "used_bytes": int(11.8 * GIB), "total_bytes": 12 * GIB, "utilization_percent": 99.0}
        }
    )
    monitor.apply_settings(auto)
    snap = monitor.snapshot(catalog)
    pressure = recommend_fallback(cuda, catalog, snapshot=snap, settings=auto)
    assert pressure.action == "recommend" and pressure.to_provider == "directml"

    # Unknown failure and CPU-current are never masked.
    assert recommend_fallback(cuda, catalog, failure=ValueError("bad model")).action == "none"
    assert recommend_fallback(catalog[0], catalog, failure="out of memory", settings=auto).action == "none"
    # DirectML failure goes straight to CPU.
    dml_decision = recommend_fallback(catalog[2], catalog, failure="0x8007000E", settings=auto)
    assert dml_decision.to_canonical_id == "cpu"


def test_attempt_with_fallback_walks_chain_and_records_notice():
    catalog = _catalog()
    monitor = _monitor()
    monitor.apply_settings(GpuMonitorSettings(auto_fallback_enabled=True))
    tried: list[str] = []

    def attempt(dev):
        tried.append(dev.canonical_id)
        if dev.provider in ("cuda", "directml"):
            raise RuntimeError("CUDA out of memory")
        return "pipeline"

    result, used, decision = attempt_with_fallback(attempt, catalog[1], catalog, monitor=monitor)
    assert result == "pipeline" and used.canonical_id == "cpu"
    assert tried == ["cuda:0", "dml:0", "cpu"]
    assert decision is not None and decision.action == "trigger"
    assert monitor.snapshot(catalog).fallback_notice is not None


def test_attempt_with_fallback_off_reraises_and_unknown_never_retried():
    catalog = _catalog()
    monitor = _monitor()  # auto off by default
    with pytest.raises(RuntimeError, match="out of memory"):
        attempt_with_fallback(
            lambda dev: (_ for _ in ()).throw(RuntimeError("out of memory")),
            catalog[1],
            catalog,
            monitor=monitor,
        )
    notice = monitor.snapshot(catalog).fallback_notice
    assert notice is not None and notice.action == "recommend"

    monitor.apply_settings(GpuMonitorSettings(auto_fallback_enabled=True))
    calls = {"n": 0}

    def bad_model(dev):
        calls["n"] += 1
        raise ValueError("corrupt model")

    with pytest.raises(ValueError):
        attempt_with_fallback(bad_model, catalog[1], catalog, monitor=monitor)
    assert calls["n"] == 1


# --- 13: feedback guard ------------------------------------------------------------


def _run_guard(guard: FeedbackGuard, x: np.ndarray, input_x: np.ndarray | None = None) -> np.ndarray:
    outs = []
    for i in range(0, x.size, CHUNK):
        chunk_in = input_x[i : i + CHUNK] if input_x is not None else None
        outs.append(guard.process(x[i : i + CHUNK], SR, input_samples=chunk_in))
    return np.concatenate(outs)


def _growing_sine(seconds: float = 3.0, freq: float = 1200.0) -> np.ndarray:
    t = np.arange(int(SR * seconds)) / SR
    amp = 0.005 * (8.0**t)  # faster: +18 dB/s, saturates near the end
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def _speech_like(seconds: float = 3.0, seed: int = 3) -> np.ndarray:
    rng = np.random.default_rng(seed)
    t = np.arange(int(SR * seconds)) / SR
    f0 = 140 + 40 * np.sin(2 * np.pi * 0.7 * t)  # wandering pitch
    phase = 2 * np.pi * np.cumsum(f0) / SR
    voice = sum((0.22 / k) * np.sin(k * phase + 0.3 * k) for k in range(1, 9))
    bursts = ((t % 0.7) < 0.45).astype(float)  # syllable-like gating + pauses
    return (voice * bursts + 0.01 * rng.standard_normal(t.size)).astype(np.float32)


def test_feedback_bypass_bit_identical_when_off():
    x = _growing_sine()
    guard = FeedbackGuard()  # default off
    assert guard.process(x, SR) is x
    get_feedback_guard().apply_settings(FeedbackGuardSettings(enabled=False))
    assert apply_feedback_guard(x, SR, input_samples=x) is x


def test_feedback_growing_sine_loop_is_ducked():
    x = _growing_sine()
    guard = FeedbackGuard()
    guard.apply_settings(FeedbackGuardSettings(enabled=True))
    out = _run_guard(guard, x, input_x=x)  # output re-entering the mic
    status = guard.status()
    assert status["event_count"] >= 1
    assert status["last_event"]["dominant_freq_hz"] == pytest.approx(1200, abs=60)
    # Last second: input is loud (amp>0.3), output must be heavily ducked.
    tail_in = np.sqrt(np.mean(x[-SR:].astype(np.float64) ** 2))
    tail_out = np.sqrt(np.mean(out[-SR:].astype(np.float64) ** 2))
    assert tail_out < tail_in * 0.1, f"in {tail_in:.3f} out {tail_out:.3f}"


def test_feedback_speech_like_untouched():
    x = _speech_like()
    guard = FeedbackGuard()
    guard.apply_settings(FeedbackGuardSettings(enabled=True))
    out = _run_guard(guard, x, input_x=x)
    assert guard.status()["event_count"] == 0
    assert np.array_equal(out, x)  # enabled but no feedback: bit-identical


def test_feedback_constant_quiet_tone_not_ducked():
    t = np.arange(SR * 3) / SR
    x = (0.1 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32)  # -23 dBFS RMS, stable
    guard = FeedbackGuard()
    guard.apply_settings(FeedbackGuardSettings(enabled=True))
    out = _run_guard(guard, x)
    assert guard.status()["event_count"] == 0
    assert np.array_equal(out, x)


def test_feedback_recovery_ramp_returns_to_unity():
    guard = FeedbackGuard()
    guard.apply_settings(FeedbackGuardSettings(enabled=True, hold_ms=200.0, recovery_ms=1000.0))
    _run_guard(guard, _growing_sine(seconds=2.0))
    assert guard.status()["state"] in ("ducking", "recovering")
    # Loop broken (user muted speakers): quiet speech-like signal now.
    quiet = _speech_like(seconds=3.0) * 0.5
    out = _run_guard(guard, quiet)
    assert guard.status()["state"] == "ok"
    assert guard.status()["gain_db"] == 0.0
    # Final second fully recovered: bit-identical again.
    assert np.array_equal(out[-SR:], quiet[-SR:])


def test_feedback_int16_dtype_preserved_when_ducking():
    x = (_growing_sine() * 32767).astype(np.int16)
    guard = FeedbackGuard()
    guard.apply_settings(FeedbackGuardSettings(enabled=True))
    out = _run_guard(guard, x)
    assert out.dtype == np.int16
    assert np.max(np.abs(out[-SR:].astype(np.float64))) < np.max(np.abs(x[-SR:].astype(np.float64))) * 0.2


def test_analyze_chunk_narrowband_vs_broadband():
    t = np.arange(CHUNK) / SR
    sine = (0.3 * np.sin(2 * np.pi * 1200 * t)).astype(np.float32)
    noise = (0.3 * np.random.default_rng(0).standard_normal(CHUNK)).astype(np.float32)
    assert analyze_chunk(sine, SR).concentration > 0.9
    assert analyze_chunk(noise, SR).concentration < 0.2


# --- router ------------------------------------------------------------------------


def test_router_endpoints_and_persistence(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from vcclient.server.vcserver_rest_api_gpu import RestAPIGpu

    path = tmp_path / "gpu_feedback.json"
    api = RestAPIGpu(
        monitor=_monitor(),
        guard=FeedbackGuard(),
        settings_path=path,
        catalog_provider=_catalog,
        active_device_id_provider=lambda: 1,
        load_persisted=False,
    )
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)

    combined = client.get("/api/domain/gpu-feedback").json()
    assert combined["monitor"]["devices"][1]["source"] == "nvidia-smi"
    assert combined["feedback_guard"]["enabled"] is False  # safe default
    assert combined["monitor"]["settings"]["auto_fallback_enabled"] is False

    check = client.post(
        "/api/domain/gpu-monitor/fallback-check",
        json={"device_id": 1, "error_text": "CUDA out of memory"},
    ).json()
    assert check["action"] == "recommend" and check["to_canonical_id"] == "dml:0"
    snap = client.get("/api/domain/gpu-monitor").json()
    assert snap["fallback_notice"]["action"] == "recommend"
    client.post("/api/domain/gpu-monitor/fallback-notice/dismiss")
    assert client.get("/api/domain/gpu-monitor").json()["fallback_notice"] is None

    put = client.put(
        "/api/domain/feedback-guard",
        json={"enabled": True, "sensitivity": 0.7, "duck_gain_db": -30.0, "hold_ms": 500.0, "recovery_ms": 1000.0},
    )
    assert put.status_code == 200 and put.json()["enabled"] is True
    client.put(
        "/api/domain/gpu-monitor/settings", json={**combined["monitor"]["settings"], "auto_fallback_enabled": True}
    )
    assert path.exists()

    # A fresh router over the same file restores persisted settings.
    api2 = RestAPIGpu(
        monitor=_monitor(),
        guard=FeedbackGuard(),
        settings_path=path,
        catalog_provider=_catalog,
        active_device_id_provider=lambda: 1,
    )
    assert api2.guard.settings.enabled is True
    assert api2.monitor.settings.auto_fallback_enabled is True
    assert client.post("/api/domain/feedback-guard/reset").json()["state"] == "ok"
