"""Pick the right Telegram send* method for a downloaded file."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from urllib.parse import urljoin
from typing import Awaitable, Callable, Iterable, Sequence

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.types import (
    BufferedInputFile,
    Document,
    FSInputFile,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    Video,
)

from bot.config import settings
from core import jobs, netguard
from engines import postprocess

log = logging.getLogger(__name__)

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".flv", ".avi", ".ts", ".m4v"}
AUDIO_EXTS = {".mp3", ".m4a", ".opus", ".ogg", ".wav", ".flac", ".aac", ".wma"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
TELEGRAM_VIDEO_EXTS = {".mp4", ".mov", ".m4v"}  # what Telegram renders inline

THUMB_MAX_SIDE = 320
THUMB_DOWNLOAD_MAX = 2 * 1024 * 1024
THUMB_MAX_REDIRECTS = 3
THUMB_MAX_BYTES = 200_000  # Telegram rejects thumbnails larger than this
PHOTO_MAX_BYTES = 10 * 1024 * 1024  # Telegram sendPhoto limit is 10 MB
MEDIA_GROUP_MAX = 10

_IMAGE_MAGIC = (
    b"\xff\xd8\xff",       # JPEG
    b"\x89PNG\r\n\x1a\n",  # PNG
    b"GIF8",               # GIF
    b"RIFF",               # WebP (RIFF....WEBP)
)


_thumbnail_session: aiohttp.ClientSession | None = None


def _thumbnail_session_for_reuse() -> aiohttp.ClientSession:
    """One session for preview downloads, so TLS setup isn't redone per thumbnail."""
    global _thumbnail_session
    if _thumbnail_session is None or _thumbnail_session.closed:
        _thumbnail_session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=4),
            connector=aiohttp.TCPConnector(limit=16, resolver=netguard.SafeResolver(), use_dns_cache=False),
        )
    return _thumbnail_session


async def close_shared_session() -> None:
    """Close the reused preview session on shutdown."""
    global _thumbnail_session
    session = _thumbnail_session
    _thumbnail_session = None
    if session is not None and not session.closed:
        await session.close()


async def fetch_thumbnail(url: str | None) -> BufferedInputFile | None:
    """Download a preview image and return it as a Telegram-valid JPEG thumbnail.

    Returns None on any failure - thumbnails are pure polish.  Images that are not
    already a small JPEG (PNG/WebP/GIF, big or wide JPEGs) are converted with ffmpeg,
    because Telegram rejects anything else and a rejected thumbnail would force the
    whole file to be uploaded again.
    """
    if not url:
        return None
    try:
        data = await _download_image(url)
        if not data or not data.startswith(_IMAGE_MAGIC):
            return None
        jpeg = data if _is_valid_thumbnail(data) else await postprocess.thumbnail_to_jpeg(data)
        if not jpeg:
            return None
        return BufferedInputFile(jpeg, filename="thumb.jpg")
    except Exception:  # noqa: BLE001 - thumbnails are pure polish
        log.debug("thumbnail fetch failed", exc_info=True)
        return None


def caption_for(bot_username: str | None = None) -> str:
    """Clean media caption containing only the bot's @username."""
    if not bot_username:
        return ""
    handle = bot_username.lstrip("@")
    return f"@{handle}" if handle else ""


async def _with_retry(call: Callable[[], Awaitable[Message]]) -> Message:
    for attempt in range(3):
        try:
            return await call()
        except TelegramRetryAfter as exc:
            if attempt == 2:
                raise
            await asyncio.sleep(exc.retry_after + 0.5)
        except (TelegramNetworkError, asyncio.TimeoutError, aiohttp.ClientError) as exc:
            if attempt == 2:
                raise
            delay = 2 ** attempt
            log.warning("telegram request failed (%s); retrying in %ss", exc, delay)
            await asyncio.sleep(delay)
    raise RuntimeError("unreachable")  # pragma: no cover


@jobs.limited("uploads")
async def send_media(
    bot: Bot,
    chat_id: int,
    path: Path,
    caption: str,
    thumbnail: BufferedInputFile | None = None,
    duration: int | None = None,
    width: int | None = None,
    height: int | None = None,
    title: str | None = None,
    performer: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
    request_timeout: int | None = None,
) -> Message:
    """Send `path` using the most appropriate Telegram method."""
    ext = path.suffix.lower()
    size = path.stat().st_size
    file = FSInputFile(path)
    timeout = request_timeout if request_timeout is not None else settings.upload_timeout
    text_caption = caption or None

    if ext == ".gif":
        try:
            return await _with_retry(
                lambda: bot.send_animation(
                    chat_id=chat_id,
                    animation=file,
                    caption=text_caption,
                    duration=duration,
                    width=width,
                    height=height,
                    thumbnail=thumbnail,
                    reply_markup=reply_markup,
                    request_timeout=timeout,
                )
            )
        except TelegramBadRequest:
            log.info("sendAnimation rejected; falling back to document", exc_info=True)

    if ext in TELEGRAM_VIDEO_EXTS:
        try:
            return await _with_retry(
                lambda: bot.send_video(
                    chat_id=chat_id,
                    video=file,
                    caption=text_caption,
                    supports_streaming=True,
                    thumbnail=thumbnail,
                    duration=duration,
                    width=width,
                    height=height,
                    reply_markup=reply_markup,
                    request_timeout=timeout,
                )
            )
        except TelegramBadRequest:
            log.info("sendVideo rejected; falling back to document", exc_info=True)

    if ext in AUDIO_EXTS:
        try:
            return await _with_retry(
                lambda: bot.send_audio(
                    chat_id=chat_id,
                    audio=file,
                    caption=text_caption,
                    thumbnail=thumbnail,
                    duration=duration,
                    title=title,
                    performer=performer,
                    reply_markup=reply_markup,
                    request_timeout=timeout,
                )
            )
        except TelegramBadRequest:
            log.info("sendAudio rejected; falling back to document", exc_info=True)

    if ext in IMAGE_EXTS and size <= PHOTO_MAX_BYTES:
        try:
            return await _with_retry(
                lambda: bot.send_photo(
                    chat_id=chat_id,
                    photo=file,
                    caption=text_caption,
                    reply_markup=reply_markup,
                    request_timeout=timeout,
                )
            )
        except TelegramBadRequest:
            log.info("sendPhoto rejected; falling back to document", exc_info=True)

    return await _with_retry(
        lambda: bot.send_document(
            chat_id=chat_id,
            document=file,
            caption=text_caption,
            thumbnail=thumbnail,
            reply_markup=reply_markup,
            request_timeout=timeout,
        )
    )


def get_video_media(message: Message) -> Video | Document | None:
    if message.video is not None:
        return message.video
    document = message.document
    if document is not None and (
        (document.mime_type or "").startswith("video/")
        or Path(document.file_name or "").suffix.lower() in VIDEO_EXTS
    ):
        return document
    return None


def extract_file_id(msg: Message) -> tuple[str, str] | None:
    """Extract `(kind, file_id)` from a sent Telegram message."""
    if msg.video:
        return ("video", msg.video.file_id)
    if msg.audio:
        return ("audio", msg.audio.file_id)
    if msg.photo:
        return ("photo", msg.photo[-1].file_id)
    if msg.document:
        kind = "video_document" if get_video_media(msg) is not None else "document"
        return (kind, msg.document.file_id)
    if msg.video_note:
        return ("video_note", msg.video_note.file_id)
    if msg.animation:
        return ("animation", msg.animation.file_id)
    return None


async def send_cached_media(
    bot: Bot,
    chat_id: int,
    kind: str,
    file_id: str,
    caption: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    """Instantly resend already-uploaded media by Telegram `file_id`."""
    text_caption = caption or None
    if kind == "video_note":
        return await _with_retry(
            lambda: bot.send_video_note(
                chat_id=chat_id,
                video_note=file_id,
            )
        )
    if kind == "animation":
        return await _with_retry(
            lambda: bot.send_animation(
                chat_id=chat_id,
                animation=file_id,
                caption=text_caption,
                reply_markup=reply_markup,
            )
        )
    if kind == "video":
        return await _with_retry(
            lambda: bot.send_video(
                chat_id=chat_id,
                video=file_id,
                caption=text_caption,
                supports_streaming=True,
                reply_markup=reply_markup,
            )
        )
    if kind == "audio":
        return await _with_retry(
            lambda: bot.send_audio(
                chat_id=chat_id,
                audio=file_id,
                caption=text_caption,
                reply_markup=reply_markup,
            )
        )
    if kind == "photo":
        return await _with_retry(
            lambda: bot.send_photo(
                chat_id=chat_id,
                photo=file_id,
                caption=text_caption,
                reply_markup=reply_markup,
            )
        )
    return await _with_retry(
        lambda: bot.send_document(
            chat_id=chat_id,
            document=file_id,
            caption=text_caption,
            reply_markup=reply_markup,
        )
    )


def _group_media(paths: Sequence[Path], caption: str) -> list[list]:
    """Build up to 10-item media groups for photos and videos."""
    photos = [p for p in paths if p.suffix.lower() in IMAGE_EXTS and p.suffix.lower() != ".gif"]
    videos = [p for p in paths if p.suffix.lower() in TELEGRAM_VIDEO_EXTS]
    groups: list[list] = []

    for chunk_start in range(0, len(photos), MEDIA_GROUP_MAX):
        chunk = photos[chunk_start:chunk_start + MEDIA_GROUP_MAX]
        if len(chunk) < 2:
            continue  # sendMediaGroup requires 2–10 items
        media = []
        for index, path in enumerate(chunk):
            media.append(
                InputMediaPhoto(
                    media=FSInputFile(path),
                    caption=caption if not groups and index == 0 else None,
                )
            )
        groups.append(media)

    for chunk_start in range(0, len(videos), MEDIA_GROUP_MAX):
        chunk = videos[chunk_start:chunk_start + MEDIA_GROUP_MAX]
        if len(chunk) < 2:
            continue
        media = []
        for index, path in enumerate(chunk):
            media.append(
                InputMediaVideo(
                    media=FSInputFile(path),
                    supports_streaming=True,
                    caption=caption if not groups and index == 0 else None,
                )
            )
        groups.append(media)

    return groups


async def send_gallery(
    bot: Bot,
    chat_id: int,
    paths: Iterable[Path],
    caption: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    request_timeout: int | None = None,
) -> list[Message]:
    """Send a set of images/videos, using Telegram albums where possible."""
    path_list = [path for path in paths if path.exists() and path.stat().st_size > 0]
    if not path_list:
        return []

    timeout = request_timeout if request_timeout is not None else settings.upload_timeout
    sent: list[Message] = []
    groups = _group_media(path_list, caption)
    grouped_paths = {
        str(item.media.path)
        for group in groups
        for item in group
        if isinstance(item.media, FSInputFile)
    }

    for group in groups:
        try:
            async with jobs.manager().uploads:
                messages = await bot.send_media_group(
                    chat_id=chat_id, media=group, request_timeout=timeout,
                )
            sent.extend(messages)
        except TelegramBadRequest:
            log.info("media group rejected; falling back to individual sends", exc_info=True)
            for item in group:
                if isinstance(item.media, FSInputFile):
                    sent.append(
                        await send_media(
                            bot,
                            chat_id=chat_id,
                            path=item.media.path,
                            caption=item.caption or "",
                            request_timeout=timeout,
                        )
                    )

    for path in path_list:
        if str(path) in grouped_paths:
            continue
        sent.append(
            await send_media(
                bot,
                chat_id=chat_id,
                path=path,
                caption=caption if not sent else "",
                reply_markup=reply_markup if not sent else None,
                request_timeout=timeout,
            )
        )

    return sent


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    """Return ``(width, height)`` of a JPEG by scanning for its SOF marker."""
    if not data.startswith(b"\xff\xd8"):
        return None
    index, limit = 2, len(data)
    while index + 9 < limit:
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker == 0xFF:
            index += 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:  # markers without a length
            index += 2
            continue
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):  # SOFn
            height = int.from_bytes(data[index + 5:index + 7], "big")
            width = int.from_bytes(data[index + 7:index + 9], "big")
            return width, height
        index += 2 + int.from_bytes(data[index + 2:index + 4], "big")
    return None


def _is_valid_thumbnail(data: bytes) -> bool:
    """Telegram accepts only small JPEGs: < 200 kB and at most 320 px per side."""
    if len(data) > THUMB_MAX_BYTES:
        return False
    size = _jpeg_size(data)
    return size is not None and max(size) <= THUMB_MAX_SIDE


async def _download_image(url: str) -> bytes | None:
    """Fetch an image without ever touching a non-public address.

    Every hop (including redirects) is validated, and the connector re-checks the
    resolved addresses at connection time so DNS rebinding cannot help an attacker.
    """
    session = _thumbnail_session_for_reuse()
    if not session.closed:
        current = url
        for _ in range(THUMB_MAX_REDIRECTS + 1):
            await netguard.ensure_public_url(current)
            async with session.get(current, allow_redirects=False) as resp:
                if resp.status in {301, 302, 303, 307, 308}:
                    location = resp.headers.get("Location")
                    if not location:
                        return None
                    current = urljoin(current, location)
                    continue
                if resp.status != 200:
                    return None
                if resp.content_length is not None and resp.content_length > THUMB_DOWNLOAD_MAX:
                    return None
                buffer = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    buffer.extend(chunk)
                    if len(buffer) > THUMB_DOWNLOAD_MAX:
                        return None
                return bytes(buffer)
    return None
