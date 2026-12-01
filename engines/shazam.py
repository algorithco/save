"""Shazam audio recognition engine for voice messages, video notes, and videos."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

from shazamio import Shazam

from bot.config import settings
from engines.postprocess import probe_audio, probe_duration
from engines.base import EngineError
from core import jobs, processes

log = logging.getLogger(__name__)

SAMPLE_SECONDS = 15
EXTRACT_TIMEOUT = 45
LOOKUP_TIMEOUT = 30


@dataclass(frozen=True)
class RecognizedTrack:
    title: str
    artist: str
    shazam_key: str
    cover_url: str | None = None

    @property
    def display_name(self) -> str:
        return f"{self.artist} — {self.title}"


async def extract_audio_sample(
    src: Path,
    dst_wav: Path,
    start_sec: float = 0.0,
    duration_sec: int = SAMPLE_SECONDS,
) -> bool:
    """Extract a short mono 16kHz WAV snippet from `src` for Shazam fingerprinting."""
    cmd = [
        settings.ffmpeg, "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
    ]
    if start_sec > 0:
        cmd += ["-ss", f"{start_sec:.1f}"]
    cmd += [
        "-i", str(src),
        "-t", str(duration_sec),
        "-vn", "-ac", "1", "-ar", "16000",
        str(dst_wav),
    ]
    try:
        async with jobs.manager().processing:
            code, _, stderr = await processes.run(cmd, timeout=EXTRACT_TIMEOUT)
    except (asyncio.TimeoutError, OSError):
        return False

    if code != 0:
        log.debug("audio extract failed (%s): %s", src.name, stderr.decode(errors="replace")[:200])
        return False
    return dst_wav.exists() and dst_wav.stat().st_size > 1024


def _parse_shazam_response(raw: dict) -> RecognizedTrack | None:
    if not isinstance(raw, dict):
        raise EngineError("Musiqani aniqlash xizmati noto‘g‘ri javob qaytardi.", code="RECOGNITION_PROVIDER_ERROR")
    track = raw.get("track")
    if not isinstance(track, dict):
        return None
    title = (track.get("title") or "").strip()
    artist = (track.get("subtitle") or "").strip()
    if not title or not artist:
        return None

    key = str(track.get("key") or f"{artist}:{title}").strip()
    images = track.get("images") if isinstance(track.get("images"), dict) else {}
    cover = images.get("coverart") or images.get("background")
    if not cover and isinstance(track.get("share"), dict):
        cover = track["share"].get("image")

    return RecognizedTrack(
        title=title,
        artist=artist,
        shazam_key=key,
        cover_url=str(cover) if isinstance(cover, str) and cover else None,
    )


def sample_offsets(duration: float | None) -> list[float]:
    """Distinct beginning, middle, and end windows, including 16–22 second clips."""
    if not duration or duration <= SAMPLE_SECONDS:
        return [0.0]
    # Keep distinct later windows even for a 16–22 second clip.
    end = max(0.0, duration - min(12, SAMPLE_SECONDS))
    offsets = [0.0]
    # Include the same second window that works in save-fixed for longer clips.
    for offset in ((min(20.0, duration / 3.0) if duration > 22 else end / 2), end):
        if offset - offsets[-1] >= 2:
            offsets.append(round(offset, 1))
    return offsets[:3]


async def _recognize_file(
    media_path: Path,
    work_dir: Path,
    duration: float | None = None,
) -> RecognizedTrack | None:
    """Identify the song playing in `media_path` using Shazam."""
    if not await probe_audio(media_path):
        raise EngineError("Bu faylda o‘qiladigan audio yo‘q. Boshqa video yoki ovoz yuboring.", code="NO_AUDIO_STREAM")
    if duration is None:
        duration = await probe_duration(media_path)
    extracted = 0
    provider_errors = 0
    async with Shazam() as shazam:
        for index, offset in enumerate(sample_offsets(duration)):
            sample = work_dir / f"sample_{index}.wav"
            if not await extract_audio_sample(media_path, sample, start_sec=offset):
                continue
            extracted += 1
            try:
                async with jobs.manager().recognition:
                    raw = await asyncio.wait_for(shazam.recognize(sample), timeout=LOOKUP_TIMEOUT)
                track = _parse_shazam_response(raw)
            except (asyncio.CancelledError, EngineError):
                raise
            except Exception as exc:
                provider_errors += 1
                log.warning("recognition provider attempt failed offset=%.1f error_type=%s", offset, type(exc).__name__)
                continue
            log.info("recognition attempt offset=%.1f outcome=%s", offset, "matched" if track else "no_match")
            if track is not None:
                return track
    if not extracted:
        raise EngineError("Fayldan audio olib bo‘lmadi. Boshqa video yuboring.", code="AUDIO_EXTRACTION_FAILED")
    if provider_errors:
        raise EngineError("Musiqani aniqlash xizmati hozir javob bermayapti. Keyinroq qayta urinib ko‘ring.",
                          code="RECOGNITION_PROVIDER_ERROR")
    return None


async def recognize_file(media_path: Path, work_dir: Path, duration: float | None = None) -> RecognizedTrack | None:
    jobs.stage("recognition")
    try:
        return await asyncio.wait_for(_recognize_file(media_path, work_dir, duration), timeout=settings.recognition_timeout)
    except asyncio.TimeoutError as exc:
        raise EngineError("Musiqani aniqlash vaqti tugadi. Keyinroq qayta urinib ko‘ring.",
                          code="RECOGNITION_TIMEOUT") from exc
