"""One-file backup/restore + scheduled auto-backup API (batch3 feature 10).

Parent wiring (vcserver_rest_api.py, next to RestAPIDomain):
    from vcclient.server.vcserver_rest_api_backup import RestAPIBackup
    app_fastapi.include_router(RestAPIBackup().router)
Constructing it starts the auto-backup scheduler thread; it does nothing
until the user opts in (config default: disabled). Frontend wiring: mount
BackupPanel.svelte in a LazyPanel (Controls). Optional shutdown hook
(main.py terminate block): ``shutdown_backup()`` — the thread is a daemon
and atexit-registered, so this is belt-and-braces only.

Endpoints:
  GET  /api/domain/backup/status     what a backup would contain + auto status
  GET  /api/domain/backup/export     download one-file backup JSON
  POST /api/domain/backup/preview    multipart file -> restore diff (no changes)
  POST /api/domain/backup/apply      multipart file -> pre-restore snapshot,
                                     atomic apply, rollback on failure
  GET  /api/domain/backup/auto       auto-backup config/status/files
  PUT  /api/domain/backup/auto       replace config (opt-in, interval, keep N, folder)
  POST /api/domain/backup/auto/run   run an auto-backup now (also prunes)

Safety: OBS password and model weights are never in a backup (see
domain/backup.py). Restore never deletes sidecars absent from the backup,
and sidecar-backed features (transmit/triggers/voice memory) pick up
restored files on next start — the apply response says so.
"""

from __future__ import annotations

import atexit
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Response, UploadFile
from pydantic import BaseModel, Field

from vcclient.domain.backup import (
    MAX_BACKUP_BYTES,
    PRE_RESTORE_PREFIX,
    SIDECAR_FILES,
    AutoBackupConfig,
    AutoBackupScheduler,
    BackupError,
    RestoreError,
    _atomic_write_json,
    build_backup,
    diff_backup,
    parse_backup,
    prune_backups,
    restore_backup,
    write_backup_file,
)
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiError, DomainApiRoute
from vcclient.voice_changer import voice_changer_const
from vcclient.voice_changer.settings_manager import get_settings, mutate_settings

_MODEL_FIELDS = (
    "id", "name", "sample_rate", "supports_f0", "has_index", "embedder",
    "emb_channels", "version", "pitch_shift", "index_ratio",
    "formant_shift", "chunk_sec", "pitch_estimator", "boost_mode",
)


def _settings_dir() -> Path:
    # Derived at call time so tests isolating ConfigFile stay isolated.
    return Path(voice_changer_const.ConfigFile).parent


def _config_path() -> Path:
    override = os.environ.get("FORGE_BACKUP_CONFIG_PATH")
    return Path(override) if override else _settings_dir() / "backup_auto.json"


def _load_config() -> AutoBackupConfig:
    try:
        path = _config_path()
        if path.exists():
            return AutoBackupConfig.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except Exception as exc:
        logger.warning("auto-backup config unreadable, defaulting to off: %s", exc)
    return AutoBackupConfig()


def _save_config(config: AutoBackupConfig) -> None:
    _atomic_write_json(_config_path(), config.model_dump())


def _read_sidecars() -> tuple[dict[str, Any], list[str]]:
    """Audit sidecars at runtime; missing/corrupt -> omitted, never raises."""
    sidecars: dict[str, Any] = {}
    warnings: list[str] = []
    for name, candidates in SIDECAR_FILES.items():
        for filename in candidates:
            path = _settings_dir() / filename
            if not path.is_file():
                continue
            try:
                sidecars[name] = json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:
                warnings.append(f"{filename} unreadable and was omitted: {exc}")
            break
    return sidecars, warnings


def _model_inventory() -> list[dict]:
    """Id/name/metadata + per-model defaults only; never weights/paths."""
    try:
        from vcclient.voice_changer.model_catalog.model_catalog_manager import list_models

        return [{k: getattr(m, k, None) for k in _MODEL_FIELDS} for m in list_models()]
    except Exception as exc:
        logger.warning("model inventory unavailable for backup: %s", exc)
        return []


def collect_backup() -> dict:
    settings, _etag = get_settings()
    sidecars, warnings = _read_sidecars()
    backup = build_backup(
        settings.model_dump(),
        sidecars=sidecars,
        models=_model_inventory(),
        auto_backup=_load_config().model_dump(),
    )
    if warnings:
        backup["manifest"]["warnings"] = warnings
    return backup


class AutoBackupUpdate(BaseModel):
    enabled: bool = False
    interval_hours: float = Field(default=24.0, ge=0.25, le=24 * 30)
    keep_n: int = Field(default=7, ge=1, le=100)
    folder: str | None = None


class RestAPIBackup:
    def __init__(self, *, start_scheduler: bool = True) -> None:
        self.scheduler = AutoBackupScheduler(
            collect=collect_backup,
            load_config=_load_config,
            save_config=_save_config,
            default_folder=lambda: _settings_dir() / "backups",
        )
        if start_scheduler:
            self.scheduler.start()
            atexit.register(self.scheduler.stop)
        _register_instance(self)

        self.router = APIRouter(route_class=DomainApiRoute)
        self.router.add_api_route("/api/domain/backup/status", self.get_status, methods=["GET"])
        self.router.add_api_route("/api/domain/backup/export", self.get_export, methods=["GET"])
        self.router.add_api_route("/api/domain/backup/preview", self.post_preview, methods=["POST"])
        self.router.add_api_route("/api/domain/backup/apply", self.post_apply, methods=["POST"])
        self.router.add_api_route("/api/domain/backup/auto", self.get_auto, methods=["GET"])
        self.router.add_api_route("/api/domain/backup/auto", self.put_auto, methods=["PUT"])
        self.router.add_api_route("/api/domain/backup/auto/run", self.post_auto_run, methods=["POST"])

    # -- helpers -------------------------------------------------------------
    async def _read_upload(self, file: UploadFile) -> dict:
        raw = await file.read(MAX_BACKUP_BYTES + 1)
        try:
            return parse_backup(raw)
        except BackupError as exc:
            raise DomainApiError(422, "invalid_backup", str(exc)) from exc

    def _diff(self, backup: dict) -> dict:
        settings, _etag = get_settings()
        sidecars, _warnings = _read_sidecars()
        return diff_backup(
            backup,
            current_settings=settings.model_dump(),
            current_sidecars=sidecars,
            current_models=_model_inventory(),
        )

    def _apply_section(self, name: str, value: Any) -> None:
        if name == "settings":
            settings, _etag = get_settings()
            merged = settings.model_dump()
            merged.update(value)
            validated = type(settings).model_validate(merged)  # raises before any write

            def _mutate(s) -> None:
                for key in value:
                    if hasattr(validated, key):
                        setattr(s, key, getattr(validated, key))

            mutate_settings(_mutate)
        elif name.startswith("sidecar:"):
            logical = name.split(":", 1)[1]
            _atomic_write_json(_settings_dir() / SIDECAR_FILES[logical][0], value)
        elif name == "auto_backup":
            _save_config(AutoBackupConfig.model_validate(value))
        else:  # pragma: no cover - restore_backup only emits known names
            raise ValueError(f"unknown backup section {name!r}")

    # -- endpoints -----------------------------------------------------------
    def get_status(self) -> dict:
        backup = collect_backup()
        return {"manifest": backup["manifest"], "auto": self.scheduler.status()}

    def get_export(self) -> Response:
        stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
        return Response(
            content=json.dumps(collect_backup(), indent=2, ensure_ascii=False),
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="vcclient-forge-backup-{stamp}.json"'
            },
        )

    async def post_preview(self, file: UploadFile = File(...)) -> dict:
        backup = await self._read_upload(file)
        return {"preview": self._diff(backup)}

    async def post_apply(self, file: UploadFile = File(...)) -> dict:
        backup = await self._read_upload(file)
        preview = self._diff(backup)
        # Pre-restore snapshot first: even a successful restore is undoable,
        # and a failed one rolls back from this same snapshot.
        snapshot = collect_backup()
        snapshot_path = write_backup_file(
            _settings_dir() / "backups", snapshot, prefix=PRE_RESTORE_PREFIX
        )
        prune_backups(_settings_dir() / "backups", keep_n=5, prefix=PRE_RESTORE_PREFIX)
        try:
            result = restore_backup(backup, snapshot=snapshot, apply_section=self._apply_section)
        except RestoreError as exc:
            raise DomainApiError(
                500, "restore_failed", str(exc),
                {"rolled_back": exc.rolled_back, "pre_restore_snapshot": str(snapshot_path)},
            ) from exc
        try:
            from vcclient.server.vcserver_rest_api_domain import refresh_hotkeys

            refresh_hotkeys()
        except Exception as exc:
            logger.warning("hotkey refresh after restore failed: %s", exc)
        logger.info("backup restored from %s", backup.get("created_at"))
        return {
            "applied": True,
            **result,
            "preview": preview,
            "pre_restore_snapshot": str(snapshot_path),
            "restart_recommended": True,
            "note": (
                "Settings and hotkeys apply immediately. Transmit, scene-trigger and "
                "voice-memory sidecars are picked up on next start; re-enter the OBS "
                "password if you use OBS control."
            ),
        }

    def get_auto(self) -> dict:
        return self.scheduler.status()

    def put_auto(self, payload: AutoBackupUpdate) -> dict:
        current = _load_config()
        config = AutoBackupConfig(
            **payload.model_dump(),
            last_run_at=current.last_run_at,
            last_file=current.last_file,
            last_error=current.last_error,
        )
        _save_config(config)
        if config.enabled:
            self.scheduler.run_once()  # due immediately if never run / overdue
        return self.scheduler.status()

    def post_auto_run(self) -> dict:
        return {"result": self.scheduler.run_once(force=True), **self.scheduler.status()}


_instance: RestAPIBackup | None = None


def _register_instance(instance: RestAPIBackup) -> None:
    global _instance
    _instance = instance


def shutdown_backup() -> None:
    if _instance is not None:
        _instance.scheduler.stop()
