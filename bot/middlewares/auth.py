"""Blocklist enforcement + lightweight user registry."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message, TelegramObject

from bot.config import settings
from core import users

log = logging.getLogger(__name__)


class AuthMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is not None:
            if user.id not in settings.admin_ids:
                refusal = None
                if settings.allowed_user_ids and user.id not in settings.allowed_user_ids:
                    refusal = "🔒 Bu bot hozircha yopiq."
                elif users.is_blocked(user.id):
                    refusal = "🚫 Siz bloklangansiz."
                if refusal:
                    try:
                        if isinstance(event, CallbackQuery):
                            await event.answer(refusal, show_alert=True)
                        elif isinstance(event, Message):
                            await event.answer(refusal)
                    except TelegramAPIError:
                        log.debug("could not deliver access refusal")
                    return None
            # The gate is in-memory, so a repeat update costs a dict lookup;
            # the (rare) write happens off the event loop.
            if users.claim_touch(user.id):
                try:
                    await asyncio.to_thread(
                        users.touch, user.id, user.username, user.first_name
                    )
                except Exception:  # noqa: BLE001 - registry must never break updates
                    log.debug("could not record user %s", user.id, exc_info=True)

        return await handler(event, data)
