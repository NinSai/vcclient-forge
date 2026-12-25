"""voice-models.com search + one-click RVC model install.

The site has no public API: its catalog page POSTs to ``fetch_data.php``
(page/search) and receives JSON with an HTML table fragment + pagination.
We parse that fragment (robots.txt allows crawling), cache results for
10 minutes, rate-limit outbound requests, and only ever fetch on explicit
user action. Downloads are restricted to Hugging Face (direct files);
Google Drive links are handed back for the browser — Drive confirmation
is never bypassed. Models are user-uploaded community content: install
requires an explicit rights confirmation and records provenance.
"""

from __future__ import annotations

import hashlib
import html as _html
import ipaddress
import json
import re
import tempfile
import threading
import time
import urllib.parse
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import requests
from pydantic import BaseModel, Field

from vcclient.logger import logger

SITE = "https://voice-models.com"
SEARCH_ENDPOINT = f"{SITE}/fetch_data.php"
USER_AGENT = "VCClient-Forge/0.1 (+https://github.com/Maki-Daisuke/vcclient-forge)"
CACHE_TTL_SEC = 600.0
MIN_OUTBOUND_INTERVAL_SEC = 1.0
MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024
MAX_ZIP_ENTRIES = 200
MAX_ZIP_UNCOMPRESSED = 4 * 1024 * 1024 * 1024
ALLOWED_DOWNLOAD_HOSTS = {"huggingface.co", "cdn-lfs.huggingface.co", "drive.google.com"}
# Hugging Face redirects file downloads to regional CDN hosts such as
# us.aws.cdn.hf.co / eu.aws.cdn.hf.co; allow those suffixes.
ALLOWED_DOWNLOAD_HOST_SUFFIXES = (".cdn.hf.co", ".huggingface.co")


def _download_host_allowed(host: str) -> bool:
    return host in ALLOWED_DOWNLOAD_HOSTS or host.endswith(ALLOWED_DOWNLOAD_HOST_SUFFIXES)
_MODEL_SUFFIXES = {".pth", ".index"}
_ICON_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


class VoiceModelsError(ValueError):
    """Typed, user-friendly failure (code mirrors the API error code)."""

    def __init__(self, code: str, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class VoiceModelCard(BaseModel):
    name: str
    creator: str | None = None
    size: str | None = None
    tags: list[str] = Field(default_factory=list)
    page_url: str | None = None
    download_url: str
    host: str  # huggingface | drive | other
    preview_url: str | None = None


class SearchResult(BaseModel):
    mode: str = "search"  # search | new | top
    query: str
    page: int
    results: list[VoiceModelCard]
    has_next: bool = False
    max_page: int = 1


def host_of(url: str) -> str:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in {"huggingface.co", "cdn-lfs.huggingface.co"} or host.endswith(".cdn.hf.co"):
        return "huggingface"
    if host == "drive.google.com":
        return "drive"
    return "other"


def _strip_tags(fragment: str) -> str:
    return _html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment))).strip()


def parse_table(table_html: str) -> list[VoiceModelCard]:
    cards: list[VoiceModelCard] = []
    for row in re.findall(r"<tr>(.*?)</tr>", table_html, flags=re.S):
        copy = re.search(r"data-clipboard-text='([^']+)'", row)
        name_match = re.search(r"<a href='(/model/[^']*)'[^>]*>(.*?)</a>", row, flags=re.S)
        if not copy or not name_match:
            continue
        download_url = _html.unescape(copy.group(1))
        name = _strip_tags(name_match.group(2))
        creator_match = re.search(r"href='/creator/([^']*)'", row)
        size_match = re.search(r"badge bg-secondary[^>]*>([^<]+)</span>", row)
        tags = [t.strip().lower() for t in re.findall(r"\[([^\]]+)\]", name)]
        sample = re.search(r"data-sample-name='([^']+)'[^>]*data-sample-ready='1'", row) or re.search(
            r"data-sample-ready='1'[^>]*data-sample-name='([^']+)'", row
        )
        preview_url = (
            "https://s3.us-west-000.backblazeb2.com/bbvoe3/samples2/"
            + urllib.parse.quote(_html.unescape(sample.group(1)))
            + ".mp3"
            if sample
            else None
        )
        cards.append(
            VoiceModelCard(
                name=name,
                creator=_html.unescape(creator_match.group(1)) if creator_match else None,
                size=size_match.group(1).strip() if size_match else None,
                tags=tags,
                page_url=SITE + name_match.group(1),
                download_url=download_url,
                host=host_of(download_url),
                preview_url=preview_url,
            )
        )
    return cards


def parse_pagination(pagination_html: str, page: int) -> tuple[bool, int]:
    pages = [int(p) for p in re.findall(r"fetchData\((\d+)", pagination_html)]
    max_page = max(pages, default=page)
    return max_page > page, max_page


# --- polite fetching: cache + rate limit, user-initiated only ---------------
_cache: dict[tuple[str, int], tuple[float, SearchResult]] = {}
_cache_lock = threading.Lock()
_last_outbound = 0.0


def _read_capped(response, cap: int = 4 * 1024 * 1024) -> bytes:  # noqa: ANN001
    chunks, total = [], 0
    for chunk in response.iter_content(65536):
        total += len(chunk)
        if total > cap:
            raise VoiceModelsError("upstream_unavailable", "voice-models.com response too large.", 502)
        chunks.append(chunk)
    return b"".join(chunks)


def _fetch_search_page(query: str, page: int) -> dict:
    global _last_outbound
    with _cache_lock:
        wait = _last_outbound + MIN_OUTBOUND_INTERVAL_SEC - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_outbound = time.monotonic()
    try:
        with requests.post(
            SEARCH_ENDPOINT,
            data={"page": page, "search": query},
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout=20,
            stream=True,
        ) as response:
            response.raise_for_status()
            return json.loads(_read_capped(response))
    except Exception as exc:
        raise VoiceModelsError("upstream_unavailable", f"voice-models.com search failed: {exc}", 502) from exc


def _fetch_top_page() -> dict:
    global _last_outbound
    with _cache_lock:
        wait = _last_outbound + MIN_OUTBOUND_INTERVAL_SEC - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_outbound = time.monotonic()
    try:
        with requests.get(f"{SITE}/top", headers={"User-Agent": USER_AGENT}, timeout=20, stream=True) as response:
            response.raise_for_status()
            return {"table": _read_capped(response).decode("utf-8", "ignore"), "pagination": ""}
    except Exception as exc:
        raise VoiceModelsError("upstream_unavailable", f"voice-models.com top list failed: {exc}", 502) from exc


def search_voice_models(
    query: str,
    page: int = 1,
    *,
    mode: str = "search",
    fetcher: Callable[[str, int], dict] | None = None,
) -> SearchResult:
    if mode not in ("search", "new", "top"):
        raise VoiceModelsError("validation_error", f"Unknown browse mode: {mode}.")
    query = "" if mode != "search" else query.strip()[:100]
    page = 1 if mode == "top" else max(1, min(page, 1000))
    key = (f"{mode}:{query.lower()}", page)
    if fetcher is None:
        with _cache_lock:
            hit = _cache.get(key)
            if hit and time.monotonic() - hit[0] < CACHE_TTL_SEC:
                return hit[1]
    if fetcher is not None:
        payload = fetcher(query, page)
    elif mode == "top":
        payload = _fetch_top_page()
    else:  # search, or "new" = homepage catalog with empty search (latest first)
        payload = _fetch_search_page(query, page)
    cards = parse_table(str(payload.get("table", "")))
    has_next, max_page = parse_pagination(str(payload.get("pagination", "")), page)
    result = SearchResult(mode=mode, query=query, page=page, results=cards, has_next=has_next, max_page=max_page)
    if fetcher is None:
        with _cache_lock:
            _cache[key] = (time.monotonic(), result)
    return result


# --- download safety ----------------------------------------------------------
def validate_download_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise VoiceModelsError("blocked_host", "Only https download URLs are allowed.")
    if parsed.username or parsed.password:
        raise VoiceModelsError("blocked_host", "Download URLs with credentials are not allowed.")
    host = (parsed.hostname or "").lower()
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise VoiceModelsError("blocked_host", "Download host is a private address.")
    except ValueError:
        pass  # not an IP literal
    if not _download_host_allowed(host):
        raise VoiceModelsError(
            "blocked_host",
            f"Downloads are only allowed from Hugging Face; {host or 'that host'} is not supported for one-click install.",
        )
    return url


def download_file(
    url: str,
    dest: Path,
    *,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    progress: Callable[[int, int | None], None] | None = None,
) -> tuple[int, str]:
    """Stream-download with per-redirect host validation; returns (bytes, sha256)."""
    current = validate_download_url(url)
    for _ in range(6):
        try:
            response = requests.get(
                current,
                headers={"User-Agent": USER_AGENT},
                timeout=60,
                stream=True,
                allow_redirects=False,
            )
        except Exception as exc:
            raise VoiceModelsError("download_failed", f"Download failed: {exc}", 502) from exc
        with response:
            if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                current = validate_download_url(urllib.parse.urljoin(current, response.headers["Location"]))
                continue
            if response.status_code != 200:
                raise VoiceModelsError("download_failed", f"Download failed with HTTP {response.status_code}.", 502)
            total_header = response.headers.get("Content-Length")
            total = int(total_header) if total_header and total_header.isdigit() else None
            if total is not None and total > max_bytes:
                raise VoiceModelsError("too_large", "Model file exceeds the 2 GB download limit.", 413)
            digest = hashlib.sha256()
            written = 0
            with dest.open("wb") as out:
                for chunk in response.iter_content(1024 * 1024):
                    written += len(chunk)
                    if written > max_bytes:
                        raise VoiceModelsError("too_large", "Model file exceeds the 2 GB download limit.", 413)
                    digest.update(chunk)
                    out.write(chunk)
                    if progress:
                        progress(written, total)
            return written, digest.hexdigest()
    raise VoiceModelsError("download_failed", "Too many redirects while downloading.", 502)


def safe_extract_model(archive: Path, dest_dir: Path) -> dict[str, Path]:
    """Extract only .pth/.index/icon from a zip; reject traversal/oversize.

    Returns {"model": path, "index": path|None, "icon": path|None}.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    found: dict[str, Path] = {}
    try:
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise VoiceModelsError("invalid_archive", "Archive has too many files.")
            if sum(i.file_size for i in infos) > MAX_ZIP_UNCOMPRESSED:
                raise VoiceModelsError("too_large", "Archive expands beyond the size limit.", 413)
            for info in infos:
                name = Path(info.filename).name  # basename only: traversal-proof
                suffix = Path(name).suffix.lower()
                if info.is_dir() or suffix not in _MODEL_SUFFIXES | _ICON_SUFFIXES:
                    continue
                if ".." in Path(info.filename).parts or Path(info.filename).is_absolute():
                    raise VoiceModelsError("invalid_archive", "Archive contains unsafe paths.")
                kind = "model" if suffix == ".pth" else "index" if suffix == ".index" else "icon"
                if kind in found:
                    continue  # first of each kind wins
                target = dest_dir / name
                with zf.open(info) as src, target.open("wb") as out:
                    while chunk := src.read(1024 * 1024):
                        out.write(chunk)
                found[kind] = target
    except zipfile.BadZipFile as exc:
        raise VoiceModelsError("invalid_archive", "Downloaded file is not a valid zip archive.") from exc
    if "model" not in found:
        raise VoiceModelsError("invalid_archive", "Archive contains no .pth RVC model file.")
    return found


def install_voice_model(
    *,
    download_url: str,
    name: str,
    rights_confirmed: bool,
    page_url: str | None = None,
    tags: list[str] | None = None,
    downloader: Callable[..., tuple[int, str]] | None = None,
    create_model_fn: Callable[..., tuple] | None = None,
    progress: Callable[[int, int | None], None] | None = None,
) -> dict:
    """Install one model; Drive/non-direct links return browser_required."""
    if not rights_confirmed:
        raise VoiceModelsError(
            "rights_not_confirmed",
            "Confirm you have the rights to use this voice and have checked the source terms.",
            403,
        )
    validate_download_url(download_url)
    if host_of(download_url) == "drive":
        return {"status": "browser_required", "url": download_url, "host": "drive"}
    clean_name = re.sub(r"\s+", " ", name).strip()[:80] or "Downloaded voice"
    with tempfile.TemporaryDirectory(prefix="vcforge-voice-") as tmp:
        tmp_dir = Path(tmp)
        suffix = Path(urllib.parse.urlparse(download_url).path).suffix.lower()
        archive = tmp_dir / f"download{suffix or '.zip'}"
        size, sha256 = (downloader or download_file)(download_url, archive, progress=progress)
        if suffix == ".pth":
            parts = {"model": archive}
        elif suffix in (".zip", ""):
            parts = safe_extract_model(archive, tmp_dir / "extracted")
        else:
            raise VoiceModelsError("invalid_archive", f"Unsupported model file type: {suffix or 'unknown'}.")
        if create_model_fn is None:
            from vcclient.voice_changer.model_catalog.model_catalog_manager import create_model

            create_model_fn = create_model
        model, _etag = create_model_fn(
            name=clean_name,
            model_path=parts["model"],
            index_path=parts.get("index"),
            icon_path=parts.get("icon"),
            auto_benchmark_chunk=False,
        )
    provenance = {
        "source": "voice-models.com",
        "page_url": page_url,
        "download_url": download_url,
        "sha256": sha256,
        "bytes": size,
        "installed_at": datetime.now(UTC).isoformat(),
    }
    logger.info("installed voice model %s from %s", model.id, download_url)
    return {
        "status": "installed",
        "model_id": model.id,
        "name": clean_name,
        "tags": tags or [],
        "provenance": provenance,
    }
