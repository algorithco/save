"""Recognize songs from voice messages, video notes, uploaded videos, or delivered videos."""

from __future__ import annotations

import asyncio
import html
import logging
import shutil
import time
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramEntityTooLarge
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from bot.config import settings
from bot.handlers.download import edit_status, get_semaphore
from core import cache
from engines import postprocess, shazam, ytdlp
from uploader import caption_for, extract_file_id, fetch_thumbnail, send_cached_media, send_media

log = logging.getLogger(__name__)
router = Router()

_bot_username: str = ""
_active_users: set[int] = set()
_active_buttons: set[str] = set()


def setup(concurrency: int, bot_username: str = "") -> None:
    global _bot_username
    _ = concurrency
    _bot_username = bot_username


def active_count() -> int:
    return len(_active_users)


def _bot_name_sync(bot: Bot) -> str:
    return _bot_username


async def _get_bot_name(bot: Bot) -> str:
    if _bot_username:
        return _bot_username
    return (await bot.me()).username or ""


# (search prefix, query suffix) tried in order; the first playable hit wins.
_AUDIO_SOURCES = (
    ("ytsearch", "official audio"),
    ("ytsearch", ""),
    ("scsearch", ""),
)


async def _download_official_audio(track: shazam.RecognizedTrack, out_dir: Path) -> tuple[Path, ytdlp.Job]:
    """Find and download the full track, falling back across sources and hits.

    A single `ytsearch1:` used to be enough, but the top hit for a song is often
    private, region-locked or DRM-protected — that failed the whole request even
    though a dozen other uploads of the same track were playable.
    """
    base = f"{track.artist} - {track.title}".strip(" -")
    last_exc: Exception | None = None
    for prefix, suffix in _AUDIO_SOURCES:
        query = f"{base} {suffix}".strip()
        try:
            return await ytdlp.search_and_download(query, out_dir, mode="audio", prefix=prefix)
        except ytdlp.DownloadError as exc:
            last_exc = exc
            log.info("%s search failed for %r: %s", prefix, query, exc)
    raise last_exc or ytdlp.DownloadError("Qo‘shiqni yuklab bo‘lmadi.")


async def _recognize_and_send(
    bot: Bot,
    status: Message,
    chat_id: int,
    media_path: Path,
    duration: float | None,
    work_dir: Path,
    video_file_id: str | None = None,
) -> None:
    track = await shazam.recognize_file(media_path, work_dir, duration=duration)
    if track is None:
        await edit_status(
            status,
            "😔 Qo‘shiqni aniqlab bo‘lmadi. Aniqroq yoki shovqinsiz qismini yuborib ko‘ring.",
        )
        return

    bot_name = await _get_bot_name(bot)
    shazam_url_key = f"shazam:{track.shazam_key}"

    # 1. Instant send if this recognized track was already downloaded before
    cached = cache.get(shazam_url_key, "audio")
    if cached is not None:
        try:
            await send_cached_media(
                bot,
                chat_id=chat_id,
                kind=cached.kind,
                file_id=cached.file_id,
                caption=caption_for(bot_name),
            )
            if video_file_id:
                cache.link_video_music(video_file_id, cached.kind, cached.file_id)
            try:
                await status.delete()
            except Exception:  # noqa: BLE001
                pass
            return
        except TelegramBadRequest:
            cache.delete(shazam_url_key, "audio")

    # 2. Download full official track
    await edit_status(
        status,
        f"🎵 <b>{html.escape(track.display_name)}</b>\n"
        f"⬇️ <i>Original audio yuklanmoqda…</i>",
    )

    cover_task: asyncio.Task[BufferedInputFile | None] | None = None
    if track.cover_url:
        cover_task = asyncio.create_task(fetch_thumbnail(track.cover_url))

    try:
        audio_path, audio_job = await _download_official_audio(track, work_dir / "track")
    except ytdlp.DownloadError as exc:
        if cover_task and not cover_task.done():
            cover_task.cancel()
        # Say *which* song was found: the user's own file was fine, only the
        # fetch of the full track failed.
        await edit_status(
            status,
            f"🎵 <b>{html.escape(track.display_name)}</b>\n"
            f"❌ Original versiyani yuklab bo‘lmadi: {html.escape(str(exc))}",
        )
        return
    except BaseException:
        if cover_task and not cover_task.done():
            cover_task.cancel()
        raise

    if audio_path.stat().st_size > settings.max_upload_bytes:
        await edit_status(
            status,
            f"🎵 <b>{html.escape(track.display_name)}</b>\n"
            f"🗜 <i>Hajm limitga moslashtirilmoqda…</i>",
        )
        audio_path = await postprocess.compress_audio_to_limit(
            audio_path,
            target_bytes=int(settings.max_upload_bytes * 0.92),
            duration=audio_job.duration,
        )

    cover: BufferedInputFile | None = None
    if cover_task is not None:
        try:
            cover = await asyncio.wait_for(cover_task, timeout=1.5)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            cover_task.cancel()

    await edit_status(
        status,
        f"🎵 <b>{html.escape(track.display_name)}</b>\n"
        f"⬆️ <i>Yuborilmoqda…</i>",
    )

    sent = await send_media(
        bot,
        chat_id=chat_id,
        path=audio_path,
        caption=caption_for(bot_name),
        thumbnail=cover,
        duration=audio_job.duration,
        title=track.title,
        performer=track.artist,
    )

    extracted = extract_file_id(sent)
    if extracted is not None:
        kind, file_id = extracted
        cache.put(shazam_url_key, "audio", kind, file_id)
        if video_file_id:
            cache.link_video_music(video_file_id, kind, file_id)

    try:
        await status.delete()
    except Exception:  # noqa: BLE001
        pass


@router.message(F.voice | F.video_note | F.video | (F.document & F.document.mime_type.startswith("video/")))
async def on_media_for_music(message: Message, bot: Bot) -> None:
    """Identify and send the full official song from a voice message, video note, or video."""
    user_id = message.from_user.id if message.from_user else 0
    if user_id in _active_users:
        await message.answer("⏳ Oldingi musiqani aniqlash tugashini kuting.")
        return

    if message.voice:
        file_id = message.voice.file_id
        ext = ".ogg"
        duration: float | None = message.voice.duration
    elif message.video_note:
        file_id = message.video_note.file_id
        ext = ".mp4"
        duration = message.video_note.duration
    elif message.video:
        file_id = message.video.file_id
        ext = ".mp4"
        duration = message.video.duration
    elif message.document:
        file_id = message.document.file_id
        ext = Path(message.document.file_name or "video.mp4").suffix or ".mp4"
        duration = None
    else:
        return

    _active_users.add(user_id)
    status = await message.reply("🔎 <b>Musiqa aniqlanmoqda…</b>")
    work_dir = settings.data_dir / f"shazam_{user_id}_{int(time.time())}"
    work_dir.mkdir(parents=True, exist_ok=True)
    media_path = work_dir / f"input{ext}"

    try:
        async with get_semaphore():
            try:
                await bot.download(file_id, destination=media_path, timeout=settings.upload_timeout)
            except (FileNotFoundError, PermissionError):
                await edit_status(
                    status,
                    "❌ Local Bot API papkasi ulanmagan.\n"
                    "Serverda <code>sudo ./scripts/start_bot_api.sh</code> ni qayta ishga tushiring.",
                )
                return
            except TelegramEntityTooLarge:
                await edit_status(
                    status,
                    "❌ Fayl 20 MB dan katta. Katta fayllar uchun Local Bot API Server kerak.",
                )
                return
            except TelegramBadRequest as exc:
                await edit_status(status, f"❌ Faylni olishda xatolik: {html.escape(str(exc))}")
                return

            await _recognize_and_send(
                bot,
                status=status,
                chat_id=message.chat.id,
                media_path=media_path,
                duration=duration,
                work_dir=work_dir,
            )
    except ytdlp.DownloadError as exc:
        await edit_status(status, f"❌ {html.escape(str(exc))}")
    except Exception:  # noqa: BLE001
        log.exception("music recognition failed for user %s", user_id)
        await edit_status(status, "❌ Musiqani topishda xatolik yuz berdi. Qayta urinib ko‘ring.")
    finally:
        _active_users.discard(user_id)
        shutil.rmtree(work_dir, ignore_errors=True)


@router.callback_query(F.data == "dl:music")
async def cb_video_music(call: CallbackQuery, bot: Bot) -> None:
    """Handle 'Musiqani yuklash' button underneath a downloaded video."""
    msg = call.message
    if not isinstance(msg, Message):
        await call.answer()
        return

    if msg.video:
        video_file_id = msg.video.file_id
        duration: float | None = msg.video.duration
    elif msg.document:
        video_file_id = msg.document.file_id
        duration = None
    else:
        await call.answer("Video topilmadi.", show_alert=True)
        return

    bot_name = await _get_bot_name(bot)

    # 1. Instant hit if this video's official song was already resolved before
    linked = cache.get_music_for_video(video_file_id)
    if linked is not None:
        try:
            await call.answer("🎵 Yuborilmoqda…")
            await send_cached_media(
                bot,
                chat_id=msg.chat.id,
                kind=linked.kind,
                file_id=linked.file_id,
                caption=caption_for(bot_name),
            )
            return
        except TelegramBadRequest:
            cache.delete_music_for_video(video_file_id)

    if video_file_id in _active_buttons:
        await call.answer("⏳ Musiqa allaqachon qidirilmoqda…")
        return

    _active_buttons.add(video_file_id)
    await call.answer("🔎 Musiqa aniqlanmoqda…")
    status = await msg.reply("🔎 <b>Videodagi musiqa aniqlanmoqda…</b>")
    work_dir = settings.data_dir / f"vshazam_{msg.chat.id}_{int(time.time())}"
    work_dir.mkdir(parents=True, exist_ok=True)
    media_path = work_dir / "video.mp4"

    try:
        async with get_semaphore():
            try:
                await bot.download(video_file_id, destination=media_path, timeout=settings.upload_timeout)
            except (FileNotFoundError, PermissionError, TelegramEntityTooLarge, TelegramBadRequest):
                # Fallback if the local Bot API file isn't reachable (or the
                # cloud API's 20 MB download cap was hit).
                source_url = cache.get_url_by_file_id(video_file_id)
                if not source_url:
                    await edit_status(
                        status,
                        "❌ Videoni o‘qib bo‘lmadi. <code>sudo ./scripts/start_bot_api.sh</code> ni qayta ishga tushiring.",
                    )
                    return
                media_path, _ = await ytdlp.download(source_url, work_dir / "src", mode="audio")

            await _recognize_and_send(
                bot,
                status=status,
                chat_id=msg.chat.id,
                media_path=media_path,
                duration=duration,
                work_dir=work_dir,
                video_file_id=video_file_id,
            )
    except ytdlp.DownloadError as exc:
        await edit_status(status, f"❌ {html.escape(str(exc))}")
    except Exception:  # noqa: BLE001
        log.exception("video music button failed for %s", video_file_id)
        await edit_status(status, "❌ Musiqani topishda xatolik yuz berdi.")
    finally:
        _active_buttons.discard(video_file_id)
        shutil.rmtree(work_dir, ignore_errors=True)
