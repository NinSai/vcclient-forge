"""Feature 12: performance profiles (domain ranking/bundles + API apply/undo).

Synthetic catalog/model/session via router DI; settings persistence is the
real mutate_settings against the conftest-isolated ConfigFile.
"""

import pytest

from vcclient.device.data_types import DeviceConfig
from vcclient.domain.cleanup import CleanupSettings
from vcclient.domain.effects import OutputEffectsSettings
from vcclient.domain.perf_profiles import (
    PROFILES,
    PerfState,
    build_target,
    diff_states,
    pick_best_device,
    suggest_profile,
)
from vcclient.server import vcserver_rest_api_perf as perf
from vcclient.server.api_common import DomainApiError
from vcclient.voice_changer.settings_manager import get_settings, mutate_settings

GIB = 1024**3


def _dev(id_, canonical, provider, name, *, ram=0, discrete=None, device_type="GPU"):
    metadata = {} if discrete is None else {"discrete": discrete}
    return DeviceConfig(
        id=id_,
        canonical_id=canonical,
        provider=provider,
        device_type=device_type,
        name=name,
        adapter_ram=ram,
        metadata=metadata,
    )


CPU = _dev(0, "cpu", "cpu", "CPU", device_type="CPU")
CUDA = _dev(1, "cuda:0", "cuda", "[CUDA] RTX", ram=12 * GIB)
TRT = _dev(2, "tensorrt_rtx:0", "tensorrt_rtx", "[TensorRT-RTX] RTX", ram=12 * GIB)
DML_DISCRETE = _dev(3, "dml:0", "directml", "[DirectML] RX", ram=8 * GIB, discrete=True)
IGPU = _dev(4, "openvino:gpu:0", "openvino", "[OpenVINO] iGPU", discrete=False)
NPU = _dev(5, "openvino:npu:0", "openvino", "[OpenVINO] NPU", device_type="NPU")
FULL = [CPU, CUDA, TRT, DML_DISCRETE, IGPU, NPU]


def _current(**overrides) -> PerfState:
    base = dict(
        compute_device_id=0,
        compute_device_name="CPU",
        chunk_sec=0.5,
        extra_frame_sec=0.5,
        pitch_estimator="rmvpe",
        boost_mode=False,
        output_effects=OutputEffectsSettings(eq_low_db=3.0, compressor_threshold_db=-24.0),
        cleanup=CleanupSettings(denoise_strength=0.9, max_attenuation_db=24.0),
    )
    return PerfState(**{**base, **overrides})


# --- domain -------------------------------------------------------------------


def test_pick_best_device_tiers_and_never_unavailable():
    assert pick_best_device(FULL).provider == "tensorrt_rtx"
    assert pick_best_device([CPU, DML_DISCRETE, CUDA]).provider == "cuda"
    assert pick_best_device([CPU, IGPU, DML_DISCRETE]).id == DML_DISCRETE.id
    assert pick_best_device([CPU, IGPU]).id == IGPU.id
    assert pick_best_device([CPU]).provider == "cpu"
    # NPU is in the catalog but never auto-picked (vocoder falls back to CPU).
    assert pick_best_device([CPU, NPU]).provider == "cpu"
    assert pick_best_device([]) is None
    # Same tier: more adapter RAM wins, deterministically.
    small = _dev(1, "cuda:0", "cuda", "[CUDA] small", ram=4 * GIB)
    big = _dev(2, "cuda:1", "cuda", "[CUDA] big", ram=16 * GIB)
    assert pick_best_device([CPU, small, big]).id == 2


def test_profile_bundles_exact_and_preserve_user_subsettings():
    low, warnings = build_target(PROFILES["low_latency"], _current(), FULL)
    assert (low.chunk_sec, low.extra_frame_sec, low.pitch_estimator, low.boost_mode) == (0.20, 0.30, "fcpe", True)
    assert low.compute_device_id == TRT.id and low.compute_device_key == "tensorrt_rtx:0|[TensorRT-RTX] RTX"
    assert not low.cleanup.enabled and not low.output_effects.enabled and low.adaptive_quality
    assert low.enable_noise_suppression
    # Preserved, not reset: EQ/thresholds/cleanup strengths survive "off".
    assert low.output_effects.eq_low_db == 3.0 and low.output_effects.compressor_threshold_db == -24.0
    assert low.cleanup.denoise_strength == 0.9 and low.cleanup.max_attenuation_db == 24.0
    assert warnings == []

    quality, _ = build_target(PROFILES["quality"], _current(), FULL)
    assert (quality.chunk_sec, quality.extra_frame_sec, quality.boost_mode) == (0.50, 1.00, False)
    assert quality.cleanup.enabled and quality.cleanup.denoise_strength == 0.7
    assert quality.cleanup.max_attenuation_db == 24.0  # untouched sub-setting
    assert quality.output_effects.compressor_enabled and quality.output_effects.limiter_enabled
    assert quality.output_effects.loudness_enabled and not quality.adaptive_quality

    balanced, _ = build_target(PROFILES["balanced"], _current(), [CPU])
    assert (balanced.chunk_sec, balanced.extra_frame_sec) == (0.35, 0.50)
    assert balanced.output_effects.limiter_enabled and not balanced.output_effects.compressor_enabled


def test_build_target_cpu_only_and_no_model_warnings():
    _target, warnings = build_target(PROFILES["low_latency"], _current(pitch_estimator=None, boost_mode=None), [CPU])
    assert any("CPU" in w for w in warnings)
    assert any("No model is selected" in w for w in warnings)
    target, warnings = build_target(PROFILES["balanced"], _current(), [])
    assert target.compute_device_id == 0  # left unchanged, never forced
    assert any("empty" in w for w in warnings)


def test_diff_rows_changed_and_effect():
    current = _current()
    target, _ = build_target(PROFILES["low_latency"], current, FULL)
    rows = {r["field"]: r for r in diff_states(current, target)}
    assert rows["chunk_sec"]["changed"] and rows["chunk_sec"]["effect"] == "restart_required"
    assert rows["chunk_sec"]["current_display"] == "0.50 s"
    assert rows["chunk_sec"]["target_display"] == "0.20 s"
    assert rows["cleanup"]["effect"] == "live" and rows["adaptive_quality"]["effect"] == "live"
    assert rows["compute_device_id"]["target_display"] == "[TensorRT-RTX] RTX"
    assert not rows["enable_noise_suppression"]["changed"]


def test_suggestion_catalog_and_gpu_pressure():
    assert suggest_profile(FULL)["profile"] == "low_latency"
    assert suggest_profile([CPU])["profile"] == "balanced"
    assert suggest_profile([CPU, IGPU])["profile"] == "balanced"
    pressured = suggest_profile(FULL, {"warning": "critical", "used_percent": 97.0, "source": "nvidia-smi"})
    assert pressured["profile"] == "balanced" and pressured["basis"] == "gpu_monitor"
    assert "97%" in pressured["reasons"][0]
    # Unavailable GPU data falls back to catalog-only, no invented numbers.
    assert suggest_profile(FULL, {"warning": "unknown", "used_percent": None})["profile"] == "low_latency"
    assert suggest_profile([])["profile"] == "balanced"


# --- API ----------------------------------------------------------------------


@pytest.fixture
def rig(monkeypatch, tmp_path):
    """Router with fake catalog/model/session; real settings persistence."""
    from vcclient.voice_changer.settings_manager import settings_manager as sm

    catalog = [CPU, CUDA]
    monkeypatch.setattr(sm, "get_device_catalog", lambda: catalog)
    monkeypatch.setattr(sm, "validate_user_settings", lambda settings: None)

    model = {
        "model_id": "model-1",
        "chunk_sec": 0.5,
        "pitch_estimator": "rmvpe",
        "boost_mode": False,
        "supports_f0": True,
    }
    session = {"status": "stopped", "snapshot": None}
    live_updates: list[dict] = []

    def model_provider(model_id):
        return dict(model) if model_id == model["model_id"] else None

    def model_updater(model_id, values):
        assert model_id == model["model_id"]
        model.update(values)

    def live_updater(values):
        live_updates.append(values)
        session["snapshot"].update(values)

    mutate_settings(lambda s: setattr(s, "model_id", "model-1"))
    api = perf.RestAPIPerf(
        state_path=tmp_path / "perf_profiles.json",
        catalog_provider=lambda: catalog,
        model_provider=model_provider,
        model_updater=model_updater,
        session_provider=lambda: session,
        session_live_updater=live_updater,
        gpu_provider=lambda catalog_, active: None,
    )
    return api, model, session, live_updates


def test_api_list_preview_no_mutation(rig):
    api, model, _session, _live = rig
    listing = api.get_profiles()
    assert [p["id"] for p in listing["profiles"]] == ["low_latency", "balanced", "quality"]
    assert listing["suggestion"]["profile"] == "low_latency"
    assert listing["can_undo"] is False and listing["active_profile"] is None
    assert listing["profiles"][0]["target_device"]["name"] == "[CUDA] RTX"

    preview = api.get_preview("low_latency")
    assert "chunk_sec" in preview["changed_fields"]
    assert preview["restart_required"] is False  # stopped: applies next start
    settings, _ = get_settings()
    assert settings.extra_frame_sec == 0.5 and model["chunk_sec"] == 0.5  # untouched

    with pytest.raises(DomainApiError) as exc:
        api.get_preview("turbo")
    assert exc.value.status_code == 404


def test_api_apply_persists_settings_and_model_then_undo(rig):
    api, model, _session, _live = rig
    out = api.post_apply("low_latency")
    assert out["applied"] == "low_latency" and out["can_undo"] and not out["restart_required"]
    settings, _ = get_settings()
    assert settings.compute_device_id == CUDA.id
    assert settings.compute_device_key == "cuda:0|[CUDA] RTX"
    assert settings.default_chunk_sec == 0.20 and settings.extra_frame_sec == 0.30
    assert settings.adaptive_quality is True and settings.cleanup.enabled is False
    assert model == {
        "model_id": "model-1",
        "chunk_sec": 0.20,
        "pitch_estimator": "fcpe",
        "boost_mode": True,
        "supports_f0": True,
    }
    assert api.get_profiles()["active_profile"] == "low_latency"

    undone = api.post_undo()
    assert undone["can_undo"] is False and undone["active_profile"] is None
    settings, _ = get_settings()
    assert settings.compute_device_id == 0 and settings.default_chunk_sec is None
    assert settings.extra_frame_sec == 0.5 and settings.adaptive_quality is False
    assert model["chunk_sec"] == 0.5 and model["pitch_estimator"] == "rmvpe"
    assert model["boost_mode"] is False
    with pytest.raises(DomainApiError) as exc:
        api.post_undo()
    assert exc.value.code == "nothing_to_undo"


def test_api_apply_while_running_live_subset_and_restart_required(rig):
    api, _model, session, live = rig
    session["status"] = "running"
    session["snapshot"] = {
        "compute_device_id": 0,
        "chunk_sec": 0.5,
        "extra_frame_sec": 0.5,
        "pitch_estimator": "rmvpe",
        "boost_mode": False,
        "enable_noise_suppression": True,
        "cleanup": CleanupSettings().model_dump(),
        "output_effects": OutputEffectsSettings().model_dump(),
        "adaptive_quality": False,
    }
    preview = api.get_preview("quality")
    assert preview["restart_required"] is True
    assert set(preview["restart_fields"]) == {"compute_device_id", "extra_frame_sec"}
    assert "cleanup" in preview["live_fields"]

    out = api.post_apply("quality")
    assert out["live_applied"] is True and out["restart_required"] is True
    assert live and live[0]["cleanup"]["enabled"] is True
    assert live[0]["output_effects"]["limiter_enabled"] is True
    # Locked fields were persisted, not pushed into the running snapshot.
    assert session["snapshot"]["chunk_sec"] == 0.5
    settings, _ = get_settings()
    assert settings.extra_frame_sec == 1.0


def test_api_apply_without_model_warns_and_still_persists(rig):
    api, _model, _session, _live = rig
    mutate_settings(lambda s: setattr(s, "model_id", None))
    out = api.post_apply("balanced")
    assert any("No model is selected" in w for w in out["warnings"])
    settings, _ = get_settings()
    assert settings.default_chunk_sec == 0.35 and settings.cleanup.enabled is True
    api.post_undo()
    settings, _ = get_settings()
    assert settings.default_chunk_sec is None


def test_api_state_survives_new_router_instance(rig, tmp_path):
    api, model, session, _live = rig
    api.post_apply("balanced")
    fresh = perf.RestAPIPerf(
        state_path=tmp_path / "perf_profiles.json",
        catalog_provider=lambda: [CPU, CUDA],
        model_provider=lambda mid: dict(model) if mid == "model-1" else None,
        model_updater=lambda mid, values: model.update(values),
        session_provider=lambda: session,
        session_live_updater=lambda values: None,
        gpu_provider=lambda catalog, active: None,
    )
    assert fresh.get_profiles()["active_profile"] == "balanced"
    assert fresh.get_profiles()["can_undo"] is True
