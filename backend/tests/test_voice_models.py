"""voice-models.com parser + install flow (mocked download, no network)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from vcclient.domain import voice_models as vm

FIXTURE = Path(__file__).parent / "fixtures" / "voice_models_search.json"


def test_parser_on_fixture() -> None:
    payload = json.loads(FIXTURE.read_text())
    result = vm.search_voice_models("mario", 1, fetcher=lambda q, p: payload)
    assert len(result.results) == 2
    first = result.results[0]
    assert "Mario" in first.name
    assert first.host == "huggingface"
    assert first.download_url.startswith("https://huggingface.co/")
    assert first.page_url and first.page_url.startswith("https://voice-models.com/model/")
    assert first.creator
    assert result.has_next and result.max_page >= 3


def test_drive_row_parses_as_drive() -> None:
    table = (
        "<tr><td><a href='/model/x' class='fs-5'>Test Voice [RVC v2]</a>"
        "<a href='/creator/bob' class='badge'>bob</a>"
        "<button class='copy-btn' data-clipboard-text='https://drive.google.com/file/d/abc/view'></button>"
        "</td></tr>"
    )
    cards = vm.parse_table(table)
    assert len(cards) == 1 and cards[0].host == "drive" and cards[0].creator == "bob"


def test_rights_gate_and_drive_fallback() -> None:
    with pytest.raises(vm.VoiceModelsError) as exc:
        vm.install_voice_model(
            download_url="https://huggingface.co/a/b/resolve/main/m.zip",
            name="x",
            rights_confirmed=False,
        )
    assert exc.value.code == "rights_not_confirmed"
    result = vm.install_voice_model(
        download_url="https://drive.google.com/file/d/abc/view",
        name="x",
        rights_confirmed=True,
    )
    assert result == {"status": "browser_required", "url": "https://drive.google.com/file/d/abc/view", "host": "drive"}


@pytest.mark.parametrize(
    "url",
    [
        "http://huggingface.co/a/b.zip",
        "https://evil.example.com/m.zip",
        "https://127.0.0.1/m.zip",
        "https://192.168.1.5/m.zip",
        "https://user:pass@huggingface.co/m.zip",
    ],
)
def test_ssrf_host_block(url: str) -> None:
    with pytest.raises(vm.VoiceModelsError) as exc:
        vm.validate_download_url(url)
    assert exc.value.code == "blocked_host"


def _make_zip(path: Path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def test_install_flow_mocked(tmp_path: Path) -> None:
    archive = tmp_path / "voice.zip"
    _make_zip(archive, {"voice.pth": b"weights", "voice.index": b"idx", "readme.txt": b"hi", "icon.png": b"png"})
    created: dict = {}

    def fake_download(url, dest, progress=None):  # noqa: ANN001, ANN202
        dest.write_bytes(archive.read_bytes())
        return dest.stat().st_size, "deadbeef"

    def fake_create(**kwargs):  # noqa: ANN003, ANN202
        created.update(kwargs)
        assert kwargs["model_path"].name == "voice.pth"
        assert kwargs["index_path"].name == "voice.index"
        return SimpleNamespace(id="model-1"), "etag"

    result = vm.install_voice_model(
        download_url="https://huggingface.co/a/b/resolve/main/voice.zip",
        name="Test Voice",
        rights_confirmed=True,
        page_url="https://voice-models.com/model/x",
        tags=["rvc v2"],
        downloader=fake_download,
        create_model_fn=fake_create,
    )
    assert result["status"] == "installed" and result["model_id"] == "model-1"
    assert result["provenance"]["sha256"] == "deadbeef"
    assert result["provenance"]["page_url"] == "https://voice-models.com/model/x"


def test_traversal_and_oversize_rejected(tmp_path: Path) -> None:
    evil = tmp_path / "evil.zip"
    _make_zip(evil, {"../voice.pth": b"x"})
    with pytest.raises(vm.VoiceModelsError):
        vm.safe_extract_model(evil, tmp_path / "out")
    assert not (tmp_path / "voice.pth").exists()

    no_model = tmp_path / "none.zip"
    _make_zip(no_model, {"readme.txt": b"x"})
    with pytest.raises(vm.VoiceModelsError) as exc:
        vm.safe_extract_model(no_model, tmp_path / "out2")
    assert exc.value.code == "invalid_archive"


def test_browse_modes() -> None:
    payload = json.loads(FIXTURE.read_text())
    seen: list[tuple[str, int]] = []

    def fetcher(q: str, p: int) -> dict:
        seen.append((q, p))
        return payload

    new = vm.search_voice_models("ignored", 2, mode="new", fetcher=fetcher)
    assert new.mode == "new" and seen == [("", 2)]
    top = vm.search_voice_models("", 5, mode="top", fetcher=fetcher)
    assert top.mode == "top" and top.page == 1
    with pytest.raises(vm.VoiceModelsError):
        vm.search_voice_models("", 1, mode="bogus", fetcher=fetcher)


def test_preview_url_from_sample_button() -> None:
    payload = json.loads(FIXTURE.read_text())
    result = vm.search_voice_models("mario", 1, fetcher=lambda q, p: payload)
    assert result.results[0].preview_url is not None
    assert result.results[0].preview_url.startswith(
        "https://s3.us-west-000.backblazeb2.com/bbvoe3/samples2/"
    ) and result.results[0].preview_url.endswith(".mp3")
    no_sample = vm.parse_table(
        "<tr><td><a href='/model/x' class='fs-5'>V</a>"
        "<button class='copy-btn' data-clipboard-text='https://huggingface.co/a/b.zip'></button></td></tr>"
    )
    assert no_sample[0].preview_url is None
