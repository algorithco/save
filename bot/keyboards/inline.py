"""Inline keyboards for SaveBot UI."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.prefs import MODE_LABELS, VideoQuality


def start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⚙️ Video sifati", callback_data="ui:settings"),
                InlineKeyboardButton(text="📖 Yordam", callback_data="ui:help"),
            ],
        ]
    )


def back_home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⚙️ Video sifati", callback_data="ui:settings"),
                InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="ui:home"),
            ],
        ]
    )


def settings_keyboard(current: VideoQuality) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for mode, label in MODE_LABELS.items():
        prefix = "✓ " if mode == current else ""
        rows.append(
            [InlineKeyboardButton(text=f"{prefix}{label}", callback_data=f"ui:mode:{mode}")]
        )
    rows.append([InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="ui:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel_keyboard(user_id: int) -> InlineKeyboardMarkup:
    from core.jobs import current
    job = current()
    data = f"dl:cancel:{user_id}" + (f":{job.id}" if job else "")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✖️ Bekor qilish", callback_data=data)]
        ]
    )


def video_actions_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🎵 Musiqani topish", callback_data="dl:music"),
                InlineKeyboardButton(text="⭕ Aylana video", callback_data="dl:circle"),
            ],
        ]
    )


def music_choices_keyboard(menu_id: str, count: int, has_video: bool) -> InlineKeyboardMarkup:
    rows = []
    if has_video:
        rows.append([InlineKeyboardButton(text="🎞 Video", callback_data=f"music:{menu_id}:video")])
    if count:
        rows.append([
            InlineKeyboardButton(text=str(index), callback_data=f"music:{menu_id}:{index}")
            for index in range(1, count + 1)
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def music_recovery_keyboard(menu_id: str | None = None) -> InlineKeyboardMarkup:
    rows = []
    if menu_id:
        rows.append([InlineKeyboardButton(text="🔎 Boshqa variantlar", callback_data=f"musicalt:{menu_id}")])
    rows.append([InlineKeyboardButton(text="✍️ Nom bilan qidirish", callback_data="ui:music-help")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def playlist_keyboard(token: str, has_seed: bool, limit: int) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"📥 {limit} tagacha yuklash", callback_data=f"playlist:{token}")]]
    if has_seed:
        rows.append([InlineKeyboardButton(text="🎵 Faqat shu trek", callback_data=f"seed:{token}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
