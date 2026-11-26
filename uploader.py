"""Pick the right Telegram send* method for a downloaded file."""

from __future__ import annotations

import html
import logging
from pathlib import Path

import aiohttp
from aiogram import Bot
from aiogram.types import BufferedInputFile, FSInputFile

log = logging.getLogger(__name__)

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".flv", ".avi", ".ts", ".m4v"}
AUDIO_EXTS = {".mp3", ".m4a", ".opus", ".ogg", ".wav", ".flac", ".aac", ".wma"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
TELEGRAM_VIDEO_EXTS = {".mp4", ".mov", ".m4v"}  # what Telegram renders inline

THUMB_MAX_BYTES = 200_000  # Telegram rejects thumbnails larger than this


async def fetch_thumbnail(url: str | None) -> BufferedInputFile | None:
    """Download a preview image, returning None on any failure."""
    if not url:
        return None
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return None
                data = await resp.read()
        if not data or len(data) > THUMB_MAX_BYTES:
            return None
        return BufferedInputFile(data, filename="thumb.jpg")
    except Exception:  # noqa: BLE001 - thumbnails are pure polish
        log.debug("thumbnail fetch failed", exc_info=True)
        return None


def caption_for(title: str, source_url: str) -> str:
    safe_title = html.escape(title[:300])
    safe_url = html.escape(source_url, quote=True)
    return f"🎬 <b>{safe_title}</b>\n\n<a href=\"{safe_url}\">Source link</a>"


async def send_media(
    bot: Bot,
    chat_id: int,
    path: Path,
    caption: str,
    thumbnail: BufferedInputFile | None = None,
    duration: int | None = None,
) -> None:
    """Send `path` using the most appropriate Telegram method."""
    ext = path.suffix.lower()
    size = path.stat().st_size
    file = FSInputFile(path)

    if ext in TELEGRAM_VIDEO_EXTS:
        await bot.send_video(
            chat_id=chat_id,
            video=file,
            caption=caption,
            supports_streaming=True,
            thumbnail=thumbnail,
            duration=duration,
        )
        return

    if ext in AUDIO_EXTS:
        await bot.send_audio(
            chat_id=chat_id,
            audio=file,
            caption=caption,
            thumbnail=thumbnail,
            duration=duration,
        )
        return

    if ext in IMAGE_EXTS and size <= 10 * 1024 * 1024:
        await bot.send_photo(
            chat_id=chat_id,
            photo=file,
            caption=caption,
            thumbnail=thumbnail,
        )
        return

    # Anything else (webm, mkv, zip, ...) goes as a document.
    await bot.send_document(
        chat_id=chat_id,
        document=file,
        caption=caption,
        thumbnail=thumbnail,
    )
