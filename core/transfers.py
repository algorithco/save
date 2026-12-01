"""Bounded Telegram media downloads with cancellation and disk supervision."""
from __future__ import annotations

import asyncio
from pathlib import Path

from bot.config import settings
from core import jobs, limits
from engines.base import EngineError


async def local_file(bot, file_id: str, *, max_bytes: int | None = None) -> Path | None:
    """Read an existing Local Bot API file in place; callers must write outputs elsewhere."""
    if not settings.is_local_api or not settings.bot_api_local:
        return None
    metadata = await asyncio.wait_for(bot.get_file(file_id), timeout=10)
    if not metadata.file_path:
        return None
    try:
        path = Path(bot.session.api.wrap_local_file.to_local(metadata.file_path)).resolve()
        root = settings.bot_api_data_dir.resolve()
        if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size == 0:
            return None
        if path.stat().st_size > (max_bytes or settings.max_download_bytes):
            raise EngineError("Fayl juda katta. Kichikroq nusxasini yuboring.", code="MEDIA_TOO_LARGE")
        jobs.stage("local_media")
        return path
    except (ValueError, OSError):
        return None


async def download_telegram(bot, file_id: str, path: Path, known_size: int | None = None, *, max_bytes: int | None = None) -> None:
    maximum = max_bytes or settings.max_download_bytes
    if known_size and known_size > maximum:
        raise EngineError("Fayl juda katta. Kichikroq nusxasini yuboring.", code="MEDIA_TOO_LARGE")
    limits.ensure_disk_space((known_size or 0) + settings.min_free_disk_mb * 1024 * 1024)
    jobs.stage("telegram_download")
    task = asyncio.create_task(bot.download(file_id, destination=path, timeout=settings.upload_timeout))
    async def watch():
        while not task.done():
            await asyncio.sleep(0.5)
            limits.ensure_disk_space()
            if path.is_file() and path.stat().st_size > maximum:
                raise EngineError("Fayl juda katta. Kichikroq nusxasini yuboring.", code="MEDIA_TOO_LARGE")
    watcher = asyncio.create_task(watch())
    try:
        done, _ = await asyncio.wait((task, watcher), return_when=asyncio.FIRST_COMPLETED)
        if watcher in done:
            await watcher
        await task
    finally:
        for pending in (task, watcher):
            if not pending.done():
                pending.cancel()
        await asyncio.gather(task, watcher, return_exceptions=True)
    if not path.is_file() or path.stat().st_size == 0:
        raise EngineError("Faylni hozir olish imkoni bo‘lmadi. Qayta yuboring.", code="MEDIA_UNAVAILABLE")
    if path.stat().st_size > maximum:
        raise EngineError("Fayl juda katta. Kichikroq nusxasini yuboring.", code="MEDIA_TOO_LARGE")
