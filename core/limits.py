"""Disk-space guards and temp-directory cleanup."""

from __future__ import annotations

import logging
import re
import shutil
import time
from pathlib import Path

from bot.config import settings
from core import cache
from engines.base import EngineError

log = logging.getLogger(__name__)

# Job directories created by the handlers:
#   123456789_1700000000
#   shazam_123456789_1700000000
#   vshazam_123456789_1700000000
_JOB_DIR_RE = re.compile(r"^(?:(?:shazam_|vshazam_)?\d+_\d+(?:_[a-f0-9]+)?|(?:circle|music_choice|vshazam|job)_[A-Za-z0-9_-]+)$")

PROTECTED_NAMES = frozenset({"bot-api", "cache.db", "users.db", "jobs.db", "prefs.json", "bot.log", "samples"})


def check_job_size(directory: Path) -> None:
    try:
        ensure_disk_space()
    except RuntimeError as exc:
        raise EngineError("Diskda yetarli joy qolmadi. Keyinroq qayta urinib ko‘ring.", code="DISK_LOW") from exc
    size = 0
    for path in directory.rglob("*"):
        try:
            if path.is_file():
                size += path.stat().st_size
        except FileNotFoundError:
            continue
    # Allow a second copy while remuxing, but bound the complete temporary job.
    if size > settings.max_download_mb * 2 * 1024 * 1024:
        raise EngineError("Fayl yuklash limitidan katta. Qisqaroq video tanlang.", code="DOWNLOAD_TOO_LARGE")


def human_size(num_bytes: float | int | None) -> str:
    if num_bytes is None:
        return "—"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"


def disk_free_bytes(path: Path | None = None) -> int:
    target = path or settings.data_dir
    try:
        while not target.exists() and target != target.parent:
            target = target.parent
        return shutil.disk_usage(target).free
    except OSError:
        return 0


def ensure_disk_space(required_bytes: int = 0) -> None:
    """Raise if the data disk is below the configured safety margin."""
    free = disk_free_bytes()
    floor = settings.min_free_disk_mb * 1024 * 1024
    needed = max(required_bytes, floor)
    if free < needed:
        raise RuntimeError(
            f"Disk space is too low ({human_size(free)} free, "
            f"{human_size(needed)} required)."
        )


def _age_seconds(path: Path) -> float:
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return 0.0


def cleanup_stale_dirs(
    root: Path | None = None,
    max_age_seconds: int | None = None,
) -> int:
    """Delete old job directories under `root`; returns the number removed."""
    root = root or settings.data_dir
    if not root.exists():
        return 0
    max_age = max_age_seconds if max_age_seconds is not None else settings.cleanup_ttl_hours * 3600
    removed = 0
    for entry in root.iterdir():
        if entry.name in PROTECTED_NAMES or not entry.is_dir():
            continue
        if not _JOB_DIR_RE.match(entry.name):
            continue
        from core import jobs
        if jobs.is_active_directory(entry):
            continue
        if _age_seconds(entry) < max_age:
            continue
        shutil.rmtree(entry, ignore_errors=True)
        removed += 1
        log.info("removed stale job dir %s", entry)
    return removed


def cleanup_partial_files(root: Path | None = None, max_age_seconds: int = 6 * 3600) -> int:
    """Remove leftover `.part`/`.ytdl` files from interrupted downloads."""
    root = root or settings.data_dir
    if not root.exists():
        return 0
    removed = 0
    for path in root.rglob("*"):
        if not path.is_file() or "bot-api" in path.parts:
            continue
        if path.suffix not in {".part", ".ytdl", ".tmp"}:
            continue
        if _age_seconds(path) < max_age_seconds:
            continue
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def cleanup_cache() -> int:
    if settings.cache_ttl_days <= 0:
        return 0
    return cache.purge(older_than_days=settings.cache_ttl_days)


def run_cleanup() -> dict[str, int]:
    """One maintenance pass; safe to call from a worker thread."""
    dirs = cleanup_stale_dirs()
    partials = cleanup_partial_files()
    cached = cleanup_cache()
    free = disk_free_bytes()
    if settings.min_free_disk_mb and free < settings.min_free_disk_mb * 1024 * 1024:
        log.warning(
            "low disk space: %s free (minimum %s MB)",
            human_size(free),
            settings.min_free_disk_mb,
        )
    return {"dirs": dirs, "partials": partials, "cache": cached, "free": free}
