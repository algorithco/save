"""Music recognition, stable choice menus, and explicit alternate-source recovery."""
from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramEntityTooLarge
from aiogram.types import CallbackQuery, Message, Video, InlineKeyboardButton

from bot.config import settings
from bot import ui
from bot.keyboards.inline import cancel_keyboard, music_choices_keyboard, music_recovery_keyboard, video_actions_keyboard
from bot.handlers.download import edit_status, fetch_video_for_action, get_semaphore
from core import cache, jobs, limits
from engines import music, postprocess, shazam, ytdlp
from engines.base import EngineError
from uploader import caption_for, extract_file_id, get_video_media, send_cached_media, send_media

log = logging.getLogger(__name__)
router = Router()
_bot_username = ""
# Kept as public compatibility hooks; the shared manager now owns admission/lifecycle.
_active_users: set[int] = set()


def setup(concurrency: int, bot_username: str = "") -> None:
    global _bot_username
    _bot_username = bot_username


def active_count() -> int:
    return sum(job.kind.startswith("music") for job in jobs.manager().active.values())


async def _get_bot_name(bot: Bot) -> str:
    return _bot_username or (await bot.me()).username or ""


def _menu_text(payload: dict) -> str:
    name = " — ".join(part for part in (payload["artist"], payload["title"]) if part)
    lines = [f"🎵 <b>{html.escape(name)}</b>", ""]
    for index, item in enumerate(payload["variants"], start=1):
        duration = item["duration"]
        length = f"{duration // 60}:{duration % 60:02}" if duration is not None else "—"
        lines.append(f"{index}. {html.escape(item['title'][:95])} <b>{length}</b> · {music.version_label(item['title'])}")
    return "\n".join(lines)


async def _show_menu(status: Message, menu_id: str, payload: dict) -> None:
    keyboard = music_choices_keyboard(menu_id, len(payload["variants"]), payload["clip"] is not None)
    if payload.get("search_query"):
        keyboard.inline_keyboard.insert(0, [InlineKeyboardButton(text="🎵 Musiqani yuklash", callback_data=f"music:{menu_id}:search")])
    keyboard.inline_keyboard.extend(music_recovery_keyboard(menu_id).inline_keyboard[:1])
    await edit_status(status, _menu_text(payload), reply_markup=keyboard, progress=False)


async def _recognize_and_send(
    bot: Bot, status: Message, chat_id: int, media_path: Path | None, duration: float | None,
    work_dir: Path, video_file_id: str | None = None, *, recognition_key: str | None = None,
) -> None:
    async def identify():
        saved = await asyncio.to_thread(cache.get_recognition, recognition_key) if recognition_key else None
        if saved is not None:
            jobs.stage("recognition_cache")
            return shazam.RecognizedTrack(**saved["track"]) if saved["track"] else None
        if media_path is None:
            raise EngineError("Fayl topilmadi. Videoni qayta yuboring.", code="MEDIA_UNAVAILABLE")
        result = await shazam.recognize_file(media_path, work_dir, duration=duration)
        if recognition_key:
            await asyncio.to_thread(cache.save_recognition, recognition_key, asdict(result) if result else None)
        return result
    if recognition_key:
        async with jobs.shared("recognition:" + recognition_key):
            track = await identify()
    else:
        track = await identify()
    if track is None:
        jobs.failed("RECOGNITION_NO_MATCH")
        log.info("recognition outcome=no_match")
        await edit_status(status,
            "Musiqa topilmadi.", reply_markup=music_recovery_keyboard(), progress=False)
        return
    await edit_status(status, f"🎵 <b>{html.escape(track.display_name)}</b>\n🔎 Variantlar qidirilmoqda…",
                      reply_markup=cancel_keyboard(jobs.current().user_id if jobs.current() else 0))
    jobs.stage("music_search")
    try:
        choices = await music.find_choices(track)
        payload = {**asdict(choices), "version": 2}
    except EngineError as exc:
        log.info("recognized song choice search unavailable code=%s", exc.code)
        payload = {"artist": track.artist, "title": track.title, "variants": [], "clip": None,
                   "version": 2, "search_query": f"{track.artist} - {track.title}",
                   "track_key": track.shazam_key}
    menu_id = await asyncio.to_thread(cache.save_music_menu, chat_id, payload, video_file_id)
    await _show_menu(status, menu_id, payload)


def is_music_text(message: Message) -> bool:
    text = (message.text or "").strip()
    return bool(text) and not text.startswith("/") and ytdlp.URL_RE.search(text) is None


@router.message(is_music_text)
@jobs.managed("music_search")
async def on_music_text(message: Message) -> None:
    status = None
    try:
        status = await ui.pending(message, message.from_user.id if message.from_user else 0)
        choices = await music.find_by_name(message.text or "")
        payload = {**asdict(choices), "version": 2}
        menu_id = await asyncio.to_thread(cache.save_music_menu, message.chat.id, payload)
        await _show_menu(status, menu_id, payload)
    except EngineError as exc:
        await _error(status, exc)
    except Exception:
        jobs.failed("MUSIC_SEARCH_FAILED")
        log.exception("music title search failed")
        if status is not None:
            await edit_status(status, "Topilmadi.",
                              reply_markup=music_recovery_keyboard(), progress=False)


async def _error(status: Message | None, exc: EngineError, menu_id: str | None = None) -> None:
    jobs.failed(exc)
    log.info("music job failed code=%s", exc.code)
    if status is not None:
        await edit_status(status, ui.error_text(exc.code), reply_markup=None if menu_id else music_recovery_keyboard(), progress=False)


@router.message(F.voice | F.video_note | F.video | F.audio |
                (F.document & (F.document.mime_type.startswith("video/") | F.document.mime_type.startswith("audio/"))))
@jobs.managed("music_recognition")
async def on_media_for_music(message: Message, bot: Bot) -> None:
    media = message.voice or message.video_note or message.video or message.audio or message.document
    if media is None:
        return
    status = None
    try:
        user_id = message.from_user.id if message.from_user else 0
        status = await ui.pending(message, user_id)
        if getattr(media, "file_size", 0) and media.file_size > settings.max_recognize_bytes:
            raise EngineError("Musiqa uchun kichikroq fayl yuboring.", code="MEDIA_TOO_LARGE")
        duration = getattr(media, "duration", None)
        recognition_key = media.file_unique_id
        saved = await asyncio.to_thread(cache.get_recognition, recognition_key)
        limits.ensure_disk_space()
        with TemporaryDirectory(prefix="vshazam_", dir=settings.data_dir) as directory:
            work_dir = Path(directory)
            jobs.protect(work_dir)
            media_path = None
            if saved is None:
                from core.transfers import download_telegram, local_file
                async with get_semaphore():
                    media_path = await local_file(bot, media.file_id, max_bytes=settings.max_recognize_bytes)
                    if media_path is None:
                        media_path = work_dir / "input.media"
                        await download_telegram(bot, media.file_id, media_path, getattr(media, "file_size", None), max_bytes=settings.max_recognize_bytes)
            await _recognize_and_send(bot, status, message.chat.id, media_path, duration, work_dir,
                                      recognition_key=recognition_key)
    except TelegramEntityTooLarge:
        await _error(status, EngineError("Bu faylni olish uchun hajmi kichikroq nusxasini yuboring.", code="MEDIA_TOO_LARGE"))
    except (FileNotFoundError, PermissionError):
        log.exception("telegram media storage is unavailable")
        await _error(status, EngineError("Faylni hozir o‘qib bo‘lmadi. Keyinroq qayta urinib ko‘ring.", code="MEDIA_UNAVAILABLE"))
    except EngineError as exc:
        await _error(status, exc)
    except Exception:
        jobs.failed("RECOGNITION_FAILED")
        log.exception("music recognition failed")
        if status is not None:
            await edit_status(status, "Musiqani aniqlab bo‘lmadi.",
                              reply_markup=music_recovery_keyboard(), progress=False)


@router.callback_query(F.data == "dl:music")
@jobs.managed("music_recognition")
async def cb_video_music(call: CallbackQuery, bot: Bot) -> None:
    message = call.message
    if not isinstance(message, Message) or (video := get_video_media(message)) is None:
        await call.answer("Video topilmadi.", show_alert=True)
        return
    status = None
    try:
        await call.answer()
        saved_menu = await asyncio.to_thread(cache.get_video_music_menu, video.file_id, message.chat.id)
        if saved_menu is not None and saved_menu[1].get("version") == 2:
            status = await ui.pending(message, call.from_user.id if getattr(call, "from_user", None) else 0)
            await _show_menu(status, *saved_menu)
            return
        status = await ui.pending(message, call.from_user.id if getattr(call, "from_user", None) else 0)
        duration = video.duration if isinstance(video, Video) else None
        recognition_key = video.file_unique_id
        saved = await asyncio.to_thread(cache.get_recognition, recognition_key)
        limits.ensure_disk_space()
        with TemporaryDirectory(prefix="vshazam_", dir=settings.data_dir) as directory:
            work_dir = Path(directory)
            jobs.protect(work_dir)
            async with get_semaphore():
                media_path = None if saved is not None else await fetch_video_for_action(bot, video, work_dir, fallback_mode="audio", max_bytes=settings.max_recognize_bytes)
            await _recognize_and_send(bot, status, message.chat.id, media_path, duration, work_dir,
                                      video_file_id=video.file_id, recognition_key=recognition_key)
    except EngineError as exc:
        await _error(status, exc)
    except Exception:
        jobs.failed("RECOGNITION_FAILED")
        log.exception("video music action failed")
        if status is not None:
            await edit_status(status, "Musiqani aniqlab bo‘lmadi.",
                              reply_markup=music_recovery_keyboard(), progress=False)


@router.callback_query(F.data.startswith("musicalt:"))
@jobs.managed("music_alternatives")
async def cb_music_alternatives(call: CallbackQuery) -> None:
    if not isinstance(call.message, Message):
        await call.answer("Menyu topilmadi.", show_alert=True)
        return
    token = (call.data or "").split(":", 1)[-1]
    payload = await asyncio.to_thread(cache.get_music_menu, token, call.message.chat.id)
    if not payload or "variants" not in payload:
        await call.answer("Menyu muddati tugagan. Qo‘shiq nomini yozib qidiring.", show_alert=True)
        return
    await call.answer()
    status = await ui.pending(call.message, call.from_user.id)
    try:
        choices = await music.find_alternatives(payload["artist"], payload["title"])
        new_payload = {**asdict(choices), "version": 2}
        menu_id = await asyncio.to_thread(cache.save_music_menu, call.message.chat.id, new_payload)
        await _show_menu(status, menu_id, new_payload)
    except EngineError as exc:
        await _error(status, exc)
    except Exception:
        jobs.failed("MUSIC_SEARCH_FAILED")
        log.exception("alternate music search failed")
        await edit_status(status, "Topilmadi.",
                          reply_markup=music_recovery_keyboard(), progress=False)


@router.callback_query(F.data == "ui:music-help")
async def cb_music_help(call: CallbackQuery) -> None:
    await call.answer()
    if isinstance(call.message, Message):
        await call.message.answer("Qo‘shiq yoki ijrochi nomini yuboring.")


@router.callback_query(F.data.startswith("music:"))
@jobs.managed("music_download")
async def cb_music_choice(call: CallbackQuery, bot: Bot) -> None:
    message = call.message
    if not isinstance(message, Message):
        await call.answer("Musiqa menyusi topilmadi.", show_alert=True)
        return
    parts = (call.data or "").split(":")
    if len(parts) != 3:
        await call.answer("Tanlov topilmadi.", show_alert=True)
        return
    _, menu_id, choice = parts
    payload = await asyncio.to_thread(cache.get_music_menu, menu_id, message.chat.id)
    if payload is None or "variants" not in payload:
        await call.answer("Menyu muddati tugagan. Musiqani qayta qidiring.", show_alert=True)
        return
    mode = "audio"
    if choice == "video":
        selected = payload["clip"]
        mode = "auto"
    elif choice == "search" and payload.get("search_query"):
        selected = {"url": "shazam:" + payload["track_key"], "title": payload["title"]}
    elif choice.isdigit() and 1 <= int(choice) <= len(payload["variants"]):
        selected = payload["variants"][int(choice) - 1]
    else:
        selected = None
    if selected is None:
        await call.answer("Bu variant topilmadi.", show_alert=True)
        return
    status = None
    try:
        await call.answer()
        markup = video_actions_keyboard() if mode == "auto" else None
        async with jobs.shared(cache.make_key(selected["url"], mode)):
            cached = await asyncio.to_thread(cache.get, selected["url"], mode)
            if cached is not None:
                try:
                    jobs.stage("cached_upload")
                    await send_cached_media(bot, message.chat.id, cached.kind, cached.file_id,
                                            caption_for(await _get_bot_name(bot)), reply_markup=markup)
                    await asyncio.to_thread(cache.put, selected["url"], mode, cached.kind, cached.file_id)
                    return
                except TelegramBadRequest:
                    await asyncio.to_thread(cache.delete, selected["url"], mode)
            status = await ui.pending(message, call.from_user.id)
            limits.ensure_disk_space()
            with TemporaryDirectory(prefix="music_choice_", dir=settings.data_dir) as directory:
                work_dir = Path(directory)
                jobs.protect(work_dir)
                async with get_semaphore():
                    if choice == "search":
                        path, job = await _download_recognized(payload["search_query"], work_dir)
                    else:
                        path, job = await ytdlp.download(selected["url"], work_dir, mode=mode)
                if path.stat().st_size > settings.max_upload_bytes:
                    await edit_status(status, "🗜 <b>Hajm moslashtirilmoqda…</b>", reply_markup=cancel_keyboard(call.from_user.id))
                    compress = postprocess.compress_audio_to_limit if mode == "audio" else postprocess.compress_to_limit
                    path = await compress(path, target_bytes=int(settings.max_upload_bytes * 0.92), duration=job.duration)
                    if mode != "audio":
                        dimensions = await postprocess.probe_dimensions(path)
                        job.width, job.height = dimensions or (None, None)
                if path.stat().st_size > settings.max_upload_bytes:
                    raise EngineError("Tanlangan fayl hajm limitidan katta.", code="MEDIA_TOO_LARGE")
                jobs.stage("upload")
                sent = await send_media(bot, chat_id=message.chat.id, path=path,
                    caption=caption_for(await _get_bot_name(bot)), duration=job.duration,
                    title=selected["title"], performer=payload["artist"], width=job.width, height=job.height, reply_markup=markup)
                extracted = extract_file_id(sent)
                if extracted is not None:
                    kind, file_id = extracted
                    await asyncio.to_thread(cache.put, selected["url"], mode, kind, file_id)
            try:
                await status.delete()
                ui.forget(status)
            except TelegramBadRequest:
                pass
    except EngineError as exc:
        await _error(status, exc, menu_id)
    except RuntimeError as exc:
        await _error(status, EngineError(str(exc), code="MEDIA_PROCESSING_FAILED"), menu_id)
    except Exception:
        jobs.failed("MUSIC_DELIVERY_FAILED")
        log.exception("music choice delivery failed")
        if status is not None:
            await edit_status(status, "Yuklab bo‘lmadi.",
                              reply_markup=None, progress=False)


async def _download_recognized(query: str, work_dir: Path):
    error = None
    for prefix in ("ytsearch", "scsearch"):
        try:
            return await asyncio.wait_for(ytdlp.search_and_download(query, work_dir / prefix, mode="audio", prefix=prefix), timeout=90)
        except asyncio.TimeoutError:
            error = EngineError("Musiqani yuklash vaqti tugadi.", code="SOURCE_UNAVAILABLE")
        except EngineError as exc:
            error = exc
    raise error
