"""Model storage manager: inventory, bulk delete, library move (feature 10).

Filesystem behaviour is mocked through tmp_path libraries plus injected
copy/move/disk-usage callables that fail on demand.
"""

import json
import shutil
from collections import namedtuple
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from vcclient.domain import storage
from vcclient.domain.storage import MoveManager, StorageError, bulk_delete, scan_library
from vcclient.server import vcserver_rest_api_storage as storage_api
from vcclient.server.api_common import DomainApiError
from vcclient.server.vcserver_rest_api_storage import RestAPIStorage
from vcclient.voice_changer import voice_changer_const

Usage = namedtuple("Usage", ["total", "used", "free"])


def make_model(library: Path, model_id: str, name: str, files: dict[str, int]) -> Path:
    entry = library / f"{name} - {model_id}"
    entry.mkdir(parents=True)
    params = {
        "id": model_id,
        "name": name,
        "model_file": "model.onnx",
        "index_file": "added.index",
    }
    (entry / "params.json").write_text(json.dumps(params), encoding="utf-8")
    for filename, size in files.items():
        (entry / filename).write_bytes(b"x" * size)
    return entry


@pytest.fixture
def library(tmp_path: Path) -> Path:
    lib = tmp_path / "model_dir"
    lib.mkdir()
    make_model(lib, "voice-a", "Voice A", {"model.onnx": 1000, "added.index": 200, "legacy.pth": 50, "icon.png": 10})
    make_model(lib, "voice-b", "Voice B", {"model.onnx": 500})
    (lib / "catalog.json").write_text('{"order": ["voice-a", "voice-b"]}', encoding="utf-8")
    (lib / "stray.bin").write_bytes(b"y" * 7)
    return lib


def fake_disk(free: int = 10**12):
    return lambda _path: Usage(total=free + 123, used=123, free=free)


# ---------------------------------------------------------------- inventory


def test_scan_library_sizes_breakdown_last_used_and_disk(library: Path):
    report = scan_library(
        library,
        last_used={"voice-a": 1_700_000_000.0},
        selected_id="voice-b",
        running_id="voice-a",
        disk_usage=fake_disk(free=999),
    )
    assert report["model_count"] == 2
    by_id = {m["id"]: m for m in report["models"]}
    a = by_id["voice-a"]
    assert a["breakdown"]["onnx"] == 1000
    assert a["breakdown"]["index"] == 200
    assert a["breakdown"]["pth"] == 50
    assert a["breakdown"]["other"] >= 10  # icon + params.json
    assert a["size_bytes"] == sum(a["breakdown"].values())
    assert a["last_used_at"] == 1_700_000_000.0
    assert a["running"] is True and a["protected"] is True
    assert by_id["voice-b"]["selected"] is True and by_id["voice-b"]["protected"] is True
    assert by_id["voice-b"]["last_used_at"] is None
    assert report["models"][0]["id"] == "voice-a"  # largest first
    assert report["total_library_bytes"] == report["models_bytes"] + report["other_bytes"]
    assert report["other_bytes"] >= 7  # catalog.json + stray.bin
    assert report["disk"] == {"total_bytes": 1122, "used_bytes": 123, "free_bytes": 999}


def test_scan_missing_library_is_empty(tmp_path: Path):
    report = scan_library(tmp_path / "nope", disk_usage=fake_disk())
    assert report["models"] == [] and report["total_library_bytes"] == 0


# ---------------------------------------------------------------- bulk delete


def rmtree_deleter(library: Path):
    def delete(model_id: str) -> None:
        for child in library.iterdir():
            params = child / "params.json"
            if params.is_file() and json.loads(params.read_text())["id"] == model_id:
                shutil.rmtree(child)
                return
        raise KeyError(model_id)

    return delete


def test_bulk_delete_requires_confirm(library: Path):
    with pytest.raises(StorageError) as exc:
        bulk_delete(library, ["voice-a"], confirm=False, protected={}, deleter=rmtree_deleter(library))
    assert exc.value.code == "confirm_required"
    assert len(list(library.iterdir())) == 4  # nothing touched


def test_bulk_delete_protects_selected_and_running_and_reports_freed(library: Path):
    result = bulk_delete(
        library,
        ["voice-a", "voice-b", "voice-b"],
        confirm=True,
        protected={"voice-a": "running"},
        deleter=rmtree_deleter(library),
    )
    assert result["deleted"] == ["voice-b"]
    assert result["skipped_protected"] == [{"id": "voice-a", "reason": "running"}]
    assert result["failed"] == []
    assert result["freed_bytes"] > 500
    assert (library / "Voice A - voice-a").is_dir()
    assert not (library / "Voice B - voice-b").exists()


def test_bulk_delete_traversal_and_unknown_ids_never_escape(library: Path, tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    result = bulk_delete(
        library,
        ["../outside", "..%2foutside", "nope"],
        confirm=True,
        protected={},
        deleter=rmtree_deleter(library),
    )
    assert result["deleted"] == [] and result["freed_bytes"] == 0
    assert {f["error"] for f in result["failed"]} == {"model_not_found"}
    assert (outside / "keep.txt").read_text() == "keep"


def test_bulk_delete_refuses_symlinked_entry(library: Path, tmp_path: Path):
    target = tmp_path / "elsewhere"
    make_model(tmp_path, "voice-c", "Voice C", {"model.onnx": 10})
    real = tmp_path / "Voice C - voice-c"
    real.rename(target)
    try:
        (library / "Voice C - voice-c").symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    # Symlinked entries are not even inventoried as models.
    result = bulk_delete(library, ["voice-c"], confirm=True, protected={}, deleter=rmtree_deleter(library))
    assert result["deleted"] == []
    assert (target / "model.onnx").exists()


def test_bulk_delete_deleter_failure_is_reported(library: Path):
    def boom(_model_id: str) -> None:
        raise OSError("file locked")

    result = bulk_delete(library, ["voice-a"], confirm=True, protected={}, deleter=boom)
    assert result["deleted"] == [] and result["freed_bytes"] == 0
    assert "file locked" in result["failed"][0]["error"]


# ---------------------------------------------------------------- move


def make_manager(**kwargs) -> MoveManager:
    kwargs.setdefault("is_running", lambda: False)
    kwargs.setdefault("disk_usage", fake_disk())
    return MoveManager(**kwargs)


def test_move_same_device_renames_verifies_and_updates_config(library: Path, tmp_path: Path):
    saved: list[Path | None] = []
    manager = make_manager(save_config=saved.append)
    dest = tmp_path / "new_library"
    job = manager.start(library, dest)
    done = manager.wait(timeout=10)
    assert done["id"] == job["id"] and done["status"] == "done"
    assert done["percent"] == 100.0
    assert done["verified"]["files"] == done["total_files"] > 0
    assert saved == [dest.resolve()]
    assert (dest / "Voice A - voice-a" / "model.onnx").stat().st_size == 1000
    assert not any(library.iterdir())  # entries moved out


def test_move_cross_device_copies_then_cleans_source(library: Path, tmp_path: Path):
    saved: list[Path | None] = []
    manager = make_manager(save_config=saved.append)
    manager._same_device = lambda _s, _d: False  # type: ignore[method-assign]
    dest = tmp_path / "elsewhere" / "lib"
    manager.start(library, dest)
    done = manager.wait(timeout=10)
    assert done["status"] == "done" and done["same_device"] is False
    assert saved == [dest.resolve()]
    assert (dest / "catalog.json").is_file()
    assert not any(library.iterdir())


def test_move_copy_failure_rolls_back_and_keeps_config(library: Path, tmp_path: Path):
    saved: list[Path | None] = []
    calls = {"n": 0}

    def flaky_copy(src: Path, dst: Path):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return shutil.copy2(src, dst)

    manager = make_manager(save_config=saved.append, copy_file=flaky_copy)
    manager._same_device = lambda _s, _d: False  # type: ignore[method-assign]
    dest = tmp_path / "new_library"
    manager.start(library, dest)
    done = manager.wait(timeout=10)
    assert done["status"] == "rolled_back"
    assert "disk full" in done["error"]
    assert saved == []  # config untouched
    assert not dest.exists()  # partial copy cleaned
    assert (library / "Voice A - voice-a" / "model.onnx").exists()  # source intact


def test_move_rename_failure_moves_entries_back(library: Path, tmp_path: Path):
    calls = {"n": 0}

    def flaky_move(src: Path, dst: Path):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("locked")
        return shutil.move(src, dst)

    manager = make_manager(save_config=lambda _p: None, move_entry=flaky_move)
    dest = tmp_path / "new_library"
    manager.start(library, dest)
    done = manager.wait(timeout=10)
    assert done["status"] == "rolled_back"
    assert not dest.exists()
    assert (library / "Voice A - voice-a" / "model.onnx").exists()
    assert (library / "catalog.json").exists()


def test_move_config_failure_rolls_back(library: Path, tmp_path: Path):
    def bad_save(_path: Path | None) -> None:
        raise OSError("config read-only")

    manager = make_manager(save_config=bad_save)
    dest = tmp_path / "new_library"
    manager.start(library, dest)
    done = manager.wait(timeout=10)
    assert done["status"] == "rolled_back"
    assert (library / "Voice B - voice-b" / "model.onnx").exists()
    assert not dest.exists()


def test_move_verify_mismatch_rolls_back(library: Path, tmp_path: Path):
    def truncating_copy(src: Path, dst: Path):
        data = Path(src).read_bytes()
        Path(dst).write_bytes(data[: max(0, len(data) - 1)])

    manager = make_manager(save_config=lambda _p: None, copy_file=truncating_copy)
    manager._same_device = lambda _s, _d: False  # type: ignore[method-assign]
    dest = tmp_path / "new_library"
    manager.start(library, dest)
    done = manager.wait(timeout=10)
    assert done["status"] == "rolled_back"
    assert "do not match" in done["error"]
    assert (library / "Voice A - voice-a").is_dir()


def test_move_refused_while_conversion_running(library: Path, tmp_path: Path):
    manager = make_manager(is_running=lambda: True)
    with pytest.raises(StorageError) as exc:
        manager.start(library, tmp_path / "new")
    assert exc.value.status_code == 409 and exc.value.code == "conversion_running"


def test_move_rolls_back_if_conversion_starts_mid_move(library: Path, tmp_path: Path):
    checks = {"n": 0}

    def running() -> bool:
        checks["n"] += 1
        return checks["n"] > 1  # stopped at start, running at config switch

    manager = make_manager(is_running=running, save_config=lambda _p: None)
    manager._same_device = lambda _s, _d: False  # type: ignore[method-assign]
    dest = tmp_path / "new_library"
    manager.start(library, dest)
    done = manager.wait(timeout=10)
    assert done["status"] == "rolled_back"
    assert (library / "Voice A - voice-a" / "model.onnx").exists()
    assert not dest.exists()


@pytest.mark.parametrize(
    "dest_rel,code",
    [
        ("model_dir", "destination_is_current"),
        ("model_dir/sub", "destination_inside_library"),
        (".", "library_inside_destination"),
    ],
)
def test_move_destination_validation(library: Path, tmp_path: Path, dest_rel: str, code: str):
    manager = make_manager()
    with pytest.raises(StorageError) as exc:
        manager.start(library, tmp_path / dest_rel)
    assert exc.value.code == code


def test_move_refuses_non_empty_destination_and_insufficient_space(library: Path, tmp_path: Path):
    dest = tmp_path / "occupied"
    dest.mkdir()
    (dest / "file.txt").write_text("hi", encoding="utf-8")
    with pytest.raises(StorageError) as exc:
        make_manager().start(library, dest)
    assert exc.value.code == "destination_not_empty"

    manager = make_manager(disk_usage=fake_disk(free=10))
    manager._same_device = lambda _s, _d: False  # type: ignore[method-assign]
    with pytest.raises(StorageError) as exc:
        manager.start(library, tmp_path / "tiny")
    assert exc.value.code == "insufficient_space"


# ---------------------------------------------------------------- config + last used


def test_model_dir_sidecar_config_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(voice_changer_const, "ModelDir", tmp_path / "default_lib")
    assert storage.resolve_model_dir() == tmp_path / "default_lib"
    assert storage.is_custom_model_dir() is False
    custom = tmp_path / "custom_lib"
    storage.save_model_dir_config(custom)
    assert storage.resolve_model_dir() == custom
    assert storage.is_custom_model_dir() is True
    storage.save_model_dir_config(None)
    assert storage.resolve_model_dir() == tmp_path / "default_lib"


def test_record_last_used_preserves_existing_meta():
    from vcclient.domain.scenes import ModelMeta
    from vcclient.voice_changer.settings_manager import get_settings, mutate_settings

    mutate_settings(lambda s: s.model_meta.__setitem__("voice-a", ModelMeta(tags=["anime"], favourite=True)))
    assert storage.record_last_used("voice-a", now=1_700_000_123.0) is True
    settings, _ = get_settings()
    meta = settings.model_meta["voice-a"]
    assert meta.last_used_at == 1_700_000_123.0
    assert meta.tags == ["anime"] and meta.favourite is True
    assert storage.record_last_used(None) is False


def test_selecting_model_stamps_last_used():
    from vcclient.voice_changer.settings_manager import get_settings, update_settings

    settings, _ = get_settings()
    settings.model_id = "voice-a"
    update_settings(settings)
    after, _ = get_settings()
    assert after.model_meta["voice-a"].last_used_at is not None


# ---------------------------------------------------------------- API


@pytest.fixture
def client(library: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(voice_changer_const, "ModelDir", library)
    app = FastAPI()
    app.add_exception_handler(DomainApiError, lambda _req, exc: exc.to_response())
    app.include_router(RestAPIStorage().router)
    return TestClient(app)


def test_api_inventory_and_delete_flow(client: TestClient, library: Path):
    from vcclient.voice_changer.settings_manager import mutate_settings

    mutate_settings(lambda s: setattr(s, "model_id", "voice-a"))
    report = client.get("/api/domain/storage").json()
    assert report["model_count"] == 2
    assert report["selected_model_id"] == "voice-a"
    assert report["disk"]["free_bytes"] > 0

    refused = client.post("/api/domain/storage/delete", json={"model_ids": ["voice-b"], "confirm": False})
    assert refused.status_code == 422
    assert refused.json()["code"] == "confirm_required"

    result = client.post(
        "/api/domain/storage/delete",
        json={"model_ids": ["voice-a", "voice-b"], "confirm": True},
    ).json()
    assert result["deleted"] == ["voice-b"]
    assert result["skipped_protected"] == [{"id": "voice-a", "reason": "selected"}]
    assert result["freed_bytes"] > 500
    assert not (library / "Voice B - voice-b").exists()


def test_api_move_flow_and_running_refusal(
    client: TestClient, library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    dest = tmp_path / "moved_lib"
    refused = client.post("/api/domain/storage/move", json={"destination": str(dest), "confirm": False})
    assert refused.status_code == 422

    monkeypatch.setattr(storage_api, "_is_conversion_running", lambda: True)
    # New router instance so its MoveManager picks up the patched check.
    app = FastAPI()
    app.add_exception_handler(DomainApiError, lambda _req, exc: exc.to_response())
    app.include_router(RestAPIStorage().router)
    running_client = TestClient(app)
    blocked = running_client.post("/api/domain/storage/move", json={"destination": str(dest), "confirm": True})
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "conversion_running"
    monkeypatch.setattr(storage_api, "_is_conversion_running", lambda: False)

    started = client.post("/api/domain/storage/move", json={"destination": str(dest), "confirm": True})
    assert started.status_code == 202
    job_id = started.json()["job"]["id"]
    job = None
    for _ in range(100):
        job = client.get(f"/api/domain/storage/move/{job_id}").json()["job"]
        if job["status"] in ("done", "failed", "rolled_back"):
            break
    assert job is not None and job["status"] == "done"
    assert (dest / "Voice A - voice-a" / "model.onnx").exists()
    # Config now points at the new library.
    assert storage.resolve_model_dir() == dest.resolve()
    report = client.get("/api/domain/storage").json()
    assert report["model_dir"] == str(dest.resolve()) and report["is_custom_dir"] is True
    assert client.get("/api/domain/storage/move/nope").status_code == 404
