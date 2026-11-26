"""ffmpeg helpers: probing and squeezing files under Telegram's upload cap.

The compressor is *self-verifying*: it encodes to a bitrate derived from the
target size and duration, checks the real result, and retries at a lower
bitrate if ffmpeg overshot. We never trust ffmpeg's `-fs` flag alone - it is
silently ignored for seekable outputs in some builds.
"""

from __future__ import annotations

import asyncio
import logging

from bot.config import settings

log = logging.getLogger(__name__)

ENCODE_TIMEOUT = 900  # 15 minutes for a very long video
MAX_ATTEMPTS = 4


async def probe_duration(path) -> float | None:
    """Return media duration in seconds, or None if it can't be read."""
    cmd = [
        settings.ffprobe, "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        return float(stdout.decode().strip())
    except (ValueError, OSError, asyncio.TimeoutError):
        return None


def _encode_cmd(src, dst, target_bytes: int, duration: float, scale: float) -> list[str]:
    """Build an ffmpeg command sized to land just under `target_bytes`."""
    # 4% headroom for mp4 container + AAC frame overhead.
    total_kbps = (target_bytes * scale * 0.96 * 8 / duration) / 1000
    # Audio shrinks first when the budget is tight; 128k when we can afford it.
    audio_kbps = max(24, min(128, int(total_kbps * 0.2)))
    video_kbps = max(16, int(total_kbps - audio_kbps))
    video_kbps = min(video_kbps, 6000)  # quality ceiling - no point going higher

    return [
        settings.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{video_kbps}k",
        "-c:a", "aac", "-b:a", f"{audio_kbps}k",
        "-movflags", "+faststart",
        str(dst),
    ]


async def _run(cmd: list[str]) -> str:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=ENCODE_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError("Compressing took too long.")
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {stderr.decode(errors='replace')[:200]}")
    return stderr.decode(errors="replace")


async def compress_to_limit(src, target_bytes: int, duration: float | None = None):
    """Re-encode `src` so it is guaranteed to fit inside `target_bytes`.

    Raises RuntimeError if no attempt gets under the limit - callers must
    handle that rather than send an oversized file Telegram will reject.
    """
    if not duration or duration <= 1:
        duration = await probe_duration(src)

    dst = src.with_name(f"{src.stem}.fit.mp4")

    if duration and duration > 1:
        scale = 1.0
        for attempt in range(1, MAX_ATTEMPTS + 1):
            cmd = _encode_cmd(src, dst, target_bytes, duration, scale)
            log.info("compress attempt %d/%d (scale=%.2f) -> %s",
                     attempt, MAX_ATTEMPTS, scale, dst.name)
            await _run(cmd)

            if not dst.exists() or dst.stat().st_size == 0:
                raise RuntimeError("Compressing produced no output.")

            size = dst.stat().st_size
            if size <= target_bytes:
                return dst

            log.warning("overshot: %d > %d bytes (scale=%.2f)", size, target_bytes, scale)
            scale *= 0.7

        dst.unlink(missing_ok=True)
        raise RuntimeError(
            "Could not squeeze the file under Telegram's size limit. "
            "Try a shorter video or a lower quality."
        )

    # No duration available at all: give up cleanly instead of guessing.
    raise RuntimeError("Could not read the video's duration, so it can't be resized.")
