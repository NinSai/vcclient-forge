"""Model storage manager: library inventory, bulk delete, library move.

Pure filesystem logic with injectable seams (deleter, copy/move callables,
disk-usage, running-check, config writer) so tests can mock the filesystem
behaviour without touching a real library. The REST layer
(``vcserver_rest_api_storage``) wires in the catalog deleter, the session
running-check and settings.

Library location: by default ``voice_changer_const.ModelDir`` (``model_dir/``
next to the app). Moving the library persists the new folder in a sidecar
``model_storage.json`` next to ``vc_conf.json``; ``resolve_model_dir()`` is
the single choke point the model catalog consults, so a move takes effect
without a restart and deleting the sidecar reverts to the default folder.

Safety invariants:
- Bulk delete requires an explicit ``confirm=True``, never touches the
  selected/running model, and only deletes entry directories that resolve
  to a direct child of the library folder (symlinked entries are refused).
- A move refuses to run while conversion is running, refuses a non-empty
  destination, verifies file counts/sizes at the destination before the
  config switch, and rolls back (destination cleaned / entries moved back,
  config untouched) on any failure before the switch. Source files are
  only removed after the destination is verified and the config points at
  it, so a crash mid-move never loses the library.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from vcclient.logger import logger

SIDECAR_NAME = "model_storage.json"
MAX_BULK_DELETE = 200
_WEIGHT_KINDS = ("onnx", "pth", "index", "other")


class StorageError(Exception):
    """Domain error carrying an HTTP status + stable code for the API layer."""

    def __init__(self, status_code: int, code: str, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


# --------------------------------------------------------------------------
# Library location config (sidecar next to vc_conf.json)
# --------------------------------------------------------------------------

_config_cache: dict[tuple[str, int, int], str | None] = {}
_config_lock = threading.Lock()


def storage_config_path() -> Path:
    override = os.environ.get("FORGE_MODEL_STORAGE_CONFIG_PATH")
    if override:
        return Path(override)
    from vcclient.voice_changer import voice_changer_const

    return Path(voice_changer_const.ConfigFile).with_name(SIDECAR_NAME)


def _configured_model_dir() -> str | None:
    path = storage_config_path()
    try:
        stat = path.stat()
    except OSError:
        return None
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _config_lock:
        if key in _config_cache:
            return _config_cache[key]
    value: str | None = None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        candidate = raw.get("model_dir") if isinstance(raw, dict) else None
        if isinstance(candidate, str) and candidate.strip():
            value = candidate.strip()
    except Exception as exc:
        logger.warning("model storage config unreadable, using default folder: %s", exc)
    with _config_lock:
        _config_cache.clear()
        _config_cache[key] = value
    return value


def resolve_model_dir() -> Path:
    """Effective library folder: sidecar override, else the default ModelDir."""
    configured = _configured_model_dir()
    if configured:
        return Path(configured)
    from vcclient.voice_changer import voice_changer_const

    return Path(voice_changer_const.ModelDir)


def is_custom_model_dir() -> bool:
    return _configured_model_dir() is not None


def save_model_dir_config(model_dir: Path | None) -> None:
    """Persist (or clear, with None) the library folder override atomically."""
    path = storage_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"model_dir": str(model_dir) if model_dir is not None else None}
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    with _config_lock:
        _config_cache.clear()


# --------------------------------------------------------------------------
# Last-used tracking (persisted in settings model_meta)
# --------------------------------------------------------------------------


def record_last_used(model_id: str | None, *, now: float | None = None) -> bool:
    """Stamp ``model_meta[model_id].last_used_at``; never raises.

    Called on model select and conversion start. A failure here must never
    break selecting or starting a voice, so it logs and returns False.
    """
    if not model_id:
        return False
    try:
        from vcclient.domain.scenes import ModelMeta
        from vcclient.voice_changer.settings_manager import mutate_settings

        stamp = float(now if now is not None else time.time())

        def _mutate(settings: Any) -> None:
            meta = settings.model_meta.get(model_id) or ModelMeta()
            settings.model_meta[model_id] = meta.model_copy(update={"last_used_at": stamp})

        mutate_settings(_mutate)
        return True
    except Exception as exc:
        logger.warning("failed to record last-used for model %s: %s", model_id, exc)
        return False


# --------------------------------------------------------------------------
# Inventory
# --------------------------------------------------------------------------


def _classify(filename: str, *, model_file: str | None, index_file: str | None) -> str:
    if index_file and filename == index_file:
        return "index"
    suffix = Path(filename).suffix.lower()
    if suffix == ".onnx":
        return "onnx"
    if suffix == ".pth":
        return "pth"
    if suffix == ".index":
        return "index"
    if model_file and filename == model_file:
        return "onnx"
    return "other"


def _walk_files(root: Path) -> list[tuple[Path, int]]:
    """(path, size) for every file under root; symlinks are never followed."""
    out: list[tuple[Path, int]] = []
    if root.is_symlink() or not root.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
        for name in filenames:
            path = Path(dirpath) / name
            try:
                out.append((path, path.lstat().st_size))
            except OSError:
                continue
    return out


def _entry_info(entry_dir: Path) -> dict[str, Any] | None:
    """Inventory row for one library entry, or None if it is not a model."""
    params_path = entry_dir / "params.json"
    if entry_dir.is_symlink() or not params_path.is_file():
        return None
    try:
        raw = json.loads(params_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    model_file = raw.get("model_file") if isinstance(raw.get("model_file"), str) else None
    index_file = raw.get("index_file") if isinstance(raw.get("index_file"), str) else None
    breakdown = dict.fromkeys(_WEIGHT_KINDS, 0)
    files = _walk_files(entry_dir)
    for path, size in files:
        breakdown[_classify(path.name, model_file=model_file, index_file=index_file)] += size
    return {
        "id": str(raw["id"]),
        "name": str(raw.get("name") or ""),
        "dirname": entry_dir.name,
        "size_bytes": sum(size for _, size in files),
        "breakdown": breakdown,
        "file_count": len(files),
        "has_index": bool(index_file),
        "is_symlink": False,
        "_entry_dir": entry_dir,
    }


def _scan_entries(model_dir: Path) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    if not model_dir.is_dir():
        return entries
    for child in sorted(model_dir.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or child.name.startswith("."):
            continue
        info = _entry_info(child)
        if info is not None and info["id"] not in entries:
            entries[info["id"]] = info
    return entries


def _disk_usage(path: Path, disk_usage: Callable[[Path], Any]) -> dict[str, int | None]:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = disk_usage(probe)
        return {"total_bytes": int(usage.total), "used_bytes": int(usage.used), "free_bytes": int(usage.free)}
    except OSError as exc:
        logger.warning("disk usage unavailable for %s: %s", path, exc)
        return {"total_bytes": None, "used_bytes": None, "free_bytes": None}


def scan_library(
    model_dir: Path,
    *,
    last_used: Mapping[str, float | None] | None = None,
    selected_id: str | None = None,
    running_id: str | None = None,
    disk_usage: Callable[[Path], Any] = shutil.disk_usage,
) -> dict[str, Any]:
    """Full storage report: per-model sizes, totals, disk space."""
    model_dir = Path(model_dir)
    last_used = last_used or {}
    entries = _scan_entries(model_dir)
    models: list[dict[str, Any]] = []
    for info in entries.values():
        row = {k: v for k, v in info.items() if not k.startswith("_")}
        row["last_used_at"] = last_used.get(info["id"])
        row["selected"] = info["id"] == selected_id
        row["running"] = info["id"] == running_id
        row["protected"] = row["selected"] or row["running"]
        models.append(row)
    models.sort(key=lambda r: (-r["size_bytes"], r["name"].lower(), r["id"]))

    all_files = _walk_files(model_dir) if model_dir.is_dir() else []
    total_bytes = sum(size for _, size in all_files)
    models_bytes = sum(m["size_bytes"] for m in models)
    return {
        "model_dir": str(model_dir),
        "is_custom_dir": is_custom_model_dir(),
        "models": models,
        "model_count": len(models),
        "models_bytes": models_bytes,
        "total_library_bytes": total_bytes,
        "other_bytes": max(0, total_bytes - models_bytes),
        "disk": _disk_usage(model_dir, disk_usage),
        "selected_model_id": selected_id,
        "running_model_id": running_id,
    }


# --------------------------------------------------------------------------
# Bulk delete
# --------------------------------------------------------------------------


def bulk_delete(
    model_dir: Path,
    model_ids: list[str],
    *,
    confirm: bool,
    protected: Mapping[str, str],
    deleter: Callable[[str], None],
) -> dict[str, Any]:
    """Delete models by id via ``deleter`` after guard checks.

    ``protected`` maps model_id -> reason ("selected"/"running"); those ids
    are reported as skipped, never deleted. Ids that do not resolve to a
    direct, non-symlink child of ``model_dir`` are refused/not-found, so a
    crafted id can never delete outside the library.
    """
    if confirm is not True:
        raise StorageError(422, "confirm_required", "Bulk delete requires an explicit confirm flag.")
    unique_ids = list(dict.fromkeys(str(mid) for mid in model_ids if str(mid).strip()))
    if not unique_ids:
        raise StorageError(422, "no_models_selected", "Select at least one model to delete.")
    if len(unique_ids) > MAX_BULK_DELETE:
        raise StorageError(422, "too_many_models", f"Delete at most {MAX_BULK_DELETE} models at once.")

    model_dir = Path(model_dir)
    library_root = model_dir.resolve()
    entries = _scan_entries(model_dir)
    deleted: list[str] = []
    skipped: list[dict[str, str]] = []
    failed: list[dict[str, str]] = []
    freed_bytes = 0
    for model_id in unique_ids:
        if model_id in protected:
            skipped.append({"id": model_id, "reason": protected[model_id]})
            continue
        info = entries.get(model_id)
        if info is None:
            failed.append({"id": model_id, "error": "model_not_found"})
            continue
        entry_dir: Path = info["_entry_dir"]
        resolved = entry_dir.resolve()
        if entry_dir.is_symlink() or resolved.parent != library_root or resolved == library_root:
            failed.append({"id": model_id, "error": "unsafe_path_refused"})
            continue
        try:
            deleter(model_id)
        except Exception as exc:
            failed.append({"id": model_id, "error": str(exc)})
            continue
        if entry_dir.exists():
            failed.append({"id": model_id, "error": "delete_did_not_remove_directory"})
            continue
        deleted.append(model_id)
        freed_bytes += int(info["size_bytes"])
    return {
        "deleted": deleted,
        "skipped_protected": skipped,
        "failed": failed,
        "freed_bytes": freed_bytes,
    }


# --------------------------------------------------------------------------
# Move library folder (progress job with rollback)
# --------------------------------------------------------------------------


def _inventory(root: Path) -> dict[str, int]:
    """relpath -> size for every file under root (symlinks not followed)."""
    return {str(path.relative_to(root)): size for path, size in _walk_files(root)}


def _nearest_existing(path: Path) -> Path:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return probe


def validate_move_destination(source: Path, destination: Path) -> tuple[Path, Path]:
    src = Path(source).resolve()
    dst = Path(destination).expanduser().resolve()
    if dst == src:
        raise StorageError(422, "destination_is_current", "That is already the library folder.")
    if dst.is_relative_to(src):
        raise StorageError(422, "destination_inside_library", "Destination must not be inside the current library.")
    if src.is_relative_to(dst):
        raise StorageError(
            422, "library_inside_destination", "Destination must not contain the current library folder."
        )
    if dst.exists() and not dst.is_dir():
        raise StorageError(422, "destination_not_a_folder", "Destination exists and is not a folder.")
    if dst.is_dir() and any(dst.iterdir()):
        raise StorageError(
            422,
            "destination_not_empty",
            "Destination folder is not empty; choose an empty or new folder so nothing is overwritten.",
        )
    if src.is_dir():
        for child in src.iterdir():
            if child.is_symlink():
                raise StorageError(
                    422,
                    "library_contains_symlink",
                    f"Library entry '{child.name}' is a symlink; move it manually first.",
                    {"entry": child.name},
                )
    return src, dst


class MoveManager:
    """Runs one library move at a time on a daemon thread, with progress."""

    def __init__(
        self,
        *,
        is_running: Callable[[], bool],
        save_config: Callable[[Path | None], None] = save_model_dir_config,
        copy_file: Callable[[Path, Path], Any] = shutil.copy2,
        move_entry: Callable[[Path, Path], Any] = shutil.move,
        disk_usage: Callable[[Path], Any] = shutil.disk_usage,
    ) -> None:
        self._is_running = is_running
        self._save_config = save_config
        self._copy_file = copy_file
        self._move_entry = move_entry
        self._disk_usage = disk_usage
        self._lock = threading.Lock()
        self._job: dict[str, Any] | None = None
        self._thread: threading.Thread | None = None

    # -- public ------------------------------------------------------------
    def start(self, source: Path, destination: Path) -> dict[str, Any]:
        with self._lock:
            if self._job is not None and self._job["status"] in ("pending", "running", "verifying"):
                raise StorageError(409, "move_in_progress", "A library move is already in progress.")
            if self._is_running():
                raise StorageError(
                    409,
                    "conversion_running",
                    "Stop conversion before moving the model library.",
                )
            src, dst = validate_move_destination(Path(source), Path(destination))
            inventory = _inventory(src) if src.is_dir() else {}
            total_bytes = sum(inventory.values())
            same_device = self._same_device(src, dst)
            if not same_device and total_bytes:
                free = self._disk_usage(_nearest_existing(dst)).free
                if free < total_bytes:
                    raise StorageError(
                        422,
                        "insufficient_space",
                        "Destination drive does not have enough free space for the library.",
                        {"needed_bytes": total_bytes, "free_bytes": int(free)},
                    )
            job: dict[str, Any] = {
                "id": uuid.uuid4().hex[:12],
                "status": "pending",
                "phase": "queued",
                "source": str(src),
                "destination": str(dst),
                "same_device": same_device,
                "total_files": len(inventory),
                "total_bytes": total_bytes,
                "copied_files": 0,
                "copied_bytes": 0,
                "percent": 0.0,
                "current": None,
                "verified": None,
                "warnings": [],
                "error": None,
                "started_at": time.time(),
                "finished_at": None,
            }
            self._job = job
            self._thread = threading.Thread(
                target=self._run, args=(job, src, dst, inventory), daemon=True, name="model-library-move"
            )
            self._thread.start()
            return self._snapshot(job)

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            if self._job is not None and self._job["id"] == job_id:
                return self._snapshot(self._job)
            return None

    def latest(self) -> dict[str, Any] | None:
        with self._lock:
            return self._snapshot(self._job) if self._job is not None else None

    def is_active(self) -> bool:
        with self._lock:
            return self._job is not None and self._job["status"] in ("pending", "running", "verifying")

    def wait(self, timeout: float | None = None) -> dict[str, Any] | None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
        return self.latest()

    # -- internals ---------------------------------------------------------
    @staticmethod
    def _snapshot(job: dict[str, Any]) -> dict[str, Any]:
        snap = dict(job)
        snap["warnings"] = list(job["warnings"])
        total = job["total_bytes"]
        if job["status"] == "done":
            snap["percent"] = 100.0
        elif total:
            snap["percent"] = round(min(100.0, 100.0 * job["copied_bytes"] / total), 1)
        return snap

    @staticmethod
    def _same_device(src: Path, dst: Path) -> bool:
        try:
            return _nearest_existing(src).stat().st_dev == _nearest_existing(dst).stat().st_dev
        except OSError:
            return False

    def _run(self, job: dict[str, Any], src: Path, dst: Path, inventory: dict[str, int]) -> None:
        created_dst = not dst.exists()
        moved_entries: list[str] = []
        config_switched = False
        try:
            job["status"] = "running"
            job["phase"] = "moving" if job["same_device"] else "copying"
            dst.mkdir(parents=True, exist_ok=True)
            if job["same_device"]:
                self._transfer_by_move(job, src, dst, moved_entries)
            else:
                self._transfer_by_copy(job, src, dst, inventory)

            job["status"] = "verifying"
            job["phase"] = "verifying"
            job["current"] = None
            actual = _inventory(dst)
            if actual != inventory:
                raise StorageError(
                    500,
                    "verify_failed",
                    "Destination contents do not match the library (file count/size mismatch).",
                    {"expected_files": len(inventory), "actual_files": len(actual)},
                )
            job["verified"] = {"files": len(actual), "bytes": sum(actual.values())}

            if self._is_running():
                raise StorageError(409, "conversion_running", "Conversion started during the move; rolling back.")
            job["phase"] = "updating_config"
            self._save_config(dst)
            config_switched = True

            if not job["same_device"]:
                job["phase"] = "cleaning_source"
                self._clean_source(job, src)
            job["status"] = "done"
            job["phase"] = "done"
            logger.info("model library moved from %s to %s", src, dst)
        except Exception as exc:
            message = exc.message if isinstance(exc, StorageError) else str(exc)
            job["error"] = message
            logger.warning("model library move failed (%s -> %s): %s", src, dst, message)
            if config_switched:
                # Destination is verified and live; never roll back past here.
                job["status"] = "done"
                job["phase"] = "done"
                job["warnings"].append(f"Library is live at the destination; cleanup reported: {message}")
            else:
                rolled_back = self._rollback(job, src, dst, moved_entries, created_dst)
                job["status"] = "rolled_back" if rolled_back else "failed"
                job["phase"] = job["status"]
        finally:
            job["current"] = None
            job["finished_at"] = time.time()

    def _transfer_by_move(self, job: dict[str, Any], src: Path, dst: Path, moved_entries: list[str]) -> None:
        if not src.is_dir():
            return
        for child in sorted(src.iterdir(), key=lambda p: p.name):
            entry_files = _walk_files(child) if child.is_dir() else [(child, child.lstat().st_size)]
            job["current"] = child.name
            self._move_entry(child, dst / child.name)
            moved_entries.append(child.name)
            job["copied_files"] += len(entry_files)
            job["copied_bytes"] += sum(size for _, size in entry_files)

    def _transfer_by_copy(self, job: dict[str, Any], src: Path, dst: Path, inventory: dict[str, int]) -> None:
        # Recreate empty directories too, then copy file by file for progress.
        if src.is_dir():
            for dirpath, dirnames, _ in os.walk(src, followlinks=False):
                for name in dirnames:
                    (dst / Path(dirpath, name).relative_to(src)).mkdir(parents=True, exist_ok=True)
        for rel, size in sorted(inventory.items()):
            job["current"] = rel
            target = dst / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            self._copy_file(src / rel, target)
            job["copied_files"] += 1
            job["copied_bytes"] += size

    def _clean_source(self, job: dict[str, Any], src: Path) -> None:
        if not src.is_dir():
            return
        for child in list(src.iterdir()):
            try:
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            except OSError as exc:
                job["warnings"].append(f"Could not remove old library entry '{child.name}': {exc}")

    def _rollback(self, job: dict[str, Any], src: Path, dst: Path, moved_entries: list[str], created_dst: bool) -> bool:
        job["phase"] = "rolling_back"
        ok = True
        try:
            if job["same_device"]:
                src.mkdir(parents=True, exist_ok=True)
                for name in reversed(moved_entries):
                    if (dst / name).exists() and not (src / name).exists():
                        self._move_entry(dst / name, src / name)
            if dst.is_dir():
                if created_dst:
                    shutil.rmtree(dst, ignore_errors=True)
                else:
                    for child in list(dst.iterdir()):
                        if child.is_dir() and not child.is_symlink():
                            shutil.rmtree(child, ignore_errors=True)
                        else:
                            child.unlink(missing_ok=True)
            if created_dst and dst.exists():
                ok = False
        except Exception as exc:
            ok = False
            job["warnings"].append(f"Rollback incomplete: {exc}")
            logger.warning("model library move rollback incomplete: %s", exc)
        return ok
