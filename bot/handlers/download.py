"""Core flow: link -> engine router -> download -> postprocess -> send."""

from __future__ import annotations

import asyncio
import html
import logging
import shutil
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramEntityTooLarge, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile, CallbackQuery, Document, FSInputFile, InlineKeyboardMarkup, Message, ReplyParameters, Video,
)

from bot.config import settings
from bot.keyboards.inline import cancel_keyboard, video_actions_keyboard
from bot.prefs import VideoQuality, get_mode
from core import cache, limits
from engines import cobalt, gdl, postprocess, ytdlp
from engines import router as engine_router
from engines.base import EngineError, MediaItem
from uploader import (
    AUDIO_EXTS,
    IMAGE_EXTS,
    TELEGRAM_VIDEO_EXTS,
    VIDEO_EXTS,
    caption_for,
    extract_file_id,
    fetch_thumbnail,
    get_video_media,
    send_cached_media,
    send_gallery,
    send_media,
)

log = logging.getLogger(__name__)
router = Router()

_semaphore: asyncio.Semaphore | None = None
_active_tasks: dict[int, asyncio.Task[None]] = {}
_active_circles: set[tuple[int, str]] = set()
_bot_username: str = ""

EDIT_INTERVAL = 1.5  # seconds between progress edits (1 msg/sec chat limit)


def setup(concurrency: int, bot_username: str = "") -> None:
    global _semaphore, _bot_username
    _semaphore = asyncio.Semaphore(concurrency)
    _bot_username = bot_username


def get_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(settings.global_concurrency)
    return _semaphore


def _sem() -> asyncio.Semaphore:
    return get_semaphore()


def active_count() -> int:
    return sum(1 for task in _active_tasks.values() if not task.done())


def cancel_all() -> None:
    for task in list(_active_tasks.values()):
        if not task.done():
            task.cancel()


def _fmt_duration(seconds: float | None) -> str:
    if not seconds:
        return "—"
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _bar(pct: float, width: int = 10) -> str:
    filled = max(0, min(width, round(pct / 100 * width)))
    return "▰" * filled + "▱" * (width - filled)


async def edit_status(
    message: Message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """Edit a status message, swallowing 'not modified' and rate-limit errors."""
    for attempt in range(3):
        try:
            await message.edit_text(text, reply_markup=reply_markup)
            return
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 0.5)
        except TelegramBadRequest:
            return
        except Exception:  # noqa: BLE001
            log.debug("status edit failed", exc_info=True)
            return
    _ = attempt


_edit = edit_status


def _oversize_hint() -> str:
    if settings.is_local_api:
        return f"❌ Fayl hajmi {settings.max_upload_mb} MB limitdan oshib ketdi."
    return (
        f"❌ Siqilgandan keyin ham fayl {settings.max_upload_mb} MB limitdan katta.\n\n"
        "<i>Katta fayllar (2000 MB) uchun Local Bot API Serverni yoqing.</i>"
    )


def _item_from_job(path: Path, job: ytdlp.Job) -> MediaItem:
    return MediaItem(
        path=path,
        title=job.title,
        duration=job.duration,
        width=job.width,
        height=job.height,
        thumbnail=job.thumbnail,
        webpage_url=job.webpage_url,
        extractor=job.extractor,
        artist=job.artist,
        track=job.track,
    )


def _take_thumb_task(item: MediaItem) -> asyncio.Task[BufferedInputFile | None] | None:
    """Pop a preview task the engine started while it was downloading."""
    task = item.extra.pop("thumb_task", None)
    return task if isinstance(task, asyncio.Task) else None


async def _thumbnail_for(item: MediaItem, timeout: float = 2.0) -> BufferedInputFile | None:
    """Return a preview for `item`, waiting at most `timeout` seconds.

    yt-dlp announces the thumbnail URL before the download starts, so the fetch
    usually runs alongside the download and is already done by delivery time.
    """
    task = _take_thumb_task(item)
    if task is not None:
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.TimeoutError:
            task.cancel()
            return None
        except Exception:  # noqa: BLE001 - previews are pure polish
            return None
    if not item.thumbnail:
        return None
    try:
        return await asyncio.wait_for(fetch_thumbnail(item.thumbnail), timeout=timeout)
    except Exception:  # noqa: BLE001
        return None


def _remember_cache(source_url: str, mode: VideoQuality, message: Message) -> None:
    extracted = extract_file_id(message)
    if extracted is None:
        return
    kind, file_id = extracted
    cache.put(source_url, mode, kind, file_id)


@router.callback_query(F.data.startswith("dl:cancel:"))
async def cb_cancel(call: CallbackQuery) -> None:
    raw_id = (call.data or "").rsplit(":", 1)[-1]
    target_uid = int(raw_id) if raw_id.isdigit() else 0
    if call.from_user.id != target_uid:
        await call.answer("Bu yuklashni faqat egasi bekor qila oladi.", show_alert=True)
        return
    task = _active_tasks.get(target_uid)
    if task and not task.done():
        task.cancel()
        await call.answer("Bekor qilinmoqda…")
    else:
        await call.answer("Yuklash allaqachon tugagan.")


def _check_disk() -> str | None:
    try:
        limits.ensure_disk_space()
    except RuntimeError as exc:
        return str(exc)
    return None


@router.message(Command("playlist"))
async def cmd_playlist(message: Message, bot: Bot) -> None:
    """Download the first `PLAYLIST_LIMIT` items from a playlist URL."""
    text = (message.text or "").strip()
    match = ytdlp.URL_RE.search(text)
    if not match:
        await message.answer(
            "📥 <b>Playlist yuklash</b>\n\n"
            "Foydalanish: <code>/playlist https://youtube.com/playlist?list=…</code>\n"
            f"Bir marta {settings.playlist_limit} tagacha element yuklanadi."
        )
        return

    url = match.group(0)
    user_id = message.from_user.id if message.from_user else 0
    mode = get_mode(user_id)

    existing = _active_tasks.get(user_id)
    if existing and not existing.done():
        await message.answer("⏳ Sizda hozir yuklash jarayoni ketmoqda — tugashini kuting yoki bekor qiling.")
        return

    disk_error = _check_disk()
    if disk_error:
        await message.answer(f"❌ {html.escape(disk_error)}")
        return
    kb = cancel_keyboard(user_id)
    status = await message.answer("📥 <b>Playlist tayyorlanmoqda…</b>", reply_markup=kb)
    job_dir = settings.data_dir / f"{user_id}_{int(time.time())}"

    current = asyncio.current_task()
    if current is not None:
        _active_tasks[user_id] = current

    try:
        async with _sem():
            await _run_playlist(bot, status, url, job_dir, mode, kb)
    except asyncio.CancelledError:
        await _edit(status, "🚫 <b>Playlist bekor qilindi.</b>", reply_markup=None)
    except EngineError as exc:
        await _edit(status, f"❌ {html.escape(str(exc))}", reply_markup=None)
    except Exception:  # noqa: BLE001
        log.exception("playlist download failed for %s", url)
        await _edit(status, "❌ Xatolik yuz berdi. Qayta urinib ko‘ring.", reply_markup=None)
    finally:
        if _active_tasks.get(user_id) is current:
            _active_tasks.pop(user_id, None)
        shutil.rmtree(job_dir, ignore_errors=True)


@router.message(F.text)
async def on_text(message: Message, bot: Bot) -> None:
    text = (message.text or "").strip()
    match = ytdlp.URL_RE.search(text)
    if not match:
        await message.answer(
            "🎵 Qo‘shiq nomini yozing yoki video/audio havolasini yuboring.\n\n"
            "<i>Masalan:</i> <code>https://youtu.be/dQw4w9WgXcQ</code>"
        )
        return

    url = match.group(0)
    user_id = message.from_user.id if message.from_user else 0
    mode = get_mode(user_id)

    # Instant delivery if this URL (+ mode) was already downloaded before.
    cached = cache.get(url, mode)
    if cached is not None and cached.kind != "video_note":
        bot_name = _bot_username or ((await bot.me()).username or "")
        kb_cached = video_actions_keyboard() if cached.kind in {"video", "video_document"} else None
        try:
            sent = await send_cached_media(
                bot,
                chat_id=message.chat.id,
                kind=cached.kind,
                file_id=cached.file_id,
                caption=caption_for(bot_name),
                reply_markup=kb_cached,
            )
        except TelegramBadRequest:
            log.info("stale cached file_id for %s (%s), re-downloading", url, mode)
            cache.delete(url, mode)
        else:
            # Older cache entries did not distinguish video documents.
            if cached.kind == "document" and get_video_media(sent) is not None:
                try:
                    await sent.edit_reply_markup(reply_markup=video_actions_keyboard())
                except TelegramBadRequest:
                    log.info("could not add actions to cached video document", exc_info=True)
                _remember_cache(url, mode, sent)
            return

    existing = _active_tasks.get(user_id)
    if existing and not existing.done():
        await message.answer("⏳ Sizda hozir yuklash jarayoni ketmoqda — tugashini kuting yoki bekor qiling.")
        return

    disk_error = _check_disk()
    if disk_error:
        await message.answer(f"❌ {html.escape(disk_error)}")
        return

    engines = engine_router.choose(url)
    kb = cancel_keyboard(user_id)
    status = await message.answer("⏳ <b>Havola tayyorlanmoqda…</b>", reply_markup=kb)
    job_dir = settings.data_dir / f"{user_id}_{int(time.time())}"

    current = asyncio.current_task()
    if current is not None:
        _active_tasks[user_id] = current

    try:
        async with _sem():
            await _run(bot, status, url, job_dir, mode, kb, engines)
    except asyncio.CancelledError:
        await _edit(status, "🚫 <b>Yuklash bekor qilindi.</b>", reply_markup=None)
    except EngineError as exc:
        await _edit(status, f"❌ {html.escape(str(exc))}", reply_markup=None)
    except Exception:  # noqa: BLE001
        log.exception("download failed for %s", url)
        await _edit(status, "❌ Xatolik yuz berdi. Qayta urinib ko‘ring.", reply_markup=None)
    finally:
        if _active_tasks.get(user_id) is current:
            _active_tasks.pop(user_id, None)
        shutil.rmtree(job_dir, ignore_errors=True)


async def _run(
    bot: Bot,
    status: Message,
    url: str,
    job_dir: Path,
    mode: VideoQuality,
    kb: InlineKeyboardMarkup,
    engines: list[engine_router.Engine],
) -> None:
    last_error: EngineError | None = None
    authentication_error: ytdlp.YouTubeAuthenticationRequired | None = None
    for index, engine in enumerate(engines):
        try:
            if engine is engine_router.Engine.COBALT:
                await _edit(status, "⚡ <b>Cobalt orqali yuklanmoqda…</b>", reply_markup=kb)
                items = await cobalt.download(url, job_dir, limit=settings.gallery_limit)
            elif engine is engine_router.Engine.GALLERY:
                await _edit(status, "🖼 <b>Galereya yuklanmoqda…</b>", reply_markup=kb)
                items = await gdl.download(url, job_dir, limit=settings.gallery_limit)
            else:
                items = await _download_with_ytdlp(status, url, job_dir, mode, kb)
            await _deliver_items(bot, status, url, items, mode, kb)
            return
        except EngineError as exc:
            last_error = exc
            if isinstance(exc, ytdlp.YouTubeAuthenticationRequired):
                authentication_error = exc
            if index + 1 < len(engines):
                log.info("%s failed for %s: %s; trying next engine", engine.value, url, exc)
                await _edit(
                    status,
                    f"⚠️ {html.escape(str(exc))}\n<i>Boshqa usulda urinib ko‘riladi…</i>",
                    reply_markup=kb,
                )
    if last_error is not None:
        raise authentication_error or last_error


async def _download_with_ytdlp(
    status: Message,
    url: str,
    job_dir: Path,
    mode: VideoQuality,
    kb: InlineKeyboardMarkup,
) -> list[MediaItem]:
    meta: ytdlp.Job | None = None
    last_edit = 0.0
    thumb_task: asyncio.Task[BufferedInputFile | None] | None = None

    def _header(job: ytdlp.Job | None) -> str:
        source = html.escape(job.extractor) if job and job.extractor else "Media"
        dur = _fmt_duration(job.duration) if job else "—"
        return f"⬇️ <b>{source}</b>  ·  ⏱ {dur}\n"

    async def on_meta(job: ytdlp.Job) -> None:
        nonlocal meta, last_edit, thumb_task
        meta = job
        last_edit = time.monotonic()
        if thumb_task is None and job.thumbnail:
            # Overlap the preview fetch with the download instead of paying for
            # it serially right before the upload.
            thumb_task = asyncio.create_task(fetch_thumbnail(job.thumbnail))
        await _edit(status, f"{_header(job)}\n<i>Yuklanmoqda…</i>", reply_markup=kb)

    async def on_progress(pct: float, speed: str | None, eta: str | None) -> None:
        nonlocal last_edit
        now = time.monotonic()
        if now - last_edit < EDIT_INTERVAL:
            return
        last_edit = now
        line = f"{_bar(pct)} <b>{pct:5.1f}%</b>"
        if speed and speed != "Unknown":
            line += f"  ·  {speed}"
        if eta and eta != "Unknown":
            line += f"  ·  {eta}"
        await _edit(status, f"{_header(meta)}\n{line}", reply_markup=kb)

    try:
        path, job = await ytdlp.download(
            url,
            job_dir,
            mode=mode,
            on_meta=on_meta,
            on_progress=on_progress,
        )
    except BaseException:
        if thumb_task is not None:
            thumb_task.cancel()
        raise

    item = _item_from_job(path, job)
    if thumb_task is not None:
        item.extra["thumb_task"] = thumb_task
    return [item]


async def _run_playlist(
    bot: Bot,
    status: Message,
    url: str,
    job_dir: Path,
    mode: VideoQuality,
    kb: InlineKeyboardMarkup,
) -> None:
    last_edit = 0.0

    async def on_progress(pct: float, speed: str | None, eta: str | None) -> None:
        nonlocal last_edit
        now = time.monotonic()
        if now - last_edit < EDIT_INTERVAL:
            return
        last_edit = now
        line = f"{_bar(pct)} <b>{pct:5.1f}%</b>"
        if speed and speed != "Unknown":
            line += f"  ·  {speed}"
        if eta and eta != "Unknown":
            line += f"  ·  {eta}"
        await _edit(
            status,
            f"📥 <b>Playlist yuklanmoqda…</b> (1–{settings.playlist_limit})\n{line}",
            reply_markup=kb,
        )

    entries = await ytdlp.download_playlist(url, job_dir, mode=mode, on_progress=on_progress)
    total = len(entries)
    sent = 0
    for index, (path, job) in enumerate(entries, start=1):
        await _edit(
            status,
            f"📤 <b>{index}/{total}</b> · {html.escape(job.title[:80])}",
            reply_markup=kb,
        )
        try:
            await _deliver_items(
                bot,
                status,
                job.webpage_url or url,
                [_item_from_job(path, job)],
                mode,
                kb,
                delete_status=False,
            )
            sent += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - continue with the rest of the playlist
            log.warning("playlist item %d/%d failed: %s", index, total, exc)
            await _edit(
                status,
                f"⚠️ <b>{index}/{total}</b> xato: {html.escape(str(exc))}",
                reply_markup=kb,
            )

    if sent == 0:
        raise EngineError("Playlistdan hech qanday fayl yuborilmadi.")

    await _edit(status, f"✅ <b>Playlist tugadi:</b> {sent}/{total} yuborildi.", reply_markup=None)
    try:
        await status.delete()
    except Exception:  # noqa: BLE001
        pass


async def _deliver_items(
    bot: Bot,
    status: Message,
    source_url: str,
    items: list[MediaItem],
    mode: VideoQuality,
    kb: InlineKeyboardMarkup,
    *,
    delete_status: bool = True,
) -> None:
    if not items:
        raise EngineError("Yuklash tugadi, lekin fayl topilmadi.")

    prepared: list[MediaItem] = []
    skipped = 0
    for item in items:
        path = item.path
        ext = path.suffix.lower()
        remuxed = False
        if ext in VIDEO_EXTS - TELEGRAM_VIDEO_EXTS:
            new_path = await postprocess.remux_to_mp4(path)
            if new_path != path:
                remuxed = True
                path = new_path
                ext = path.suffix.lower()
            item.path = path

        size = path.stat().st_size
        if size > settings.max_upload_bytes:
            if ext in IMAGE_EXTS:
                skipped += 1
                log.info("skipping oversized image %s (%.1f MB)", path.name, size / 1048576)
                continue

            await _edit(
                status,
                f"🗜 <b>Siqilmoqda…</b> ({size / 1048576:.1f} MB → {settings.max_upload_mb} MB)",
                reply_markup=kb,
            )
            target_bytes = int(settings.max_upload_bytes * 0.92)
            try:
                if ext in AUDIO_EXTS:
                    path = await postprocess.compress_audio_to_limit(
                        path,
                        target_bytes=target_bytes,
                        duration=item.duration,
                    )
                else:
                    path = await postprocess.compress_to_limit(
                        path,
                        target_bytes=target_bytes,
                        duration=item.duration,
                    )
            except RuntimeError as exc:
                raise EngineError(str(exc)) from exc
            item.path = path
            if path.stat().st_size > settings.max_upload_bytes:
                skipped += 1
                continue

        if remuxed or (item.width is None or item.height is None):
            if ext in TELEGRAM_VIDEO_EXTS:
                dims = await postprocess.probe_dimensions(path)
                if dims:
                    item.width, item.height = dims
        prepared.append(item)

    if not prepared:
        raise EngineError(_oversize_hint())

    await _edit(status, "⬆️ <b>Telegramga yuborilmoqda…</b>", reply_markup=None)
    bot_name = _bot_username or ((await bot.me()).username or "")
    caption = caption_for(bot_name)

    if len(prepared) == 1:
        item = prepared[0]
        sent = await _send_item(bot, status.chat.id, item, caption)
        _remember_cache(source_url, mode, sent)
        if item.webpage_url and item.webpage_url != source_url:
            _remember_cache(item.webpage_url, mode, sent)
    elif any(item.path.suffix.lower() in VIDEO_EXTS for item in prepared):
        # Telegram media groups cannot include per-video inline keyboards.
        for item in prepared:
            sent = await _send_item(bot, status.chat.id, item, caption)
            if item.webpage_url and item.webpage_url != source_url:
                _remember_cache(item.webpage_url, mode, sent)
    else:
        await send_gallery(
            bot,
            chat_id=status.chat.id,
            paths=[item.path for item in prepared],
            caption=caption,
        )

    if skipped:
        await bot.send_message(
            status.chat.id,
            f"⚠️ {skipped} ta fayl hajm limitidan katta bo‘lgani uchun o‘tkazib yuborildi.",
        )

    if delete_status:
        try:
            await status.delete()
        except Exception:  # noqa: BLE001
            pass


async def _send_item(bot: Bot, chat_id: int, item: MediaItem, caption: str) -> Message:
    thumbnail = await _thumbnail_for(item)
    markup = video_actions_keyboard() if item.path.suffix.lower() in VIDEO_EXTS else None
    try:
        return await send_media(
            bot, chat_id, item.path, caption, thumbnail=thumbnail, duration=item.duration,
            width=item.width, height=item.height, title=item.track or item.title,
            performer=item.artist, reply_markup=markup,
        )
    except TelegramBadRequest:
        if thumbnail is None:
            raise
        return await send_media(
            bot, chat_id, item.path, caption, duration=item.duration,
            width=item.width, height=item.height, title=item.track or item.title,
            performer=item.artist, reply_markup=markup,
        )


async def fetch_video_for_action(
    bot: Bot, video: Video | Document, work_dir: Path, *, fallback_mode: Literal["audio", "fast"],
) -> Path:
    path = work_dir / "input.mp4"
    try:
        await bot.download(video.file_id, destination=path, timeout=settings.upload_timeout)
        if path.is_file() and path.stat().st_size > 0:
            return path
    except (FileNotFoundError, PermissionError, TelegramEntityTooLarge, TelegramBadRequest):
        pass

    source_url = cache.get_url_by_file_id(video.file_id)
    if not source_url:
        raise EngineError("Videoni o‘qib bo‘lmadi. Havolani qaytadan yuboring.")
    path, _ = await ytdlp.download(source_url, work_dir / "source", mode=fallback_mode)
    return path


@router.callback_query(F.data == "dl:circle")
async def cb_video_circle(call: CallbackQuery, bot: Bot) -> None:
    message = call.message
    if not isinstance(message, Message):
        await call.answer("Video topilmadi.", show_alert=True)
        return
    video = get_video_media(message)
    if video is None:
        await call.answer("Video topilmadi.", show_alert=True)
        return

    key = (message.chat.id, video.file_unique_id)
    if key in _active_circles:
        await call.answer("⏳ Aylana video tayyorlanmoqda…")
        return

    _active_circles.add(key)
    status: Message | None = None
    cache_url = f"telegram-video:{video.file_unique_id}"
    reply_to = ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True)
    try:
        await call.answer("⭕ Aylana video tayyorlanmoqda…")
        cached = cache.get(cache_url, "circle")
        if cached is not None and cached.kind == "video_note":
            try:
                await bot.send_video_note(
                    chat_id=message.chat.id, video_note=cached.file_id, reply_parameters=reply_to,
                )
                return
            except TelegramBadRequest:
                cache.delete(cache_url, "circle")

        status = await message.reply("⭕ <b>Aylana video tayyorlanmoqda…</b>")
        if disk_error := _check_disk():
            raise EngineError(disk_error)

        async with get_semaphore():
            with TemporaryDirectory(prefix="circle_", dir=settings.data_dir) as directory:
                video_path = await fetch_video_for_action(bot, video, Path(directory), fallback_mode="fast")
                circle_path = await postprocess.convert_to_circle(video_path)
                if circle_path is None:
                    raise EngineError("Aylana videoni tayyorlab bo‘lmadi.")

                duration = await postprocess.probe_duration(circle_path)
                await _edit(status, "⬆️ <b>Aylana video yuborilmoqda…</b>")
                sent = await bot.send_video_note(
                    chat_id=message.chat.id,
                    video_note=FSInputFile(circle_path),
                    duration=max(1, min(postprocess.CIRCLE_MAX_SEC, round(duration))) if duration else None,
                    length=postprocess.CIRCLE_SIZE,
                    reply_parameters=reply_to,
                    request_timeout=settings.upload_timeout,
                )
        if sent.video_note:
            cache.put(cache_url, "circle", "video_note", sent.video_note.file_id)
        try:
            await status.delete()
        except TelegramBadRequest:
            pass
    except EngineError as exc:
        if status is not None:
            await _edit(status, f"❌ {html.escape(str(exc))}")
    except Exception:  # noqa: BLE001
        log.exception("circle conversion failed for message %s", message.message_id)
        if status is not None:
            await _edit(status, "❌ Aylana videoni yuborib bo‘lmadi. Qayta urinib ko‘ring.")
    finally:
        _active_circles.discard(key)
