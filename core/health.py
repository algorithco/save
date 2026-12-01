"""Observe polling health and expose a credential-free status snapshot."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from functools import lru_cache
from dataclasses import dataclass

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramUnauthorizedError

from bot.config import settings
from core import jobs, providers

log = logging.getLogger(__name__)


@dataclass
class State:
    last_poll: float = 0
    consecutive_errors: int = 0
    auth_failed: bool = False


state = State()


@lru_cache(maxsize=1)
def release_id() -> str:
    try:
        return json.loads((settings.base_dir / "RELEASE.json").read_text())["release"]
    except (OSError, ValueError, KeyError):
        return "development"


class PollingHealth(BaseRequestMiddleware):
    async def __call__(self, make_request, bot, method):
        polling = method.__api_method__ == "getUpdates"
        try:
            response = await make_request(bot, method)
        except TelegramUnauthorizedError:
            if polling:
                state.auth_failed = True
                log.critical("polling stopped: Telegram rejected bot authorization; operator action required")
            raise
        except Exception:
            if polling:
                state.consecutive_errors += 1
            raise
        if polling:
            state.last_poll = time.time()
            state.consecutive_errors = 0
        return response


def snapshot() -> dict:
    age = round(time.time() - state.last_poll, 1) if state.last_poll else None
    mgr = jobs.manager()
    return {
        "ok": not state.auth_failed and age is not None and age < 60,
        "last_poll_age_seconds": age, "poll_errors": state.consecutive_errors,
        "auth_failed": state.auth_failed, "active_jobs": len(mgr.active),
        "queued_jobs": sum(job.state == "queued" for job in mgr.active.values()),
        "provider_cooldowns": providers.status(), "checked_at": int(time.time()),
        "release": release_id(),
    }


async def watch(dispatcher, stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        data = snapshot()
        def write(data=data):
            path = settings.data_dir / "health.json"
            temporary = path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(data), encoding="utf-8")
            temporary.replace(path)
        try:
            await asyncio.to_thread(write)
        except OSError:
            log.warning("could not write health snapshot")
        if state.auth_failed:
            await dispatcher.stop_polling()
            return
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=5)
        except asyncio.TimeoutError:
            continue
