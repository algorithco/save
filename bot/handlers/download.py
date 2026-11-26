"""Core flow: link -> probe -> download (with live progress) -> send."""

from __future__ import annotations

import asyncio
import html
import logging
import shutil
import time
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import Message

from bot.config import settings
from engines import postprocess, ytdlp
from uploader import caption_for, fetch_thumbnail, send_media

log = logging.getLogger(__name__)
router = Router()

_semaphore: asyncio.Semaphore | None = None
_active: set[int] = set()

EDIT_INTERVAL = 1.5  # seconds between progress edits (1 msg/sec chat limit)


def setup(concurrency: int) -> None:
    global _semaphore
    _semaphore = asyncio.Semaphore(concurrency)


def _sem() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(settings.global_concurrency)
    return _semaphore


def _fmt_duration(seconds: float | None) -> str:
    if not seconds:
        return "—"
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _bar(pct: float, width: int = 12) -> str:
    filled = max(0, min(width, round(pct / 100 * width)))
    return "█" * filled + "░" * (width - filled)


async def _edit(message: Message, text: str) -> None:
    """Edit a status message, swallowing 'not modified' and rate-limit errors."""
    for attempt in range(3):
        try:
            await message.edit_text(text)
            return
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 0.5)
        except TelegramBadRequest:
            return  # e.g. "message is not modified"
        except Exception:  # noqa: BLE001
            log.debug("status edit failed", exc_info=True)
            return
    _ = attempt


@router.message(F.text)
async def on_text(message: Message, bot: Bot) -> None:
    text = (message.text or "").strip()
    match = ytdlp.URL_RE.search(text)
    if not match:
        await message.answer(
            "Send me a link and I'll fetch it.\n\n"
            "Example:\n<code>https://youtu.be/dQw4w9WgXcQ</code>"
        )
        return

    url = match.group(0)
    user_id = message.from_user.id if message.from_user else 0

    if user_id in _active:
        await message.answer("⏳ You already have a download running — one at a time.")
        return

    _active.add(user_id)
    status = await message.answer("🔎 <b>Checking link…</b>")
    job_dir = settings.data_dir / f"{user_id}_{int(time.time())}"

    try:
        async with _sem():
            await _run(bot, status, url, job_dir)
    except ytdlp.DownloadError as exc:
        await _edit(status, f"❌ {html.escape(str(exc))}")
    except Exception:  # noqa: BLE001
        log.exception("download failed for %s", url)
        await _edit(status, "❌ Something went wrong. Please try again.")
    finally:
        _active.discard(user_id)
        shutil.rmtree(job_dir, ignore_errors=True)


async def _run(bot: Bot, status: Message, url: str, job_dir: Path) -> None:
    # 1. probe ------------------------------------------------------------
    info = await ytdlp.fetch_info(url)
    title = info.title
    safe_title = html.escape(title[:200])
    duration = int(info.duration) if info.duration else None

    await _edit(
        status,
        f"⬇️ <b>{safe_title}</b>\n"
        f"⏱ {_fmt_duration(info.duration)}\n\n"
        f"<i>Starting download…</i>",
    )

    # 2. download ---------------------------------------------------------
    last_edit = 0.0

    async def on_progress(pct: float, speed: str | None, eta: str | None) -> None:
        nonlocal last_edit
        now = time.monotonic()
        if now - last_edit < EDIT_INTERVAL:
            return
        last_edit = now
        line = f"{_bar(pct)} <b>{pct:5.1f}%</b>"
        if speed:
            line += f"  ·  {speed}"
        if eta:
            line += f"  ·  ETA {eta}"
        await _edit(
            status,
            f"⬇️ <b>{safe_title}</b>\n"
            f"⏱ {_fmt_duration(info.duration)}\n\n"
            f"{line}",
        )

    path = await ytdlp.download(url, job_dir, on_progress=on_progress)

    # 3. fit under Telegram's upload cap ----------------------------------
    size = path.stat().st_size
    if size > settings.max_upload_bytes:
        await _edit(
            status,
            f"⬇️ <b>{safe_title}</b>\n"
            f"📦 {size / 1048576:.1f} MB exceeds Telegram's "
            f"{settings.max_upload_mb} MB limit — compressing…",
        )
        try:
            path = await postprocess.compress_to_limit(
                path,
                target_bytes=int(settings.max_upload_bytes * 0.92),
                duration=info.duration,
            )
        except RuntimeError as exc:
            await _edit(status, f"❌ {html.escape(str(exc))}")
            return
        if path.stat().st_size > settings.max_upload_bytes:
            await _edit(
                status,
                "❌ Even after compressing, the file is too large for "
                "Telegram's Bot API.\n\n"
                "<i>Big-file support (2 GB) arrives with the Local Bot API "
                "server — see PLAN.md, Phase 4.</i>",
            )
            return

    # 4. deliver ----------------------------------------------------------
    await _edit(status, f"⬆️ <b>{safe_title}</b>\n\n<i>Uploading…</i>")

    thumbnail = await fetch_thumbnail(info.thumbnail)
    caption = caption_for(title, info.webpage_url)

    await send_media(
        bot,
        chat_id=status.chat.id,
        path=path,
        caption=caption,
        thumbnail=thumbnail,
        duration=duration,
    )

    sent_mb = path.stat().st_size / 1048576
    await _edit(
        status,
        f"✅ <b>Sent</b> — <b>{safe_title}</b>\n"
        f"📦 {sent_mb:.1f} MB · ⏱ {_fmt_duration(info.duration)}",
    )
