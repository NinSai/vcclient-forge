"""VB-CABLE one-click setup: detection, hash gate, extraction, launch, tone."""

from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path

import pytest

from vcclient.domain import vbcable


def _device(index: int, name: str, kind: str | None = None) -> dict:
    return {"index": index, "name": name, "virtual_mic_kind": kind}


def test_detection_installed_pair():
    inputs = [_device(1, "Microphone"), _device(2, "CABLE Output (VB-Audio Virtual Cable)", "vb-cable")]
    outputs = [_device(3, "Headphones"), _device(4, "CABLE Input (VB-Audio Virtual Cable)", "vb-cable")]
    result = vbcable.cable_devices(inputs, outputs)
    assert result["installed"] is True
    assert result["cable_input"]["index"] == 4
    assert result["cable_output"]["index"] == 2
    assert result["cable_mic_name"] == "CABLE Output"


def test_detection_missing_and_voicemeeter():
    assert vbcable.cable_devices([], [])["installed"] is False
    outputs = [_device(5, "Voicemeeter Input (VB-Audio Voicemeeter VAIO)", "voicemeeter")]
    result = vbcable.cable_devices([], outputs)
    assert result["installed"] is True
    assert result["cable_mic_name"] == "Voicemeeter Output"


def _make_pack(tmp_path: Path) -> tuple[Path, str]:
    archive = tmp_path / "pack.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("VBCABLE_Setup_x64.exe", b"fake-setup")
        zf.writestr("VBCABLE_Setup.exe", b"fake-setup32")
        zf.writestr("readme.txt", "hi")
    return archive, hashlib.sha256(archive.read_bytes()).hexdigest()


def test_extract_package_picks_setup(tmp_path):
    archive, _sha = _make_pack(tmp_path)
    setup = vbcable.extract_package(archive, tmp_path / "out")
    assert setup.name.startswith("VBCABLE_Setup")
    assert setup.exists()


def test_extract_rejects_traversal(tmp_path):
    archive = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../evil.exe", b"x")
        zf.writestr("VBCABLE_Setup_x64.exe", b"x")
    with pytest.raises(vbcable.VbCableError):
        vbcable.extract_package(archive, tmp_path / "out")


def test_fetch_and_launch_hash_gate(tmp_path, monkeypatch):
    archive, sha = _make_pack(tmp_path)
    monkeypatch.setitem(vbcable.PACKAGE, "sha256", sha)
    launched: list[Path] = []

    def fake_download(url, dest, progress=None):
        dest.write_bytes(archive.read_bytes())
        return dest.stat().st_size, sha

    info = vbcable.fetch_and_launch(
        downloader=fake_download, launcher=launched.append, work_dir=tmp_path / "work"
    )
    assert launched and launched[0].name.startswith("VBCABLE_Setup")
    assert info["sha256"] == sha


def test_fetch_and_launch_hash_mismatch_launches_nothing(tmp_path):
    launched: list[Path] = []

    def fake_download(url, dest, progress=None):
        dest.write_bytes(b"tampered")
        return 8, hashlib.sha256(b"tampered").hexdigest()

    with pytest.raises(vbcable.VbCableError) as exc:
        vbcable.fetch_and_launch(downloader=fake_download, launcher=launched.append, work_dir=tmp_path / "work")
    assert exc.value.code == "hash_mismatch"
    assert launched == []


def test_download_host_allowlist():
    with pytest.raises(vbcable.VbCableError):
        vbcable._validate_url("https://evil.example.com/VBCABLE.zip")
    assert vbcable._validate_url(vbcable.PACKAGE["url"]) == vbcable.PACKAGE["url"]


def test_tone_rms_dbfs():
    assert vbcable.tone_rms_dbfs([0.0] * 100) == -120.0
    assert -13.0 < vbcable.tone_rms_dbfs([0.25, -0.25] * 100) < -11.0


def test_pending_sidecar_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(vbcable, "_sidecar_path", lambda: tmp_path / "vbcable_setup.json")
    assert vbcable.load_pending() is None
    vbcable.save_pending("installer_launched", setup_path="x")
    assert vbcable.load_pending()["stage"] == "installer_launched"
    vbcable.clear_pending()
    assert vbcable.load_pending() is None
