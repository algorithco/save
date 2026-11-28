""" /start, /help, /settings and UI navigation callbacks. """

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message

from bot.config import settings
from bot.keyboards.inline import back_home_keyboard, settings_keyboard, start_keyboard
from bot.prefs import MODE_LABELS, Mode, get_mode, set_mode

router = Router()


def _welcome_text(user_id: int) -> str:
    mode_label = MODE_LABELS[get_mode(user_id)]
    return (
        "<b>SaveBot</b> — video, audio va musiqa topuvchi tezkor bot.\n\n"
        "📎 <b>Havola yuboring</b> — video, audio yoki rasm/albom yuklab beraman.\n"
        "🎵 <b>Ovozli xabar, aylana video yoki video yuboring</b> — ichidagi original musiqani topib beraman.\n"
        "📥 <b>/playlist</b> — playlistdan bir nechta elementni yuklab beraman.\n\n"
        f"⚙️ <b>Joriy rejim:</b> {mode_label}\n"
        f"📦 <b>Maksimal hajm:</b> {settings.max_upload_mb} MB\n\n"
        "<i>Masalan:</i> <code>https://youtu.be/dQw4w9WgXcQ</code>"
    )


def _help_text() -> str:
    return (
        "<b>📖 Qo‘llanma</b>\n\n"
        "<b>Qo‘llab-quvvatlanadigan saytlar:</b>\n"
        "YouTube, Shorts, Instagram, TikTok, X/Twitter, Facebook, Reddit, "
        "Twitch, Vimeo, SoundCloud, VK, Pinterest, Pixiv, Tumblr, "
        "DeviantArt, Bluesky va 1000+ boshqa manbalar.\n"
        "Rasm va albomlar <b>gallery-dl</b>, videolar <b>yt-dlp</b> orqali olinadi.\n\n"
        "<b>Musiqa topish (Shazam):</b>\n"
        "• Ovozli xabar, aylana video yoki oddiy video tashlang — qo‘shiqning to‘liq original versiyasini topib beraman.\n"
        "• Havola orqali yuklangan har bir video ostida ham <b>🎵 Musiqani yuklash</b> tugmasi chiqadi.\n\n"
        "<b>Playlist:</b>\n"
        "• <code>/playlist &lt;havola&gt;</code> — birinchi bir nechta elementni yuklaydi "
        f"(hozir {settings.playlist_limit} ta).\n\n"
        "<b>Buyruqlar:</b>\n"
        "/start — bosh menyu\n"
        "/settings — yuklash sifatini tanlash\n"
        "/playlist — playlist yuklash\n"
        "/help — yordam"
    )


def _settings_text(user_id: int) -> str:
    current = MODE_LABELS[get_mode(user_id)]
    from bot.prefs import CIRCLE_MAX_SECONDS
    return (
        "<b>⚙️ Yuklash rejimi</b>\n\n"
        f"Hozirgi tanlov: <b>{current}</b>\n\n"
        "• <b>Auto</b> — qisqa videolarda tezkor bitta oqim, uzun videolarda eng yaxshi sifat\n"
        "• <b>Tezkor (720p)</b> — minimal hajm va eng yuqori tezlik\n"
        "• <b>Faqat audio</b> — videodan faqat audio (M4A) ajratib oladi\n"
        f"• <b>Aylana video</b> — Telegram aylana (video_note) formatiga o'giradi (max {CIRCLE_MAX_SECONDS}s)"
    )


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    uid = message.from_user.id if message.from_user else 0
    await message.answer(_welcome_text(uid), reply_markup=start_keyboard())


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(_help_text(), reply_markup=back_home_keyboard())


@router.message(Command("settings"))
async def cmd_settings(message: Message) -> None:
    uid = message.from_user.id if message.from_user else 0
    mode = get_mode(uid)
    await message.answer(_settings_text(uid), reply_markup=settings_keyboard(mode))


@router.callback_query(F.data == "ui:home")
async def cb_home(call: CallbackQuery) -> None:
    uid = call.from_user.id
    if call.message:
        await call.message.edit_text(_welcome_text(uid), reply_markup=start_keyboard())
    await call.answer()


@router.callback_query(F.data == "ui:help")
async def cb_help(call: CallbackQuery) -> None:
    if call.message:
        await call.message.edit_text(_help_text(), reply_markup=back_home_keyboard())
    await call.answer()


@router.callback_query(F.data == "ui:settings")
async def cb_settings(call: CallbackQuery) -> None:
    uid = call.from_user.id
    mode = get_mode(uid)
    if call.message:
        await call.message.edit_text(_settings_text(uid), reply_markup=settings_keyboard(mode))
    await call.answer()


@router.callback_query(F.data.startswith("ui:mode:"))
async def cb_set_mode(call: CallbackQuery) -> None:
    uid = call.from_user.id
    raw_mode = (call.data or "").split("ui:mode:", 1)[-1]
    mode: Mode = set_mode(uid, raw_mode)  # type: ignore[arg-type]
    if call.message:
        await call.message.edit_text(_settings_text(uid), reply_markup=settings_keyboard(mode))
    await call.answer(f"Tanlandi: {MODE_LABELS[mode]}")
