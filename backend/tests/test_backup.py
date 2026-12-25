"""Batch3 feature 10: one-file backup/restore + scheduled auto-backup."""

import json
import os
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from vcclient.domain.backup import (
    AUTO_BACKUP_PREFIX,
    AutoBackupConfig,
    AutoBackupScheduler,
    BackupError,
    RestoreError,
    auto_backup_due,
    build_backup,
    diff_backup,
    parse_backup,
    prune_backups,
    restore_backup,
    write_backup_file,
)
from vcclient.domain.engines import build_export
from vcclient.server.vcserver_rest_api_backup import RestAPIBackup
from vcclient.voice_changer import voice_changer_const

SETTINGS = {
    "model_id": "voice-a",
    "input_gain": 2.5,
    "scenes": [{"id": "s1", "name": "Stream", "snapshot": {}}],
    "hotkey_bindings": [{"action": "scene:s1", "hotkey": "ctrl+f9"}],
    "obs": {"host": "localhost", "port": 4455, "password": "hunter2-secret"},
    "model_meta": {"voice-a": {"tags": ["anime"], "favorite": True}},
    "output_effects": {"enabled": False},
    "adaptive_quality": True,
    "telemetry_endpoint": "https://example.invalid/hook?token=abc",
    "nested": {"api_key": "sk-secret", "keep": 1},
}
SIDECARS = {
    "voice_memory": {"voices": {"voice-a": {"settings": {"pitch_shift": 3}}}},
    "transmit": {"mode": "ptt", "ptt_hotkey": "f9"},
    "scene_triggers": {"enabled": False},
    "cast": {"presets": []},
    "unknown_future_thing": {"x": 1},
}
MODELS = [{"id": "voice-a", "name": "Voice A", "version": "v2", "pitch_shift": 3}]


def make_backup():
    return build_backup(SETTINGS, sidecars=SIDECARS, models=MODELS, app_version="test", now=1_700_000_000)


def test_roundtrip_and_manifest():
    backup = make_backup()
    parsed = parse_backup(json.dumps(backup))
    assert parsed["sections"]["settings"]["input_gain"] == 2.5
    assert parsed["sections"]["sidecars"]["voice_memory"]["voices"]["voice-a"]["settings"]["pitch_shift"] == 3
    assert parsed["sections"]["models"] == MODELS
    manifest = parsed["manifest"]
    assert (manifest["scene_count"], manifest["hotkey_count"], manifest["model_count"]) == (1, 1, 1)
    assert "cast" in manifest["sidecars_included"]
    assert "audio_features" in manifest["sidecars_absent"]  # audited, gracefully absent
    assert "unknown_future_thing" not in parsed["sections"]["sidecars"]
    assert manifest["contains_secrets"] is False
    assert manifest["contains_model_weights"] is False


def test_password_and_secrets_never_included():
    blob = json.dumps(make_backup())
    for secret in ("hunter2-secret", "sk-secret", "token=abc", chr(34)+"password"+chr(34)+":", chr(34)+"api_key"+chr(34)+":", "telemetry_endpoint"):
        assert secret not in blob
    # Even a hand-edited backup smuggling a password is sanitized on parse
    # (checksum removed so the edit itself is not the rejection reason).
    evil = make_backup()
    evil["sections"]["settings"]["obs"]["password"] = "smuggled"
    del evil["checksum"]
    assert "smuggled" not in json.dumps(parse_backup(evil))


def test_corrupt_future_and_tampered_rejected():
    with pytest.raises(BackupError, match="not valid JSON"):
        parse_backup(b"{not json")
    with pytest.raises(BackupError, match="JSON object"):
        parse_backup(b"[1, 2]")
    future = make_backup()
    future["schema_version"] = 99
    with pytest.raises(BackupError, match="Unsupported backup schema_version: 99"):
        parse_backup(future)
    tampered = make_backup()
    tampered["sections"]["settings"]["input_gain"] = 99.0
    with pytest.raises(BackupError, match="checksum mismatch"):
        parse_backup(tampered)
    unknown = make_backup()
    unknown["sections"]["sidecars"]["evil"] = {}
    del unknown["checksum"]
    with pytest.raises(BackupError, match="unknown sidecars"):
        parse_backup(unknown)


def test_legacy_settings_export_migrates():
    legacy = build_export(SETTINGS)  # Phase-4 engines export shape
    parsed = parse_backup(legacy)
    assert parsed["kind"] == "vcclient-forge-backup"
    assert parsed["manifest"]["migrated_from"] == "settings-export"
    assert parsed["sections"]["settings"]["scenes"] == SETTINGS["scenes"]
    assert "hunter2-secret" not in json.dumps(parsed)
    bare = parse_backup({"input_gain": 1.0})
    assert bare["sections"]["settings"] == {"input_gain": 1.0}
    with pytest.raises(BackupError, match="Unsupported"):
        parse_backup({"schema_version": 99, "settings": {}})


def test_diff_preview():
    backup = make_backup()
    current = {**SETTINGS, "input_gain": 1.0, "scenes": []}
    current["obs"] = {"host": "localhost", "port": 4455}
    diff = diff_backup(
        backup,
        current_settings=current,
        current_sidecars={"transmit": {"mode": "off"}, "gpu_feedback": {"x": 1}},
        current_models=[],
    )
    assert "input_gain" in diff["settings_changed_keys"]
    assert "scenes" in diff["settings_changed_keys"]
    assert diff["scenes"] == {"current": 0, "incoming": 1}
    assert diff["sidecars"]["transmit"] == "replace"
    assert diff["sidecars"]["gpu_feedback"] == "kept (not in backup)"
    assert diff["sidecars"]["audio_features"] == "absent"
    assert [m["id"] for m in diff["models_missing_here"]] == ["voice-a"]
    assert any("OBS password" in w for w in diff["warnings"])


def test_restore_rolls_back_on_failure():
    backup = make_backup()
    snapshot = build_backup({"input_gain": 1.0}, sidecars={"transmit": {"mode": "off"}})
    applied = []

    def apply_section(name, value):
        if name == "sidecar:voice_memory" and value is backup["sections"]["sidecars"]["voice_memory"]:
            raise RuntimeError("disk full")
        applied.append(name)

    with pytest.raises(RestoreError) as excinfo:
        restore_backup(backup, snapshot=snapshot, apply_section=apply_section)
    assert excinfo.value.rolled_back is True
    # Snapshot sections were re-applied after the failure.
    assert applied[-2:] == ["settings", "sidecar:transmit"]


def test_retention_pruning_only_our_files(tmp_path):
    for i in range(5):
        path = write_backup_file(tmp_path, {"i": i}, prefix=AUTO_BACKUP_PREFIX, now=1_700_000_000 + i * 60)
        os.utime(path, (1_700_000_000 + i * 60,) * 2)
    keep = tmp_path / "my-manual-backup.json"
    keep.write_text("{}")
    deleted = prune_backups(tmp_path, keep_n=2)
    assert len(deleted) == 3
    remaining = sorted(p.name for p in tmp_path.glob("*.json"))
    assert keep.name in remaining
    assert len([n for n in remaining if n.startswith(AUTO_BACKUP_PREFIX)]) == 2
    assert prune_backups(tmp_path, keep_n=0) == []  # never prune to zero


def test_auto_backup_due_and_scheduler(tmp_path):
    config = AutoBackupConfig(enabled=True, interval_hours=1, keep_n=2, folder=str(tmp_path))
    assert auto_backup_due(config, now=1000)  # never run
    config.last_run_at = 1000
    assert not auto_backup_due(config, now=1000 + 1800)
    assert auto_backup_due(config, now=1000 + 3600)
    assert not auto_backup_due(AutoBackupConfig(enabled=False), now=10**10)  # opt-in

    state = {"config": AutoBackupConfig(enabled=True, interval_hours=1, keep_n=2, folder=str(tmp_path))}
    scheduler = AutoBackupScheduler(
        collect=make_backup,
        load_config=lambda: state["config"],
        save_config=lambda c: state.update(config=c),
        default_folder=lambda: tmp_path,
        clock=lambda: 1_700_100_000,
    )
    for _ in range(3):
        result = scheduler.run_once(force=True)
        assert result["ran"] and result["file"].endswith(".json")
    assert len(list(tmp_path.glob(f"{AUTO_BACKUP_PREFIX}*.json"))) == 2  # retention
    assert state["config"].last_run_at == 1_700_100_000
    assert scheduler.run_once()["ran"] is False  # not due anymore


@pytest.fixture
def client(tmp_path):
    # conftest already isolates ConfigFile into tmp_path/isolated_settings.
    settings_dir = voice_changer_const.ConfigFile.parent
    settings_dir.mkdir(parents=True, exist_ok=True)
    (settings_dir / "voice_memory.json").write_text(json.dumps(SIDECARS["voice_memory"]))
    (settings_dir / "transmit.json").write_text(json.dumps(SIDECARS["transmit"]))
    (settings_dir / "obs_password.txt").write_text("hunter2-secret")
    app = FastAPI()
    app.include_router(RestAPIBackup(start_scheduler=False).router)
    return TestClient(app)


def test_router_export_preview_apply_auto(client):
    status = client.get("/api/domain/backup/status").json()
    assert "voice_memory" in status["manifest"]["sidecars_included"]
    assert status["auto"]["config"]["enabled"] is False  # opt-in default

    export = client.get("/api/domain/backup/export")
    assert export.status_code == 200
    assert "attachment" in export.headers["content-disposition"]
    assert "hunter2-secret" not in export.text
    backup = export.json()
    assert backup["kind"] == "vcclient-forge-backup"

    # Preview a modified backup, then apply it.
    backup["sections"]["settings"]["input_gain"] = 3.25
    backup["sections"]["sidecars"]["transmit"] = {"mode": "vad"}
    del backup["checksum"]  # hand-edited: checksum optional on import
    payload = {"file": ("backup.json", json.dumps(backup), "application/json")}
    preview = client.post("/api/domain/backup/preview", files=payload)
    assert preview.status_code == 200, preview.text
    assert "input_gain" in preview.json()["preview"]["settings_changed_keys"]
    assert preview.json()["preview"]["sidecars"]["transmit"] == "replace"

    applied = client.post("/api/domain/backup/apply", files=payload)
    assert applied.status_code == 200, applied.text
    body = applied.json()
    assert body["applied"] and "sidecar:transmit" in body["applied_sections"]
    assert os.path.exists(body["pre_restore_snapshot"])
    settings_dir = voice_changer_const.ConfigFile.parent
    assert json.loads((settings_dir / "transmit.json").read_text()) == {"mode": "vad"}
    assert json.loads((settings_dir / "vc_conf.json").read_text())["input_gain"] == 3.25
    # OBS password file untouched by restore.
    assert (settings_dir / "obs_password.txt").read_text() == "hunter2-secret"

    bad = client.post(
        "/api/domain/backup/preview",
        files={"file": ("x.json", b"{broken", "application/json")},
    )
    assert bad.status_code == 422
    assert bad.json()["code"] == "invalid_backup"

    auto = client.put(
        "/api/domain/backup/auto",
        json={"enabled": True, "interval_hours": 24, "keep_n": 3, "folder": None},
    )
    assert auto.status_code == 200, auto.text
    assert auto.json()["config"]["enabled"] is True
    assert len(auto.json()["files"]) >= 1  # enabling when overdue runs once
    run = client.post("/api/domain/backup/auto/run")
    assert run.json()["result"]["ran"] is True
    assert time.time() - run.json()["config"]["last_run_at"] < 60
