"""Admin commands: stats, broadcast, blocklist, and manual cleanup."""

from __future__ import annotations

import asyncio
import importlib.metadata
import logging
import sys
import time

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.types import Message

from bot.config import settings
from bot.handlers import download, recognize
from core import cache, limits, users, jobs, health

log = logging.getLogger(__name__)
router = Router()

_STARTED_AT = time.time()


def _is_admin(user_id: int | None) -> bool:
    return bool(user_id and user_id in settings.admin_ids)


async def _deny(message: Message) -> None:
    await message.answer("⛔ Bu buyruq faqat administratorlar uchun.")


def _version(package: str) -> str:
    try:
        return importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        return "?"


def _uptime() -> str:
    total = int(time.time() - _STARTED_AT)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m {seconds}s"


@router.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        await _deny(message)
        return

    cache_stats, user_stats = await asyncio.gather(asyncio.to_thread(cache.stats), asyncio.to_thread(users.stats))
    free = limits.disk_free_bytes()
    semaphore = download.get_semaphore()
    queue_free = getattr(semaphore, "_value", "?")
    mgr = jobs.manager()
    health_state = health.snapshot()
    outcomes = ", ".join(f"{kind}/{outcome}: {count}" for (kind, outcome), count in sorted(mgr.outcomes.items())) or "—"

    text = (
        "<b>📊 SaveBot statistikasi</b>\n\n"
        f"⏱ Uptime: <b>{_uptime()}</b>\n"
        f"⬇️ Faol yuklashlar: <b>{download.active_count()}</b> "
        f"(yuklash joylari: {queue_free}/{min(settings.global_concurrency, settings.download_concurrency)})\n"
        f"⏳ Navbat: <b>{health_state['queued_jobs']}</b> · CPU joylari: <b>{mgr.processing._value}/{settings.processing_concurrency}</b>\n"
        f"🎵 Faol Shazam: <b>{recognize.active_count()}</b>\n\n"
        f"👥 Foydalanuvchilar: <b>{user_stats['users']}</b> "
        f"(bloklangan: {user_stats['blocked']})\n"
        f"🗃 Cache: <b>{cache_stats['media']}</b> media, "
        f"<b>{cache_stats['hits']}</b> hit, {cache_stats['music']} music\n"
        f"💾 Disk bo‘sh: <b>{limits.human_size(free)}</b>\n\n"
        f"🐍 Python {sys.version.split()[0]} · aiogram {_version('aiogram')}\n"
        f"🎬 yt-dlp {_version('yt-dlp')} · gallery-dl {_version('gallery-dl')}\n"
        f"🌐 API: {'local' if settings.is_local_api else 'cloud'} · "
        f"limit {settings.max_upload_mb} MB\n"
        f"💓 Polling: <b>{'OK' if health_state['ok'] else 'tekshirilmoqda'}</b> · oxirgi javob {health_state['last_poll_age_seconds']}s\n"
        f"🧾 Jarayonlar: {outcomes[:1200]}\n"
        f"Manba holati: {str(health_state['provider_cooldowns'])[:400]}"
    )
    await message.answer(text)


@router.message(Command("broadcast"))
async def cmd_broadcast(message: Message, bot: Bot) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        await _deny(message)
        return

    text = (message.text or "").partition(" ")[2].strip()
    reply = message.reply_to_message
    if not text and reply is None:
        await message.answer(
            "Foydalanish:\n"
            "<code>/broadcast Salom!</code>\n"
            "yoki biron xabarga reply qilib <code>/broadcast</code> yuboring."
        )
        return

    recipients = users.all_ids()
    if not recipients:
        await message.answer("Hozircha foydalanuvchilar yo‘q.")
        return

    status = await message.answer(f"📣 Yuborilmoqda… 0/{len(recipients)}")
    sent = failed = 0
    for index, user_id in enumerate(recipients, start=1):
        try:
            if reply is not None:
                await bot.copy_message(
                    chat_id=user_id,
                    from_chat_id=message.chat.id,
                    message_id=reply.message_id,
                )
            else:
                await bot.send_message(user_id, text)
            sent += 1
        except Exception:  # noqa: BLE001 - one blocked user must not stop the broadcast
            failed += 1
        if index % 25 == 0 or index == len(recipients):
            try:
                await status.edit_text(
                    f"📣 Yuborilmoqda… {index}/{len(recipients)}\n"
                    f"✅ {sent} · ❌ {failed}"
                )
            except Exception:  # noqa: BLE001
                pass
        await asyncio.sleep(0.05)

    await status.edit_text(
        f"✅ Broadcast tugadi.\nYuborildi: <b>{sent}</b> · Xato: <b>{failed}</b>"
    )


def _parse_target(message: Message) -> tuple[int | None, str]:
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
        return None, ""
    return int(parts[1]), parts[2].strip() if len(parts) > 2 else ""


@router.message(Command("block"))
async def cmd_block(message: Message) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        await _deny(message)
        return
    user_id, reason = _parse_target(message)
    if user_id is None:
        await message.answer("Foydalanish: <code>/block &lt;user_id&gt; [sabab]</code>")
        return
    if user_id in settings.admin_ids:
        await message.answer("Adminni bloklab bo‘lmaydi.")
        return
    users.block(user_id, reason)
    await message.answer(f"🚫 Bloklandi: <code>{user_id}</code>")


@router.message(Command("unblock"))
async def cmd_unblock(message: Message) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        await _deny(message)
        return
    user_id, _ = _parse_target(message)
    if user_id is None:
        await message.answer("Foydalanish: <code>/unblock &lt;user_id&gt;</code>")
        return
    changed = users.unblock(user_id)
    await message.answer(
        f"✅ Blokdan chiqarildi: <code>{user_id}</code>"
        if changed
        else f"<code>{user_id}</code> bloklanganlar ro‘yxatida yo‘q."
    )


@router.message(Command("blocklist"))
async def cmd_blocklist(message: Message) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        await _deny(message)
        return
    ids = users.blocked_ids()
    if not ids:
        await message.answer("Bloklangan foydalanuvchilar yo‘q.")
        return
    shown = ids[:50]
    body = "\n".join(f"• <code>{uid}</code>" for uid in shown)
    extra = f"\n… va yana {len(ids) - len(shown)} ta" if len(ids) > len(shown) else ""
    await message.answer(f"🚫 <b>Bloklanganlar</b> ({len(ids)}):\n{body}{extra}")


@router.message(Command("cleanup"))
async def cmd_cleanup(message: Message) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        await _deny(message)
        return
    result = await asyncio.to_thread(limits.run_cleanup)
    await message.answer(
        "🧹 Tozalandi:\n"
        f"• {result['dirs']} eski papka\n"
        f"• {result['partials']} tugallanmagan fayl\n"
        f"• {result['cache']} cache yozuvi\n"
        f"• Bo‘sh disk: {limits.human_size(result['free'])}"
    )


@router.message(Command("ping"))
async def cmd_ping(message: Message) -> None:
    started = time.perf_counter()
    sent = await message.answer("🏓 Pong!")
    elapsed = (time.perf_counter() - started) * 1000
    try:
        await sent.edit_text(f"🏓 Pong! <b>{elapsed:.0f} ms</b>")
    except Exception:  # noqa: BLE001
        pass
