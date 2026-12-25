"""Phase 4: engine registry, export/import, recovery/supervision, plugins."""

from __future__ import annotations

import pytest

from vcclient.domain.engines import (
    SupervisionPolicy,
    aggregate_telemetry,
    build_export,
    device_loss_decision,
    discover_plugins,
    engine_registry,
    plan_import,
    validate_onnx_slot,
)

SETTINGS = {
    "scenes": [{"id": "a", "name": "Stream"}],
    "hotkey_bindings": [],
    "obs": {"enabled": True, "host": "127.0.0.1", "password": "secret"},
    "model_meta": {"m1": {"tags": ["x"], "favourite": True}},
    "output_effects": {"enabled": False},
    "adaptive_quality": False,
}


def test_registry_rvc_available_slots_need_weights():
    engines = {e.id: e for e in engine_registry(["cpu", "directml"])}
    assert engines["rvc"].status == "available"
    assert engines["rvc"].capabilities.index_search
    assert engines["beatrice"].status == "weights_required"
    assert engines["seed_vc"].capabilities.zero_shot_reference
    assert engines["rvc"].backends == ["cpu", "directml"]


def test_validate_slot_missing_and_wrong_extension(tmp_path):
    assert validate_onnx_slot("beatrice", tmp_path / "nope.onnx").status == "weights_required"
    bad = tmp_path / "model.pth"
    bad.write_bytes(b"x")
    assert validate_onnx_slot("seed_vc", bad).status == "unsupported_graph"
    with pytest.raises(ValueError):
        validate_onnx_slot("nope", bad)


def test_export_excludes_password_and_round_trips():
    exported = build_export(SETTINGS)
    assert exported["schema_version"] == 1
    assert "password" not in str(exported)
    plan = plan_import(exported, {})
    assert set(plan["changes"]) == set(SETTINGS)
    assert plan["scene_count"] == 1
    # Importing identical settings is a no-change dry run.
    assert plan_import(exported, exported["settings"])["changes"] == []


def test_import_rejects_future_version_and_migrates_v0():
    with pytest.raises(ValueError):
        plan_import({"schema_version": 99, "settings": {}}, {})
    plan = plan_import({"scenes": []}, {})  # bare v0 settings dict
    assert plan["schema_version"] == 1
    with pytest.raises(ValueError):
        plan_import("nope", {})


def test_device_loss_policy():
    base = dict(running=True, enabled=True, input_indices={1, 2}, output_indices={3})
    assert device_loss_decision(wanted={"input": 1, "output": 3}, **base).action == "ok"
    lost = device_loss_decision(wanted={"input": 9, "output": -1}, **base)
    assert lost.action == "fallback_default" and lost.lost_roles == ["input"]
    assert device_loss_decision(wanted={"input": 9}, **{**base, "enabled": False}).action == "ok"
    assert device_loss_decision(wanted={"input": 9}, **{**base, "running": False}).action == "ok"


def test_supervision_policy():
    policy = SupervisionPolicy(heartbeat_timeout_sec=5, max_restarts=2, window_sec=60)
    assert policy.decide(last_heartbeat=100, now=103, restart_times=[]) == "ok"
    assert policy.decide(last_heartbeat=100, now=110, restart_times=[105]) == "restart"
    assert policy.decide(last_heartbeat=100, now=110, restart_times=[105, 108]) == "give_up"
    assert policy.next_backoff(0) < policy.next_backoff(3) <= 30


def test_plugin_discovery_metadata_only(tmp_path):
    (tmp_path / "VendorA").mkdir()
    (tmp_path / "VendorA" / "Verb.vst3").mkdir()
    (tmp_path / "Comp.clap").write_bytes(b"not a real plugin")
    (tmp_path / "ignore.dll").write_bytes(b"x")
    plugins = discover_plugins([tmp_path])
    assert {(p.name, p.format, p.vendor) for p in plugins} == {
        ("Verb", "vst3", "VendorA"),
        ("Comp", "clap", None),
    }


def test_plugin_discovery_dedupes_overlapping_dirs(tmp_path):
    # Windows: COMMONPROGRAMFILES and PROGRAMFILES roots overlap, yielding
    # the same plugin twice -> duplicate Svelte each-keys crashed panels.
    bundle = tmp_path / "Verb.vst3"
    (bundle / "Contents" / "x86_64-win").mkdir(parents=True)
    (bundle / "Contents" / "x86_64-win" / "Verb.vst3").write_bytes(b"inner")
    plugins = discover_plugins([tmp_path, tmp_path])
    assert [p.name for p in plugins] == ["Verb"]


def test_telemetry_aggregate_local():
    agg = aggregate_telemetry([10.0, 20.0, 30.0], backend="directml", chunk_sec=0.25)
    assert agg["samples"] == 3 and agg["conversion_ms_p50"] == 20.0
    assert aggregate_telemetry([], backend="cpu", chunk_sec=0.5)["samples"] == 0
