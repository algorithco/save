"""SaveBot entrypoint: `python -m bot.main`."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from contextlib import suppress
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import SimpleFilesPathWrapper, TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.types import BotCommand
from aiogram.exceptions import TelegramUnauthorizedError

from bot.config import settings
from bot.handlers import admin, download, recognize, start
from bot.middlewares.auth import AuthMiddleware
from bot.middlewares.throttle import ThrottleMiddleware
from core import maintenance, jobs, cache, health
from uploader import close_shared_session

log = logging.getLogger("savebot")


def _prepare_environment() -> None:
    # yt-dlp needs to find deno / aria2c; they live in our bundled bin/.
    if settings.bin_dir.exists():
        os.environ["PATH"] = f"{settings.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.bot_api_data_dir.mkdir(parents=True, exist_ok=True)


def _create_bot() -> Bot:
    if settings.bot_api_url:
        wrapper = SimpleFilesPathWrapper(
            server_path=Path("/var/lib/telegram-bot-api"),
            local_path=settings.bot_api_data_dir,
        )
        api = TelegramAPIServer.from_base(
            settings.bot_api_url,
            is_local=settings.bot_api_local,
            wrap_local_file=wrapper,
        )
        session = AiohttpSession(api=api, timeout=float(settings.upload_timeout))
    else:
        session = AiohttpSession(timeout=float(settings.upload_timeout))

    session.middleware(health.PollingHealth())
    return Bot(
        token=settings.bot_token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


async def main() -> None:
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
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
    for warning in settings.warnings:
        log.warning("config: %s", warning)

    bot = _create_bot()
    maintenance_task: asyncio.Task[None] | None = None
    health_task: asyncio.Task[None] | None = None
    stop_event = asyncio.Event()
    try:
        dp = Dispatcher()
        dp.message.middleware(AuthMiddleware())
        dp.callback_query.middleware(AuthMiddleware())
        dp.message.middleware(ThrottleMiddleware(settings.user_rate_limit))
        dp.callback_query.middleware(ThrottleMiddleware(settings.user_rate_limit))

        dp.include_router(start.router)
        dp.include_router(admin.router)
        dp.include_router(recognize.router)
        dp.include_router(download.router)

        try:
            me = await bot.get_me()
        except TelegramUnauthorizedError as exc:
            log.critical("startup failed: invalid Telegram authorization")
            raise SystemExit(78) from exc
        cache.set_bot_scope(me.id)
        await jobs.initialize()
        bot_username = me.username or ""
        recognize.setup(settings.global_concurrency, bot_username=bot_username)
        download.setup(settings.global_concurrency, bot_username=bot_username)

        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Bosh menyu"),
                BotCommand(command="settings", description="Video sifatini tanlash"),
                BotCommand(command="playlist", description="Playlistdan bir nechta media"),
                BotCommand(command="help", description="Qo‘llanma"),
            ]
        )

        maintenance_task = asyncio.create_task(maintenance.run_periodically(stop_event))
        health_task = asyncio.create_task(health.watch(dp, stop_event))

        api_mode = (
            f"local ({settings.bot_api_url}, local_files={settings.bot_api_local})"
            if settings.is_local_api
            else "cloud (api.telegram.org)"
        )
        log.info("SaveBot online as @%s (id=%s)", me.username, me.id)
        log.info(
            "api: %s · limits: %s MB upload · %s concurrent downloads · timeout %ss · data dir %s",
            api_mode,
            settings.max_upload_mb,
            settings.global_concurrency,
            settings.upload_timeout,
            settings.data_dir,
        )

        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
        if health.state.auth_failed:
            raise SystemExit(78)
    finally:
        stop_event.set()
        if health_task is not None:
            health_task.cancel()
            with suppress(asyncio.CancelledError):
                await health_task
        if maintenance_task is not None:
            maintenance_task.cancel()
            with suppress(asyncio.CancelledError):
                await maintenance_task
        await jobs.manager().close()
        await close_shared_session()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
