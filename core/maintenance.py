"""Background disk watchdog and cache cleanup."""

from __future__ import annotations

import asyncio
import logging

from bot.config import settings
from core import limits

log = logging.getLogger(__name__)


async def run_periodically(stop_event: asyncio.Event) -> None:
    """Run one cleanup pass at startup, then every `MAINTENANCE_INTERVAL` seconds."""
    while not stop_event.is_set():
        try:
            result = await asyncio.to_thread(limits.run_cleanup)
            if any(result.get(key) for key in ("dirs", "partials", "cache")):
                log.info(
                    "maintenance: removed %s dirs, %s partial files, %s cache rows",
                    result["dirs"],
                    result["partials"],
                    result["cache"],
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - maintenance must never kill the bot
            log.exception("maintenance pass failed")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=settings.maintenance_interval)
        except asyncio.TimeoutError:
            continue
