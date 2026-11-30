"""One small, reusable waiting message instead of a running commentary in the chat."""
from __future__ import annotations

import time
from typing import Any

from aiogram.exceptions import TelegramBadRequest

from bot.keyboards.inline import cancel_keyboard
from core import jobs

_messages: dict[tuple[int, int, int], tuple[Any, float]] = {}
_renders: dict[tuple[int, int], tuple[str, str | None]] = {}


def render_key(message) -> tuple[int, int] | None:
    identifier = getattr(message, "message_id", None)
    chat = getattr(message, "chat", None)
    return (chat.id, identifier) if chat and isinstance(identifier, int) else None


def unchanged(message, text: str, markup) -> bool:
    key = render_key(message)
    return bool(key and _renders.get(key) == (text, markup.model_dump_json() if markup else None))


def remember(message, text: str, markup) -> None:
    key = render_key(message)
    if key:
        if len(_renders) >= 512:
            _renders.pop(next(iter(_renders)))
        _renders[key] = (text, markup.model_dump_json() if markup else None)


def forget(message) -> None:
    for key in list(_messages):
        if _messages[key][0] is message:
            _messages.pop(key, None)
    key = render_key(message)
    if key:
        _renders.pop(key, None)


async def pending(message, user_id: int):
    now = time.monotonic()
    for key in list(_messages):
        if now - _messages[key][1] > 600:
            _messages.pop(key, None)
    if len(_messages) >= 512:
        _messages.pop(next(iter(_messages)))
    message_id = getattr(message, "message_id", None)
    key = (message.chat.id, message_id, user_id) if isinstance(message_id, int) else None
    previous = _messages.get(key) if key else None
    if previous is None and key:
        for owner_key, candidate in _messages.items():
            if owner_key[0] == message.chat.id and owner_key[2] == user_id and getattr(candidate[0], "message_id", None) == message_id:
                previous = candidate
                key = owner_key
                break
    markup = cancel_keyboard(user_id)
    if previous:
        status = previous[0]
        try:
            await status.edit_text("⏳", reply_markup=markup)
            remember(status, "⏳", markup)
            _messages[key] = (status, now)
            jobs.attach(status)
            return status
        except TelegramBadRequest as exc:
            if "not modified" in str(exc).lower():
                jobs.attach(status)
                return status
    status = await message.answer("⏳", reply_markup=markup)
    remember(status, "⏳", markup)
    if key:
        _messages[key] = (status, now)
    jobs.attach(status)
    return status


def error_text(code: str) -> str:
    if code == "INVALID_URL":
        return "To‘g‘ri havola yuboring."
    if code == "NO_AUDIO_STREAM":
        return "Videoda audio yo‘q."
    if code == "RECOGNITION_NO_MATCH":
        return "Musiqa topilmadi."
    if code == "MUSIC_NOT_FOUND":
        return "Boshqa variant topilmadi."
    if code in {"RECOGNITION_PROVIDER_ERROR", "RECOGNITION_TIMEOUT"}:
        return "Musiqani aniqlab bo‘lmadi."
    if code in {"MEDIA_TOO_LARGE", "DOWNLOAD_TOO_LARGE"}:
        return "Fayl juda katta."
    return "Yuklab bo‘lmadi."
