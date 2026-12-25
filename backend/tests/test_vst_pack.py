"""Curated VST3 pack installer: mocked downloads, hash/extract/install."""

from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path

import pytest

from vcclient.domain import vst_pack


def _zip_bytes(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _isolated_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(vst_pack, "_manifest_path", lambda: tmp_path / "vst_pack.json")


def test_catalog_pinned_and_licensed():
    assert {e["id"] for e in vst_pack.CATALOG} == {
        "open-vocal-studio",
        "dragonfly-reverb",
        "chow-tape-model",
        "airwindows-consolidated",
        "open-auto-pitch",
    }
    for entry in vst_pack.CATALOG:
        assert len(entry["sha256"]) == 64
        assert entry["url"].startswith("https://github.com/")
        assert entry["license"] and entry["version"] and entry["size"] > 0


def test_extract_bundles_only(tmp_path):
    archive = tmp_path / "pack.zip"
    archive.write_bytes(
        _zip_bytes(
            {
                "nested/Plug.vst3/Contents/x86_64-win/Plug.vst3": b"dll",
                "nested/Plug.vst3/Contents/Resources/moduleinfo.json": b"{}",
                "nested/evil.exe": b"nope",
                "Other.clap": b"nope",
            }
        )
    )
    installed = vst_pack.extract_vst3_bundles(archive, tmp_path / "vst3")
    assert [p.name for p in installed] == ["Plug.vst3"]
    assert (tmp_path / "vst3/Plug.vst3/Contents/x86_64-win/Plug.vst3").read_bytes() == b"dll"
    assert not (tmp_path / "vst3/evil.exe").exists()


def test_extract_rejects_traversal(tmp_path):
    archive = tmp_path / "bad.zip"
    archive.write_bytes(_zip_bytes({"../Plug.vst3/Contents/x86_64-win/Plug.vst3": b"x"}))
    with pytest.raises(vst_pack.VstPackError):
        vst_pack.extract_vst3_bundles(archive, tmp_path / "vst3")


def test_install_zip_hash_verified_and_detected(tmp_path, monkeypatch):
    payload = _zip_bytes({"AutoPitch.vst3/Contents/x86_64-win/AutoPitch.vst3": b"dll"})
    entry = vst_pack.entry_or_404("open-auto-pitch")
    monkeypatch.setitem(entry, "sha256", hashlib.sha256(payload).hexdigest())

    def fake_download(url, dest, progress=None):
        dest.write_bytes(payload)
        if progress:
            progress(len(payload), len(payload))
        return len(payload), hashlib.sha256(payload).hexdigest()

    dest = tmp_path / "vst3"
    result = vst_pack.install_plugin("open-auto-pitch", dest_dir=dest, downloader=fake_download)
    assert result["status"] == "installed"
    assert (dest / "AutoPitch.vst3").is_dir()
    status = vst_pack.pack_status(search_dirs=[dest])
    plugin = next(p for p in status["plugins"] if p["id"] == "open-auto-pitch")
    assert plugin["installed"] and plugin["managed"]


def test_install_hash_mismatch_installs_nothing(tmp_path):
    def fake_download(url, dest, progress=None):
        dest.write_bytes(b"tampered")
        return 8, hashlib.sha256(b"tampered").hexdigest()

    with pytest.raises(vst_pack.VstPackError) as exc:
        vst_pack.install_plugin("dragonfly-reverb", dest_dir=tmp_path / "vst3", downloader=fake_download)
    assert exc.value.code == "hash_mismatch"
    assert not (tmp_path / "vst3").exists()


def test_installer_launched_not_silent(tmp_path, monkeypatch):
    payload = b"MZ-fake-installer"
    entry = vst_pack.entry_or_404("chow-tape-model")
    monkeypatch.setitem(entry, "sha256", hashlib.sha256(payload).hexdigest())
    launched: list[Path] = []

    def fake_download(url, dest, progress=None):
        dest.write_bytes(payload)
        return len(payload), hashlib.sha256(payload).hexdigest()

    result = vst_pack.install_plugin(
        "chow-tape-model", downloader=fake_download, launcher=launched.append
    )
    assert result["status"] == "installer_launched"
    assert launched and launched[0].suffix == ".exe"


def test_uninstall_only_managed(tmp_path, monkeypatch):
    dest = tmp_path / "vst3"
    bundle = dest / "AutoPitch.vst3"
    bundle.mkdir(parents=True)
    monkeypatch.setattr(vst_pack, "user_vst3_dir", lambda: dest)
    vst_pack._save_manifest({"open-auto-pitch": {"version": "0.6.0", "paths": [str(bundle)]}})
    result = vst_pack.uninstall_plugin("open-auto-pitch")
    assert result["status"] == "uninstalled" and not bundle.exists()
    with pytest.raises(vst_pack.VstPackError):
        vst_pack.uninstall_plugin("open-auto-pitch")


def test_check_updates_mocked():
    result = vst_pack.check_updates(fetcher=lambda repo: {"tag_name": "v99.0.0"})
    assert all(p["update_available"] for p in result["plugins"])
    result = vst_pack.check_updates(fetcher=lambda repo: (_ for _ in ()).throw(RuntimeError("offline")))
    assert all(p["latest_version"] is None for p in result["plugins"])
