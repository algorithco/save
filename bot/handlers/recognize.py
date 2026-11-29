"""Recognize songs from voice messages, video notes, uploaded videos, or delivered videos."""

from __future__ import annotations

import asyncio
import html
import logging
import shutil
import time
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from weakref import WeakValueDictionary

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramEntityTooLarge
from aiogram.types import CallbackQuery, Message, Video

from bot.config import settings
from bot.keyboards.inline import music_choices_keyboard, video_actions_keyboard
from bot.handlers.download import edit_status, fetch_video_for_action, get_semaphore
from core import cache
from engines import music, postprocess, shazam, ytdlp
from engines.base import EngineError
from uploader import (
    caption_for, extract_file_id, get_video_media, send_cached_media, send_media,
)

log = logging.getLogger(__name__)
router = Router()

_bot_username: str = ""
_active_users: set[int] = set()
_active_buttons: set[tuple[int, str]] = set()
_active_choices: set[tuple[int, int]] = set()
_download_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def setup(concurrency: int, bot_username: str = "") -> None:
    global _bot_username
    _ = concurrency
    _bot_username = bot_username


def active_count() -> int:
    return len(_active_users) + len(_active_buttons) + len(_active_choices)


async def _get_bot_name(bot: Bot) -> str:
    if _bot_username:
        return _bot_username
    return (await bot.me()).username or ""


def _menu_text(payload: dict) -> str:
    name = " — ".join(part for part in (payload["artist"], payload["title"]) if part)
    lines = [f"🎵 <b>{html.escape(name)}</b>", ""]
    for index, item in enumerate(payload["variants"], start=1):
        duration = item["duration"]
        length = f"{duration // 60}:{duration % 60:02}" if duration is not None else "—"
        lines.append(f"{index}. {html.escape(item['title'][:160])} <b>{length}</b>")
    return "\n".join(lines)


async def _show_menu(status: Message, menu_id: str, payload: dict) -> None:
    await edit_status(
        status, _menu_text(payload),
        reply_markup=music_choices_keyboard(menu_id, len(payload["variants"]), payload["clip"] is not None),
    )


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
        await edit_status(status, "😔 Qo‘shiqni aniqlab bo‘lmadi. Aniqroq yoki shovqinsiz qismini yuborib ko‘ring.")
        return
    await edit_status(status, f"🎵 <b>{html.escape(track.display_name)}</b>\n🔎 Variantlar qidirilmoqda…")
    choices = await music.find_choices(track)
    payload = asdict(choices)
    menu_id = cache.save_music_menu(chat_id, payload, video_file_id)
    await _show_menu(status, menu_id, payload)


def is_music_text(message: Message) -> bool:
    text = (message.text or "").strip()
    return bool(text) and not text.startswith("/") and ytdlp.URL_RE.search(text) is None


@router.message(is_music_text)
async def on_music_text(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if user_id in _active_users:
        await message.answer("⏳ Oldingi qidiruv tugashini kuting.")
        return
    _active_users.add(user_id)
    status: Message | None = None
    try:
        status = await message.answer("🔎 <b>Musiqa qidirilmoqda…</b>")
        async with get_semaphore():
            choices = await music.find_by_name(message.text or "")
        payload = asdict(choices)
        menu_id = cache.save_music_menu(message.chat.id, payload)
        await _show_menu(status, menu_id, payload)
    except EngineError as exc:
        if status is not None:
            await edit_status(status, f"❌ {html.escape(str(exc))}")
    except Exception:  # noqa: BLE001
        log.exception("music title search failed for chat %s", message.chat.id)
        if status is not None:
            await edit_status(status, "❌ Qidiruv bajarilmadi. Qo‘shiq yoki ijrochi nomini qayta yozing.")
    finally:
        _active_users.discard(user_id)


@router.message(F.voice | F.video_note | F.video | (F.document & F.document.mime_type.startswith("video/")))
async def on_media_for_music(message: Message, bot: Bot) -> None:
    """Identify the song and display its available recordings."""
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
    """Find the soundtrack of the video whose button was pressed."""
    message = call.message
    if not isinstance(message, Message):
        await call.answer("Video topilmadi.", show_alert=True)
        return
    video = get_video_media(message)
    if video is None:
        await call.answer("Video topilmadi.", show_alert=True)
        return

    key = (message.chat.id, video.file_unique_id)
    if key in _active_buttons:
        await call.answer("⏳ Musiqa allaqachon qidirilmoqda…")
        return

    _active_buttons.add(key)
    status: Message | None = None
    try:
        await call.answer("🔎 Musiqa aniqlanmoqda…")
        saved = cache.get_video_music_menu(video.file_id, message.chat.id)
        if saved is not None:
            status = await message.reply("🎵 <b>Musiqa variantlari</b>")
            await _show_menu(status, *saved)
            return

        status = await message.reply("🔎 <b>Videodagi musiqa aniqlanmoqda…</b>")
        duration = video.duration if isinstance(video, Video) else None
        async with get_semaphore():
            with TemporaryDirectory(prefix="vshazam_", dir=settings.data_dir) as directory:
                work_dir = Path(directory)
                media_path = await fetch_video_for_action(bot, video, work_dir, fallback_mode="audio")
                await _recognize_and_send(
                    bot,
                    status=status,
                    chat_id=message.chat.id,
                    media_path=media_path,
                    duration=duration,
                    work_dir=work_dir,
                    video_file_id=video.file_id,
                )
    except EngineError as exc:
        if status is not None:
            await edit_status(status, f"❌ {html.escape(str(exc))}")
    except Exception:  # noqa: BLE001
        log.exception("video music button failed for message %s", message.message_id)
        if status is not None:
            await edit_status(status, "❌ Musiqani topishda xatolik yuz berdi.")
    finally:
        _active_buttons.discard(key)


@router.callback_query(F.data.startswith("music:"))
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
    payload = cache.get_music_menu(menu_id, message.chat.id)
    if payload is None:
        await call.answer("Menyu muddati tugagan. Musiqani qayta qidiring.", show_alert=True)
        return
    mode = "audio"
    if choice == "video":
        selected = payload["clip"]
        mode = "auto"
    elif choice.isdigit() and 1 <= int(choice) <= len(payload["variants"]):
        selected = payload["variants"][int(choice) - 1]
    else:
        selected = None
    if selected is None:
        await call.answer("Bu variant topilmadi.", show_alert=True)
        return
    key = (message.chat.id, call.from_user.id)
    if key in _active_choices:
        await call.answer("⏳ Oldingi tanlov yuklanmoqda…")
        return

    _active_choices.add(key)
    status: Message | None = None
    try:
        await call.answer("⬇️ Tanlangan variant yuklanmoqda…")
        lock_key = cache.make_key(selected["url"], mode)
        lock = _download_locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            markup = video_actions_keyboard() if mode == "auto" else None
            cached = cache.get(selected["url"], mode)
            if cached is not None:
                try:
                    await send_cached_media(
                        bot, message.chat.id, cached.kind, cached.file_id,
                        caption_for(await _get_bot_name(bot)), reply_markup=markup,
                    )
                    return
                except TelegramBadRequest:
                    cache.delete(selected["url"], mode)
            status = await message.reply(f"⬇️ <b>{html.escape(selected['title'][:160])}</b>")
            async with get_semaphore():
                with TemporaryDirectory(prefix="music_choice_", dir=settings.data_dir) as directory:
                    path, job = await ytdlp.download(selected["url"], Path(directory), mode=mode)
                    if path.stat().st_size > settings.max_upload_bytes:
                        await edit_status(status, "🗜 <b>Hajm moslashtirilmoqda…</b>")
                        if mode == "audio":
                            path = await postprocess.compress_audio_to_limit(
                                path, target_bytes=int(settings.max_upload_bytes * 0.92), duration=job.duration,
                            )
                        else:
                            path = await postprocess.compress_to_limit(
                                path, target_bytes=int(settings.max_upload_bytes * 0.92), duration=job.duration,
                            )
                    if path.stat().st_size > settings.max_upload_bytes:
                        raise EngineError("Tanlangan fayl Telegram hajm limitidan katta.")
                    sent = await send_media(
                        bot, chat_id=message.chat.id, path=path,
                        caption=caption_for(await _get_bot_name(bot)), duration=job.duration,
                        title=selected["title"], performer=payload["artist"],
                        width=job.width, height=job.height, reply_markup=markup,
                    )
                    extracted = extract_file_id(sent)
                    if extracted is not None:
                        kind, file_id = extracted
                        cache.put(selected["url"], mode, kind, file_id)
            try:
                await status.delete()
            except TelegramBadRequest:
                pass
    except (EngineError, RuntimeError) as exc:
        if status is not None:
            await edit_status(status, f"❌ {html.escape(str(exc))}")
    except Exception:  # noqa: BLE001
        log.exception("music choice download failed for message %s", message.message_id)
        if status is not None:
            await edit_status(status, "❌ Tanlangan variantni yuklab bo‘lmadi. Boshqasini tanlang.")
    finally:
        _active_choices.discard(key)
