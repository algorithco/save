"""yt-dlp engine: metadata extraction, downloading with live progress.

yt-dlp runs as a subprocess (`python -m yt_dlp`) so it can be upgraded without
restarting the bot and so a crash inside an extractor can never take the bot
down with it.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from bot.config import settings

YTDLP = [sys.executable, "-m", "yt_dlp"]

# Any URL-looking token in a message.
URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)

# [download]  23.4% of 10.00MiB at  2.50MiB/s ETA 00:03
_PROGRESS_RE = re.compile(
    r"\[download\]\s+(?P<pct>[\d.]+)%\s+of\s+\S+"
    r"(?:\s+at\s+(?P<speed>\S+))?"
    r"(?:\s+ETA\s+(?P<eta>\S+))?"
)

# Speed up multi-fragment (DASH/HLS) downloads without any risk to output.
SPEED_FLAGS = [
    "-N", "16",                  # concurrent fragments (yt-dlp default is 1)
    "--buffer-size", "1M",       # yt-dlp default buffer is a tiny 1024 bytes
    "--resize-buffer",
    "--throttled-rate", "100K",  # re-extract if the server throttles us
]

# Prefer a Telegram-playable file: mp4 / h264 / m4a avoids a remux later.
FORMAT = (
    "bv*[ext=mp4][vcodec^=avc1]+ba[ext=m4a]/"
    "bv*[ext=mp4]+ba[ext=m4a]/"
    "b[ext=mp4]/b"
)

ProgressCb = Callable[[float, str | None, str | None], Awaitable[None]]


class DownloadError(Exception):
    """User-facing download failure."""


@dataclass
class Job:
    url: str
    title: str
    duration: int | None
    thumbnail: str | None
    ext: str | None
    filesize: int | None
    webpage_url: str


def _env() -> dict[str, str]:
    import os

    env = os.environ.copy()
    # Let yt-dlp find deno / aria2c from our bundled bin directory.
    if settings.bin_dir.exists():
        env["PATH"] = f"{settings.bin_dir}:{env.get('PATH', '')}"
    return env


def _base_cmd() -> list[str]:
    cmd = [*YTDLP, "--no-warnings", "--no-playlist", "--socket-timeout", "15"]
    if Path(settings.ffmpeg).exists() or "/" in settings.ffmpeg:
        cmd += ["--ffmpeg-location", settings.ffmpeg]
    return cmd


def _human_error(stderr: str) -> str:
    """Turn yt-dlp's verbose stderr into something worth showing a user."""
    lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
    interesting = [
        ln for ln in lines
        if not ln.startswith(("WARNING:", "[debug]"))
    ]
    msg = interesting[-1] if interesting else "Unknown error"
    msg = re.sub(r"^ERROR:\s*", "", msg)
    msg = re.sub(r"^\[[\w.-]+\]\s*", "", msg)  # drop "[youtube] " prefixes

    lowered = msg.lower()
    if "unsupported url" in lowered or "no suitable" in lowered:
        return "That link isn't supported yet."
    if "private" in lowered or "sign in" in lowered or "log in" in lowered:
        return "This content is private or needs login."
    if "unavailable" in lowered or "removed" in lowered or "deleted" in lowered:
        return "That content is unavailable or was removed."
    if "404" in lowered or "unable to download webpage" in lowered:
        return "That link doesn't seem to exist (404)."
    if "timeout" in lowered or "timed out" in lowered:
        return "The site took too long to respond. Try again."
    if "geo" in lowered and "restrict" in lowered:
        return "That content is geo-restricted in this region."

    # Keep the useful tail of a long message, minus the causal chain noise.
    msg = re.split(r"\(caused by", msg)[0].strip()
    return msg[:300]


async def fetch_info(url: str) -> Job:
    """Probe a URL and return its metadata without downloading anything."""
    cmd = [*_base_cmd(), "-J", url]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_env(),
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise DownloadError(_human_error(stderr.decode(errors="replace")))

    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise DownloadError("Could not read video information.") from exc

    return Job(
        url=url,
        title=data.get("title") or "media",
        duration=data.get("duration"),
        thumbnail=data.get("thumbnail"),
        ext=data.get("ext"),
        filesize=data.get("filesize") or data.get("filesize_approx"),
        webpage_url=data.get("webpage_url") or url,
    )


async def download(url: str, dest_dir: Path, on_progress: ProgressCb | None = None) -> Path:
    """Download `url` into `dest_dir` and return the resulting file path."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    out_tmpl = str(dest_dir / "%(id)s.%(ext)s")

    cmd = [
        *_base_cmd(),
        *SPEED_FLAGS,
        "-f", FORMAT,
        "--merge-output-format", "mp4",
        "--newline",
        "--no-mtime",
        "-o", out_tmpl,
        url,
    ]

    before = set(dest_dir.iterdir())

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_env(),
    )

    async def _read_stdout() -> None:
        assert proc.stdout is not None
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            if on_progress is None:
                continue
            m = _PROGRESS_RE.search(line.decode(errors="replace"))
            if m:
                pct = float(m.group("pct"))
                await on_progress(pct, m.group("speed"), m.group("eta"))

    reader = asyncio.create_task(_read_stdout())
    _, stderr = await asyncio.gather(reader, proc.stderr.read())
    await proc.wait()

    if proc.returncode != 0:
        raise DownloadError(_human_error(stderr.decode(errors="replace")))

    new_files = [p for p in set(dest_dir.iterdir()) - before if p.is_file() and not p.name.endswith((".part", ".ytdl"))]
    if not new_files:
        # Fall back: newest non-partial file in the directory.
        candidates = [
            p for p in dest_dir.iterdir()
            if p.is_file() and not p.name.endswith((".part", ".ytdl", ".json"))
        ]
        if not candidates:
            raise DownloadError("Download finished but no file was produced.")
        new_files = candidates

    # Prefer the largest result (the actual media, not a thumbnail).
    return max(new_files, key=lambda p: p.stat().st_size)
