"""Curated VST3 plugin pack: one-click, user-initiated installs.

Pinned official GitHub-release downloads (version + size + SHA-256 verified
at pin time, 2026-12-25). Nothing downloads without an explicit install
request. Zip packs: hash-verified, safely extracted, only ``.vst3`` bundles
copied into the per-user VST3 folder (no admin). Installer packs (CHOW):
downloaded, hash-verified, then launched visibly — never silent, EULA is
the user's to accept. HyperPrism was evaluated and left out (125 MB zip).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import requests

from vcclient.logger import logger

USER_AGENT = "VCClient-Forge/2.0 (vst-pack installer)"
ALLOWED_HOSTS = {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
MAX_ZIP_ENTRIES = 2000
MAX_ZIP_UNCOMPRESSED = 600 * 1024 * 1024

CATALOG: list[dict[str, Any]] = [
    {
        "id": "open-vocal-studio",
        "name": "Open Vocal Studio",
        "description": "Full vocal channel: DeepFilterNet denoise, natural pitch correction, de-ess, EQ, dynamics, reverb/delay.",
        "license": "AGPL-3.0",
        "version": "1.3.11",
        "kind": "zip",
        "url": "https://github.com/aloomens/open-vocal-studio/releases/download/v1.3.11/OpenVocalStudio-1.3.11-win64.zip",
        "size": 22477145,
        "sha256": "e28b47de9b70fd4b6e2fe0d48ff08269754b95d0f6372607f4f7d1a6327365a3",
        "bundles": ["Open Vocal Studio.vst3"],
        "homepage": "https://github.com/aloomens/open-vocal-studio",
        "repo": "aloomens/open-vocal-studio",
    },
    {
        "id": "dragonfly-reverb",
        "name": "Dragonfly Reverb",
        "description": "Four algorithmic reverbs (hall, room, plate, early reflections), low CPU.",
        "license": "GPL-3.0",
        "version": "3.2.10",
        "kind": "zip",
        "url": "https://github.com/michaelwillis/dragonfly-reverb/releases/download/3.2.10/dragonfly-reverb-3.2.10-win64.zip",
        "size": 22447365,
        "sha256": "ca5f35f9dcd9a33f06490d3c92f04061a1a798cb81257d5ca5851bdda0824c66",
        "bundles": [
            "DragonflyEarlyReflections.vst3",
            "DragonflyHallReverb.vst3",
            "DragonflyPlateReverb.vst3",
            "DragonflyRoomReverb.vst3",
        ],
        "homepage": "https://github.com/michaelwillis/dragonfly-reverb",
        "repo": "michaelwillis/dragonfly-reverb",
    },
    {
        "id": "chow-tape-model",
        "name": "CHOW Tape Model",
        "description": "Reel-to-reel tape warmth and saturation. Ships only as an installer: it is downloaded, verified, then launched for you to complete (may ask for admin; installs to Program Files).",
        "license": "GPL-3.0",
        "version": "2.11.4",
        "kind": "installer",
        "url": "https://github.com/jatinchowdhury18/AnalogTapeModel/releases/download/v2.11.4/ChowTapeModel-Win-64bit-2.11.4.exe",
        "size": 10646528,
        "sha256": "8ba6e91196067244837877d9ca4a8e4a1f5bfad60cf33fa699c8a5b41f1211bf",
        "bundles": ["CHOWTapeModel.vst3"],
        "homepage": "https://github.com/jatinchowdhury18/AnalogTapeModel",
        "repo": "jatinchowdhury18/AnalogTapeModel",
    },
    {
        "id": "airwindows-consolidated",
        "name": "Airwindows Consolidated",
        "description": "Hundreds of Airwindows effects (tape, consoles, compressors, EQs, reverbs) in one plugin. MIT code; combined plugin build includes GPLv3 dependencies.",
        "license": "MIT (GPLv3 deps)",
        "version": "2026-12-23-3117e4a",
        "kind": "zip",
        "url": "https://github.com/baconpaul/airwin2rack/releases/download/DAWPlugin/AirwindowsConsolidated-2026-12-23-3117e4a-Windows.zip",
        "size": 14074986,
        "sha256": "9c28c18d97717451accae809473beee02a2eb105e2bf143c0127579df53e8d50",
        "bundles": ["Airwindows Consolidated.vst3"],
        "homepage": "https://github.com/baconpaul/airwin2rack",
        "repo": "baconpaul/airwin2rack",
    },
    {
        "id": "open-auto-pitch",
        "name": "Open Auto Pitch",
        "description": "Autotune from gentle correction to hard robotic snap, formants kept.",
        "license": "GPL-3.0",
        "version": "0.6.0",
        "kind": "zip",
        "url": "https://github.com/hamelatoire-plugins/open-auto-pitch/releases/download/v0.6.0/open-auto-pitch-plugins-windows.zip",
        "size": 9869414,
        "sha256": "4d7e1ded920fc75f6d0e7f87459a402299960fa93f7ca0526b5760407eaf0e14",
        "bundles": ["AutoPitch.vst3"],
        "homepage": "https://github.com/hamelatoire-plugins/open-auto-pitch",
        "repo": "hamelatoire-plugins/open-auto-pitch",
    },
]
_BY_ID = {entry["id"]: entry for entry in CATALOG}


class VstPackError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code, self.status = code, status


def entry_or_404(plugin_id: str) -> dict[str, Any]:
    entry = _BY_ID.get(plugin_id)
    if entry is None:
        raise VstPackError("unknown_plugin", f"Unknown pack plugin: {plugin_id}", 404)
    return entry


def user_vst3_dir() -> Path:
    """Per-user VST3 folder (no admin); also scanned by plugin discovery."""
    local = os.environ.get("LOCALAPPDATA")
    if sys.platform.startswith("win") and local:
        return Path(local) / "Programs" / "Common" / "VST3"
    return Path.home() / ".vst3"


def _manifest_path() -> Path:
    from vcclient.voice_changer import voice_changer_const

    return Path(voice_changer_const.ConfigFile).with_name("vst_pack.json")


def _load_manifest() -> dict[str, Any]:
    try:
        data = json.loads(_manifest_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_manifest(data: dict[str, Any]) -> None:
    path = _manifest_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def installed_paths(entry: dict[str, Any], *, search_dirs: list[Path] | None = None) -> list[Path]:
    """Bundle paths present on disk (manifest first, then discovery dirs)."""
    found: list[Path] = []
    record = _load_manifest().get(entry["id"], {})
    for raw in record.get("paths", []) if isinstance(record, dict) else []:
        if Path(raw).exists():
            found.append(Path(raw))
    if found:
        return found
    if search_dirs is None:
        from vcclient.domain.engines import default_plugin_dirs

        search_dirs = [user_vst3_dir(), *default_plugin_dirs()]
    for root in search_dirs:
        if not root.is_dir():
            continue
        for bundle in entry["bundles"]:
            for hit in root.rglob(bundle):
                found.append(hit)
    return found


def pack_status(*, search_dirs: list[Path] | None = None) -> dict[str, Any]:
    manifest = _load_manifest()
    plugins = []
    for entry in CATALOG:
        paths = installed_paths(entry, search_dirs=search_dirs)
        record = manifest.get(entry["id"], {})
        plugins.append(
            {
                **{k: entry[k] for k in ("id", "name", "description", "license", "version", "kind", "size", "homepage")},
                "installed": bool(paths),
                "installed_version": record.get("version") if isinstance(record, dict) else None,
                "paths": [str(p) for p in paths],
                "managed": bool(isinstance(record, dict) and record.get("paths")),
            }
        )
    return {"plugins": plugins, "install_dir": str(user_vst3_dir())}


def _validate_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "") not in ALLOWED_HOSTS:
        raise VstPackError("blocked_host", f"Download host not allowed: {parsed.hostname}", 403)
    return url


def download(url: str, dest: Path, *, progress: Callable[[int, int | None], None] | None = None) -> tuple[int, str]:
    current = _validate_url(url)
    for _ in range(6):
        try:
            response = requests.get(
                current, headers={"User-Agent": USER_AGENT}, timeout=60, stream=True, allow_redirects=False
            )
        except Exception as exc:
            raise VstPackError("download_failed", f"Download failed: {exc}", 502) from exc
        with response:
            if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                current = _validate_url(urllib.parse.urljoin(current, response.headers["Location"]))
                continue
            if response.status_code != 200:
                raise VstPackError("download_failed", f"Download failed with HTTP {response.status_code}.", 502)
            total = response.headers.get("Content-Length")
            total = int(total) if total and total.isdigit() else None
            if total is not None and total > MAX_DOWNLOAD_BYTES:
                raise VstPackError("too_large", "Download exceeds the size limit.", 413)
            digest, written = hashlib.sha256(), 0
            with dest.open("wb") as out:
                for chunk in response.iter_content(1024 * 1024):
                    written += len(chunk)
                    if written > MAX_DOWNLOAD_BYTES:
                        raise VstPackError("too_large", "Download exceeds the size limit.", 413)
                    digest.update(chunk)
                    out.write(chunk)
                    if progress:
                        progress(written, total)
            return written, digest.hexdigest()
    raise VstPackError("download_failed", "Too many redirects while downloading.", 502)


def extract_vst3_bundles(archive: Path, dest_dir: Path) -> list[Path]:
    """Copy only top-level .vst3 bundles out of a zip; traversal-proof."""
    try:
        zf = zipfile.ZipFile(archive)
    except zipfile.BadZipFile as exc:
        raise VstPackError("invalid_archive", "Downloaded file is not a valid zip archive.") from exc
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > MAX_ZIP_UNCOMPRESSED:
            raise VstPackError("invalid_archive", "Archive exceeds entry/size limits.", 413)
        bundles: dict[str, list[zipfile.ZipInfo]] = {}
        for info in infos:
            parts = PurePosixPath(info.filename.replace("\\", "/")).parts
            if ".." in parts or PurePosixPath(info.filename).is_absolute():
                raise VstPackError("invalid_archive", "Archive contains unsafe paths.")
            for idx, part in enumerate(parts):
                if part.lower().endswith(".vst3") and idx == len(parts) - 1 and not info.is_dir():
                    # Single-file bundle (some plugins ship a bare .vst3 file).
                    bundles.setdefault(part, []).append(info)
                elif part.lower().endswith(".vst3") and idx < len(parts) - 1:
                    bundles.setdefault(part, []).append(info)
                    break
        if not bundles:
            raise VstPackError("invalid_archive", "Archive contains no .vst3 bundle.")
        dest_dir.mkdir(parents=True, exist_ok=True)
        installed: list[Path] = []
        for bundle_name, members in sorted(bundles.items()):
            target_root = dest_dir / bundle_name
            staging = dest_dir / f".staging-{bundle_name}"
            shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(parents=True)
            try:
                for info in members:
                    parts = PurePosixPath(info.filename.replace("\\", "/")).parts
                    start = next(i for i, p in enumerate(parts) if p.lower().endswith(".vst3"))
                    rel = parts[start + 1 :]
                    if not rel:  # bare .vst3 file bundle
                        with zf.open(info) as src, (staging / "bundle.bin").open("wb") as out:
                            shutil.copyfileobj(src, out)
                        continue
                    target = staging.joinpath(*rel)
                    if info.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as src, target.open("wb") as out:
                        shutil.copyfileobj(src, out)
                bare = staging / "bundle.bin"
                if bare.exists() and len(members) == 1:
                    if target_root.is_dir():
                        shutil.rmtree(target_root)
                    bare.replace(target_root)
                    staging.rmdir()
                else:
                    if target_root.is_dir():
                        shutil.rmtree(target_root)
                    elif target_root.exists():
                        target_root.unlink()
                    staging.replace(target_root)
                installed.append(target_root)
            except Exception:
                shutil.rmtree(staging, ignore_errors=True)
                raise
        return installed


def install_plugin(
    plugin_id: str,
    *,
    dest_dir: Path | None = None,
    downloader: Callable[..., tuple[int, str]] | None = None,
    launcher: Callable[[Path], None] | None = None,
    progress: Callable[[int, int | None], None] | None = None,
) -> dict[str, Any]:
    entry = entry_or_404(plugin_id)
    dest_dir = dest_dir or user_vst3_dir()
    with tempfile.TemporaryDirectory(prefix="vcforge-vstpack-") as tmp:
        archive = Path(tmp) / Path(urllib.parse.urlparse(entry["url"]).path).name
        size, sha256 = (downloader or download)(entry["url"], archive, progress=progress)
        if sha256 != entry["sha256"]:
            raise VstPackError(
                "hash_mismatch",
                f"SHA-256 mismatch for {entry['name']} (expected {entry['sha256'][:12]}…, got {sha256[:12]}…). "
                "Nothing was installed.",
                502,
            )
        if entry["kind"] == "installer":
            keep = Path(tempfile.gettempdir()) / archive.name
            shutil.copyfile(archive, keep)
            (launcher or _launch_installer)(keep)
            logger.info("launched installer for %s from %s", entry["id"], keep)
            return {
                "status": "installer_launched",
                "id": entry["id"],
                "message": f"{entry['name']} installer launched — complete it, then refresh the plugin list.",
                "sha256": sha256,
                "bytes": size,
            }
        paths = extract_vst3_bundles(archive, dest_dir)
    manifest = _load_manifest()
    manifest[entry["id"]] = {
        "version": entry["version"],
        "paths": [str(p) for p in paths],
        "sha256": sha256,
        "installed_at": datetime.now(UTC).isoformat(),
    }
    _save_manifest(manifest)
    logger.info("installed vst pack plugin %s (%s bundles)", entry["id"], len(paths))
    return {
        "status": "installed",
        "id": entry["id"],
        "version": entry["version"],
        "paths": [str(p) for p in paths],
        "sha256": sha256,
        "bytes": size,
    }


def _launch_installer(path: Path) -> None:
    if sys.platform.startswith("win"):
        os.startfile(path)  # noqa: S606 - user-initiated, hash-verified installer
    else:
        subprocess.Popen([str(path)])  # noqa: S603


def uninstall_plugin(plugin_id: str) -> dict[str, Any]:
    entry = entry_or_404(plugin_id)
    manifest = _load_manifest()
    record = manifest.pop(entry["id"], None)
    removed: list[str] = []
    if isinstance(record, dict):
        root = user_vst3_dir().resolve()
        for raw in record.get("paths", []):
            path = Path(raw)
            # Only ever remove what we installed into the per-user folder.
            if path.exists() and root in path.resolve().parents:
                shutil.rmtree(path) if path.is_dir() else path.unlink()
                removed.append(str(path))
        _save_manifest(manifest)
    if not removed:
        raise VstPackError(
            "not_managed",
            f"{entry['name']} was not installed by the pack into the per-user folder; "
            "remove it manually from its plugin folder.",
            409,
        )
    return {"status": "uninstalled", "id": entry["id"], "removed": removed}


def check_updates(*, fetcher: Callable[[str], dict] | None = None) -> dict[str, Any]:
    """Compare pinned versions with each repo's latest GitHub release tag."""
    results = []
    for entry in CATALOG:
        latest = None
        try:
            if fetcher:
                data = fetcher(entry["repo"])
            else:
                resp = requests.get(
                    f"https://api.github.com/repos/{entry['repo']}/releases/latest",
                    headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"},
                    timeout=15,
                )
                resp.raise_for_status()
                data = resp.json()
            latest = str(data.get("tag_name") or "").lstrip("v") or None
        except Exception as exc:
            logger.warning("vst pack update check failed for %s: %s", entry["id"], exc)
        results.append(
            {
                "id": entry["id"],
                "pinned_version": entry["version"],
                "latest_version": latest,
                "update_available": bool(latest and latest != entry["version"].lstrip("v")),
            }
        )
    return {"plugins": results}
