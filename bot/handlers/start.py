""" /start, /help, /settings and UI navigation callbacks. """

from __future__ import annotations

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message

from bot.config import settings
from bot.keyboards.inline import back_home_keyboard, settings_keyboard, start_keyboard
from bot.prefs import MODE_LABELS, get_mode, set_mode

router = Router()


def _welcome_text(user_id: int) -> str:
    mode_label = MODE_LABELS[get_mode(user_id)]
    return (
        "<b>SaveBot</b> — video, audio va musiqa topuvchi tezkor bot.\n\n"
        "🔎 <b>Qo‘shiq yoki ijrochi nomini yozing</b> — 5 tagacha variantni topib beraman.\n"
        "📎 <b>Havola yuboring</b> — video, audio yoki rasm/albom yuklab beraman.\n"
        "🎵 <b>Ovozli xabar, aylana video yoki video yuboring</b> — ichidagi musiqani topib, variantlarini ko‘rsataman.\n"
        "📥 <b>/playlist</b> — playlistdan bir nechta elementni yuklab beraman.\n\n"
        f"⚙️ <b>Video sifati:</b> {mode_label}\n"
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
        "<b>Musiqa qidirish:</b>\n"
        "• Qo‘shiq yoki ijrochi nomini yozing. Masalan: <code>BODIEV Karavan</code>.\n"
        "• Ovozli xabar, aylana video yoki oddiy video tashlang — qo‘shiqning 5 tagacha variantini topib beraman.\n"
        "• Video ostidagi <b>🎵 Musiqani topish</b> tugmasi orqali undagi musiqani qidiring.\n"
        "• Raqamli tugmalar audioni, <b>🎞 Video</b> esa topilgan klipni yuboradi.\n"
        "• <b>⭕ Aylana video</b> tugmasi videoning dastlabki 60 soniyasidan aylana video yasaydi.\n\n"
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
    return (
        "<b>⚙️ Video sifati</b>\n\n"
        f"Hozirgi tanlov: <b>{current}</b>\n\n"
        "• <b>Auto</b> — qisqa videolarda tezkor bitta oqim, uzun videolarda eng yaxshi sifat\n"
        "• <b>Tezkor (720p)</b> — kichikroq hajm va tez yuklash\n\n"
        "Musiqa va aylana video tugmalari yuklangan video ostida chiqadi."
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
    mode = set_mode(uid, raw_mode)
    if isinstance(call.message, Message):
        try:
            await call.message.edit_text(_settings_text(uid), reply_markup=settings_keyboard(mode))
        except TelegramBadRequest as exc:
            if "message is not modified" not in exc.message.lower():
                raise
    await call.answer(f"Tanlandi: {MODE_LABELS[mode]}")
