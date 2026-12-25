"""One-click VB-CABLE setup: download, verify, launch installer, detect.

VB-CABLE (VB-Audio) is donationware: free for end users, donations welcome.
We never bundle or redistribute the driver; on explicit user request we
download the pinned official package from download.vb-audio.com, verify its
SHA-256, extract it, and launch the official setup program visibly (UAC
admin prompt expected). The user clicks "Install Driver" themselves and
reboots if Windows asks. Nothing is installed silently.
"""

from __future__ import annotations

import hashlib
import json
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

from vcclient.domain.wizard_routing import cable_mic_name, detect_virtual_cable
from vcclient.logger import logger

PACKAGE = {
    "name": "VB-CABLE",
    "version": "Driver Pack 46",
    "url": "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack46.zip",
    "homepage": "https://vb-audio.com/Cable/",
    "license": "Donationware (free for end users; donations welcome at vb-audio.com)",
    "size": 1324680,
    "sha256": "bc44e8974191a5a2427d6c979e2dab08dbb09925f3f435dfa2f0ba3e45b6eb90",
    "setup_x64": "VBCABLE_Setup_x64.exe",
    "setup_x86": "VBCABLE_Setup.exe",
}
ALLOWED_HOSTS = {"download.vb-audio.com", "vb-audio.com"}
MAX_DOWNLOAD_BYTES = 16 * 1024 * 1024
MAX_ZIP_ENTRIES = 200
MAX_ZIP_UNCOMPRESSED = 64 * 1024 * 1024
USER_AGENT = "VCClient-Forge/2.0 (vb-cable setup)"


class VbCableError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code, self.status = code, status


def is_windows() -> bool:
    return sys.platform.startswith("win")


def cable_devices(inputs: list[dict], outputs: list[dict]) -> dict[str, Any]:
    """Detection summary from device dicts (AudioDevice dump shape)."""
    cable_out = detect_virtual_cable(outputs)  # playback side we send into
    cable_in = next(
        (d for d in inputs if "cable output" in str(d.get("name") or "").lower()),
        next((d for d in inputs if "voicemeeter" in str(d.get("name") or "").lower() and "output" in str(d.get("name") or "").lower()), None),
    )
    return {
        "installed": cable_out is not None,
        "cable_input": cable_out,  # device VCClient outputs to ("CABLE Input")
        "cable_output": cable_in,  # device other apps pick as mic ("CABLE Output")
        "cable_mic_name": cable_mic_name(cable_out),
        "kind": (cable_out or {}).get("virtual_mic_kind"),
    }


def _validate_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "") not in ALLOWED_HOSTS:
        raise VbCableError("blocked_host", f"Download host not allowed: {parsed.hostname}", 403)
    return url


def download(url: str, dest: Path, *, progress: Callable[[int, int | None], None] | None = None) -> tuple[int, str]:
    current = _validate_url(url)
    for _ in range(6):
        try:
            response = requests.get(
                current, headers={"User-Agent": USER_AGENT}, timeout=60, stream=True, allow_redirects=False
            )
        except Exception as exc:
            raise VbCableError("download_failed", f"Download from vb-audio.com failed: {exc}", 502) from exc
        with response:
            if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                current = _validate_url(urllib.parse.urljoin(current, response.headers["Location"]))
                continue
            if response.status_code != 200:
                raise VbCableError("download_failed", f"Download failed with HTTP {response.status_code}.", 502)
            total = response.headers.get("Content-Length")
            total = int(total) if total and total.isdigit() else None
            if total is not None and total > MAX_DOWNLOAD_BYTES:
                raise VbCableError("too_large", "Download exceeds the size limit.", 413)
            digest, written = hashlib.sha256(), 0
            with dest.open("wb") as out:
                for chunk in response.iter_content(256 * 1024):
                    written += len(chunk)
                    if written > MAX_DOWNLOAD_BYTES:
                        raise VbCableError("too_large", "Download exceeds the size limit.", 413)
                    digest.update(chunk)
                    out.write(chunk)
                    if progress:
                        progress(written, total)
            return written, digest.hexdigest()
    raise VbCableError("download_failed", "Too many redirects while downloading.", 502)


def extract_package(archive: Path, dest_dir: Path) -> Path:
    """Safely extract the driver pack; return the setup exe for this arch."""
    try:
        zf = zipfile.ZipFile(archive)
    except zipfile.BadZipFile as exc:
        raise VbCableError("invalid_archive", "Downloaded file is not a valid zip archive.") from exc
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > MAX_ZIP_UNCOMPRESSED:
            raise VbCableError("invalid_archive", "Archive exceeds entry/size limits.", 413)
        dest_dir.mkdir(parents=True, exist_ok=True)
        for info in infos:
            parts = PurePosixPath(info.filename.replace("\\", "/")).parts
            if ".." in parts or PurePosixPath(info.filename).is_absolute():
                raise VbCableError("invalid_archive", "Archive contains unsafe paths.")
            if info.is_dir() or not parts:
                continue
            target = dest_dir.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
    setup_name = PACKAGE["setup_x64"] if sys.maxsize > 2**32 else PACKAGE["setup_x86"]
    setup = dest_dir / setup_name
    if not setup.exists():
        raise VbCableError("invalid_archive", f"Package does not contain {setup_name}.")
    return setup


def launch_installer(setup: Path) -> None:
    """Launch the official setup visibly, requesting admin via UAC (runas).

    Never silent: no install switches are passed; the user clicks
    "Install Driver" in VB-Audio's own window.
    """
    if is_windows():
        import ctypes

        # ShellExecuteW with "runas" shows the UAC prompt; >32 means success.
        result = ctypes.windll.shell32.ShellExecuteW(None, "runas", str(setup), None, str(setup.parent), 1)
        if result <= 32:
            if result == 1223:  # ERROR_CANCELLED: user declined UAC
                raise VbCableError("cancelled", "Admin prompt was cancelled; driver not installed.", 409)
            raise VbCableError("launch_failed", f"Could not launch the VB-CABLE setup (code {result}).", 502)
    else:
        subprocess.Popen([str(setup)])  # noqa: S603 - tests / non-Windows stub


def fetch_and_launch(
    *,
    downloader: Callable[..., tuple[int, str]] | None = None,
    launcher: Callable[[Path], None] | None = None,
    progress: Callable[[int, int | None], None] | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Download (hash-verified), extract, launch setup. Returns launch info."""
    work_dir = work_dir or Path(tempfile.gettempdir()) / "vcforge-vbcable"
    work_dir.mkdir(parents=True, exist_ok=True)
    archive = work_dir / Path(urllib.parse.urlparse(PACKAGE["url"]).path).name
    size, sha256 = (downloader or download)(PACKAGE["url"], archive, progress=progress)
    if sha256 != PACKAGE["sha256"]:
        raise VbCableError(
            "hash_mismatch",
            f"SHA-256 mismatch for VB-CABLE package (expected {PACKAGE['sha256'][:12]}…, "
            f"got {sha256[:12]}…). Nothing was launched. VB-Audio may have updated the "
            "package; download it manually from vb-audio.com/Cable.",
            502,
        )
    setup = extract_package(archive, work_dir / "pack")
    (launcher or launch_installer)(setup)
    logger.info("launched VB-CABLE setup from %s", setup)
    return {"setup_path": str(setup), "bytes": size, "sha256": sha256, "launched_at": datetime.now(UTC).isoformat()}


# --- pending-install sidecar (survives the reboot VB-CABLE may require) ---
def _sidecar_path() -> Path:
    from vcclient.voice_changer import voice_changer_const

    return Path(voice_changer_const.ConfigFile).with_name("vbcable_setup.json")


def load_pending() -> dict[str, Any] | None:
    try:
        data = json.loads(_sidecar_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("stage") else None
    except Exception:
        return None


def save_pending(stage: str, **extra: Any) -> dict[str, Any]:
    record = {"stage": stage, "updated_at": datetime.now(UTC).isoformat(), **extra}
    path = _sidecar_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
    tmp.replace(path)
    return record


def clear_pending() -> None:
    _sidecar_path().unlink(missing_ok=True)


# --- test-tone verification ---------------------------------------------
def tone_rms_dbfs(samples: Any) -> float:
    """RMS level in dBFS of a float sample array (numpy or sequence)."""
    import math

    try:
        import numpy as np

        arr = np.asarray(samples, dtype="float64").ravel()
        rms = float(np.sqrt(np.mean(arr**2))) if arr.size else 0.0
    except Exception:
        values = [float(v) for v in samples]  # type: ignore[union-attr]
        rms = math.sqrt(sum(v * v for v in values) / len(values)) if values else 0.0
    return 20 * math.log10(rms) if rms > 0 else -120.0


def verify_cable(cable_input_index: int, cable_output_index: int, *, sample_rate: int = 48000) -> dict[str, Any]:
    """Play a short tone into CABLE Input, record CABLE Output, measure level.

    Runs on the dedicated audio-device thread (PortAudio invariant). Caller
    must ensure conversion is stopped.
    """
    import numpy as np
    import sounddevice as sd

    from vcclient.voice_changer.audio_device_manager import run_on_audio_device_thread

    seconds, freq, amplitude = 0.8, 880.0, 0.25
    t = np.arange(int(sample_rate * seconds), dtype="float32") / sample_rate
    tone = (amplitude * np.sin(2 * np.pi * freq * t)).astype("float32")
    # Fade edges to avoid clicks; stereo because cables are stereo devices.
    fade = int(sample_rate * 0.02)
    tone[:fade] *= np.linspace(0, 1, fade, dtype="float32")
    tone[-fade:] *= np.linspace(1, 0, fade, dtype="float32")
    stereo = np.column_stack([tone, tone])

    def _run() -> Any:
        return sd.playrec(
            stereo,
            samplerate=sample_rate,
            input_device=cable_output_index,
            output_device=cable_input_index,
            channels=2,
            dtype="float32",
            blocking=True,
        )

    recorded = run_on_audio_device_thread(_run)
    level = tone_rms_dbfs(recorded)
    heard = level > -50.0
    return {
        "verified": heard,
        "level_dbfs": round(level, 1),
        "message": (
            f"Test tone heard on CABLE Output at {level:.1f} dBFS — the cable works."
            if heard
            else "Test tone was not heard on CABLE Output. Check Windows sound settings: "
            "CABLE Input/Output enabled, levels up, sample rate 48 kHz, then reboot if you just installed."
        ),
    }
