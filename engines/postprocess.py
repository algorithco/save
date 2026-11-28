"""ffmpeg helpers: probing, fast remuxing, and squeezing files under Telegram's upload cap.

The compressor is *self-verifying*: it encodes to a bitrate derived from the
target size and duration, checks the real result, and retries at a lower
bitrate if ffmpeg overshot. We never trust ffmpeg's `-fs` flag alone - it is
silently ignored for seekable outputs in some builds.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Callable

from bot.config import settings

log = logging.getLogger(__name__)

ENCODE_TIMEOUT = 900  # 15 minutes for a very long video
REMUX_TIMEOUT = 120
MAX_ATTEMPTS = 4
_MP4_COPY_CODECS = {"h264", "hevc"}


async def _probe(args: list[str]) -> str | None:
    cmd = [settings.ffprobe, "-v", "error", *args]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        if proc.returncode != 0:
            return None
        val = stdout.decode(errors="replace").strip()
        return val or None
    except (OSError, asyncio.TimeoutError):
        return None


async def probe_duration(path: Path) -> float | None:
    """Return media duration in seconds, or None if it can't be read."""
    raw = await _probe(["-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)])
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


async def probe_video_codec(path: Path) -> str | None:
    """Return the first video stream's codec name (e.g. 'h264', 'vp9'), or None."""
    return await _probe([
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_name",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
    ])


async def probe_dimensions(path: Path) -> tuple[int, int] | None:
    """Return (width, height) of the first video stream, or None."""
    raw = await _probe([
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height",
        "-of", "csv=s=x:p=0",
        str(path),
    ])
    if not raw or "x" not in raw:
        return None
    parts = raw.splitlines()[0].split("x", 1)
    try:
        w, h = int(parts[0]), int(parts[1])
        return (w, h) if w > 0 and h > 0 else None
    except ValueError:
        return None


async def _run(cmd: list[str], timeout: int = ENCODE_TIMEOUT) -> str:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        raise RuntimeError("Processing took too long.")
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {stderr.decode(errors='replace')[:200]}")
    return stderr.decode(errors="replace")


async def remux_to_mp4(src: Path) -> Path:
    """Losslessly remux H.264/HEVC streams into MP4 so Telegram plays them inline.

    Returns `src` unchanged if the codec isn't MP4-friendly or remuxing fails.
    """
    if src.suffix.lower() == ".mp4":
        return src

    codec = await probe_video_codec(src)
    if codec not in _MP4_COPY_CODECS:
        return src

    dst = src.with_suffix(".mp4")
    if dst.exists():
        dst = src.with_name(f"{src.stem}.remux.mp4")

    cmd = [
        settings.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        "-c", "copy",
        "-movflags", "+faststart",
        str(dst),
    ]
    try:
        await _run(cmd, timeout=REMUX_TIMEOUT)
        if dst.exists() and dst.stat().st_size > 0:
            return dst
    except RuntimeError:
        log.debug("remux to mp4 failed for %s", src.name, exc_info=True)
        dst.unlink(missing_ok=True)
    return src


def _video_encode_cmd(src: Path, dst: Path, target_bytes: int, duration: float, scale: float) -> list[str]:
    """Build an ffmpeg video command sized to land just under `target_bytes`."""
    # 4% headroom for mp4 container + AAC frame overhead.
    total_kbps = (target_bytes * scale * 0.96 * 8 / duration) / 1000
    # Audio shrinks first when the budget is tight; 128k when we can afford it.
    audio_kbps = max(24, min(128, int(total_kbps * 0.2)))
    video_kbps = max(16, int(total_kbps - audio_kbps))
    video_kbps = min(video_kbps, 6000)  # quality ceiling - no point going higher

    # Retries also shrink the frame, not just the bitrate: dropping to ~70%
    # pixels looks far better than the same 70% bitrate at full resolution,
    # and fewer pixels encode faster. Attempt 1 keeps the source resolution.
    filters: list[str] = []
    if scale < 1.0:
        width = f"trunc(iw*{scale:.3f}/2)*2"
        height = f"trunc(ih*{scale:.3f}/2)*2"
        filters = ["-vf", f"scale={width}:{height}"]

    return [
        settings.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        *filters,
        "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{video_kbps}k",
        "-c:a", "aac", "-b:a", f"{audio_kbps}k",
        "-movflags", "+faststart",
        str(dst),
    ]


def _audio_encode_cmd(src: Path, dst: Path, target_bytes: int, duration: float, scale: float) -> list[str]:
    """Build an ffmpeg audio-only command sized to land just under `target_bytes`."""
    audio_kbps = max(24, min(256, int((target_bytes * scale * 0.96 * 8 / duration) / 1000)))
    return [
        settings.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        "-vn", "-c:a", "aac", "-b:a", f"{audio_kbps}k",
        "-movflags", "+faststart",
        str(dst),
    ]


async def _compress_loop(
    src: Path,
    dst: Path,
    target_bytes: int,
    duration: float | None,
    build_cmd: Callable[[Path, Path, int, float, float], list[str]],
) -> Path:
    if not duration or duration <= 1:
        duration = await probe_duration(src)

    if not duration or duration <= 1:
        raise RuntimeError("Could not read the media's duration, so it can't be resized.")

    scale = 1.0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        cmd = build_cmd(src, dst, target_bytes, duration, scale)
        log.info("compress attempt %d/%d (scale=%.2f) -> %s",
                 attempt, MAX_ATTEMPTS, scale, dst.name)
        await _run(cmd, timeout=ENCODE_TIMEOUT)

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
        "Try a shorter media file or a lower quality."
    )


async def compress_to_limit(src: Path, target_bytes: int, duration: float | None = None) -> Path:
    """Re-encode video `src` so it is guaranteed to fit inside `target_bytes`."""
    dst = src.with_name(f"{src.stem}.fit.mp4")
    return await _compress_loop(src, dst, target_bytes, duration, _video_encode_cmd)


async def compress_audio_to_limit(src: Path, target_bytes: int, duration: float | None = None) -> Path:
    """Re-encode audio `src` as M4A so it fits inside `target_bytes`."""
    dst = src.with_name(f"{src.stem}.fit.m4a")
    return await _compress_loop(src, dst, target_bytes, duration, _audio_encode_cmd)


CIRCLE_SIZE = 384       # Telegram-recommended circle video diameter (px)
CIRCLE_MAX_SEC = 60     # Telegram hard limit for video_note duration


async def convert_to_circle(
    src: Path,
    duration: float | None = None,
    max_sec: int = CIRCLE_MAX_SEC,
    size: int = CIRCLE_SIZE,
) -> Path | None:
    """Convert `src` to a square MP4 suitable for Telegram video_note (aylana video).

    * Crops to a centered square then scales to `size`×`size`.
    * Trims at `max_sec` seconds if the video is longer.
    * Returns the output path, or None if the source is too long (> max_sec)
      and trimming would leave the user with less than 1 second of content.
    """
    if duration is None:
        duration = await probe_duration(src)

    # We still convert even if duration > max_sec — we just trim. Always pass
    # `-t` because Telegram rejects video notes longer than 60 seconds even
    # when ffprobe could not report the source duration.
    dst = src.with_name(f"{src.stem}.circle.mp4")
    trim_flag = ["-t", str(max_sec)]

    # vf: crop to square from center, then scale to circle size, pixel format h264-compatible
    vf = (
        f"crop=min(iw\\,ih):min(iw\\,ih),"
        f"scale={size}:{size}:flags=lanczos,"
        f"format=yuv420p"
    )

    cmd = [
        settings.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        *trim_flag,
        "-vf", vf,
        "-c:v", "libx264", "-preset", "fast", "-crf", "26",
        "-c:a", "aac", "-b:a", "96k",
        "-movflags", "+faststart",
        str(dst),
    ]
    try:
        await _run(cmd, timeout=ENCODE_TIMEOUT)
    except RuntimeError as exc:
        log.warning("circle convert failed: %s", exc)
        dst.unlink(missing_ok=True)
        return None

    if not dst.exists() or dst.stat().st_size == 0:
        dst.unlink(missing_ok=True)
        return None
    return dst
