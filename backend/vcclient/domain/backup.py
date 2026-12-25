"""One-file backup / restore for everything portable (batch3 feature 10).

A backup is a single JSON envelope::

    {
      "kind": "vcclient-forge-backup",
      "schema_version": 1,
      "app": "vcclient-forge", "app_version": "...",
      "created_at": "2026-12-25T01:00:00+00:00", "exported_at": 1766...,
      "manifest": {...counts, included/absent sidecars, safety flags...},
      "sections": {
        "settings":    {full UserSettings dump, sanitized},
        "sidecars":    {"voice_memory": {...}, "transmit": {...}, ...},
        "models":      [{"id": ..., "name": ..., ...metadata only...}],
        "auto_backup": {AutoBackupConfig} | null
      },
      "checksum": "sha256:<hex of canonical sections JSON>"
    }

What is included (audited at runtime, gracefully absent -> omitted and
listed in ``manifest.sidecars_absent``):

- full settings, which already carry scenes, hotkey bindings, OBS
  host/port/scene mapping (never the password), model metadata
  (``model_meta``), output effects, wizard/routing/cleanup/morph state;
- sidecar JSON files next to ``vc_conf.json`` when present:
  ``voice_memory.json`` (per-voice settings), ``transmit.json``,
  ``scene_triggers.json``, a cast sidecar (``cast.json`` /
  ``cast_presets.json`` / ``casting.json``, first present wins — no cast
  feature exists yet, so this is forward-compatible), plus
  ``audio_features.json`` and ``gpu_feedback.json``;
- a model *inventory*: id/name/sample-rate/version and per-model
  conversion defaults (pitch/index/formant/chunk). **Model weights are
  never embedded**, even on request — a weights bundle would be hundreds
  of MB and is better served by copying ``model_dir``; the inventory tells
  you exactly what to re-download/copy. There is deliberately no
  size-capped-weights mode in v1.

Never included, by construction:

- the OBS password (separate ``obs_password.txt``, never read here) and
  any key whose name looks secret (password/passwd/secret/token/api_key/
  credential, recursively) plus ``telemetry_endpoint``;
- transient state (``session_recovery.json`` is excluded on purpose).

Compatibility: this extends, not duplicates, the Phase-4 settings
export/import in ``engines.py``. A legacy engines export
(``{"schema_version": 1, "settings": {...subset...}}``) or a bare settings
dict is migrated into a backup envelope on import (settings-only restore).
Future schema versions are rejected, never guessed at.

Restore semantics (see ``restore_backup``): the caller first snapshots the
current state as a backup (pre-restore snapshot on disk), then sections are
applied one by one; any failure rolls back from the snapshot. Sections
absent from the backup leave current state untouched. Settings are merged
over current settings (missing keys keep current values) by the caller.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from vcclient.domain.engines import EXPORT_SCHEMA_VERSION, build_export

BACKUP_KIND = "vcclient-forge-backup"
BACKUP_SCHEMA_VERSION = 1
MAX_BACKUP_BYTES = 32 * 1024 * 1024  # settings/sidecars only; weights never embedded
AUTO_BACKUP_PREFIX = "vcclient-forge-auto-backup-"
PRE_RESTORE_PREFIX = "vcclient-forge-pre-restore-"

# Logical sidecar name -> candidate filenames next to vc_conf.json, in
# priority order. Restore writes the first (canonical) filename.
SIDECAR_FILES: dict[str, tuple[str, ...]] = {
    "voice_memory": ("voice_memory.json",),
    "transmit": ("transmit.json",),
    "scene_triggers": ("scene_triggers.json",),
    "cast": ("cast.json", "cast_presets.json", "casting.json"),
    "audio_features": ("audio_features.json",),
    "gpu_feedback": ("gpu_feedback.json",),
}

_SECRET_KEY_RE = re.compile(r"password|passwd|secret|token|api[_-]?key|credential|private[_-]?key", re.I)
_DROP_KEYS = {"telemetry_endpoint"}


class BackupError(ValueError):
    """Corrupt, unsupported, or unsafe backup payload."""


class RestoreError(RuntimeError):
    def __init__(self, message: str, *, rolled_back: bool) -> None:
        super().__init__(message)
        self.rolled_back = rolled_back


def sanitize(value: Any) -> Any:
    """Deep-copy dropping secret-looking keys at any depth."""
    if isinstance(value, dict):
        return {
            k: sanitize(v)
            for k, v in value.items()
            if k not in _DROP_KEYS and not _SECRET_KEY_RE.search(str(k))
        }
    if isinstance(value, list):
        return [sanitize(v) for v in value]
    return value


def _checksum(sections: dict) -> str:
    canonical = json.dumps(sections, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _manifest(settings: dict, sidecars: dict, models: list) -> dict:
    return {
        "scene_count": len(settings.get("scenes") or []),
        "hotkey_count": len(settings.get("hotkey_bindings") or []),
        "model_meta_count": len(settings.get("model_meta") or {}),
        "model_count": len(models),
        "sidecars_included": sorted(sidecars),
        "sidecars_absent": sorted(set(SIDECAR_FILES) - set(sidecars)),
        "contains_secrets": False,
        "contains_model_weights": False,
        "notes": [
            "OBS password is never included; re-enter it after restore.",
            "Model weights are never included; models lists id/name/metadata only.",
        ],
    }


def build_backup(
    settings: dict,
    *,
    sidecars: dict[str, Any] | None = None,
    models: list[dict] | None = None,
    auto_backup: dict | None = None,
    app_version: str = "",
    now: float | None = None,
) -> dict:
    """Assemble a backup envelope from already-collected state.

    ``sidecars`` maps logical name -> parsed JSON (absent/None = omitted).
    Unknown sidecar names are ignored so a future file can never smuggle
    itself into a restore.
    """
    if not isinstance(settings, dict):
        raise BackupError("settings must be a JSON object")
    clean_settings = sanitize(settings)
    # Reuse the Phase-4 portable export as a cross-check of the subset it
    # owns (scenes/hotkeys/obs/model_meta/effects): if it ever starts
    # carrying a secret, build_export's own stripping is the second line.
    portable = build_export(clean_settings, app_version=app_version)
    for key, value in (portable.get("settings") or {}).items():
        if value is not None:
            clean_settings[key] = value
    clean_sidecars = {
        name: sanitize(value)
        for name, value in (sidecars or {}).items()
        if name in SIDECAR_FILES and value is not None
    }
    clean_models = [sanitize(m) for m in (models or []) if isinstance(m, dict) and m.get("id")]
    sections: dict[str, Any] = {
        "settings": clean_settings,
        "sidecars": clean_sidecars,
        "models": clean_models,
        "auto_backup": sanitize(auto_backup) if isinstance(auto_backup, dict) else None,
    }
    ts = time.time() if now is None else now
    return {
        "kind": BACKUP_KIND,
        "schema_version": BACKUP_SCHEMA_VERSION,
        "app": "vcclient-forge",
        "app_version": app_version,
        "created_at": datetime.fromtimestamp(ts, tz=UTC).isoformat(),
        "exported_at": int(ts),
        "manifest": _manifest(clean_settings, clean_sidecars, clean_models),
        "sections": sections,
        "checksum": _checksum(sections),
    }


def _migrate_legacy(payload: dict) -> dict:
    """Wrap a Phase-4 engines export / bare settings dict as a backup."""
    settings = payload.get("settings", payload)
    if not isinstance(settings, dict):
        raise BackupError("Import payload has no settings object.")
    backup = build_backup(settings, app_version=str(payload.get("app_version") or ""))
    backup["manifest"]["migrated_from"] = "settings-export"
    return backup


def parse_backup(data: bytes | str | dict) -> dict:
    """Validate + migrate a backup payload. Raises BackupError; applies nothing."""
    if isinstance(data, (bytes, str)):
        raw = data.encode("utf-8") if isinstance(data, str) else data
        if len(raw) > MAX_BACKUP_BYTES:
            raise BackupError(f"Backup file too large ({len(raw)} bytes; limit {MAX_BACKUP_BYTES}).")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BackupError(f"Backup file is not valid JSON: {exc}") from exc
    else:
        payload = data
    if not isinstance(payload, dict):
        raise BackupError("Backup payload must be a JSON object.")

    kind = payload.get("kind")
    version = payload.get("schema_version")
    if kind != BACKUP_KIND:
        # Legacy shapes: engines export (schema <= EXPORT_SCHEMA_VERSION with
        # a settings object) or a bare settings dict (no schema_version).
        if isinstance(version, int) and version > EXPORT_SCHEMA_VERSION:
            raise BackupError(
                f"Unsupported backup schema_version: {version} "
                f"(this build supports <= {BACKUP_SCHEMA_VERSION}); update VCClient Forge first."
            )
        if "sections" in payload:
            raise BackupError(f"Unknown backup kind: {kind!r}.")
        return _migrate_legacy(payload)

    if not isinstance(version, int) or version < 1:
        raise BackupError(f"Backup schema_version is missing/invalid: {version!r}.")
    if version > BACKUP_SCHEMA_VERSION:
        raise BackupError(
            f"Unsupported backup schema_version: {version} "
            f"(this build supports <= {BACKUP_SCHEMA_VERSION}); update VCClient Forge first."
        )
    sections = payload.get("sections")
    if not isinstance(sections, dict) or not isinstance(sections.get("settings"), dict):
        raise BackupError("Backup has no settings section.")
    sidecars = sections.get("sidecars") or {}
    if not isinstance(sidecars, dict):
        raise BackupError("Backup sidecars section is not an object.")
    unknown = sorted(set(sidecars) - set(SIDECAR_FILES))
    if unknown:
        raise BackupError(f"Backup contains unknown sidecars: {', '.join(unknown)}.")
    checksum = payload.get("checksum")
    if checksum is not None and checksum != _checksum(sections):
        raise BackupError("Backup checksum mismatch; the file is corrupt or was edited.")
    # Never trust a hand-edited file to be secret-free.
    payload = dict(payload)
    payload["sections"] = sanitize(sections)
    if not isinstance(payload.get("manifest"), dict):
        payload["manifest"] = _manifest(
            payload["sections"]["settings"],
            payload["sections"].get("sidecars") or {},
            payload["sections"].get("models") or [],
        )
    return payload


def diff_backup(
    backup: dict,
    *,
    current_settings: dict,
    current_sidecars: dict[str, Any] | None = None,
    current_models: list[dict] | None = None,
) -> dict:
    """Restore preview: what would change, what is kept, what to re-check."""
    sections = backup["sections"]
    incoming = sections["settings"]
    current_sidecars = current_sidecars or {}
    changed_keys = sorted(k for k, v in incoming.items() if current_settings.get(k) != v)
    sidecar_diff = {}
    for name in SIDECAR_FILES:
        if name in (sections.get("sidecars") or {}):
            sidecar_diff[name] = (
                "unchanged" if current_sidecars.get(name) == sections["sidecars"][name] else "replace"
            )
        elif name in current_sidecars and current_sidecars[name] is not None:
            sidecar_diff[name] = "kept (not in backup)"
        else:
            sidecar_diff[name] = "absent"
    incoming_models = sections.get("models") or []
    current_ids = {m.get("id") for m in (current_models or [])}
    missing_models = [m for m in incoming_models if m.get("id") not in current_ids]
    warnings = [
        "OBS password is not in the backup; re-enter it after restore if you use OBS control.",
        "Model weights are not in the backup; copy or re-download any missing models.",
    ]
    if any(k.startswith("audio_") or k in ("compute_device_id", "compute_device_key") for k in changed_keys):
        warnings.append("Audio/compute device selection differs; verify devices after restore.")
    return {
        "schema_version": backup["schema_version"],
        "created_at": backup.get("created_at"),
        "app_version": backup.get("app_version", ""),
        "manifest": backup.get("manifest") or {},
        "settings_changed_keys": changed_keys,
        "settings_unchanged": not changed_keys,
        "scenes": {
            "current": len(current_settings.get("scenes") or []),
            "incoming": len(incoming.get("scenes") or []),
        },
        "hotkeys": {
            "current": len(current_settings.get("hotkey_bindings") or []),
            "incoming": len(incoming.get("hotkey_bindings") or []),
        },
        "model_meta": {
            "current": len(current_settings.get("model_meta") or {}),
            "incoming": len(incoming.get("model_meta") or {}),
        },
        "sidecars": sidecar_diff,
        "models_in_backup": incoming_models,
        "models_missing_here": missing_models,
        "auto_backup_in_backup": sections.get("auto_backup") is not None,
        "warnings": warnings,
    }


def restore_backup(
    backup: dict,
    *,
    snapshot: dict,
    apply_section: Callable[[str, Any], None],
) -> dict:
    """Apply sections transactionally; roll back from ``snapshot`` on failure.

    ``apply_section(name, value)`` is called for ``settings``, each present
    ``sidecar:<name>``, and ``auto_backup`` when present. The caller must
    have persisted ``snapshot`` (pre-restore backup) before calling.
    """
    def _apply(payload: dict) -> list[str]:
        sections = payload["sections"]
        applied = ["settings"]
        apply_section("settings", sections["settings"])
        for name, value in sorted((sections.get("sidecars") or {}).items()):
            apply_section(f"sidecar:{name}", value)
            applied.append(f"sidecar:{name}")
        if sections.get("auto_backup") is not None:
            apply_section("auto_backup", sections["auto_backup"])
            applied.append("auto_backup")
        return applied

    try:
        applied = _apply(backup)
    except Exception as exc:
        try:
            _apply(snapshot)
        except Exception as rollback_exc:  # snapshot file on disk is the last resort
            raise RestoreError(
                f"Restore failed ({exc}) and rollback also failed ({rollback_exc}); "
                "restore the pre-restore snapshot file manually.",
                rolled_back=False,
            ) from exc
        raise RestoreError(f"Restore failed and was rolled back: {exc}", rolled_back=True) from exc
    return {"applied_sections": applied, "rolled_back": False}


# --- Scheduled auto-backup ---------------------------------------------------


class AutoBackupConfig(BaseModel):
    """Opt-in scheduled backup. Defaults: off, daily, keep 7, default folder."""

    enabled: bool = False
    interval_hours: float = Field(default=24.0, ge=0.25, le=24 * 30)
    keep_n: int = Field(default=7, ge=1, le=100)
    folder: str | None = None  # None = <settings dir>/backups
    last_run_at: float | None = None
    last_file: str | None = None
    last_error: str | None = None


def auto_backup_due(config: AutoBackupConfig, *, now: float) -> bool:
    if not config.enabled:
        return False
    if config.last_run_at is None:
        return True
    return now - config.last_run_at >= config.interval_hours * 3600


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def write_backup_file(folder: Path, backup: dict, *, prefix: str, now: float | None = None) -> Path:
    ts = time.time() if now is None else now
    stamp = datetime.fromtimestamp(ts, tz=UTC).strftime("%Y%m%d-%H%M%S")
    path = folder / f"{prefix}{stamp}-{uuid.uuid4().hex[:6]}.json"
    _atomic_write_json(path, backup)
    return path


def prune_backups(folder: Path, *, keep_n: int, prefix: str = AUTO_BACKUP_PREFIX) -> list[str]:
    """Delete oldest auto-backups beyond keep_n. Only our prefixed files."""
    if keep_n < 1 or not folder.is_dir():
        return []
    files = sorted(
        (p for p in folder.glob(f"{prefix}*.json") if p.is_file()),
        key=lambda p: (p.stat().st_mtime, p.name),
    )
    deleted: list[str] = []
    for path in files[: max(0, len(files) - keep_n)]:
        try:
            path.unlink()
            deleted.append(path.name)
        except OSError:
            continue
    return deleted


class AutoBackupScheduler:
    """Daemon thread ticking ``run_once``; all state via injected callbacks.

    ``collect()`` returns a backup dict; ``load_config``/``save_config``
    persist AutoBackupConfig; ``default_folder`` resolves folder=None.
    """

    def __init__(
        self,
        *,
        collect: Callable[[], dict],
        load_config: Callable[[], AutoBackupConfig],
        save_config: Callable[[AutoBackupConfig], None],
        default_folder: Callable[[], Path],
        tick_sec: float = 60.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._collect = collect
        self._load = load_config
        self._save = save_config
        self._default_folder = default_folder
        self._tick_sec = tick_sec
        self._clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def folder_for(self, config: AutoBackupConfig) -> Path:
        return Path(config.folder).expanduser() if config.folder else self._default_folder()

    def run_once(self, *, force: bool = False) -> dict:
        """Run if due (or forced). Returns a status dict; never raises."""
        with self._lock:
            config = self._load()
            now = self._clock()
            if not force and not auto_backup_due(config, now=now):
                return {"ran": False, "reason": "not_due" if config.enabled else "disabled"}
            try:
                folder = self.folder_for(config)
                path = write_backup_file(folder, self._collect(), prefix=AUTO_BACKUP_PREFIX, now=now)
                pruned = prune_backups(folder, keep_n=config.keep_n)
                config.last_run_at = now
                config.last_file = str(path)
                config.last_error = None
                self._save(config)
                return {"ran": True, "file": str(path), "pruned": pruned}
            except Exception as exc:  # a failed backup must never crash the app
                config.last_error = str(exc)
                try:
                    self._save(config)
                except Exception:
                    pass
                return {"ran": False, "reason": "error", "error": str(exc)}

    def status(self) -> dict:
        config = self._load()
        folder = self.folder_for(config)
        files = (
            sorted((p.name for p in folder.glob(f"{AUTO_BACKUP_PREFIX}*.json")), reverse=True)
            if folder.is_dir()
            else []
        )
        next_run = None
        if config.enabled:
            base = config.last_run_at if config.last_run_at is not None else self._clock()
            next_run = base + config.interval_hours * 3600 if config.last_run_at is not None else base
        return {
            "config": config.model_dump(),
            "folder": str(folder),
            "files": files,
            "next_run_at": next_run,
        }

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()

        def _loop() -> None:
            while not self._stop.wait(self._tick_sec):
                self.run_once()

        self._thread = threading.Thread(target=_loop, name="auto-backup", daemon=True)
        self._thread.start()
        # Check promptly on startup too (due backups shouldn't wait a tick).
        threading.Thread(target=self.run_once, name="auto-backup-initial", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self._thread = None
