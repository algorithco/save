"""gallery-dl engine for image posts, albums, and image-heavy social sites."""

from __future__ import annotations

import asyncio
import logging
import re
import sys
from pathlib import Path

from bot.config import settings
from engines.base import EngineError, MediaItem

log = logging.getLogger(__name__)

GDL = [sys.executable, "-m", "gallery_dl"]
DOWNLOAD_TIMEOUT = 600  # 10 minutes for a gallery/album
_SKIP_SUFFIXES = frozenset({
    ".part", ".tmp", ".json", ".txt", ".log", ".sqlite", ".db", ".ytdl",
})


def build_command(url: str, dest_dir: Path, limit: int) -> list[str]:
    cmd = [
        *GDL,
        "--no-colors",
        "--no-mtime",
        "--no-part",
        "--retries", "3",
        "--http-timeout", "20",
        "--destination", str(dest_dir),
        "--range", f"1-{max(1, limit)}",
    ]
    if settings.ytdlp_cookies and settings.ytdlp_cookies.exists():
        cmd += ["--cookies", str(settings.ytdlp_cookies)]
    cmd.append(url)
    return cmd


def _human_error(stderr: str) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    useful = [line for line in lines if not line.startswith(("[debug]", "[info]"))]
    message = useful[-1] if useful else "Unknown error"
    message = re.sub(r"^\[[\w.-]+\]\s*", "", message)
    message = re.sub(r"^(ERROR|WARNING):\s*", "", message, flags=re.IGNORECASE)

    lowered = message.lower()
    if "unsupported url" in lowered or "no extractor" in lowered:
        return "Bu havola galereya sifatida qo‘llab-quvvatlanmaydi."
    if "login" in lowered or "authentication" in lowered or "cookies" in lowered:
        return "Bu kontent uchun login/cookie kerak."
    if "not found" in lowered or "404" in lowered:
        return "Havola yoki post topilmadi."
    if "timeout" in lowered or "timed out" in lowered:
        return "Sayt javob berishga ulgurmadi. Qayta urinib ko‘ring."
    return message[:300]


def _collect_files(dest_dir: Path, limit: int) -> list[Path]:
    files: list[Path] = []
    for path in dest_dir.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix.lower() in _SKIP_SUFFIXES:
            continue
        try:
            if path.stat().st_size <= 0:
                continue
        except OSError:
            continue
        files.append(path)
    files.sort(key=lambda p: (p.stat().st_mtime, str(p)))
    return files[: max(1, limit)]


async def download(url: str, dest_dir: Path, limit: int | None = None) -> list[MediaItem]:
    """Download up to `limit` files from `url` into `dest_dir`."""
    limit = limit or settings.gallery_limit
    dest_dir.mkdir(parents=True, exist_ok=True)
    cmd = build_command(url, dest_dir, limit)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=DOWNLOAD_TIMEOUT)
    except asyncio.TimeoutError as exc:
        await _terminate(proc)
        raise EngineError("Galereya yuklash vaqti tugadi.") from exc
    except asyncio.CancelledError:
        await _terminate(proc)
        raise

    files = _collect_files(dest_dir, limit)
    if not files:
        err = _human_error(stderr.decode(errors="replace"))
        log.info("gallery-dl produced no files for %s: %s", url, err)
        raise EngineError(err)

    host = ""
    try:
        host = url.split("//", 1)[-1].split("/", 1)[0]
    except Exception:  # noqa: BLE001
        pass

    items = [
        MediaItem(
            path=path,
            title=path.stem,
            webpage_url=url,
            extractor=f"gallery-dl · {host}" if host else "gallery-dl",
        )
        for path in files
    ]
    log.info("gallery-dl downloaded %d file(s) from %s", len(items), url)
    return items


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    try:
        proc.kill()
    except ProcessLookupError:
        return
    await proc.wait()
