"""Simple per-user anti-spam throttle for expensive updates."""

from __future__ import annotations

import time
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from engines import ytdlp


class ThrottleMiddleware(BaseMiddleware):
    def __init__(self, interval: float = 0.7, max_entries: int = 10_000) -> None:
        self.interval = max(0.0, interval)
        self.max_entries = max_entries
        self._last: dict[int, float] = {}

    def _is_expensive(self, event: TelegramObject) -> bool:
        if isinstance(event, CallbackQuery):
            data = event.data or ""
            # Cancelling must always work instantly.
            return not data.startswith("dl:cancel:")
        if isinstance(event, Message):
            text = (event.text or "").strip()
            if text.startswith("/"):
                return False
            has_media = any(
                getattr(event, attr, None) is not None
                for attr in ("voice", "video_note", "video", "document", "audio", "photo")
            )
            return has_media or bool(ytdlp.URL_RE.search(text))
        return False

    def _prune(self) -> None:
        if len(self._last) <= self.max_entries:
            return
        cutoff = time.monotonic() - 300
        self._last = {uid: ts for uid, ts in self._last.items() if ts >= cutoff}

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if self.interval <= 0 or not self._is_expensive(event):
            return await handler(event, data)

        user = getattr(event, "from_user", None)
        if user is None:
            return await handler(event, data)

        now = time.monotonic()
        last = self._last.get(user.id)
        if last is not None and now - last < self.interval:
            if isinstance(event, CallbackQuery):
                await event.answer("⏳ Biroz kuting…")
            elif isinstance(event, Message):
                await event.answer("⏳ Iltimos, biroz kuting.")
            return None

        self._last[user.id] = now
        self._prune()
        return await handler(event, data)
