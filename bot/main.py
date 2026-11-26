"""SaveBot entrypoint: `python -m bot.main`."""

from __future__ import annotations

import asyncio
import logging
import os
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from bot.config import settings
from bot.handlers import download, start

log = logging.getLogger("savebot")


def _prepare_environment() -> None:
    # yt-dlp needs to find deno / aria2c; they live in our bundled bin/.
    if settings.bin_dir.exists():
        os.environ["PATH"] = f"{settings.bin_dir}:{os.environ.get('PATH', '')}"
    settings.data_dir.mkdir(parents=True, exist_ok=True)


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    logging.getLogger("aiogram").setLevel(logging.WARNING)

    if not settings.bot_token:
        sys.exit(
            "BOT_TOKEN is not set.\n"
            "  1. Talk to @BotFather on Telegram → /newbot\n"
            "  2. cp .env.example .env\n"
            "  3. Put the token into .env as BOT_TOKEN=...\n"
            "  4. Run this again."
        )

    _prepare_environment()

    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    try:
        dp = Dispatcher()
        dp.include_router(start.router)
        dp.include_router(download.router)

        download.setup(settings.global_concurrency)

        me = await bot.get_me()
        log.info("SaveBot online as @%s (id=%s)", me.username, me.id)
        log.info(
            "limits: %s MB upload · %s concurrent downloads · data dir %s",
            settings.max_upload_mb, settings.global_concurrency, settings.data_dir,
        )

        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
