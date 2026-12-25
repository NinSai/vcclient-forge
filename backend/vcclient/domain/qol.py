"""QOL batch: drag-drop model install, diagnostics, update check (6+13+18).

6  Drop install: validation + install for dropped ``.zip`` / ``.pth``
   (+ optional ``.index`` / icon). Reuses ``voice_models.safe_extract_model``
   and ``create_model`` exactly like the voice-models.com install, with a
   stricter pre-validation pass: traversal/absolute/symlink entries,
   dangerous payloads (.exe/.dll/scripts/...), multiple ``.pth`` files,
   entry-count / uncompressed-size / compression-ratio bombs and oversize
   files are rejected outright instead of silently skipped. A zip drop
   requires the same explicit rights confirmation as a downloaded model.
13 Diagnostics: a plain-text report (version, platform, devices, settings
   summary, model inventory, sanitized log tail) safe to paste into a bug
   report. Sanitization layers on ``backup.sanitize`` (secret-looking keys
   dropped recursively) plus value-level redaction for log lines and URLs,
   and the settings section is an allowlist summary, never a full dump.
18 Update check: unauthenticated GitHub "latest release" lookup for
   NinSai/vcclient-forge, cached, opt-out, dismissible per version.
   Current version comes from ``vcclient.const.VERSION`` (root
   ``package.json``, e.g. ``2.0.78-forge.0.7.1``); no commit is embedded in
   packaged builds, so commit is reported when known (env) but never
   compared. All network access is injectable for tests.
"""

from __future__ import annotations

import hashlib
import json
import platform
import re
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests
from pydantic import BaseModel

from vcclient.domain.backup import sanitize as _backup_sanitize
from vcclient.domain.voice_models import (
    MAX_DOWNLOAD_BYTES,
    MAX_ZIP_ENTRIES,
    MAX_ZIP_UNCOMPRESSED,
    VoiceModelsError,
    safe_extract_model,
)
from vcclient.logger import logger

# --- 6: drag-drop model install ---------------------------------------------

MAX_DROP_FILES = 3  # .pth + .index + icon, or a single .zip
MAX_DROP_FILE_BYTES = MAX_DOWNLOAD_BYTES  # same 2 GiB cap as downloads
MAX_DROP_TOTAL_BYTES = MAX_DOWNLOAD_BYTES
MAX_ZIP_RATIO = 200  # uncompressed/compressed above this smells like a bomb
_DROP_SUFFIXES = {".zip", ".pth", ".index", ".png", ".jpg", ".jpeg", ".webp"}
_ICON_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
_DANGEROUS_SUFFIXES = {
    ".exe",
    ".dll",
    ".com",
    ".scr",
    ".msi",
    ".bat",
    ".cmd",
    ".ps1",
    ".sh",
    ".js",
    ".vbs",
    ".jar",
    ".app",
    ".dmg",
    ".so",
    ".dylib",
    ".sys",
    ".reg",
}
RIGHTS_NOTE = (
    "This zip may contain a community voice model. Only install voices you "
    "have the rights to use, and check the source terms before converting."
)


class QolError(ValueError):
    """Typed, user-friendly failure (code mirrors the API error code)."""

    def __init__(self, code: str, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _clean_model_name(raw: str) -> str:
    name = re.sub(r"[_-]+", " ", Path(raw).stem)
    name = re.sub(r"\s+", " ", name).strip()[:80]
    return name or "Dropped voice"


def _check_drop_filename(filename: str) -> str:
    """Reject traversal / absolute / drive-qualified drop filenames."""
    name = (filename or "").strip()
    if not name or name in (".", ".."):
        raise QolError("invalid_drop", "Dropped file has no usable name.")
    if "/" in name or "\\" in name or "\x00" in name or re.match(r"^[A-Za-z]:", name):
        raise QolError("invalid_drop", f"Unsafe file name: {name!r}. Drop the file itself, not a path.")
    suffix = Path(name).suffix.lower()
    if suffix in _DANGEROUS_SUFFIXES:
        raise QolError("dangerous_file", f"{name} is an executable/script and cannot be installed as a model.")
    if suffix not in _DROP_SUFFIXES:
        raise QolError(
            "unsupported_file",
            f"Unsupported file type: {name}. Drop a .zip, or a .pth model with an optional .index.",
        )
    return name


def classify_drop(files: list[tuple[str, int | None]]) -> dict:
    """Validate a drop set ``[(filename, size|None)]``; return an install plan.

    Plan: ``{kind: zip|pth, name, files, has_index, has_icon,
    requires_rights, rights_note}``. Raises QolError on anything unsafe,
    ambiguous, or oversize. Pure: no filesystem access.
    """
    if not files:
        raise QolError("invalid_drop", "No files were dropped.")
    if len(files) > MAX_DROP_FILES:
        raise QolError("invalid_drop", f"Drop at most {MAX_DROP_FILES} files (.zip alone, or .pth + .index).")
    kinds: dict[str, str] = {}
    total = 0
    for filename, size in files:
        name = _check_drop_filename(filename)
        suffix = Path(name).suffix.lower()
        kind = "zip" if suffix == ".zip" else "pth" if suffix == ".pth" else "index" if suffix == ".index" else "icon"
        if kind in kinds:
            raise QolError("invalid_drop", f"Drop only one {suffix} file at a time (got {kinds[kind]} and {name}).")
        kinds[kind] = name
        if size is not None:
            if size <= 0:
                raise QolError("invalid_drop", f"{name} is empty.")
            if size > MAX_DROP_FILE_BYTES:
                raise QolError("too_large", f"{name} exceeds the 2 GB install limit.", 413)
            total += size
    if total > MAX_DROP_TOTAL_BYTES:
        raise QolError("too_large", "Dropped files exceed the 2 GB install limit in total.", 413)
    if "zip" in kinds and len(kinds) > 1:
        raise QolError("invalid_drop", "Drop a .zip on its own; do not combine it with loose model files.")
    if "zip" not in kinds and "pth" not in kinds:
        raise QolError("invalid_drop", "No model found: drop a .zip or a .pth file (an .index alone is not a model).")
    primary = kinds.get("zip") or kinds["pth"]
    return {
        "kind": "zip" if "zip" in kinds else "pth",
        "name": _clean_model_name(primary),
        "files": kinds,
        "has_index": "index" in kinds,
        "has_icon": "icon" in kinds,
        "requires_rights": "zip" in kinds,
        "rights_note": RIGHTS_NOTE if "zip" in kinds else None,
        "total_bytes": total or None,
    }


def validate_zip_archive(archive: Path) -> dict:
    """Strict pre-validation before ``safe_extract_model`` touches a drop zip.

    Unlike the download path (which skips unknown entries), a dropped zip
    is rejected for traversal/absolute/symlink entries, dangerous payloads,
    encrypted entries, more than one ``.pth``, or bomb-like expansion.
    Returns ``{entries, uncompressed_bytes, model_name}``.
    """
    try:
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise QolError("invalid_archive", "Archive has too many files.")
            uncompressed = sum(i.file_size for i in infos)
            compressed = sum(i.compress_size for i in infos)
            if uncompressed > MAX_ZIP_UNCOMPRESSED:
                raise QolError("too_large", "Archive expands beyond the size limit.", 413)
            if compressed > 0 and uncompressed / compressed > MAX_ZIP_RATIO and uncompressed > 64 * 1024 * 1024:
                raise QolError("invalid_archive", "Archive expansion ratio looks like a zip bomb.")
            models: list[str] = []
            for info in infos:
                raw = info.filename.replace("\\", "/")
                parts = [p for p in raw.split("/") if p not in ("", ".")]
                if raw.startswith("/") or ".." in parts or re.match(r"^[A-Za-z]:", raw):
                    raise QolError("invalid_archive", f"Archive contains an unsafe path: {info.filename!r}.")
                if info.is_dir():
                    continue
                # Unix symlink entries carry S_IFLNK in the high mode bits.
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise QolError("invalid_archive", f"Archive contains a symlink: {info.filename!r}.")
                if info.flag_bits & 0x1:
                    raise QolError("invalid_archive", "Archive is password-encrypted; extract it yourself first.")
                suffix = Path(raw).suffix.lower()
                if suffix in _DANGEROUS_SUFFIXES:
                    raise QolError(
                        "dangerous_file",
                        f"Archive contains {Path(raw).name}, an executable/script. Refusing to install it.",
                    )
                if suffix == ".pth":
                    if info.file_size <= 0:
                        raise QolError("invalid_archive", f"{Path(raw).name} is empty.")
                    models.append(Path(raw).name)
    except zipfile.BadZipFile as exc:
        raise QolError("invalid_archive", "Dropped file is not a valid zip archive.") from exc
    if not models:
        raise QolError("invalid_archive", "Archive contains no .pth RVC model file.")
    if len(models) > 1:
        raise QolError(
            "invalid_archive",
            f"Archive contains {len(models)} .pth models ({', '.join(models[:4])}); drop one voice at a time.",
        )
    return {"entries": len(infos), "uncompressed_bytes": uncompressed, "model_name": models[0]}


def _check_pth_magic(path: Path) -> None:
    """Reject executables renamed to .pth (torch files are zip or pickle)."""
    with path.open("rb") as fh:
        head = fh.read(4)
    if head[:2] == b"MZ" or head[:4] == b"\x7fELF" or head[:2] == b"#!":
        raise QolError("dangerous_file", f"{path.name} is an executable/script renamed to .pth; refusing it.")
    if not head:
        raise QolError("invalid_drop", f"{path.name} is empty.")


def install_dropped_model(
    staged: dict[str, Path],
    *,
    name: str | None = None,
    rights_confirmed: bool = False,
    create_model_fn: Callable[..., tuple] | None = None,
) -> dict:
    """Install staged drop files (kind -> path) via the shared create_model.

    ``staged`` keys mirror ``classify_drop`` kinds. Zip drops need
    ``rights_confirmed`` (same gate as voice-models.com installs).
    """
    plan = classify_drop([(p.name, p.stat().st_size) for p in staged.values()])
    if plan["requires_rights"] and not rights_confirmed:
        raise QolError("rights_not_confirmed", RIGHTS_NOTE + " Confirm to continue.", 403)
    clean_name = re.sub(r"\s+", " ", name or "").strip()[:80] or plan["name"]
    primary = staged["zip"] if plan["kind"] == "zip" else staged["pth"]
    digest = hashlib.sha256()
    with primary.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    with tempfile.TemporaryDirectory(prefix="vcforge-drop-") as tmp:
        if plan["kind"] == "zip":
            validate_zip_archive(primary)
            try:
                parts = safe_extract_model(primary, Path(tmp) / "extracted")
            except VoiceModelsError as exc:
                raise QolError(exc.code, str(exc), exc.status) from exc
            model_path, index_path, icon_path = parts["model"], parts.get("index"), parts.get("icon")
            _check_pth_magic(model_path)
        else:
            model_path = staged["pth"]
            _check_pth_magic(model_path)
            index_path, icon_path = staged.get("index"), staged.get("icon")
        if create_model_fn is None:
            from vcclient.voice_changer.model_catalog.model_catalog_manager import create_model

            create_model_fn = create_model
        model, _etag = create_model_fn(
            name=clean_name,
            model_path=model_path,
            index_path=index_path,
            icon_path=icon_path,
            auto_benchmark_chunk=False,
        )
    provenance = {
        "source": "drag-drop",
        "file_name": primary.name,
        "kind": plan["kind"],
        "sha256": digest.hexdigest(),
        "bytes": primary.stat().st_size,
        "installed_at": datetime.now(UTC).isoformat(),
    }
    logger.info("installed dropped model %s from %s", model.id, primary.name)
    return {"status": "installed", "model_id": model.id, "name": clean_name, "provenance": provenance}


# --- 13: diagnostics ----------------------------------------------------------

_SECRET_VALUE_RES = [
    # Bearer first, so "Authorization: Bearer <tok>" redacts the token,
    # not just the word Bearer.
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]+"), "Bearer <redacted>"),
    # key=value / key: value / "key": "value" for secret-looking keys
    (
        re.compile(
            r"(?i)\b(password|passwd|secret|token|api[_-]?key|credential|authorization|cookie|session[_-]?id)\b(\s*[:=]\s*|\s*\"?\s*:\s*\")([^\s\"',}]+)"
        ),
        r"\1\2<redacted>",
    ),
    (
        re.compile(
            r"\b(sk-[A-Za-z0-9_\-]{8,}|gh[pousr]_[A-Za-z0-9]{8,}|github_pat_[A-Za-z0-9_]{8,}|AKIA[A-Z0-9]{12,}|xox[baprs]-[A-Za-z0-9\-]{8,})"
        ),
        "<redacted>",
    ),
    # credentials embedded in URLs: scheme://user:pass@host
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^/@\s:]+:[^/@\s]+@"), r"\1<redacted>@"),
    # query strings can carry tokens; keep the path, drop the query
    (re.compile(r"(\bhttps?://[^\s\"'<>?]+)\?[^\s\"'<>]*"), r"\1?<redacted>"),
]
_DROP_KEY_RE = re.compile(
    r"password|passwd|secret|token|api[_-]?key|credential|private[_-]?key|authorization|cookie|telemetry_endpoint|endpoint$",
    re.I,
)


def sanitize_text(text: str) -> str:
    """Redact secret-looking values from free text (log lines, errors)."""
    out = text
    for pattern, repl in _SECRET_VALUE_RES:
        out = pattern.sub(repl, out)
    return out


def sanitize_value(value: Any) -> Any:
    """Deep-copy with secret keys dropped and string values redacted.

    Starts from backup.sanitize (same secret-key policy as backups), then
    additionally drops endpoint/auth/cookie keys and redacts values, so a
    secret pasted into an innocuous field still cannot leak.
    """
    if isinstance(value, dict):
        return {k: sanitize_value(v) for k, v in value.items() if not _DROP_KEY_RE.search(str(k))}
    if isinstance(value, (list, tuple)):
        return [sanitize_value(v) for v in value]
    if isinstance(value, str):
        return sanitize_text(value)
    return _backup_sanitize(value)


# Allowlisted settings summary: enough to debug audio/model setup, nothing
# that identifies accounts or carries credentials. Unknown/future keys are
# omitted by construction.
_SUMMARY_KEYS = (
    "model_id",
    "input_mode",
    "compute_device_id",
    "compute_device_key",
    "default_chunk_sec",
    "extra_frame_sec",
    "audio_input_device_index",
    "audio_output_device_index",
    "audio_monitor_device_index",
    "audio_input_device_sample_rate",
    "audio_output_device_sample_rate",
    "audio_monitor_device_sample_rate",
    "audio_input_wasapi_exclusive",
    "audio_output_wasapi_exclusive",
    "audio_monitor_wasapi_exclusive",
    "input_gain",
    "output_gain",
    "enable_noise_suppression",
    "noise_gate",
    "enable_high_pass_filter",
    "high_pass_filter_cutoff",
    "enable_low_pass_filter",
    "low_pass_filter_cutoff",
    "adaptive_quality",
    "device_recovery_enabled",
    "telemetry_enabled",
)


def settings_summary(settings: dict) -> dict:
    summary = {k: settings.get(k) for k in _SUMMARY_KEYS if k in settings}
    obs = settings.get("obs") or {}
    summary["obs"] = {
        "enabled": bool(obs.get("enabled")),
        "host": obs.get("host"),
        "port": obs.get("port"),
        # password is stored separately and never read here
    }
    effects = settings.get("output_effects") or {}
    summary["output_effects_enabled"] = bool(effects.get("enabled")) if isinstance(effects, dict) else None
    summary["scene_count"] = len(settings.get("scenes") or [])
    summary["hotkey_count"] = len(settings.get("hotkey_bindings") or [])
    summary["model_meta_count"] = len(settings.get("model_meta") or {})
    return sanitize_value(summary)


def tail_log_text(raw: str, *, max_lines: int = 200, max_chars: int = 60_000) -> str:
    lines = raw.splitlines()[-max_lines:]
    text = sanitize_text("\n".join(lines))
    if len(text) > max_chars:
        text = "…(truncated)…\n" + text[-max_chars:]
    return text


def read_log_tail(path: Path, *, max_lines: int = 200, max_bytes: int = 512 * 1024) -> str:
    """Last lines of the log file, sanitized; '' when unreadable/absent."""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            raw = fh.read().decode("utf-8", "ignore")
    except OSError:
        return ""
    return tail_log_text(raw, max_lines=max_lines)


def build_diagnostics(
    *,
    version: str,
    commit: str | None = None,
    settings: dict | None = None,
    compute_devices: list | None = None,
    audio_inputs: list | None = None,
    audio_outputs: list | None = None,
    models: list | None = None,
    log_tail: str = "",
    now: float | None = None,
) -> dict:
    """Assemble the copyable diagnostics report. Inputs are plain dicts."""
    generated = datetime.fromtimestamp(now if now is not None else time.time(), tz=UTC)
    report: dict[str, Any] = {
        "generated_at": generated.isoformat(),
        "app": "VCClient Forge",
        "version": version,
        "commit": commit or "unknown (packaged build)",
        "platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "python": sys.version.split()[0],
        "settings_summary": settings_summary(settings or {}),
        "compute_devices": sanitize_value(compute_devices or []),
        "audio_inputs": sanitize_value(audio_inputs or []),
        "audio_outputs": sanitize_value(audio_outputs or []),
        "models": sanitize_value(models or []),
        "log_tail": tail_log_text(log_tail) if log_tail else "",
        "contains_secrets": False,
    }
    lines = [
        "VCClient Forge diagnostics",
        f"Generated: {report['generated_at']}",
        f"Version: {version}" + (f" (commit {commit})" if commit else ""),
        f"Platform: {report['platform']} · Python {report['python']}",
        "",
        "Settings summary (secrets removed):",
        json.dumps(report["settings_summary"], indent=2, ensure_ascii=False, default=str),
        "",
        f"Compute devices ({len(report['compute_devices'])}):",
        *(_device_line(d) for d in report["compute_devices"]),
        "",
        f"Audio inputs ({len(report['audio_inputs'])}):",
        *(_device_line(d) for d in report["audio_inputs"]),
        "",
        f"Audio outputs ({len(report['audio_outputs'])}):",
        *(_device_line(d) for d in report["audio_outputs"]),
        "",
        f"Models ({len(report['models'])}):",
        *(_model_line(m) for m in report["models"]),
        "",
        "Log tail (sanitized):",
        report["log_tail"] or "(no log available)",
    ]
    report["text"] = sanitize_text("\n".join(lines)) + "\n"
    return report


def _device_line(device: Any) -> str:
    if not isinstance(device, dict):
        return f"  - {device}"
    name = device.get("name") or device.get("canonical_id") or "?"
    bits = [str(name)]
    for key in ("canonical_id", "provider", "device_type", "host_api", "index", "default_samplerate"):
        if device.get(key) not in (None, ""):
            bits.append(f"{key}={device[key]}")
    return "  - " + " · ".join(bits)


def _model_line(model: Any) -> str:
    if not isinstance(model, dict):
        return f"  - {model}"
    bits = [str(model.get("name") or model.get("id") or "?")]
    for key in ("id", "status", "version", "sample_rate", "embedder", "has_index"):
        if model.get(key) not in (None, ""):
            bits.append(f"{key}={model[key]}")
    return "  - " + " · ".join(bits)


# --- 18: update check ---------------------------------------------------------

UPDATE_REPO = "NinSai/vcclient-forge"
UPDATE_API_URL = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
UPDATE_CACHE_TTL_SEC = 6 * 3600.0
UPDATE_USER_AGENT = "VCClient-Forge update-check (+https://github.com/NinSai/vcclient-forge)"


class UpdatePrefs(BaseModel):
    """Persisted update-check preferences (sidecar qol.json)."""

    update_check_enabled: bool = True  # opt-out; banner + panel can disable
    dismissed_version: str | None = None  # tag dismissed; newer tags re-show
    last_checked_at: float | None = None
    cached_release: dict | None = None


def parse_version(raw: str | None) -> tuple[int, ...] | None:
    """Numeric version tuple from 'v2.0.79-forge.0.8.0' -> (2,0,79,0,8,0).

    All numeric groups count, in order, so the forge suffix participates.
    Returns None when no digits are present (e.g. 'unknown').
    """
    if not raw:
        return None
    nums = [int(n) for n in re.findall(r"\d+", str(raw))]
    return tuple(nums) if nums else None


def is_newer(latest: str | None, current: str | None) -> bool:
    a, b = parse_version(latest), parse_version(current)
    if a is None or b is None:
        return False
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) > b + (0,) * (width - len(b))


def _pick_download_url(release: dict) -> str | None:
    """Prefer a Windows package asset; fall back to the release page."""
    assets = [a for a in (release.get("assets") or []) if isinstance(a, dict) and a.get("browser_download_url")]

    def score(asset: dict) -> int:
        name = str(asset.get("name") or "").lower()
        s = 0
        if "win" in name or "windows" in name:
            s += 4
        if name.endswith((".7z", ".zip", ".exe", ".msi")):
            s += 2
        if "standard" in name:
            s += 1
        return s

    if assets:
        return max(assets, key=score)["browser_download_url"]
    return release.get("html_url")


def evaluate_update(
    *,
    current_version: str,
    release: dict | None,
    prefs: UpdatePrefs,
    checked_at: float | None = None,
    error: str | None = None,
) -> dict:
    """Pure banner decision: available / dismissed / opt-out / unknown."""
    tag = (release or {}).get("tag_name") or (release or {}).get("name")
    available = bool(release) and is_newer(tag, current_version)
    dismissed = bool(tag) and prefs.dismissed_version == tag
    return {
        "current_version": current_version,
        "latest_version": tag,
        "release_name": (release or {}).get("name"),
        "release_url": (release or {}).get("html_url"),
        "download_url": _pick_download_url(release) if release else None,
        "published_at": (release or {}).get("published_at"),
        "prerelease": bool((release or {}).get("prerelease")),
        "update_available": available,
        "dismissed": dismissed,
        "enabled": prefs.update_check_enabled,
        "dismissed_version": prefs.dismissed_version,
        # The banner shows only for a newer, undismissed release while
        # checks are enabled; dismissing silences that version only.
        "should_show": available and not dismissed and prefs.update_check_enabled,
        "checked_at": checked_at,
        "error": error,
        "repo": UPDATE_REPO,
    }


def fetch_latest_release(*, timeout: float = 10.0) -> dict:
    """Unauthenticated GitHub latest-release fetch (no token ever sent)."""
    response = requests.get(
        UPDATE_API_URL,
        headers={"User-Agent": UPDATE_USER_AGENT, "Accept": "application/vnd.github+json"},
        timeout=timeout,
    )
    if response.status_code == 404:
        raise QolError("no_release", f"No published release found for {UPDATE_REPO} yet.", 404)
    if response.status_code != 200:
        raise QolError("update_check_failed", f"GitHub returned HTTP {response.status_code}.", 502)
    payload = response.json()
    if not isinstance(payload, dict):
        raise QolError("update_check_failed", "GitHub returned an unexpected payload.", 502)
    # Keep only what the banner needs; never cache bodies/tokens wholesale.
    return {
        key: payload.get(key) for key in ("tag_name", "name", "html_url", "published_at", "prerelease", "draft")
    } | {
        "assets": [
            {"name": a.get("name"), "browser_download_url": a.get("browser_download_url")}
            for a in (payload.get("assets") or [])
            if isinstance(a, dict)
        ]
    }


class UpdateChecker:
    """Cached, opt-out update check over persisted prefs.

    ``load_prefs``/``save_prefs`` persist UpdatePrefs; ``fetcher`` is
    injectable. A check hits the network at most once per TTL (default
    6 h) and never when disabled unless forced by an explicit user action.
    Failures are reported in the status, never raised to the banner.
    """

    def __init__(
        self,
        *,
        current_version: str,
        load_prefs: Callable[[], UpdatePrefs],
        save_prefs: Callable[[UpdatePrefs], None],
        fetcher: Callable[[], dict] | None = None,
        ttl_sec: float = UPDATE_CACHE_TTL_SEC,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._current = current_version
        self._load = load_prefs
        self._save = save_prefs
        self._fetcher = fetcher or fetch_latest_release
        self._ttl = ttl_sec
        self._clock = clock

    def check(self, *, force: bool = False) -> dict:
        prefs = self._load()
        now = self._clock()
        if not prefs.update_check_enabled and not force:
            return evaluate_update(
                current_version=self._current,
                release=prefs.cached_release,
                prefs=prefs,
                checked_at=prefs.last_checked_at,
            )
        fresh = (
            prefs.cached_release is not None
            and prefs.last_checked_at is not None
            and now - prefs.last_checked_at < self._ttl
        )
        if fresh and not force:
            return evaluate_update(
                current_version=self._current,
                release=prefs.cached_release,
                prefs=prefs,
                checked_at=prefs.last_checked_at,
            )
        try:
            release = self._fetcher()
        except Exception as exc:  # offline / rate-limited: stay quiet, keep cache
            logger.info("update check failed: %s", exc)
            return evaluate_update(
                current_version=self._current,
                release=prefs.cached_release,
                prefs=prefs,
                checked_at=prefs.last_checked_at,
                error=sanitize_text(str(exc)),
            )
        prefs.cached_release = release
        prefs.last_checked_at = now
        self._save(prefs)
        return evaluate_update(current_version=self._current, release=release, prefs=prefs, checked_at=now)

    def dismiss(self, version: str) -> dict:
        prefs = self._load()
        prefs.dismissed_version = version or None
        self._save(prefs)
        return evaluate_update(
            current_version=self._current, release=prefs.cached_release, prefs=prefs, checked_at=prefs.last_checked_at
        )

    def set_enabled(self, enabled: bool) -> dict:
        prefs = self._load()
        prefs.update_check_enabled = enabled
        self._save(prefs)
        return (
            self.check()
            if enabled
            else evaluate_update(
                current_version=self._current,
                release=prefs.cached_release,
                prefs=prefs,
                checked_at=prefs.last_checked_at,
            )
        )
