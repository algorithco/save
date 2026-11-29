"""Inline keyboards for SaveBot UI."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.prefs import MODE_LABELS, VideoQuality


def start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⚙️ Sifat rejimi", callback_data="ui:settings"),
                InlineKeyboardButton(text="📖 Qo‘llanma", callback_data="ui:help"),
            ],
        ]
    )


def back_home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⚙️ Sifat rejimi", callback_data="ui:settings"),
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
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✖️ Bekor qilish", callback_data=f"dl:cancel:{user_id}")]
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
    rows.append([
        InlineKeyboardButton(text=str(index), callback_data=f"music:{menu_id}:{index}")
        for index in range(1, count + 1)
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)
