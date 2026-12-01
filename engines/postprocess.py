"""ffmpeg helpers: probing, fast remuxing, and squeezing files under Telegram's upload cap.

The compressor is *self-verifying*: it encodes to a bitrate derived from the
target size and duration, checks the real result, and retries at a lower
bitrate if ffmpeg overshot. We never trust ffmpeg's `-fs` flag alone - it is
silently ignored for seekable outputs in some builds.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path
from typing import Callable

from bot.config import settings
from core import jobs, limits, processes

log = logging.getLogger(__name__)

ENCODE_BUDGET = 1200
PROBE_TIMEOUT = 30
MIN_VIDEO_TOTAL_KBPS = 48
_RESOLUTION_LADDER = ((3500, None), (2200, 1080), (1100, 720), (550, 480), (280, 360), (0, 240))
ENCODE_TIMEOUT = 900  # 15 minutes for a very long video
REMUX_TIMEOUT = 120
MAX_ATTEMPTS = 4
_MP4_COPY_CODECS = {"h264", "hevc"}


async def _probe(args: list[str]) -> str | None:
    cmd = [settings.ffprobe, "-v", "error", *args]
    try:
        code, stdout, _ = await processes.run(cmd, timeout=15)
        if code != 0:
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
    try:
        async with jobs.manager().processing:
            # One encoder on a 2-CPU server; cap codec/filter threads as well.
            command = [*cmd[:1], "-threads", "2", "-filter_threads", "1", *cmd[1:-1], "-threads", "2", cmd[-1]]
            monitor = None if cmd[-1] in {"-", "pipe:1", "/dev/null"} else lambda: asyncio.to_thread(limits.check_job_size, Path(cmd[-1]).parent)
            code, _, stderr = await processes.run(command, timeout=timeout, monitor=monitor)
    except asyncio.TimeoutError as exc:
        raise RuntimeError("Tayyorlash vaqti tugadi. Qisqaroq video tanlang.") from exc
    except OSError as exc:
        raise RuntimeError("Server faylni qayta ishlay olmadi.") from exc
    if code != 0:
        log.warning("ffmpeg failed: %.300s", stderr.decode(errors="replace"))
        raise RuntimeError("Videoni tayyorlab bo‘lmadi. Boshqa format yoki qisqaroq video tanlang.")
    return stderr.decode(errors="replace")


async def probe_audio(path: Path) -> bool:
    return bool(await _probe([
        "-select_streams", "a:0", "-show_entries", "stream=codec_name",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ]))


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
        settings.ffmpeg, "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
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

    filters: list[str] = []
    cap = _short_side_cap(video_kbps)
    if cap is not None:
        filters.append(_scale_filter(cap))
    filters.append("format=yuv420p")  # plays everywhere, incl. 10-bit sources

    return [
        settings.ffmpeg, "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
        "-vf", ",".join(filters),
        "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{video_kbps}k",
        "-maxrate", f"{int(video_kbps * 1.25)}k", "-bufsize", f"{video_kbps * 2}k",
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
    *,
    min_total_kbps: float = 0,
) -> Path:
    if not duration or duration <= 1:
        duration = await probe_duration(src)

    if not duration or duration <= 1:
        raise RuntimeError("Davomiylikni aniqlab bo‘lmadi, shuning uchun hajmini kamaytirib bo‘lmaydi.")

    total_kbps = target_bytes * 0.96 * 8 / duration / 1000
    if total_kbps < min_total_kbps:
        raise RuntimeError(
            "Fayl juda uzun: uni Telegram hajm chegarasiga sifatli sig‘dirib bo‘lmaydi."
        )

    loop = asyncio.get_running_loop()
    deadline = loop.time() + ENCODE_BUDGET
    scale = 1.0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        remaining = deadline - loop.time()
        if remaining < 30:
            break
        cmd = build_cmd(src, dst, target_bytes, duration, scale)
        log.info("compress attempt %d/%d (scale=%.2f) -> %s",
                 attempt, MAX_ATTEMPTS, scale, dst.name)
        await _run(cmd, timeout=int(min(ENCODE_TIMEOUT, remaining)))

        if not dst.exists() or dst.stat().st_size == 0:
            raise RuntimeError("Siqish natija bermadi.")

        size = dst.stat().st_size
        if size <= target_bytes:
            return dst

        log.warning("overshot: %d > %d bytes (scale=%.2f)", size, target_bytes, scale)
        scale *= 0.7

    dst.unlink(missing_ok=True)
    raise RuntimeError(
        "Faylni Telegram hajm chegarasiga sig‘dirib bo‘lmadi. "
        "Qisqaroq media yoki pastroq sifatni sinab ko‘ring."
    )


async def compress_to_limit(src: Path, target_bytes: int, duration: float | None = None) -> Path:
    """Re-encode video `src` so it is guaranteed to fit inside `target_bytes`."""
    dst = src.with_name(f"{src.stem}.fit.mp4")
    return await _compress_loop(
        src, dst, target_bytes, duration, _video_encode_cmd, min_total_kbps=MIN_VIDEO_TOTAL_KBPS,
    )


async def compress_audio_to_limit(src: Path, target_bytes: int, duration: float | None = None) -> Path:
    """Re-encode audio `src` as M4A so it fits inside `target_bytes`."""
    dst = src.with_name(f"{src.stem}.fit.m4a")
    return await _compress_loop(src, dst, target_bytes, duration, _audio_encode_cmd)


CIRCLE_SIZE = 384       # Telegram-recommended circle video diameter (px)
CIRCLE_MAX_SEC = 60     # Telegram hard limit for video_note duration


async def convert_to_circle(
    src: Path,
    max_sec: int = CIRCLE_MAX_SEC,
    size: int = CIRCLE_SIZE,
    *, dest_dir: Path | None = None,
) -> Path | None:
    """Convert `src` to a square MP4 suitable for Telegram video_note (aylana video).

    * Crops to a centered square then scales to `size`×`size`.
    * Trims at `max_sec` seconds if the video is longer.
    * Returns the output path, or None if conversion fails.
    """
    # Always cap the output because Telegram rejects longer video notes.
    dst = (dest_dir or src.parent) / f"{src.stem}.circle.mp4"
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


def _short_side_cap(video_kbps: int) -> int | None:
    for floor, cap in _RESOLUTION_LADDER:
        if video_kbps >= floor:
            return cap
    return 240  # pragma: no cover - the ladder ends with floor 0


def _scale_filter(cap: int) -> str:
    """Limit the *short* side to ``cap`` px (never upscale), keeping aspect and even sizes."""
    return (
        f"scale='if(gt(iw,ih),-2,min(iw,{cap}))':'if(gt(iw,ih),min(ih,{cap}),-2)'"
    )


async def thumbnail_to_jpeg(data: bytes) -> bytes | None:
    """Convert any image ffmpeg can read into a Telegram-valid JPEG thumbnail.

    Returns ``None`` when ffmpeg is unavailable or the conversion fails - callers
    then simply send the media without a thumbnail.
    """
    with tempfile.TemporaryDirectory(prefix="thumb_") as tmp:
        src = Path(tmp) / "in.img"
        dst = Path(tmp) / "out.jpg"
        src.write_bytes(data)
        for quality in ("5", "12", "24"):
            cmd = [
                settings.ffmpeg, "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-i", str(src),
                "-frames:v", "1",
                "-vf", (
                    f"scale='min({THUMB_MAX_SIDE},iw)':'min({THUMB_MAX_SIDE},ih)':"
                    "force_original_aspect_ratio=decrease,format=yuvj420p"
                ),
                "-q:v", quality,
                str(dst),
            ]
            try:
                await _run(cmd, timeout=PROBE_TIMEOUT)
            except RuntimeError:
                return None
            if dst.exists() and 0 < dst.stat().st_size <= THUMB_MAX_BYTES:
                return dst.read_bytes()
    return None


THUMB_MAX_BYTES = 200_000
THUMB_MAX_SIDE = 320
