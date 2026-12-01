"""Core flow: link -> engine router -> download -> postprocess -> send."""

from __future__ import annotations

import asyncio
import html
import logging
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
from bot import ui
from bot.keyboards.inline import cancel_keyboard, video_actions_keyboard
from bot.keyboards.inline import playlist_keyboard
from bot.prefs import VideoQuality, get_mode
from core import cache, limits, jobs, urls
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

_active_circles: set[tuple[int, str]] = set()
_bot_username: str = ""

EDIT_INTERVAL = 1.5  # seconds between progress edits (1 msg/sec chat limit)


def setup(concurrency: int, bot_username: str = "") -> None:
    global _bot_username
    _bot_username = bot_username


def get_semaphore() -> jobs.Pool:
    return jobs.manager().downloads


def active_count() -> int:
    return sum(job.kind in {"download", "playlist", "circle"} for job in jobs.manager().active.values())


def cancel_all() -> None:
    for job in list(jobs.manager().active.values()):
        job.cancelled = True
        job.task.cancel()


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
    *, progress: bool = True,
) -> None:
    """Edit a status message, swallowing 'not modified' and rate-limit errors."""
    if progress:
        text = "⏳"
    if ui.unchanged(message, text, reply_markup):
        return
    for _attempt in range(3):
        try:
            await message.edit_text(text, reply_markup=reply_markup)
            ui.remember(message, text, reply_markup)
            return
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 0.5)
        except TelegramBadRequest:
            ui.remember(message, text, reply_markup)
            return
        except Exception:  # noqa: BLE001
            log.debug("status edit failed", exc_info=True)
            return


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
    parts = (call.data or "").split(":")
    raw_id = parts[2] if len(parts) >= 3 else ""
    target_uid = int(raw_id) if raw_id.isdigit() else 0
    if call.from_user.id != target_uid:
        await call.answer("Bu yuklashni faqat egasi bekor qila oladi.", show_alert=True)
        return
    if len(parts) == 4 and call.message is not None and jobs.manager().cancel(parts[3], target_uid, call.message.chat.id):
        await call.answer()
    else:
        await call.answer("Yuklash allaqachon tugagan.")


def _check_disk() -> str | None:
    try:
        limits.ensure_disk_space()
    except RuntimeError as exc:
        return str(exc)
    return None


@router.message(Command("playlist"))
@jobs.managed("playlist")
async def cmd_playlist(message: Message, bot: Bot) -> None:
    match = ytdlp.URL_RE.search(message.text or "")
    if not match:
        await message.answer(
            "📥 Playlist havolasini yuboring yoki <code>/playlist &lt;havola&gt;</code> yozing."
            f" Bir marta {settings.playlist_limit} tagacha element yuklanadi."
        )
        return
    await _execute_link(message, bot, match.group(0), playlist=True)


@router.message(F.text)
@jobs.managed("download")
async def on_text(message: Message, bot: Bot) -> None:
    match = ytdlp.URL_RE.search(message.text or "")
    if not match:
        await message.answer("🎵 Qo‘shiq nomini yozing yoki video/audio havolasini yuboring.")
        return
    url = match.group(0)
    if engine_router.is_playlist_url(url):
        token = await asyncio.to_thread(cache.save_music_menu, message.chat.id, {
            "playlist_url": url, "seed_url": engine_router.mix_seed(url),
        })
        await message.answer(
            f"📥 Playlist · {settings.playlist_limit} tagacha",
            reply_markup=playlist_keyboard(token, engine_router.mix_seed(url) is not None,
                                          limit=settings.playlist_limit),
        )
        return
    await _execute_link(message, bot, url)


@router.callback_query(F.data.startswith("playlist:") | F.data.startswith("seed:"))
@jobs.managed("playlist")
async def cb_playlist(call: CallbackQuery, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer("Playlist topilmadi.", show_alert=True)
        return
    prefix, token = (call.data or "").split(":", 1)
    payload = await asyncio.to_thread(cache.get_music_menu, token, call.message.chat.id)
    if not payload or "playlist_url" not in payload:
        await call.answer("Menyu muddati tugagan. Havolani qayta yuboring.", show_alert=True)
        return
    url = payload.get("seed_url") if prefix == "seed" else payload["playlist_url"]
    if not url:
        await call.answer("Trek topilmadi.", show_alert=True)
        return
    await call.answer()
    await _execute_link(call.message, bot, url, playlist=prefix == "playlist")


async def _try_cached(bot: Bot, message: Message, url: str, mode: VideoQuality) -> bool:
    cached = await asyncio.to_thread(cache.get, url, mode)
    if cached is None or cached.kind == "video_note":
        return False
    bot_name = _bot_username or ((await bot.me()).username or "")
    markup = video_actions_keyboard() if cached.kind in {"video", "video_document"} else None
    jobs.stage("cached_upload")
    try:
        sent = await send_cached_media(bot, message.chat.id, cached.kind, cached.file_id,
                                       caption_for(bot_name), reply_markup=markup)
    except TelegramBadRequest:
        await asyncio.to_thread(cache.delete, url, mode)
        return False
    if cached.kind == "document" and get_video_media(sent) is not None:
        try:
            await sent.edit_reply_markup(reply_markup=video_actions_keyboard())
        except TelegramBadRequest:
            pass
    await asyncio.to_thread(_remember_cache, url, mode, sent)
    return True


async def _execute_link(message: Message, bot: Bot, url: str, *, playlist: bool = False) -> None:
    owner = jobs.current()
    user_id = owner.user_id if owner else message.from_user.id if message.from_user else 0
    mode = get_mode(user_id)
    status = None
    directory = None
    try:
        if not playlist and await _try_cached(bot, message, url, mode):
            return
        await urls.validate(url)
        if disk_error := _check_disk():
            raise EngineError(disk_error, code="DISK_LOW")
        kb = cancel_keyboard(user_id)
        status = await ui.pending(message, user_id)
        directory = TemporaryDirectory(prefix="job_", dir=settings.data_dir)
        job_dir = Path(directory.name)
        jobs.protect(job_dir)
        async with jobs.shared(cache.make_key(url, "playlist" if playlist else mode)):
            if not playlist and await _try_cached(bot, message, url, mode):
                await status.delete()
                ui.forget(status)
                return
            if playlist:
                async with get_semaphore():
                    await _run_playlist(bot, status, url, job_dir, mode, kb)
            else:
                await _run(bot, status, url, job_dir, mode, kb, engine_router.choose(url))
    except EngineError as exc:
        jobs.failed(exc)
        log.info("link failed stage=%s code=%s", jobs.current().stage if jobs.current() else "download", exc.code)
        if status is not None:
            await _edit(status, ui.error_text(exc.code), reply_markup=None, progress=False)
        else:
            await message.answer(ui.error_text(exc.code))
    except asyncio.CancelledError:
        raise
    except Exception:
        jobs.failed("INTERNAL_ERROR")
        log.exception("link job failed")
        if status is not None:
            await _edit(status, "Yuklab bo‘lmadi.", reply_markup=None, progress=False)
        else:
            await message.answer("Yuklab bo‘lmadi.")
    finally:
        if directory is not None:
            directory.cleanup()


async def _run(
    bot: Bot, status: Message, url: str, job_dir: Path, mode: VideoQuality,
    kb: InlineKeyboardMarkup, engines: list[engine_router.Engine],
) -> None:
    best_error: EngineError | None = None
    for index, engine in enumerate(engines):
        attempt_dir = job_dir / engine.value
        try:
            async with get_semaphore():
                jobs.stage("download", engine=engine.value)
                if engine is engine_router.Engine.COBALT:
                    items = await cobalt.download(url, attempt_dir, limit=settings.gallery_limit)
                elif engine is engine_router.Engine.GALLERY:
                    items = await gdl.download(url, attempt_dir, limit=settings.gallery_limit)
                else:
                    items = await _download_with_ytdlp(status, url, attempt_dir, mode, kb)
        except EngineError as exc:
            if exc.code in {"DOWNLOAD_TOO_LARGE", "MEDIA_TOO_LARGE", "DISK_LOW"}:
                raise
            if best_error is None or exc.priority > best_error.priority:
                best_error = exc
            log.info("engine attempt failed engine=%s code=%s", engine.value, exc.code)
            if engine_router.is_youtube(url) and exc.code in {"SOURCE_AUTH_REQUIRED", "SOURCE_RATE_LIMITED", "SOURCE_ACCESS_DENIED"}:
                break
            if index + 1 < len(engines):
                await _edit(status, "⏳ <b>Boshqa usulda tekshirilmoqda…</b>", reply_markup=kb)
            continue
        # Delivery/processing errors must not trigger another source download.
        await _deliver_items(bot, status, url, items, mode, kb)
        return
    raise best_error or EngineError("Yuklanadigan media topilmadi.", code="SOURCE_UNSUPPORTED")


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

    seen: set[str] = set()
    sent = 0
    failed = 0

    async def on_item(path: Path, job: ytdlp.Job) -> None:
        nonlocal sent, failed
        key = str(path)
        if key in seen:
            return
        seen.add(key)
        try:
            await _deliver_items(bot, status, job.webpage_url or url, [_item_from_job(path, job)],
                                 mode, kb, delete_status=False)
            sent += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failed += 1
            log.warning("playlist item failed code=%s", getattr(exc, "code", "DELIVERY_FAILED"))
        await _edit(status, f"📥 <b>Playlist:</b> {sent} ta yuborildi, {failed} ta xato.", reply_markup=kb)

    try:
        entries = await ytdlp.download_playlist(url, job_dir, mode=mode, on_progress=on_progress, on_item=on_item)
        # Also support engines/adapters that return items without streaming them.
        for path, job in entries:
            await on_item(path, job)
    except EngineError:
        if not sent:
            raise
        failed += 1
        log.info("playlist extraction stopped after partial delivery")
    if not sent:
        raise EngineError("Playlistdan hech qanday fayl yuborilmadi. Boshqa havolani tanlang.", code="PLAYLIST_UNAVAILABLE")
    if failed:
        jobs.failed("PLAYLIST_PARTIAL")
    await _edit(status, f"✅ {sent} ta yuborildi." + (f" {failed} ta xato." if failed else ""),
                reply_markup=None, progress=False)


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
                task = _take_thumb_task(item)
                if task:
                    task.cancel()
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
                raise EngineError(str(exc), code="MEDIA_PROCESSING_FAILED") from exc
            item.path = path
            if path.stat().st_size > settings.max_upload_bytes:
                skipped += 1
                continue
            item.width = item.height = None

        if remuxed or (item.width is None or item.height is None):
            if ext in TELEGRAM_VIDEO_EXTS:
                dims = await postprocess.probe_dimensions(path)
                if dims:
                    item.width, item.height = dims
        prepared.append(item)

    if not prepared:
        raise EngineError(_oversize_hint())

    await _edit(status, "⬆️ <b>Telegramga yuborilmoqda…</b>", reply_markup=None)
    jobs.stage("upload")
    bot_name = _bot_username or ((await bot.me()).username or "")
    caption = caption_for(bot_name)

    if len(prepared) == 1:
        item = prepared[0]
        sent = await _send_item(bot, status.chat.id, item, caption)
        await asyncio.to_thread(_remember_cache, source_url, mode, sent)
        if item.webpage_url and item.webpage_url != source_url:
            await asyncio.to_thread(_remember_cache, item.webpage_url, mode, sent)
    elif any(item.path.suffix.lower() in VIDEO_EXTS for item in prepared):
        # Telegram media groups cannot include per-video inline keyboards.
        for item in prepared:
            sent = await _send_item(bot, status.chat.id, item, caption)
            if item.webpage_url and item.webpage_url != source_url:
                await asyncio.to_thread(_remember_cache, item.webpage_url, mode, sent)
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
            ui.forget(status)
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
    max_bytes: int | None = None,
) -> Path:
    path = work_dir / "input.mp4"
    try:
        from core.transfers import download_telegram, local_file
        if local := await local_file(bot, video.file_id, max_bytes=max_bytes):
            return local
        await download_telegram(bot, video.file_id, path, video.file_size, max_bytes=max_bytes)
        if path.is_file() and path.stat().st_size > 0:
            return path
    except (FileNotFoundError, PermissionError, TelegramEntityTooLarge, TelegramBadRequest):
        pass

    source_url = cache.get_url_by_file_id(video.file_id)
    if not source_url:
        raise EngineError("Videoni o‘qib bo‘lmadi. Havolani qaytadan yuboring.")
    path, _ = await ytdlp.download(source_url, work_dir / "source", mode=fallback_mode)
    if max_bytes and path.stat().st_size > max_bytes:
        raise EngineError("Fayl juda katta.", code="MEDIA_TOO_LARGE")
    return path


@router.callback_query(F.data == "dl:circle")
@jobs.managed("circle")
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
        await call.answer()
        cached = cache.get(cache_url, "circle")
        if cached is not None and cached.kind == "video_note":
            try:
                await bot.send_video_note(
                    chat_id=message.chat.id, video_note=cached.file_id, reply_parameters=reply_to,
                )
                return
            except TelegramBadRequest:
                cache.delete(cache_url, "circle")

        status = await ui.pending(message, call.from_user.id if getattr(call, "from_user", None) else 0)
        if disk_error := _check_disk():
            raise EngineError(disk_error)

        with TemporaryDirectory(prefix="circle_", dir=settings.data_dir) as directory:
            jobs.protect(Path(directory))
            async with get_semaphore():
                video_path = await fetch_video_for_action(bot, video, Path(directory), fallback_mode="fast")
            circle_path = await postprocess.convert_to_circle(video_path, dest_dir=Path(directory))
            if circle_path is None:
                raise EngineError("Aylana videoni tayyorlab bo‘lmadi.")

            duration = await postprocess.probe_duration(circle_path)
            await _edit(status, "⬆️ <b>Aylana video yuborilmoqda…</b>")
            async with jobs.manager().uploads:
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
            ui.forget(status)
        except TelegramBadRequest:
            pass
    except EngineError as exc:
        jobs.failed(exc)
        if status is not None:
            await _edit(status, ui.error_text(exc.code), progress=False)
    except Exception:  # noqa: BLE001
        jobs.failed("CIRCLE_FAILED")
        log.exception("circle conversion failed for message %s", message.message_id)
        if status is not None:
            await _edit(status, "Tayyorlab bo‘lmadi.", progress=False)
    finally:
        _active_circles.discard(key)
