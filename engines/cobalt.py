"""Optional self-hosted cobalt fast-path client.

Cobalt's public instance is protected; set `COBALT_API_URL` to your own
instance (and `COBALT_API_KEY` if it requires one) to enable this engine.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
import aiofiles

from bot.config import settings
from engines.base import EngineError, MediaItem
from core import limits

log = logging.getLogger(__name__)

API_TIMEOUT = 45
DOWNLOAD_TIMEOUT = 300
_SAFE_NAME_RE = re.compile(r"[^\w.\- ()\[\]]+", re.UNICODE)

_MIME_EXT = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def enabled() -> bool:
    return bool(settings.cobalt_api_url)


def _headers() -> dict[str, str]:
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if settings.cobalt_api_key:
        headers["Authorization"] = f"Api-Key {settings.cobalt_api_key}"
    return headers


def _safe_filename(name: str | None, fallback: str, content_type: str | None = None) -> str:
    raw = Path(name or fallback).name
    raw = _SAFE_NAME_RE.sub("_", raw).strip(" ._") or "media"
    suffix = Path(raw).suffix
    if not suffix:
        raw += _MIME_EXT.get((content_type or "").split(";")[0].strip().lower(), ".mp4")
    return raw[:150]


def _unique_path(dest_dir: Path, filename: str) -> Path:
    path = dest_dir / filename
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for index in range(1, 1000):
        candidate = dest_dir / f"{stem}-{index}{suffix}"
        if not candidate.exists():
            return candidate
    return dest_dir / f"{stem}-{id(path)}{suffix}"


async def _request(session: aiohttp.ClientSession, url: str) -> dict:
    try:
        async with session.post(
            settings.cobalt_api_url,
            json={"url": url},
            headers=_headers(),
            timeout=aiohttp.ClientTimeout(total=API_TIMEOUT),
        ) as resp:
            text = await resp.text()
            if resp.status >= 400:
                raise EngineError(f"Cobalt API xatosi ({resp.status}).")
            try:
                data = await resp.json(content_type=None)
            except ValueError as exc:
                raise EngineError("Cobalt API noto‘g‘ri javob qaytardi.") from exc
    except aiohttp.ClientError as exc:
        raise EngineError("Cobalt serveriga ulanib bo‘lmadi.") from exc
    except asyncio.TimeoutError as exc:
        raise EngineError("Cobalt serveri javob bermadi.") from exc

    status = str(data.get("status", "")).lower()
    if status == "error":
        error = data.get("error") or data.get("text") or "noma’lum xato"
        if isinstance(error, dict):
            error = error.get("code") or error.get("text") or "noma’lum xato"
        raise EngineError(f"Cobalt: {str(error)[:200]}")
    return data


def _extract_urls(data: dict) -> list[str]:
    status = str(data.get("status", "")).lower()
    if status == "picker":
        picker = data.get("picker") or []
        return [str(item["url"]) for item in picker if isinstance(item, dict) and item.get("url")]
    if status in {"tunnel", "redirect"} and data.get("url"):
        return [str(data["url"])]
    if data.get("url"):
        return [str(data["url"])]
    return []


async def _download_one(
    session: aiohttp.ClientSession,
    url: str,
    dest_dir: Path,
    filename: str | None,
    source_url: str,
    index: int,
) -> MediaItem:
    fallback = urlparse(url).path.rsplit("/", 1)[-1] or f"media_{index}"
    path: Path | None = None
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)) as resp:
            if resp.status >= 400:
                raise EngineError(f"Faylni yuklab bo‘lmadi ({resp.status}).")
            maximum = settings.max_download_mb * 1024 * 1024
            if resp.content_length and resp.content_length > maximum:
                raise EngineError("Fayl yuklash limitidan katta.", code="DOWNLOAD_TOO_LARGE")
            name = _safe_filename(filename, fallback, resp.headers.get("Content-Type"))
            path = _unique_path(dest_dir, name)
            tmp = path.with_suffix(path.suffix + ".part")
            written = 0
            async with aiofiles.open(tmp, "wb") as handle:
                async for chunk in resp.content.iter_chunked(1024 * 1024):
                    written += len(chunk)
                    if written > maximum:
                        raise EngineError("Fayl yuklash limitidan katta.", code="DOWNLOAD_TOO_LARGE")
                    limits.ensure_disk_space()
                    await handle.write(chunk)
            tmp.replace(path)
    except aiohttp.ClientError as exc:
        if path is not None:
            path.with_suffix(path.suffix + ".part").unlink(missing_ok=True)
        raise EngineError("Cobalt faylini yuklab bo‘lmadi.") from exc
    except asyncio.TimeoutError as exc:
        if path is not None:
            path.with_suffix(path.suffix + ".part").unlink(missing_ok=True)
        raise EngineError("Cobalt faylini yuklash vaqti tugadi.") from exc

    return MediaItem(
        path=path,
        title=path.stem,
        webpage_url=source_url,
        extractor="cobalt",
    )


async def download(url: str, dest_dir: Path, limit: int | None = None) -> list[MediaItem]:
    """Ask cobalt for direct media URLs and download them."""
    if not enabled():
        raise EngineError("Cobalt sozlanmagan.")

    limit = max(1, limit or settings.gallery_limit)
    dest_dir.mkdir(parents=True, exist_ok=True)
    timeout = aiohttp.ClientTimeout(total=API_TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        data = await _request(session, url)
        urls = _extract_urls(data)[:limit]
        if not urls:
            raise EngineError("Cobalt media havolasini qaytarmadi.")
        items = []
        for index, media_url in enumerate(urls, start=1):
            item = await _download_one(
                session,
                media_url,
                dest_dir,
                data.get("filename") if len(urls) == 1 else None,
                source_url=url,
                index=index,
            )
            items.append(item)
    log.info("cobalt downloaded %d file(s) from %s", len(items), url)
    return items
