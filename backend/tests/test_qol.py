"""QOL 6+13+18: drop-install validation, diagnostics sanitizer, update check.

No network: GitHub fetch and create_model are injected fakes.
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from vcclient.domain import qol
from vcclient.server.vcserver_rest_api_qol import RestAPIQol

SECRET = "hunter2-secret"
SETTINGS = {
    "model_id": "voice-a",
    "input_mode": "server",
    "compute_device_key": "cuda:0",
    "input_gain": 2.5,
    "obs": {"enabled": True, "host": "127.0.0.1", "port": 4455, "password": SECRET},
    "telemetry_enabled": False,
    "telemetry_endpoint": f"https://example.invalid/hook?token={SECRET}",
    "scenes": [{"id": "s1"}],
    "hotkey_bindings": [{"action": "x"}],
    "model_meta": {"voice-a": {"tags": []}},
    "nested": {"api_key": "sk-live-123456789", "keep": 1},
    "future_secret_field": {"auth_token": SECRET},
}


def make_zip(path: Path, entries: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


def fake_create_model(**kwargs):
    assert kwargs["model_path"].exists()
    return SimpleNamespace(id="dropped-1", name=kwargs["name"]), '"etag"'


# --- 13: sanitizer / diagnostics ---------------------------------------------


def test_sanitize_value_drops_secret_keys_recursively() -> None:
    clean = qol.sanitize_value(SETTINGS)
    blob = json.dumps(clean)
    assert SECRET not in blob
    assert "sk-live" not in blob
    assert "telemetry_endpoint" not in blob
    assert clean["model_id"] == "voice-a"
    assert clean["obs"] == {"enabled": True, "host": "127.0.0.1", "port": 4455}


@pytest.mark.parametrize(
    "line",
    [
        f"obs connect password={SECRET}",
        f'"api_key": "{SECRET}"',
        f"Authorization: Bearer {SECRET}.abc",
        f"GET https://user:{SECRET}@example.com/x",
        f"POST https://example.com/hook?token={SECRET} failed",
        "key sk-live-123456789 rejected",
        "token ghp_1234567890abcdef expired",
    ],
)
def test_sanitize_text_redacts_log_secrets(line: str) -> None:
    out = qol.sanitize_text(line)
    assert SECRET not in out
    assert "sk-live" not in out
    assert "ghp_" not in out


def test_diagnostics_text_has_no_secrets_and_has_sections() -> None:
    report = qol.build_diagnostics(
        version="2.0.78-forge.0.7.1",
        settings=SETTINGS,
        compute_devices=[{"name": "[CUDA] RTX", "canonical_id": "cuda:0", "provider": "cuda"}],
        audio_inputs=[{"name": "Mic", "index": 1, "host_api": "WASAPI"}],
        audio_outputs=[],
        models=[{"id": "voice-a", "name": "Voice A", "status": "ready", "version": "v2"}],
        log_tail=f"started ok\npassword={SECRET}\nready",
    )
    text = report["text"]
    assert SECRET not in text and "sk-live" not in text
    assert report["contains_secrets"] is False
    for needle in ("2.0.78-forge.0.7.1", "Settings summary", "cuda:0", "Mic", "Voice A", "started ok"):
        assert needle in text
    summary = report["settings_summary"]
    assert summary["scene_count"] == 1 and summary["obs"]["port"] == 4455
    assert "nested" not in summary  # allowlist: unknown keys omitted


def test_log_tail_caps_and_sanitizes(tmp_path: Path) -> None:
    log = tmp_path / "vcclient.log"
    log.write_text("\n".join(f"line {i} token={SECRET}" for i in range(500)))
    tail = qol.read_log_tail(log, max_lines=10)
    assert len(tail.splitlines()) == 10
    assert SECRET not in tail and "line 499" in tail
    assert qol.read_log_tail(tmp_path / "missing.log") == ""


# --- 18: update compare / dismiss / opt-out / cache ---------------------------


@pytest.mark.parametrize(
    ("latest", "current", "expected"),
    [
        ("v2.0.79-forge.0.8.0", "2.0.78-forge.0.7.1", True),
        ("v2.0.78-forge.0.7.2", "2.0.78-forge.0.7.1", True),
        ("v2.0.78-forge.0.7.1", "2.0.78-forge.0.7.1", False),
        ("v2.0.78-forge.0.7.0", "2.0.78-forge.0.7.1", False),
        ("v2.1.0", "2.0.78-forge.0.7.1", True),
        ("not-a-version", "2.0.78", False),
        ("v9.9.9", "unknown", False),
        (None, "2.0.78", False),
    ],
)
def test_is_newer(latest, current, expected) -> None:
    assert qol.is_newer(latest, current) is expected


RELEASE = {
    "tag_name": "v2.0.79-forge.0.8.0",
    "name": "Forge 0.8.0",
    "html_url": "https://github.com/NinSai/vcclient-forge/releases/tag/v2.0.79-forge.0.8.0",
    "published_at": "2026-12-26T00:00:00Z",
    "prerelease": False,
    "assets": [
        {"name": "notes.txt", "browser_download_url": "https://example.invalid/notes.txt"},
        {"name": "vcclient-forge-win-x64-standard.7z", "browser_download_url": "https://example.invalid/win.7z"},
    ],
}


def test_evaluate_update_dismiss_and_opt_out() -> None:
    prefs = qol.UpdatePrefs()
    status = qol.evaluate_update(current_version="2.0.78-forge.0.7.1", release=RELEASE, prefs=prefs)
    assert status["update_available"] and status["should_show"]
    assert status["download_url"] == "https://example.invalid/win.7z"  # windows asset preferred

    prefs.dismissed_version = RELEASE["tag_name"]
    status = qol.evaluate_update(current_version="2.0.78-forge.0.7.1", release=RELEASE, prefs=prefs)
    assert status["update_available"] and status["dismissed"] and not status["should_show"]

    # A newer release after dismissal shows again (per-version dismiss).
    newer = {**RELEASE, "tag_name": "v2.0.80-forge.0.9.0"}
    assert qol.evaluate_update(current_version="2.0.78", release=newer, prefs=prefs)["should_show"]

    prefs.dismissed_version = None
    prefs.update_check_enabled = False
    status = qol.evaluate_update(current_version="2.0.78", release=RELEASE, prefs=prefs)
    assert status["update_available"] and not status["should_show"] and not status["enabled"]


def test_update_checker_cache_optout_and_failure() -> None:
    prefs = qol.UpdatePrefs()
    calls = {"n": 0}

    def fetcher() -> dict:
        calls["n"] += 1
        return RELEASE

    checker = qol.UpdateChecker(
        current_version="2.0.78-forge.0.7.1",
        load_prefs=lambda: prefs,
        save_prefs=lambda p: None,
        fetcher=fetcher,
        clock=lambda: 1_000_000.0,
    )
    assert checker.check()["should_show"] and calls["n"] == 1
    assert checker.check()["should_show"] and calls["n"] == 1  # cached within TTL
    assert checker.check(force=True)["should_show"] and calls["n"] == 2

    checker.set_enabled(False)
    assert not checker.check()["should_show"] and calls["n"] == 2  # opt-out: no network

    def boom() -> dict:
        raise RuntimeError(f"offline password={SECRET}")

    failing = qol.UpdateChecker(
        current_version="2.0.78",
        load_prefs=lambda: qol.UpdatePrefs(),
        save_prefs=lambda p: None,
        fetcher=boom,
    )
    status = failing.check()  # never raises to the banner
    assert not status["should_show"] and SECRET not in (status["error"] or "")


# --- 6: drop validation --------------------------------------------------------


@pytest.mark.parametrize(
    "files",
    [
        [],
        [("voice.index", 10)],  # index alone is not a model
        [("a.pth", 10), ("b.pth", 10)],  # ambiguous
        [("a.zip", 10), ("a.pth", 10)],  # zip must be alone
        [("evil.exe", 10)],
        [("voice.onnx", 10)],  # task scope: zip/pth only
        [("../voice.pth", 10)],  # traversal
        [("sub/voice.pth", 10)],
        [(r"C:\voice.pth", 10)],
        [("voice.pth", 0)],  # empty
        [("voice.pth", qol.MAX_DROP_FILE_BYTES + 1)],  # oversize
        [("a.pth", 1), ("a.index", 1), ("a.png", 1), ("b.png", 1)],  # too many
    ],
)
def test_classify_drop_rejects(files) -> None:
    with pytest.raises(qol.QolError):
        qol.classify_drop(files)


def test_classify_drop_plans() -> None:
    zip_plan = qol.classify_drop([("My_Voice-v2.zip", 123)])
    assert zip_plan["kind"] == "zip" and zip_plan["requires_rights"] and zip_plan["rights_note"]
    assert zip_plan["name"] == "My Voice v2"
    pth_plan = qol.classify_drop([("singer.pth", 10), ("singer.index", 5)])
    assert pth_plan["kind"] == "pth" and pth_plan["has_index"] and not pth_plan["requires_rights"]


def test_validate_zip_rejects_dangerous_and_traversal(tmp_path: Path) -> None:
    cases = [
        {"voice.pth": b"PK\x03\x04x", "setup.exe": b"MZ"},  # dangerous payload
        {"../voice.pth": b"PK\x03\x04x"},  # traversal
        {"/abs/voice.pth": b"PK\x03\x04x"},  # absolute
        {"a.pth": b"PK\x03\x04x", "b.pth": b"PK\x03\x04y"},  # two models
        {"readme.txt": b"hi"},  # no model
        {"voice.pth": b""},  # empty model
    ]
    for i, entries in enumerate(cases):
        archive = make_zip(tmp_path / f"case{i}.zip", entries)
        with pytest.raises(qol.QolError):
            qol.validate_zip_archive(archive)
    not_zip = tmp_path / "fake.zip"
    not_zip.write_bytes(b"MZ not a zip")
    with pytest.raises(qol.QolError):
        qol.validate_zip_archive(not_zip)

    good = make_zip(tmp_path / "good.zip", {"voice/voice.pth": b"PK\x03\x04x", "voice/voice.index": b"idx"})
    info = qol.validate_zip_archive(good)
    assert info["model_name"] == "voice.pth" and info["entries"] == 2


def test_install_dropped_zip_rights_gate_and_success(tmp_path: Path) -> None:
    archive = make_zip(tmp_path / "Singer.zip", {"singer.pth": b"PK\x03\x04model", "singer.index": b"idx"})
    with pytest.raises(qol.QolError) as exc:
        qol.install_dropped_model({"zip": archive}, create_model_fn=fake_create_model)
    assert exc.value.code == "rights_not_confirmed" and exc.value.status == 403

    result = qol.install_dropped_model({"zip": archive}, rights_confirmed=True, create_model_fn=fake_create_model)
    assert result["status"] == "installed" and result["model_id"] == "dropped-1"
    assert result["name"] == "Singer"
    assert result["provenance"]["source"] == "drag-drop" and len(result["provenance"]["sha256"]) == 64


def test_install_dropped_pth_index_and_exe_disguise(tmp_path: Path) -> None:
    pth = tmp_path / "singer.pth"
    pth.write_bytes(b"PK\x03\x04model")
    index = tmp_path / "singer.index"
    index.write_bytes(b"idx")
    seen = {}

    def create(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(id="m1"), '"e"'

    result = qol.install_dropped_model({"pth": pth, "index": index}, create_model_fn=create)
    assert result["status"] == "installed" and seen["index_path"] == index

    disguised = tmp_path / "evil.pth"
    disguised.write_bytes(b"MZ\x90\x00payload")
    with pytest.raises(qol.QolError) as exc:
        qol.install_dropped_model({"pth": disguised}, create_model_fn=fake_create_model)
    assert exc.value.code == "dangerous_file"


# --- API -----------------------------------------------------------------------


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("FORGE_QOL_CONFIG_PATH", str(tmp_path / "qol.json"))
    app = FastAPI()
    app.include_router(RestAPIQol(fetcher=lambda: RELEASE, create_model_fn=fake_create_model).router)
    return TestClient(app)


def test_api_update_dismiss_optout(client: TestClient) -> None:
    # VERSION in this repo is older than the fake release tag.
    status = client.get("/api/domain/qol/update").json()
    assert status["latest_version"] == RELEASE["tag_name"]
    assert status["download_url"].endswith("win.7z")
    dismissed = client.post("/api/domain/qol/update/dismiss", json={"version": RELEASE["tag_name"]}).json()
    assert dismissed["dismissed"] and not dismissed["should_show"]
    off = client.put("/api/domain/qol/update/settings", json={"update_check_enabled": False}).json()
    assert off["enabled"] is False and not off["should_show"]


def test_api_diagnostics_no_secrets(client: TestClient) -> None:
    body = client.get("/api/domain/qol/diagnostics").json()
    assert body["contains_secrets"] is False
    assert "VCClient Forge diagnostics" in body["text"]
    assert SECRET not in body["text"]
    txt = client.get("/api/domain/qol/diagnostics.txt")
    assert txt.status_code == 200
    assert "attachment" in txt.headers["content-disposition"]
    assert txt.text == body["text"] or "diagnostics" in txt.text


def test_api_drop_install_job_and_rejections(client: TestClient) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("singer.pth", b"PK\x03\x04model")
    payload = {"files": ("Singer.zip", buf.getvalue(), "application/zip")}

    no_rights = client.post("/api/domain/qol/drop-install", files=payload)
    assert no_rights.status_code == 403
    assert no_rights.json()["code"] == "rights_not_confirmed"

    ok = client.post("/api/domain/qol/drop-install", files=payload, data={"rights_confirmed": "true"})
    assert ok.status_code == 202, ok.text
    job_id = ok.json()["job_id"]
    for _ in range(50):
        job = client.get(f"/api/domain/qol/drop-install/{job_id}").json()
        if job["status"] in ("installed", "failed"):
            break
    assert job["status"] == "installed" and job["model_id"] == "dropped-1"

    evil = client.post(
        "/api/domain/qol/drop-install",
        files={"files": ("evil.exe", b"MZ", "application/octet-stream")},
    )
    assert evil.status_code == 422 and evil.json()["code"] == "dangerous_file"

    traversal = io.BytesIO()
    with zipfile.ZipFile(traversal, "w") as zf:
        zf.writestr("../voice.pth", b"PK\x03\x04x")
    bad_zip = client.post(
        "/api/domain/qol/drop-install",
        files={"files": ("x.zip", traversal.getvalue(), "application/zip")},
        data={"rights_confirmed": "true"},
    )
    assert bad_zip.status_code == 422 and bad_zip.json()["code"] == "invalid_archive"
