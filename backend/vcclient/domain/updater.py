"""Built-in updater (feature 14): GitHub Releases -> staged -> apply.

Flow, always with explicit user confirmation (never silent):

1. ``check()`` — unauthenticated ``releases/latest`` lookup for
   NinSai/vcclient-forge (reuses qol's version comparison). If no
   release exists yet, status explains that and links the Releases
   and Actions pages (Actions artifacts need a GitHub login, so they
   cannot be fetched in-app).
2. ``start_download(confirm=True)`` — downloads the Windows standard
   asset (``.zip`` preferred, ``.7z`` accepted when a 7-Zip binary is
   available) with progress, verifies SHA-256 against the GitHub API
   asset ``digest`` or a checksum-file asset (``*.sha256`` /
   ``SHA256SUMS``); with neither, download requires an extra
   ``accept_unverified=True`` confirmation. Extracts to a staging
   area and validates the payload (``main.exe`` present, bundled
   version matches the tag when readable).
3. ``apply(confirm=True)`` — on Windows a generated PowerShell helper
   (outside the app dir, so no locked-file fights) waits for the app
   to close, swaps top-level entries, and relaunches. Elsewhere the
   same swap runs in-process. ``settings/``, ``model_dir/``,
   ``modules/`` and ``.forge-update/`` are never touched; replaced
   entries are kept under ``.forge-update/previous/`` for rollback.
4. ``rollback(confirm=True)`` — swaps ``previous/`` back in (the
   displaced version becomes the new ``previous/``, so it is
   reversible). ``discard_previous(confirm=True)`` frees the space.

Failure safety: marker files in ``.forge-update/``
(``pending-apply.json``, ``apply-in-progress.json``,
``last-result.json``) make every phase recoverable. A swap that dies
midway is detected on next start by ``recover()``: any top-level
entry missing from the app root but present in the backup is moved
back, so the install is never left without e.g. ``main.exe`` when a
previous copy exists. Nothing here runs automatically: no check, no
download and no apply happen without an explicit API call.

All network/filesystem/process seams are injectable for tests.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

import requests

from vcclient.domain.notifications import NotificationStore, atomic_write_json, notify
from vcclient.domain.qol import UPDATE_REPO, is_newer
from vcclient.logger import logger

RELEASES_URL = f"https://github.com/{UPDATE_REPO}/releases"
ACTIONS_URL = f"https://github.com/{UPDATE_REPO}/actions"
LATEST_API_URL = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
USER_AGENT = "VCClient-Forge updater (+https://github.com/NinSai/vcclient-forge)"
ALLOWED_HOSTS = {
    "github.com",
    "api.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
}
PRESERVE_ENTRIES = ("settings", "model_dir", "modules", ".forge-update")
UPDATE_DIR_NAME = ".forge-update"
DESKTOP_EXE = "vcclient-forge.exe"
BACKEND_EXE = "main.exe"
MAX_DOWNLOAD_BYTES = 2 * 1024**3  # packages are capped < 2 GiB by build_package.py
MAX_ARCHIVE_ENTRIES = 200_000
MAX_UNCOMPRESSED_BYTES = 8 * 1024**3
_HELPER_WAIT_TIMEOUT_SEC = 600


class UpdaterError(Exception):
    def __init__(self, code: str, message: str, status: int = 422) -> None:
        self.code = code
        self.status = status
        super().__init__(message)


# --- release / asset selection ----------------------------------------------


def parse_digest(raw: Any) -> str | None:
    """GitHub asset digest 'sha256:<hex>' -> lowercase hex, else None."""
    if isinstance(raw, str) and raw.lower().startswith("sha256:"):
        hexpart = raw.split(":", 1)[1].strip().lower()
        if re.fullmatch(r"[0-9a-f]{64}", hexpart):
            return hexpart
    return None


def parse_checksum_text(text: str, asset_name: str) -> str | None:
    """Find '<hex>  <name>' (or a bare hex line) for asset_name."""
    bare: str | None = None
    for line in text.splitlines():
        parts = line.strip().split()
        if not parts or not re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            continue
        if len(parts) == 1:
            bare = parts[0].lower()
        elif Path(parts[-1].lstrip("*")).name == asset_name:
            return parts[0].lower()
    return bare


def _is_checksum_asset(name: str) -> bool:
    lower = name.lower()
    return lower.endswith((".sha256", ".sha256sum")) or lower in ("sha256sums", "sha256sums.txt", "checksums.txt")


def pick_asset(release: dict, *, edition: str = "standard") -> tuple[dict | None, dict | None]:
    """Return (package_asset, checksum_asset) for Windows/edition.

    Prefers win+standard .zip (extractable with the stdlib) over .7z
    (needs a 7-Zip binary). NVIDIA assets are only picked for the
    nvidia edition; other platforms never match.
    """
    assets = [a for a in (release.get("assets") or []) if isinstance(a, dict) and a.get("browser_download_url")]
    checksum = next((a for a in assets if _is_checksum_asset(str(a.get("name") or ""))), None)
    best: dict | None = None
    best_score = -1
    for asset in assets:
        name = str(asset.get("name") or "").lower()
        if _is_checksum_asset(name) or not name.endswith((".zip", ".7z")):
            continue
        if "win" not in name and "windows" not in name:
            continue
        if "nvidia" in name and edition != "nvidia":
            continue
        if edition == "nvidia" and "nvidia" not in name and "standard" in name:
            continue
        score = 0
        if edition in name:
            score += 4
        if name.endswith(".zip"):
            score += 2  # stdlib extraction, no external 7-Zip needed
        if "x64" in name or "amd64" in name:
            score += 1
        if score > best_score:
            best, best_score = asset, score
    return best, checksum


def fetch_latest_release(*, timeout: float = 15.0) -> dict:
    """Unauthenticated latest-release fetch keeping asset digests."""
    try:
        response = requests.get(
            LATEST_API_URL,
            headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"},
            timeout=timeout,
        )
    except Exception as exc:
        raise UpdaterError("check_failed", f"Could not reach GitHub: {exc}", 502) from exc
    if response.status_code == 404:
        raise UpdaterError(
            "no_release",
            f"No published release exists for {UPDATE_REPO} yet. "
            "Builds currently come from GitHub Actions artifacts, which need a GitHub login "
            "and cannot be downloaded in-app. Publish a tagged release with the Windows "
            "package asset to enable in-app updates (see okf/notification-center-and-updater.md).",
            404,
        )
    if response.status_code != 200:
        raise UpdaterError("check_failed", f"GitHub returned HTTP {response.status_code}.", 502)
    payload = response.json()
    if not isinstance(payload, dict):
        raise UpdaterError("check_failed", "GitHub returned an unexpected payload.", 502)
    return {
        key: payload.get(key) for key in ("tag_name", "name", "html_url", "published_at", "prerelease", "draft", "body")
    } | {
        "assets": [
            {
                "name": a.get("name"),
                "browser_download_url": a.get("browser_download_url"),
                "size": a.get("size"),
                "digest": a.get("digest"),
            }
            for a in (payload.get("assets") or [])
            if isinstance(a, dict)
        ]
    }


def _validate_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "") not in ALLOWED_HOSTS:
        raise UpdaterError("blocked_host", f"Download host not allowed: {parsed.hostname}", 403)
    return url


def download_file(
    url: str, dest: Path, *, progress: Callable[[int, int | None], None] | None = None
) -> tuple[int, str]:
    """Stream url -> dest with host allowlist; returns (bytes, sha256)."""
    current = _validate_url(url)
    for _ in range(6):
        try:
            response = requests.get(
                current, headers={"User-Agent": USER_AGENT}, timeout=60, stream=True, allow_redirects=False
            )
        except Exception as exc:
            raise UpdaterError("download_failed", f"Download failed: {exc}", 502) from exc
        with response:
            if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                current = _validate_url(urllib.parse.urljoin(current, response.headers["Location"]))
                continue
            if response.status_code != 200:
                raise UpdaterError("download_failed", f"Download failed with HTTP {response.status_code}.", 502)
            total_raw = response.headers.get("Content-Length")
            total = int(total_raw) if total_raw and total_raw.isdigit() else None
            if total is not None and total > MAX_DOWNLOAD_BYTES:
                raise UpdaterError("too_large", "Update package exceeds the 2 GiB size limit.", 413)
            digest, written = hashlib.sha256(), 0
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("wb") as out:
                for chunk in response.iter_content(1024 * 1024):
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > MAX_DOWNLOAD_BYTES:
                        raise UpdaterError("too_large", "Update package exceeds the 2 GiB size limit.", 413)
                    digest.update(chunk)
                    out.write(chunk)
                    if progress:
                        progress(written, total)
            return written, digest.hexdigest()
    raise UpdaterError("download_failed", "Too many redirects while downloading.", 502)


def fetch_text(url: str, *, timeout: float = 15.0) -> str:
    """Fetch a small text asset (checksum file) with the host allowlist."""
    current = _validate_url(url)
    for _ in range(6):
        response = requests.get(current, headers={"User-Agent": USER_AGENT}, timeout=timeout, allow_redirects=False)
        if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("Location"):
            current = _validate_url(urllib.parse.urljoin(current, response.headers["Location"]))
            continue
        if response.status_code != 200:
            raise UpdaterError("download_failed", f"Checksum fetch failed with HTTP {response.status_code}.", 502)
        return response.text[:100_000]
    raise UpdaterError("download_failed", "Too many redirects while fetching checksum.", 502)


# --- archive extraction / payload validation ---------------------------------


def _safe_member_parts(name: str) -> tuple[str, ...]:
    parts = PurePosixPath(name.replace("\\", "/")).parts
    if not parts or ".." in parts or PurePosixPath(name).is_absolute() or (parts and ":" in parts[0]):
        raise UpdaterError("invalid_archive", f"Archive contains an unsafe path: {name!r}")
    return tuple(p for p in parts if p not in ("", "."))


def extract_zip(archive: Path, dest: Path) -> None:
    try:
        zf = zipfile.ZipFile(archive)
    except zipfile.BadZipFile as exc:
        raise UpdaterError("invalid_archive", "Downloaded file is not a valid zip archive.") from exc
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ARCHIVE_ENTRIES or sum(i.file_size for i in infos) > MAX_UNCOMPRESSED_BYTES:
            raise UpdaterError("invalid_archive", "Archive exceeds entry/size limits.", 413)
        dest.mkdir(parents=True, exist_ok=True)
        for info in infos:
            parts = _safe_member_parts(info.filename)
            if not parts:
                continue
            # Reject symlink entries (unix mode in external_attr).
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise UpdaterError("invalid_archive", "Archive contains a symlink entry.")
            target = dest.joinpath(*parts)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)


def find_7z() -> str | None:
    for cmd in ("7z", "7za", "7zz"):
        found = shutil.which(cmd)
        if found:
            return found
    if sys.platform.startswith("win"):
        for candidate in (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "7-Zip" / "7z.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "7-Zip" / "7z.exe",
        ):
            if candidate.is_file():
                return str(candidate)
    return None


def extract_7z(archive: Path, dest: Path, *, runner: Callable[..., Any] = subprocess.run) -> None:
    seven_zip = find_7z()
    if not seven_zip:
        raise UpdaterError(
            "no_7z",
            "This update is a .7z package and no 7-Zip executable was found. "
            "Install 7-Zip, or download the package manually from the release page. "
            "(Publishing a .zip asset avoids this requirement.)",
        )
    dest.mkdir(parents=True, exist_ok=True)
    result = runner([seven_zip, "x", "-y", f"-o{dest}", str(archive)], capture_output=True, text=True, timeout=1800)
    if result.returncode != 0:
        raise UpdaterError("invalid_archive", f"7-Zip extraction failed: {(result.stderr or result.stdout)[-500:]}")
    # 7z can create symlinks; refuse any that escape the staging dir.
    root = dest.resolve()
    for path in dest.rglob("*"):
        if path.is_symlink() and root not in path.resolve().parents and path.resolve() != root:
            raise UpdaterError("invalid_archive", "Archive contains a symlink escaping the staging folder.")


def extract_archive(archive: Path, dest: Path) -> None:
    if archive.name.lower().endswith(".zip"):
        extract_zip(archive, dest)
    elif archive.name.lower().endswith(".7z"):
        extract_7z(archive, dest)
    else:
        raise UpdaterError("invalid_archive", f"Unsupported update package type: {archive.name}")


def find_payload_root(extracted: Path) -> Path:
    """Package archives wrap everything in one top folder; find it."""
    if (extracted / BACKEND_EXE).is_file() or (extracted / "main").is_file():
        return extracted
    children = [p for p in extracted.iterdir() if p.is_dir()]
    for child in children:
        if (child / BACKEND_EXE).is_file() or (child / "main").is_file():
            return child
    raise UpdaterError(
        "invalid_payload",
        "Update package does not contain main.exe at its root or in a single top folder; refusing to stage it.",
    )


def payload_version(payload: Path) -> str | None:
    for candidate in (payload / "vcclient" / "package.json", payload / "package.json"):
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(data.get("version"), str):
                return data["version"].strip()
        except Exception:
            continue
    return None


def build_manifest(payload: Path) -> dict[str, Any]:
    """Entry list + file sizes; SHA-256 for executables (apply-time check)."""
    entries = sorted(p.name for p in payload.iterdir())
    files: list[dict[str, Any]] = []
    for path in sorted(payload.rglob("*")):
        if path.is_file() and not path.is_symlink():
            record: dict[str, Any] = {"path": path.relative_to(payload).as_posix(), "size": path.stat().st_size}
            if path.suffix.lower() in (".exe", ".dll") and path.parent == payload:
                record["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
            files.append(record)
    return {"entries": entries, "files": files}


def verify_manifest(payload: Path, manifest: dict[str, Any]) -> None:
    for record in manifest.get("files") or []:
        path = payload.joinpath(*PurePosixPath(record["path"]).parts)
        if not path.is_file() or path.stat().st_size != record["size"]:
            raise UpdaterError("staged_corrupt", f"Staged update file missing or changed: {record['path']}")
        expected = record.get("sha256")
        if expected and hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise UpdaterError("staged_corrupt", f"Staged executable failed SHA-256 check: {record['path']}")


# --- filesystem swap / rollback / recovery ------------------------------------


def swap_entries(
    *,
    app_root: Path,
    source_dir: Path,
    backup_dir: Path,
    entries: list[str],
    preserve: tuple[str, ...] = PRESERVE_ENTRIES,
    marker_path: Path | None = None,
    marker_data: dict[str, Any] | None = None,
) -> list[str]:
    """Move source entries into app_root, old ones into backup_dir.

    Preserved entries are never touched. On any failure, entries
    already swapped are rolled back before re-raising, so the app
    root keeps a complete (old) install. Returns swapped entry names.
    """
    todo = [e for e in entries if e not in preserve and (source_dir / e).exists()]
    backup_dir.mkdir(parents=True, exist_ok=True)
    if marker_path is not None:
        atomic_write_json(
            marker_path,
            {**(marker_data or {}), "entries": todo, "backup_dir": str(backup_dir), "started_at": time.time()},
        )
    swapped: list[str] = []
    try:
        for entry in todo:
            current = app_root / entry
            if current.exists() or current.is_symlink():
                target = backup_dir / entry
                if target.exists() or target.is_symlink():
                    shutil.rmtree(target) if target.is_dir() and not target.is_symlink() else target.unlink()
                shutil.move(str(current), str(target))
            shutil.move(str(source_dir / entry), str(app_root / entry))
            swapped.append(entry)
    except Exception:
        # Roll back what already moved; leave the rest untouched.
        for entry in reversed(swapped):
            new = app_root / entry
            if new.exists() or new.is_symlink():
                shutil.rmtree(new) if new.is_dir() and not new.is_symlink() else new.unlink()
            old = backup_dir / entry
            if old.exists() or old.is_symlink():
                shutil.move(str(old), str(app_root / entry))
        # Entry that failed halfway may be missing from app_root.
        for entry in todo:
            if entry not in swapped and not (app_root / entry).exists() and (backup_dir / entry).exists():
                shutil.move(str(backup_dir / entry), str(app_root / entry))
        raise
    finally:
        if marker_path is not None:
            marker_path.unlink(missing_ok=True)
    return swapped


def recover_interrupted(app_root: Path, marker_path: Path) -> dict[str, Any] | None:
    """Repair a swap that died midway; returns a result dict or None.

    Rule: an entry missing from the app root but present in the
    backup is restored; an entry present in both is left as-is (the
    new copy already landed, backup stays for manual rollback).
    """
    if not marker_path.is_file():
        return None
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except Exception:
        marker = {}
    backup_dir = Path(marker.get("backup_dir") or "")
    restored: list[str] = []
    for entry in marker.get("entries") or []:
        if entry in PRESERVE_ENTRIES:
            continue
        if not (app_root / entry).exists() and (backup_dir / entry).exists():
            shutil.move(str(backup_dir / entry), str(app_root / entry))
            restored.append(entry)
    marker_path.unlink(missing_ok=True)
    return {
        "id": uuid.uuid4().hex,
        "status": "recovered",
        "action": marker.get("action", "apply"),
        "from_version": marker.get("from_version"),
        "to_version": marker.get("to_version"),
        "restored_entries": restored,
        "message": (
            "An interrupted update was detected and the previous install was restored "
            f"({', '.join(restored) if restored else 'no files were missing'}). "
            "Your settings, models and modules were not touched."
        ),
        "at": time.time(),
    }


# --- Windows helper script -----------------------------------------------------
# PowerShell runs outside the app dir and waits for the app to exit, so no
# locked exe/DLL fights. It mirrors swap_entries(): preserve list untouched,
# old entries -> backup, source entries -> app root, rollback on error,
# marker files for recovery, relaunch at the end. Config is JSON beside it.

_POWERSHELL_HELPER = r"""
$ErrorActionPreference = 'Stop'
$config = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'apply-config.json') | ConvertFrom-Json
$appRoot = $config.app_root; $source = $config.source_dir; $backup = $config.backup_dir
$preserve = @($config.preserve); $entries = @($config.entries | Where-Object { $preserve -notcontains $_ })
function Write-Json($path, $obj) { $obj | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $path -Encoding UTF8 }
function Move-Entry($from, $to) {
  if (Test-Path -LiteralPath $to) { Remove-Item -LiteralPath $to -Recurse -Force }
  Move-Item -LiteralPath $from -Destination $to
}
# Wait for the app (backend + desktop) to close; never swap under a running app.
$deadline = (Get-Date).AddSeconds($config.wait_timeout_sec)
foreach ($pidToWait in @($config.wait_pids)) {
  while (Get-Process -Id $pidToWait -ErrorAction SilentlyContinue) {
    if ((Get-Date) -gt $deadline) {
      Write-Json $config.result_path @{ id = $config.result_id; status = 'failed'; action = $config.action;
        from_version = $config.from_version; to_version = $config.to_version;
        message = 'Update was not applied because the app did not close in time. Nothing was changed.';
        at = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() }
      Remove-Item -LiteralPath $config.pending_path -Force -ErrorAction SilentlyContinue
      exit 1
    }
    Start-Sleep -Milliseconds 500
  }
}
New-Item -ItemType Directory -Force -Path $backup | Out-Null
Write-Json $config.marker_path @{ action = $config.action; entries = $entries; backup_dir = $backup;
  from_version = $config.from_version; to_version = $config.to_version;
  started_at = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() }
$swapped = @()
try {
  foreach ($entry in $entries) {
    $current = Join-Path $appRoot $entry; $incoming = Join-Path $source $entry
    if (-not (Test-Path -LiteralPath $incoming)) { continue }
    if (Test-Path -LiteralPath $current) { Move-Entry $current (Join-Path $backup $entry) }
    Move-Item -LiteralPath $incoming -Destination $current
    $swapped += $entry
  }
  Write-Json $config.result_path @{ id = $config.result_id; status = 'success'; action = $config.action;
    from_version = $config.from_version; to_version = $config.to_version; swapped_entries = $swapped;
    message = "Updated to $($config.to_version). Previous version kept for rollback.";
    at = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() }
} catch {
  foreach ($entry in $swapped) {
    $current = Join-Path $appRoot $entry; $old = Join-Path $backup $entry
    if (Test-Path -LiteralPath $current) { Remove-Item -LiteralPath $current -Recurse -Force }
    if (Test-Path -LiteralPath $old) { Move-Item -LiteralPath $old -Destination $current }
  }
  foreach ($entry in $entries) {
    $current = Join-Path $appRoot $entry; $old = Join-Path $backup $entry
    if ((-not (Test-Path -LiteralPath $current)) -and (Test-Path -LiteralPath $old)) {
      Move-Item -LiteralPath $old -Destination $current
    }
  }
  Write-Json $config.result_path @{ id = $config.result_id; status = 'failed'; action = $config.action;
    from_version = $config.from_version; to_version = $config.to_version;
    message = "Update failed and the previous version was restored: $($_.Exception.Message)";
    at = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() }
} finally {
  Remove-Item -LiteralPath $config.marker_path -Force -ErrorAction SilentlyContinue
  Remove-Item -LiteralPath $config.pending_path -Force -ErrorAction SilentlyContinue
}
if ($config.relaunch -and (Test-Path -LiteralPath $config.relaunch)) {
  Start-Process -FilePath $config.relaunch -WorkingDirectory $appRoot
}
""".strip()


def render_powershell_helper() -> str:
    return _POWERSHELL_HELPER + "\n"


def default_app_root() -> Path:
    override = os.environ.get("FORGE_APP_ROOT")
    if override:
        return Path(override)
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path.cwd()


def is_packaged(app_root: Path) -> bool:
    """True for a frozen distribution (main.exe beside the desktop exe)."""
    if os.environ.get("FORGE_APP_ROOT"):
        return True
    return bool(getattr(sys, "frozen", False)) and (app_root / BACKEND_EXE).is_file()


# --- manager -------------------------------------------------------------------


class UpdateManager:
    def __init__(
        self,
        *,
        app_root: Path | None = None,
        current_version: str | None = None,
        current_commit: str | None = None,
        edition: str | None = None,
        packaged: bool | None = None,
        platform_name: str | None = None,
        fetcher: Callable[[], dict] | None = None,
        downloader: Callable[..., tuple[int, str]] | None = None,
        text_fetcher: Callable[[str], str] | None = None,
        spawner: Callable[[list[str], Path], None] | None = None,
        notification_store: NotificationStore | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.app_root = (app_root or default_app_root()).resolve()
        if current_version is None:
            from vcclient.const import VERSION

            current_version = VERSION
        self.current_version = current_version
        self.current_commit = current_commit or os.environ.get("FORGE_BUILD_COMMIT") or os.environ.get("GIT_COMMIT")
        self.edition = edition or os.environ.get("FORGE_EDITION") or "standard"
        self.packaged = is_packaged(self.app_root) if packaged is None else packaged
        self.platform_name = platform_name or sys.platform
        self._fetcher = fetcher or fetch_latest_release
        self._downloader = downloader or download_file
        self._text_fetcher = text_fetcher or fetch_text
        self._spawner = spawner or self._spawn_detached
        self._store = notification_store
        self._clock = clock
        self._lock = threading.Lock()
        self._download_thread: threading.Thread | None = None

    # paths
    @property
    def update_dir(self) -> Path:
        override = os.environ.get("FORGE_UPDATER_DIR")
        return Path(override) if override else self.app_root / UPDATE_DIR_NAME

    @property
    def _state_path(self) -> Path:
        return self.update_dir / "state.json"

    @property
    def _pending_path(self) -> Path:
        return self.update_dir / "pending-apply.json"

    @property
    def _marker_path(self) -> Path:
        return self.update_dir / "apply-in-progress.json"

    @property
    def _result_path(self) -> Path:
        return self.update_dir / "last-result.json"

    @property
    def _staged_dir(self) -> Path:
        return self.update_dir / "staged"

    @property
    def _previous_dir(self) -> Path:
        return self.update_dir / "previous"

    # state
    def _load_state(self) -> dict[str, Any]:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_state(self, state: dict[str, Any]) -> None:
        atomic_write_json(self._state_path, state)

    def _update_state(self, **sections: Any) -> dict[str, Any]:
        with self._lock:
            state = self._load_state()
            state.update(sections)
            self._save_state(state)
            return state

    def _notify(self, title: str, body: str, **kwargs: Any) -> None:
        notify("update", title, body, store=self._store, **kwargs)

    # recovery / result reporting (call on startup; never auto-applies)
    def recover(self) -> dict[str, Any]:
        result = recover_interrupted(self.app_root, self._marker_path)
        if result is not None:
            atomic_write_json(self._result_path, result)
            self._notify(
                "Update interrupted — previous version restored",
                result["message"],
                level="warning",
                dedupe_key=f"update-result:{result['id']}",
            )
        self._report_last_result()
        return self.status()

    def _report_last_result(self) -> None:
        try:
            result = json.loads(self._result_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(result, dict) or not result.get("id"):
            return
        state = self._load_state()
        if state.get("reported_result_id") == result["id"]:
            return
        status = result.get("status")
        if status == "success":
            self._notify(
                f"Updated to {result.get('to_version')}",
                "The update was applied. Settings, models and modules were kept; "
                "the previous version is available for rollback in Updates.",
                level="success",
                dedupe_key=f"update-result:{result['id']}",
            )
            # Staged payload was consumed by the swap; drop leftovers.
            shutil.rmtree(self._staged_dir, ignore_errors=True)
            state["download"] = {"status": "idle"}
        elif status == "failed":
            self._notify(
                "Update failed — previous version restored",
                str(result.get("message") or "The update could not be applied."),
                level="error",
                dedupe_key=f"update-result:{result['id']}",
            )
        state["reported_result_id"] = result["id"]
        state["last_result"] = result
        self._save_state(state)

    # check
    def check(self) -> dict[str, Any]:
        try:
            release = self._fetcher()
        except UpdaterError as exc:
            self._update_state(
                last_check={
                    "at": self._clock(),
                    "error": str(exc),
                    "error_code": exc.code,
                    "release": None,
                    "asset": None,
                }
            )
            if exc.code != "no_release":
                self._notify("Update check failed", str(exc), level="error")
            return self.status()
        asset, checksum_asset = pick_asset(release, edition=self.edition)
        tag = release.get("tag_name") or release.get("name")
        summary = {
            "tag": tag,
            "name": release.get("name"),
            "html_url": release.get("html_url"),
            "published_at": release.get("published_at"),
            "prerelease": bool(release.get("prerelease")),
            "notes": str(release.get("body") or "")[:4000],
        }
        asset_summary = None
        if asset:
            asset_summary = {
                "name": asset.get("name"),
                "url": asset.get("browser_download_url"),
                "size": asset.get("size"),
                "sha256": parse_digest(asset.get("digest")),
                "checksum_asset_url": (checksum_asset or {}).get("browser_download_url"),
                "checksum_asset_name": (checksum_asset or {}).get("name"),
            }
        self._update_state(
            last_check={
                "at": self._clock(),
                "error": None,
                "error_code": None,
                "release": summary,
                "asset": asset_summary,
            }
        )
        if tag and is_newer(tag, self.current_version):
            self._notify(
                f"Update available: {tag}",
                f"You have {self.current_version}. Open Updates to download it — nothing is downloaded automatically.",
                level="info",
                dedupe_key=f"update-available:{tag}",
                action={"label": "Release notes", "url": release.get("html_url") or RELEASES_URL},
                meta={"version": str(tag)},
            )
        return self.status()

    # download + stage
    def start_download(self, *, confirm: bool, accept_unverified: bool = False) -> dict[str, Any]:
        if not confirm:
            raise UpdaterError("confirm_required", "Downloading an update requires explicit confirmation.")
        state = self._load_state()
        if (state.get("download") or {}).get("status") == "downloading":
            raise UpdaterError("download_in_progress", "An update download is already in progress.", 409)
        self._require_downloadable(state, accept_unverified=accept_unverified)
        self._update_state(
            download={"status": "downloading", "bytes": 0, "total": None, "error": None, "warning": None}
        )

        def run() -> None:
            try:
                self.download_and_stage(accept_unverified=accept_unverified)
            except Exception as exc:  # recorded in state by download_and_stage
                logger.warning("update download failed: %s", exc)

        self._download_thread = threading.Thread(target=run, name="forge-updater-download", daemon=True)
        self._download_thread.start()
        return self.status()

    def _require_downloadable(self, state: dict[str, Any], *, accept_unverified: bool) -> tuple[dict, dict]:
        check = state.get("last_check") or {}
        release, asset = check.get("release"), check.get("asset")
        if not release:
            raise UpdaterError("no_release_checked", "Check for updates first; no release is available to download.")
        if not is_newer(release.get("tag"), self.current_version):
            raise UpdaterError("already_current", f"{self.current_version} is already the latest release.")
        if not asset:
            raise UpdaterError(
                "no_asset",
                f"Release {release.get('tag')} has no Windows {self.edition} .zip/.7z package asset. "
                f"Download manually from {RELEASES_URL}.",
            )
        if not asset.get("sha256") and not asset.get("checksum_asset_url") and not accept_unverified:
            raise UpdaterError(
                "unverified_requires_confirm",
                "This release provides no SHA-256 digest or checksum file, so the download "
                "cannot be verified. Confirm explicitly to download it unverified.",
            )
        return release, asset

    def download_and_stage(self, *, accept_unverified: bool = False) -> dict[str, Any]:
        """Synchronous download+verify+stage (thread wrapper: start_download)."""
        release, asset = self._require_downloadable(self._load_state(), accept_unverified=accept_unverified)
        tag = str(release["tag"])
        expected_sha = asset.get("sha256")
        warning = None
        try:
            if not expected_sha and asset.get("checksum_asset_url"):
                expected_sha = parse_checksum_text(self._text_fetcher(asset["checksum_asset_url"]), str(asset["name"]))
                if not expected_sha and not accept_unverified:
                    raise UpdaterError(
                        "unverified_requires_confirm",
                        "The checksum file did not contain a SHA-256 for this asset; "
                        "confirm explicitly to download it unverified.",
                    )
            if not expected_sha:
                warning = "Downloaded without SHA-256 verification (no digest/checksum in the release)."
            download_dir = self.update_dir / "downloads"
            archive = download_dir / str(asset["name"])
            last_saved = [0.0]

            def progress(done: int, total: int | None) -> None:
                now = self._clock()
                if now - last_saved[0] >= 0.5 or (total and done >= total):
                    last_saved[0] = now
                    self._update_state(
                        download={
                            "status": "downloading",
                            "version": tag,
                            "asset_name": asset["name"],
                            "bytes": done,
                            "total": total or asset.get("size"),
                            "error": None,
                            "warning": warning,
                        }
                    )

            self._update_state(
                download={
                    "status": "downloading",
                    "version": tag,
                    "asset_name": asset["name"],
                    "bytes": 0,
                    "total": asset.get("size"),
                    "error": None,
                    "warning": warning,
                }
            )
            size, sha256 = self._downloader(asset["url"], archive, progress=progress)
            if expected_sha and sha256 != expected_sha:
                archive.unlink(missing_ok=True)
                raise UpdaterError(
                    "hash_mismatch",
                    f"SHA-256 mismatch for {asset['name']} (expected {expected_sha[:12]}…, "
                    f"got {sha256[:12]}…). The download was deleted; nothing was staged.",
                    502,
                )
            self._update_state(
                download={
                    "status": "staging",
                    "version": tag,
                    "asset_name": asset["name"],
                    "bytes": size,
                    "total": size,
                    "error": None,
                    "warning": warning,
                }
            )
            extract_dir = self.update_dir / "extract-tmp"
            shutil.rmtree(extract_dir, ignore_errors=True)
            extract_archive(archive, extract_dir)
            payload = find_payload_root(extract_dir)
            bundled = payload_version(payload)
            if bundled and is_newer(tag, bundled) or (bundled and is_newer(bundled, tag)):
                raise UpdaterError(
                    "version_mismatch",
                    f"Package contains version {bundled} but the release tag is {tag}; refusing to stage it.",
                )
            shutil.rmtree(self._staged_dir, ignore_errors=True)
            staged_payload = self._staged_dir / "payload"
            self._staged_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(payload), str(staged_payload))
            shutil.rmtree(extract_dir, ignore_errors=True)
            manifest = build_manifest(staged_payload)
            atomic_write_json(
                self._staged_dir / "staged.json",
                {
                    "version": tag,
                    "asset_name": asset["name"],
                    "archive_sha256": sha256,
                    "verified": bool(expected_sha),
                    "warning": warning,
                    "staged_at": self._clock(),
                    "manifest": manifest,
                },
            )
            archive.unlink(missing_ok=True)
        except Exception as exc:
            message = str(exc)
            self._update_state(
                download={"status": "failed", "version": tag, "asset_name": asset.get("name"), "error": message}
            )
            self._notify("Update download failed", message, level="error", dedupe_key=f"update-download-failed:{tag}")
            raise
        self._update_state(
            download={
                "status": "staged",
                "version": tag,
                "asset_name": asset["name"],
                "bytes": size,
                "total": size,
                "sha256": sha256,
                "verified": bool(expected_sha),
                "warning": warning,
                "error": None,
            }
        )
        self._notify(
            f"Update {tag} downloaded and staged",
            "Open Updates and confirm Apply to install it on restart. "
            + ("SHA-256 verified." if expected_sha else "Warning: not SHA-256 verified."),
            level="success" if expected_sha else "warning",
            dedupe_key=f"update-staged:{tag}",
        )
        return self.status()

    # apply / rollback
    def _staged_info(self) -> dict[str, Any] | None:
        try:
            data = json.loads((self._staged_dir / "staged.json").read_text(encoding="utf-8"))
            return data if isinstance(data, dict) and (self._staged_dir / "payload").is_dir() else None
        except Exception:
            return None

    def _previous_info(self) -> dict[str, Any] | None:
        try:
            data = json.loads((self._previous_dir / "previous.json").read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _spawn_detached(self, argv: list[str], cwd: Path) -> None:
        kwargs: dict[str, Any] = {"cwd": str(cwd), "close_fds": True}
        if self.platform_name.startswith("win"):
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
                subprocess, "DETACHED_PROCESS", 0
            )
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(argv, **kwargs)  # noqa: S603 - fixed helper argv, no shell

    def _relaunch_target(self) -> Path | None:
        for name in (DESKTOP_EXE, BACKEND_EXE, "main"):
            candidate = self.app_root / name
            if candidate.is_file():
                return candidate
        return None

    def _begin_swap(
        self,
        *,
        action: str,
        source_dir: Path,
        backup_dir: Path,
        entries: list[str],
        from_version: str | None,
        to_version: str | None,
        backup_meta: dict[str, Any],
    ) -> dict[str, Any]:
        """Windows: spawn helper + pending marker. Elsewhere: swap now."""
        if not self.packaged:
            raise UpdaterError(
                "not_packaged",
                "In-app apply only works in the packaged Windows build; this looks like a "
                "source/dev checkout, so replacing files would clobber the working tree. "
                f"Download the release manually from {RELEASES_URL}.",
                409,
            )
        result_id = uuid.uuid4().hex
        pending = {
            "action": action,
            "from_version": from_version,
            "to_version": to_version,
            "result_id": result_id,
            "created_at": self._clock(),
        }
        if self.platform_name.startswith("win"):
            self.update_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_json(self._pending_path, pending)
            atomic_write_json(
                backup_dir / "previous.json" if action == "apply" else self.update_dir / "rollback-backup.json",
                backup_meta,
            )
            relaunch = self._relaunch_target()
            config = {
                "app_root": str(self.app_root),
                "source_dir": str(source_dir),
                "backup_dir": str(backup_dir),
                "entries": entries,
                "preserve": list(PRESERVE_ENTRIES),
                "wait_pids": [pid for pid in {os.getpid(), os.getppid()} if pid > 1],
                "wait_timeout_sec": _HELPER_WAIT_TIMEOUT_SEC,
                "marker_path": str(self._marker_path),
                "pending_path": str(self._pending_path),
                "result_path": str(self._result_path),
                "result_id": result_id,
                "action": action,
                "from_version": from_version,
                "to_version": to_version,
                "relaunch": str(relaunch) if relaunch else None,
            }
            atomic_write_json(self.update_dir / "apply-config.json", config)
            (self.update_dir / "apply-update.ps1").write_text(render_powershell_helper(), encoding="utf-8")
            self._spawner(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-WindowStyle",
                    "Hidden",
                    "-File",
                    str(self.update_dir / "apply-update.ps1"),
                ],
                self.app_root,
            )
            return {
                "mode": "helper",
                "action": action,
                "to_version": to_version,
                "message": (
                    "Update will apply when the app closes, then relaunch automatically. "
                    "If the window stays open, close it to finish updating."
                ),
                "status": self.status(),
            }
        # Non-Windows: rename swap in-process (no file locks), restart manually.
        backup_dir.mkdir(parents=True, exist_ok=True)
        swapped = swap_entries(
            app_root=self.app_root,
            source_dir=source_dir,
            backup_dir=backup_dir,
            entries=entries,
            marker_path=self._marker_path,
            marker_data={"action": action, "from_version": from_version, "to_version": to_version},
        )
        atomic_write_json(backup_dir / "previous.json", backup_meta)
        result = {
            "id": result_id,
            "status": "success",
            "action": action,
            "from_version": from_version,
            "to_version": to_version,
            "swapped_entries": swapped,
            "message": f"{'Updated' if action == 'apply' else 'Rolled back'} to {to_version}. Restart the app.",
            "at": self._clock(),
        }
        atomic_write_json(self._result_path, result)
        self._report_last_result()
        return {
            "mode": "in_process",
            "action": action,
            "to_version": to_version,
            "message": result["message"],
            "status": self.status(),
        }

    def apply(self, *, confirm: bool) -> dict[str, Any]:
        if not confirm:
            raise UpdaterError("confirm_required", "Applying an update requires explicit confirmation.")
        if not self.packaged:
            raise UpdaterError("not_packaged", "In-app apply only works in the packaged Windows build.", 409)
        staged = self._staged_info()
        if not staged:
            raise UpdaterError("nothing_staged", "No staged update. Check and download an update first.", 409)
        payload = self._staged_dir / "payload"
        verify_manifest(payload, staged.get("manifest") or {})
        # Rotate any older previous/ aside; the swap refills it.
        if self._previous_dir.exists():
            trash = self.update_dir / f"previous-old-{uuid.uuid4().hex[:8]}"
            shutil.move(str(self._previous_dir), str(trash))
            shutil.rmtree(trash, ignore_errors=True)
        self._previous_dir.mkdir(parents=True, exist_ok=True)
        entries = [e for e in (staged.get("manifest") or {}).get("entries") or [] if e not in PRESERVE_ENTRIES]
        return self._begin_swap(
            action="apply",
            source_dir=payload,
            backup_dir=self._previous_dir,
            entries=entries,
            from_version=self.current_version,
            to_version=staged.get("version"),
            backup_meta={
                "version": self.current_version,
                "entries": entries,
                "saved_at": self._clock(),
            },
        )

    def rollback(self, *, confirm: bool) -> dict[str, Any]:
        if not confirm:
            raise UpdaterError("confirm_required", "Rolling back requires explicit confirmation.")
        if not self.packaged:
            raise UpdaterError("not_packaged", "In-app rollback only works in the packaged Windows build.", 409)
        previous = self._previous_info()
        if not previous or not self._previous_dir.is_dir():
            raise UpdaterError("no_previous", "No previous version is kept for rollback.", 409)
        entries = [e for e in previous.get("entries") or [] if e not in PRESERVE_ENTRIES]
        entries = [e for e in entries if (self._previous_dir / e).exists()]
        if not entries:
            raise UpdaterError("no_previous", "The kept previous version is empty.", 409)
        # Displaced current version becomes the new previous/ (reversible).
        holding = self.update_dir / "rollback-holding"
        shutil.rmtree(holding, ignore_errors=True)
        holding.mkdir(parents=True)
        result = self._begin_swap(
            action="rollback",
            source_dir=self._previous_dir,
            backup_dir=holding,
            entries=entries,
            from_version=self.current_version,
            to_version=previous.get("version"),
            backup_meta={"version": self.current_version, "entries": entries, "saved_at": self._clock()},
        )
        if result["mode"] == "in_process":
            # Rotate holding -> previous (old previous was consumed).
            shutil.rmtree(self._previous_dir, ignore_errors=True)
            shutil.move(str(holding), str(self._previous_dir))
            atomic_write_json(
                self._previous_dir / "previous.json",
                {"version": self.current_version, "entries": entries, "saved_at": self._clock()},
            )
            result["status"] = self.status()
        else:
            # Helper path: holding/ becomes previous/ on next startup
            # (recover() -> _finish_rollback_rotation) once result lands.
            self._update_state(rollback_holding=str(holding))
        return result

    def _finish_rollback_rotation(self) -> None:
        state = self._load_state()
        holding_raw = state.get("rollback_holding")
        if not holding_raw:
            return
        holding = Path(holding_raw)
        try:
            result = json.loads(self._result_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if result.get("action") != "rollback" or result.get("status") != "success" or not holding.is_dir():
            return
        shutil.rmtree(self._previous_dir, ignore_errors=True)
        shutil.move(str(holding), str(self._previous_dir))
        meta_path = self.update_dir / "rollback-backup.json"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = {"version": result.get("from_version"), "entries": result.get("swapped_entries") or []}
        atomic_write_json(self._previous_dir / "previous.json", meta)
        state.pop("rollback_holding", None)
        self._save_state(state)

    def discard_previous(self, *, confirm: bool) -> dict[str, Any]:
        if not confirm:
            raise UpdaterError("confirm_required", "Discarding the previous version requires explicit confirmation.")
        existed = self._previous_dir.exists()
        shutil.rmtree(self._previous_dir, ignore_errors=True)
        return {"discarded": existed, "status": self.status()}

    # status
    def status(self) -> dict[str, Any]:
        self._finish_rollback_rotation()
        state = self._load_state()
        check = state.get("last_check") or {}
        release, asset = check.get("release"), check.get("asset")
        tag = (release or {}).get("tag")
        staged = self._staged_info()
        previous = self._previous_info()
        pending = None
        try:
            pending = json.loads(self._pending_path.read_text(encoding="utf-8"))
        except Exception:
            pending = None
        explanation = None
        if check.get("error_code") == "no_release":
            explanation = check.get("error")
        elif release and not asset and is_newer(tag, self.current_version):
            explanation = (
                f"Release {tag} has no Windows {self.edition} .zip/.7z package asset, so it cannot be installed in-app."
            )
        elif not self.packaged:
            explanation = (
                "Source/dev checkout: checking and downloading work, but applying is disabled "
                "so the working tree is never overwritten. Use the packaged Windows build to update in-app."
            )
        return {
            "current_version": self.current_version,
            "current_commit": self.current_commit,
            "edition": self.edition,
            "packaged": self.packaged,
            "app_root": str(self.app_root),
            "repo": UPDATE_REPO,
            "releases_url": RELEASES_URL,
            "actions_url": ACTIONS_URL,
            "checked_at": check.get("at"),
            "check_error": check.get("error"),
            "check_error_code": check.get("error_code"),
            "latest_version": tag,
            "release": release,
            "asset": asset,
            "update_available": bool(tag) and is_newer(tag, self.current_version),
            "explanation": explanation,
            "download": state.get("download") or {"status": "idle"},
            "staged": (
                {
                    "version": staged.get("version"),
                    "asset_name": staged.get("asset_name"),
                    "verified": staged.get("verified"),
                    "warning": staged.get("warning"),
                    "staged_at": staged.get("staged_at"),
                }
                if staged
                else None
            ),
            "pending_apply": pending,
            "previous": (
                {"version": previous.get("version"), "saved_at": previous.get("saved_at")} if previous else None
            ),
            "last_result": state.get("last_result"),
            "preserve_entries": list(PRESERVE_ENTRIES),
        }


def main(argv: list[str] | None = None) -> int:
    """CLI seam for a future main.py dispatch: ``--forge-apply-update``.

    Not needed on Windows (PowerShell helper); provided so the parent
    can wire ``main.exe --forge-apply-update`` to recover()/status if
    desired. Prints status JSON; never applies without confirmation.
    """
    manager = UpdateManager()
    print(json.dumps(manager.recover(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
