"""Feature 14: notification center + built-in updater.

No network, no real app dir: GitHub/download/process seams are fakes
and every filesystem swap runs on temp dirs.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from vcclient.domain import updater
from vcclient.domain.notifications import NotificationStore, notify
from vcclient.domain.updater import UpdateManager, UpdaterError
from vcclient.server.vcserver_rest_api_notifications import RestAPINotifications

CURRENT = "2.0.78-forge.0.7.1"
NEWER = "v2.0.79-forge.0.8.0"


# --- notifications -----------------------------------------------------------


def test_notification_crud_persists(tmp_path: Path) -> None:
    path = tmp_path / "settings" / "notifications.json"
    store = NotificationStore(path)
    item = store.add("install", "Model installed", "Voice A ready", level="success")
    store.add("error", "Install failed", "boom", level="error")
    listing = store.list()
    assert listing["unread_count"] == 2
    assert listing["notifications"][0]["title"] == "Install failed"  # newest first

    # Fresh instance (restart) sees persisted read/dismiss state.
    store.mark_read(item["id"])
    again = NotificationStore(path)
    assert again.list()["unread_count"] == 1
    again.dismiss(item["id"])
    assert again.list()["total"] == 1
    assert again.list(include_dismissed=True)["total"] == 2
    assert again.mark_all_read() == 1
    assert again.clear() == 2
    assert again.list()["total"] == 0


def test_notification_dedupe_never_resurfaces_dismissed(tmp_path: Path) -> None:
    store = NotificationStore(tmp_path / "n.json")
    first = store.add("update", f"Update available: {NEWER}", dedupe_key=f"update-available:{NEWER}")
    second = store.add("update", f"Update available: {NEWER}", "again", dedupe_key=f"update-available:{NEWER}")
    assert first["id"] == second["id"]
    assert store.list()["total"] == 1
    store.dismiss(first["id"])
    third = store.add("update", f"Update available: {NEWER}", dedupe_key=f"update-available:{NEWER}")
    assert third["dismissed_at"] is not None
    assert store.list()["total"] == 0  # still dismissed, no nagging


def test_notify_helper_sanitizes_and_never_raises(tmp_path: Path) -> None:
    store = NotificationStore(tmp_path / "n.json")
    item = notify(
        "info",
        "Hi",
        meta={"version": "1", "api_key": "sk-secret", "nested": {"x": 1}},
        action={"label": "Open", "url": "javascript:alert(1)"},
        store=store,
    )
    assert item is not None
    assert item["meta"] == {"version": "1"}
    assert item["action"] is None
    # Corrupt sidecar: store starts fresh instead of raising.
    (tmp_path / "n.json").write_text("{not json", encoding="utf-8")
    assert store.list()["total"] == 0
    assert notify("info", "After corruption", store=store) is not None


# --- updater fakes -------------------------------------------------------------


def make_package_zip(
    path: Path, version: str = "2.0.79-forge.0.8.0", *, top: str = "vcclient-win-x64-standard"
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{top}/main.exe", b"NEW-BACKEND")
        zf.writestr(f"{top}/vcclient-forge.exe", b"NEW-DESKTOP")
        zf.writestr(f"{top}/vcclient/package.json", json.dumps({"version": version}))
        zf.writestr(f"{top}/frontend/dist/index.html", "<html>new</html>")
        zf.writestr(f"{top}/start.bat", "@echo new")
        zf.writestr(f"{top}/modules/should-not-overwrite.txt", "payload")
        zf.writestr(f"{top}/model_dir/should-not-overwrite.txt", "payload")
    data = buf.getvalue()
    path.write_bytes(data)
    return data


def release_payload(asset_name: str, data: bytes, *, digest: bool = True, checksum: bool = False) -> dict:
    assets = [
        {
            "name": asset_name,
            "browser_download_url": f"https://github.com/NinSai/vcclient-forge/releases/download/{NEWER}/{asset_name}",
            "size": len(data),
            "digest": f"sha256:{hashlib.sha256(data).hexdigest()}" if digest else None,
        },
        {  # decoys: other platform + nvidia must not be picked for standard
            "name": "vcclient-linux-x64-standard-v9.9.9.zip",
            "browser_download_url": "https://github.com/x/linux.zip",
            "size": 1,
            "digest": None,
        },
        {
            "name": "vcclient-win-x64-nvidia-v9.9.9.zip",
            "browser_download_url": "https://github.com/x/nvidia.zip",
            "size": 1,
            "digest": None,
        },
    ]
    if checksum:
        assets.append(
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": "https://github.com/x/SHA256SUMS.txt",
                "size": 90,
                "digest": None,
            }
        )
    return {
        "tag_name": NEWER,
        "name": f"Forge {NEWER}",
        "html_url": f"https://github.com/NinSai/vcclient-forge/releases/tag/{NEWER}",
        "published_at": "2026-12-26T00:00:00Z",
        "prerelease": False,
        "body": "notes",
        "assets": assets,
    }


def make_app_root(tmp_path: Path) -> Path:
    root = tmp_path / "app"
    (root / "settings").mkdir(parents=True)
    (root / "settings" / "vc_conf.json").write_text('{"mine": true}', encoding="utf-8")
    (root / "model_dir" / "voice-a").mkdir(parents=True)
    (root / "model_dir" / "voice-a" / "model.onnx").write_bytes(b"weights")
    (root / "modules" / "rvc").mkdir(parents=True)
    (root / "modules" / "rvc" / "keep.txt").write_text("keep", encoding="utf-8")
    (root / "main.exe").write_bytes(b"OLD-BACKEND")
    (root / "vcclient-forge.exe").write_bytes(b"OLD-DESKTOP")
    (root / "start.bat").write_text("@echo old", encoding="utf-8")
    (root / "frontend" / "dist").mkdir(parents=True)
    (root / "frontend" / "dist" / "index.html").write_text("<html>old</html>", encoding="utf-8")
    (root / "user-notes.txt").write_text("mine", encoding="utf-8")
    return root


def make_manager(tmp_path: Path, *, payload: dict, data: bytes, **overrides) -> tuple[UpdateManager, NotificationStore]:
    store = NotificationStore(tmp_path / "settings" / "notifications.json")
    asset_name = payload["assets"][0]["name"] if payload.get("assets") else "asset.zip"

    def fake_download(url: str, dest: Path, *, progress=None) -> tuple[int, str]:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        if progress:
            progress(len(data), len(data))
        return len(data), hashlib.sha256(data).hexdigest()

    kwargs = dict(
        app_root=make_app_root(tmp_path),
        current_version=CURRENT,
        packaged=True,
        platform_name="linux",  # in-process swap path; win32 helper tested separately
        fetcher=lambda: payload,
        downloader=fake_download,
        text_fetcher=lambda url: f"{hashlib.sha256(data).hexdigest()}  {asset_name}\n",
        notification_store=store,
    )
    kwargs.update(overrides)
    return UpdateManager(**kwargs), store


def test_check_notifies_once_and_picks_windows_standard_zip(tmp_path: Path) -> None:
    data = make_package_zip(tmp_path / "pkg.zip")
    manager, store = make_manager(
        tmp_path, payload=release_payload("vcclient-win-x64-standard-v2.zip", data), data=data
    )
    status = manager.check()
    assert status["update_available"] is True
    assert status["asset"]["name"].endswith("standard-v2.zip")
    assert status["asset"]["sha256"] == hashlib.sha256(data).hexdigest()
    manager.check()  # deduped notification
    titles = [n["title"] for n in store.list()["notifications"]]
    assert titles.count(f"Update available: {NEWER}") == 1


def test_no_release_explains_and_links(tmp_path: Path) -> None:
    def no_release() -> dict:
        raise UpdaterError("no_release", "No published release exists yet. Actions artifacts need a login.", 404)

    manager, _ = make_manager(tmp_path, payload={}, data=b"", fetcher=no_release)
    status = manager.check()
    assert status["update_available"] is False
    assert "Actions artifacts" in status["explanation"]
    assert status["releases_url"].endswith("/releases")
    assert status["actions_url"].endswith("/actions")


def test_download_requires_confirm_and_verification(tmp_path: Path) -> None:
    data = make_package_zip(tmp_path / "pkg.zip")
    payload = release_payload("vcclient-win-x64-standard-v2.zip", data, digest=False)  # no digest, no checksum
    manager, _ = make_manager(tmp_path, payload=payload, data=data)
    manager.check()
    with pytest.raises(UpdaterError) as exc:
        manager.start_download(confirm=False)
    assert exc.value.code == "confirm_required"
    with pytest.raises(UpdaterError) as exc:
        manager.start_download(confirm=True)
    assert exc.value.code == "unverified_requires_confirm"
    status = manager.download_and_stage(accept_unverified=True)
    assert status["staged"]["verified"] is False
    assert status["staged"]["warning"]


def test_checksum_file_asset_verifies(tmp_path: Path) -> None:
    data = make_package_zip(tmp_path / "pkg.zip")
    payload = release_payload("vcclient-win-x64-standard-v2.zip", data, digest=False, checksum=True)
    manager, _ = make_manager(tmp_path, payload=payload, data=data)
    manager.check()
    status = manager.download_and_stage()
    assert status["staged"]["verified"] is True


def test_hash_mismatch_deletes_and_notifies(tmp_path: Path) -> None:
    data = make_package_zip(tmp_path / "pkg.zip")
    payload = release_payload("vcclient-win-x64-standard-v2.zip", data)
    payload["assets"][0]["digest"] = "sha256:" + "0" * 64
    manager, store = make_manager(tmp_path, payload=payload, data=data)
    manager.check()
    with pytest.raises(UpdaterError) as exc:
        manager.download_and_stage()
    assert exc.value.code == "hash_mismatch"
    assert manager.status()["staged"] is None
    assert any(n["level"] == "error" for n in store.list()["notifications"])


def test_apply_swap_preserves_user_data_and_rollback(tmp_path: Path) -> None:
    data = make_package_zip(tmp_path / "pkg.zip")
    manager, store = make_manager(
        tmp_path, payload=release_payload("vcclient-win-x64-standard-v2.zip", data), data=data
    )
    manager.check()
    manager.download_and_stage()
    with pytest.raises(UpdaterError):
        manager.apply(confirm=False)
    result = manager.apply(confirm=True)
    root = manager.app_root
    assert result["mode"] == "in_process"
    assert (root / "main.exe").read_bytes() == b"NEW-BACKEND"
    assert (root / "frontend" / "dist" / "index.html").read_text() == "<html>new</html>"
    # Preserved: settings/models/modules/user files untouched.
    assert (root / "settings" / "vc_conf.json").read_text() == '{"mine": true}'
    assert (root / "model_dir" / "voice-a" / "model.onnx").read_bytes() == b"weights"
    assert (root / "modules" / "rvc" / "keep.txt").read_text() == "keep"
    assert not (root / "modules" / "should-not-overwrite.txt").exists()
    assert (root / "user-notes.txt").read_text() == "mine"
    # Previous kept + success notified.
    assert manager.status()["previous"]["version"] == CURRENT
    assert any("Updated to" in n["title"] for n in store.list()["notifications"])

    # Rollback restores old binaries and is itself reversible.
    manager.current_version = "2.0.79-forge.0.8.0"
    manager.rollback(confirm=True)
    assert (root / "main.exe").read_bytes() == b"OLD-BACKEND"
    assert manager.status()["previous"]["version"] == "2.0.79-forge.0.8.0"
    manager.discard_previous(confirm=True)
    assert manager.status()["previous"] is None


def test_apply_refused_in_source_checkout(tmp_path: Path) -> None:
    data = make_package_zip(tmp_path / "pkg.zip")
    manager, _ = make_manager(
        tmp_path, payload=release_payload("vcclient-win-x64-standard-v2.zip", data), data=data, packaged=False
    )
    manager.check()
    manager.download_and_stage()
    with pytest.raises(UpdaterError) as exc:
        manager.apply(confirm=True)
    assert exc.value.code == "not_packaged"
    assert (manager.app_root / "main.exe").read_bytes() == b"OLD-BACKEND"


def test_windows_apply_spawns_helper_with_markers(tmp_path: Path) -> None:
    data = make_package_zip(tmp_path / "pkg.zip")
    spawned: list[list[str]] = []
    manager, _ = make_manager(
        tmp_path,
        payload=release_payload("vcclient-win-x64-standard-v2.zip", data),
        data=data,
        platform_name="win32",
        spawner=lambda argv, cwd: spawned.append(argv),
    )
    manager.check()
    manager.download_and_stage()
    result = manager.apply(confirm=True)
    assert result["mode"] == "helper"
    assert spawned and spawned[0][0] == "powershell.exe"
    update_dir = manager.app_root / ".forge-update"
    assert (update_dir / "pending-apply.json").is_file()
    config = json.loads((update_dir / "apply-config.json").read_text())
    assert set(config["preserve"]) == {"settings", "model_dir", "modules", ".forge-update"}
    assert config["relaunch"].endswith("vcclient-forge.exe")
    script = (update_dir / "apply-update.ps1").read_text()
    assert "wait_pids" in script and "previous" not in script.split("preserve")[0]
    # Nothing swapped yet: helper waits for the app to close.
    assert (manager.app_root / "main.exe").read_bytes() == b"OLD-BACKEND"
    assert manager.status()["pending_apply"]["to_version"] == NEWER


def test_interrupted_swap_recovery_restores_missing_entries(tmp_path: Path) -> None:
    root = make_app_root(tmp_path)
    update_dir = root / ".forge-update"
    previous = update_dir / "previous"
    previous.mkdir(parents=True)
    # Simulate death mid-swap: main.exe moved to previous, new one never landed.
    (root / "main.exe").replace(previous / "main.exe")
    marker = update_dir / "apply-in-progress.json"
    marker.write_text(
        json.dumps(
            {
                "action": "apply",
                "entries": ["main.exe", "start.bat"],
                "backup_dir": str(previous),
                "from_version": CURRENT,
                "to_version": NEWER,
            }
        ),
        encoding="utf-8",
    )
    store = NotificationStore(tmp_path / "n.json")
    manager = UpdateManager(app_root=root, current_version=CURRENT, packaged=True, notification_store=store)
    manager.recover()
    assert (root / "main.exe").read_bytes() == b"OLD-BACKEND"
    assert not marker.exists()
    assert any("interrupted" in n["title"] for n in store.list()["notifications"])


def test_zip_traversal_and_version_mismatch_rejected(tmp_path: Path) -> None:
    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../escape.txt", "x")
        zf.writestr("main.exe", b"x")
    with pytest.raises(UpdaterError):
        updater.extract_zip(evil, tmp_path / "out")
    assert not (tmp_path / "escape.txt").exists()

    data = make_package_zip(tmp_path / "pkg.zip", version="9.9.9")
    manager, _ = make_manager(tmp_path, payload=release_payload("vcclient-win-x64-standard-v2.zip", data), data=data)
    manager.check()
    with pytest.raises(UpdaterError) as exc:
        manager.download_and_stage()
    assert exc.value.code == "version_mismatch"


def test_swap_failure_rolls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = make_app_root(tmp_path)
    source = tmp_path / "source"
    source.mkdir()
    (source / "main.exe").write_bytes(b"NEW-BACKEND")
    (source / "start.bat").write_text("@echo new", encoding="utf-8")
    backup = tmp_path / "backup"
    real_move = updater.shutil.move
    calls = {"n": 0}

    def flaky_move(src: str, dst: str) -> str:
        calls["n"] += 1
        if calls["n"] == 4:  # old start.bat backed up, new one fails to land
            raise OSError("simulated disk failure")
        return real_move(src, dst)

    monkeypatch.setattr(updater.shutil, "move", flaky_move)
    with pytest.raises(OSError):
        updater.swap_entries(app_root=root, source_dir=source, backup_dir=backup, entries=["main.exe", "start.bat"])
    # Complete old install restored; nothing half-swapped.
    assert (root / "main.exe").read_bytes() == b"OLD-BACKEND"
    assert (root / "start.bat").read_text() == "@echo old"


def test_start_download_thread_stages(tmp_path: Path) -> None:
    import time

    data = make_package_zip(tmp_path / "pkg.zip")
    manager, _ = make_manager(tmp_path, payload=release_payload("vcclient-win-x64-standard-v2.zip", data), data=data)
    manager.check()
    manager.start_download(confirm=True)
    deadline = time.time() + 10
    while time.time() < deadline and manager.status()["download"]["status"] in ("downloading", "staging"):
        time.sleep(0.05)
    assert manager.status()["staged"]["version"] == NEWER


# --- API -----------------------------------------------------------------------


def test_api_notifications_and_update_confirm_gates(tmp_path: Path) -> None:
    data = make_package_zip(tmp_path / "pkg.zip")
    manager, store = make_manager(
        tmp_path, payload=release_payload("vcclient-win-x64-standard-v2.zip", data), data=data
    )
    stopped: list[bool] = []
    api = RestAPINotifications(store=store, updater=manager, stop_app=lambda: stopped.append(True))
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)

    assert client.post("/api/domain/updates/check").json()["update_available"] is True
    listing = client.get("/api/domain/notifications").json()
    assert listing["unread_count"] == 1
    nid = listing["notifications"][0]["id"]
    assert client.post(f"/api/domain/notifications/{nid}/read").json()["unread_count"] == 0
    assert client.post("/api/domain/notifications/nope/read").status_code == 404

    # Confirm gates: no confirm -> 422, nothing downloaded/applied.
    res = client.post("/api/domain/updates/download", json={})
    assert res.status_code == 422 and res.json()["code"] == "confirm_required"
    res = client.post("/api/domain/updates/apply", json={"confirm": True})
    assert res.status_code == 409 and res.json()["code"] == "nothing_staged"

    manager.download_and_stage()
    res = client.post("/api/domain/updates/apply", json={"confirm": True})
    assert res.status_code == 200 and res.json()["mode"] == "in_process"
    assert stopped == []  # in-process mode does not stop the app
    status = client.get("/api/domain/updates/status").json()
    assert status["previous"]["version"] == CURRENT
    assert client.post("/api/domain/notifications/clear", json={}).json()["unread_count"] == 0
