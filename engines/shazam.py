"""Shazam audio recognition engine for voice messages, video notes, and videos."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

from shazamio import Shazam

from bot.config import settings
from engines.postprocess import probe_duration

log = logging.getLogger(__name__)

SAMPLE_SECONDS = 15
EXTRACT_TIMEOUT = 45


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
        settings.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
    ]
    if start_sec > 0:
        cmd += ["-ss", f"{start_sec:.1f}"]
    cmd += [
        "-i", str(src),
        "-t", str(duration_sec),
        "-vn", "-ac", "1", "-ar", "16000",
        str(dst_wav),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=EXTRACT_TIMEOUT)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return False
    except asyncio.CancelledError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        raise

    if proc.returncode != 0:
        log.debug("audio extract failed (%s): %s", src.name, stderr.decode(errors="replace")[:200])
        return False
    return dst_wav.exists() and dst_wav.stat().st_size > 1024


def _parse_shazam_response(raw: dict) -> RecognizedTrack | None:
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


async def recognize_file(
    media_path: Path,
    work_dir: Path,
    duration: float | None = None,
) -> RecognizedTrack | None:
    """Identify the song playing in `media_path` using Shazam."""
    sample1 = work_dir / "sample_0.wav"
    if not await extract_audio_sample(media_path, sample1, start_sec=0.0):
        return None

    async with Shazam() as shazam:
        raw = await shazam.recognize(sample1)
        track = _parse_shazam_response(raw)
        if track is not None:
            return track

        # For longer videos, the beginning may be silence or intro talking; try a second slice.
        if duration is None:
            duration = await probe_duration(media_path)
        if duration and duration > 22:
            offset = min(20.0, duration / 3.0)
            sample2 = work_dir / "sample_mid.wav"
            if await extract_audio_sample(media_path, sample2, start_sec=offset):
                raw2 = await shazam.recognize(sample2)
                return _parse_shazam_response(raw2)

    return None
