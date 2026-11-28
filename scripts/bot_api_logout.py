"""Log out the bot from Telegram's cloud Bot API before switching to a Local Bot API server.

Usage:
    .venv/bin/python scripts/bot_api_logout.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from aiogram import Bot

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.config import settings  # noqa: E402


async def main() -> None:
    if not settings.bot_token:
        sys.exit("BOT_TOKEN is not set in .env")

    bot = Bot(token=settings.bot_token)
    try:
        ok = await bot.log_out()
        if ok:
            print("Logged out from cloud Bot API (api.telegram.org). You can now start with BOT_API_URL.")
        else:
            print("logOut returned False.")
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
