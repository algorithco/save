"""yt-dlp engine: metadata + download with live progress, plus playlists.

yt-dlp runs as a subprocess (`python -m yt_dlp`) so it can be upgraded without
restarting the bot and so a crash inside an extractor can never take the bot
down with it.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import re
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import Any, Awaitable, Callable, Iterator
from urllib.parse import urlsplit

from bot.config import settings
from bot.prefs import Mode
from engines.base import EngineError
from core import jobs, limits, processes, providers

log = logging.getLogger(__name__)

YTDLP = [sys.executable, "-m", "yt_dlp"]

PROBE_TIMEOUT = 45
DOWNLOAD_TIMEOUT = 1800  # 30 minutes max per job
SEARCH_LIMIT = 5  # results walked before giving up on a search query
_META_PREFIX = "__META__:"
_ITEM_PREFIX = "__ITEM__:"

# Any URL-looking token in a message.
URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)

# [download]  23.4% of 10.00MiB at  2.50MiB/s ETA 00:03
_PROGRESS_RE = re.compile(
    r"\[download\]\s+(?P<pct>[\d.]+)%\s+of\s+\S+"
    r"(?:\s+at\s+(?P<speed>\S+))?"
    r"(?:\s+ETA\s+(?P<eta>\S+))?"
)

# Speed up downloads without false-positive throttle restarts on short clips.
SPEED_FLAGS = [
    "-4",                        # IPv4 fast path avoids slow IPv6 handshakes
    "-N", "16",                  # concurrent fragments (yt-dlp default is 1)
    "--buffer-size", "1M",       # yt-dlp default buffer is 1024 bytes
    "--resize-buffer",
    "--http-chunk-size", "10M",
    "--retries", "5",
    "--fragment-retries", "5",
    "--throttled-rate", "200K",
]

# Short audio files do not benefit from aria2's sixteen connection setup.
AUDIO_SPEED_FLAGS = ["-4", "-N", "4", "--buffer-size", "1M", "--retries", "2", "--fragment-retries", "2"]

# Prefer progressive HD MP4 first (skips separate audio download + ffmpeg merge
# on TikTok/Instagram/X/Shorts), then fall back to separate H.264+M4A streams.
FORMAT = (
    "b[ext=mp4][height>=720][vcodec^=avc1]/"
    "b[ext=mp4][height>=720]/"
    "bv*[ext=mp4][vcodec^=avc1]+ba[ext=m4a]/"
    "bv*[ext=mp4]+ba[ext=m4a]/"
    "b[ext=mp4]/b"
)

FAST_FORMAT = (
    "b[ext=mp4][height<=720][height>=480]/"
    "bv*[height<=720][ext=mp4][vcodec^=avc1]+ba[ext=m4a]/"
    "bv*[height<=720][ext=mp4]+ba[ext=m4a]/"
    "b[height<=720][ext=mp4]/"
    f"{FORMAT}"
)

AUDIO_FORMAT = "ba[ext=m4a]/ba[ext=mp3]/ba/b"

_META_TEMPLATE = (
    "video:" + _META_PREFIX +
    "%(title)j\t%(duration)j\t%(width)j\t%(height)j\t"
    "%(thumbnail)j\t%(extractor_key)j\t%(webpage_url)j\t"
    "%(artist)j\t%(track)j\t%(uploader)j"
)

_ITEM_TEMPLATE = (
    "after_move:" + _ITEM_PREFIX +
    "%(filepath)j\t%(title)j\t%(duration)j\t%(width)j\t%(height)j\t"
    "%(thumbnail)j\t%(extractor_key)j\t%(webpage_url)j\t"
    "%(artist)j\t%(track)j\t%(playlist_index)j"
)

ProgressCb = Callable[[float, str | None, str | None], Awaitable[None]]
MetaCb = Callable[["Job"], Awaitable[None]]


class DownloadError(EngineError):
    """User-facing download failure."""


class YouTubeAuthenticationRequired(DownloadError):
    """YouTube is asking the bot server to sign in."""

    code = "SOURCE_AUTH_REQUIRED"
    priority = 100


@dataclass
class Job:
    url: str
    title: str
    duration: int | None
    thumbnail: str | None
    ext: str | None
    filesize: int | None
    webpage_url: str
    width: int | None = None
    height: int | None = None
    extractor: str | None = None
    artist: str | None = None
    track: str | None = None
    uploader: str | None = None


def _env() -> dict[str, str]:
    env = os.environ.copy()
    # Let yt-dlp find deno / aria2c from our bundled bin directory.
    if settings.bin_dir.exists():
        env["PATH"] = f"{settings.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
    return env


def _aria2c_available() -> bool:
    if not settings.use_aria2c:
        return False
    path = Path(settings.aria2c)
    if path.exists():
        return True
    from shutil import which

    return which("aria2c") is not None


def _curl_cffi_available() -> bool:
    return importlib.util.find_spec("curl_cffi") is not None


def _base_cmd(
    playlist: bool = False,
    *,
    use_aria2c: bool = True,
    source: str = "",
    match_filter: str = "",
) -> list[str]:
    cmd = [*YTDLP, "--no-warnings", "--socket-timeout", "15"]
    host = urlsplit(source).hostname or ""
    if settings.ytdlp_youtube_proxy and (source == "ytsearch" or host in {"youtube.com", "youtu.be"} or host.endswith(".youtube.com")):
        cmd += ["--proxy", settings.ytdlp_youtube_proxy]
    if not playlist:
        cmd += ["--no-playlist"]
    if Path(settings.ffmpeg).exists() or "/" in settings.ffmpeg:
        cmd += ["--ffmpeg-location", settings.ffmpeg]
    cookies = settings.ytdlp_cookies
    youtube_cookies = settings.ytdlp_youtube_cookies
    if youtube_cookies is not None and youtube_cookies.is_file():
        host = urlsplit(source).hostname or ""
        if source == "ytsearch" or host in {"youtube.com", "youtu.be"} or host.endswith(".youtube.com"):
            cookies = youtube_cookies
            cmd.append("--ignore-config")
            public_filter = "availability~='^(public|unlisted)$'"
            match_filter = f"{public_filter} & {match_filter}" if match_filter else public_filter
    if cookies is not None and cookies.is_file():
        cmd += ["--cookies", str(cookies)]
    if match_filter:
        cmd += ["--match-filter", match_filter]
    if settings.ytdlp_impersonate:
        if _curl_cffi_available():
            cmd += ["--impersonate", settings.ytdlp_impersonate]
        else:
            log.warning(
                "YTDLP_IMPERSONATE is set but curl_cffi is not installed; skipping"
            )
    if use_aria2c and _aria2c_available():
        cmd += [
            "--downloader", "aria2c",
            "--downloader-args", "aria2c:-x 16 -s 16 -k 1M --file-allocation=none",
        ]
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
        return "Bu havola hozircha qo‘llab-quvvatlanmaydi."
    if "private" in lowered or "sign in" in lowered or "log in" in lowered:
        return "Bu kontent yopiq yoki akkauntga kirishni talab qiladi."
    if "unavailable" in lowered or "removed" in lowered or "deleted" in lowered:
        return "Bu kontent mavjud emas yoki o‘chirilgan."
    if "404" in lowered or "unable to download webpage" in lowered:
        return "Havola topilmadi (404)."
    if "timeout" in lowered or "timed out" in lowered:
        return "Sayt javob berishga ulgurmadi. Qayta urinib ko‘ring."
    if "geo" in lowered and "restrict" in lowered:
        return "Bu kontent hudud bo‘yicha cheklangan."
    if "aria2" in lowered:
        return "aria2c yuklab bo‘lmadi; oddiy usulda qayta urinib ko‘riladi."

    msg = re.split(r"\(caused by", msg)[0].strip()
    return msg[:300]


def _download_error(stderr: str) -> DownloadError:
    if re.search(r"sign in to confirm (?:you[’']re|you are) not a bot", stderr, re.IGNORECASE):
        return YouTubeAuthenticationRequired("YouTube hozir yuklashga ruxsat bermayapti. Boshqa manbani tanlang yoki keyinroq urinib ko‘ring.")
    lowered = stderr.lower()
    for hints, code, priority, text in (
        (("429", "too many requests"), "SOURCE_RATE_LIMITED", 100, "Manba hozir juda ko‘p so‘rov qabul qilmoqda. Birozdan so‘ng qayta urinib ko‘ring."),
        (("403", "forbidden"), "SOURCE_ACCESS_DENIED", 90, "Manba bu havolani yuklashga ruxsat bermadi. Boshqa havola yoki manbani tanlang."),
        (("requested format is not available", "no video formats"), "NO_PLAYABLE_FORMAT", 80, "Bu manbada hozir yuklanadigan audio yoki video topilmadi. Boshqa variantni tanlang."),
        (("private", "sign in", "log in"), "SOURCE_AUTH_REQUIRED", 100, "Bu kontentga kirish cheklangan. Ochiq havola yoki boshqa variantni tanlang."),
        (("unavailable", "removed", "deleted"), "SOURCE_UNAVAILABLE", 80, "Bu kontent mavjud emas yoki o‘chirilgan. Boshqa havolani tanlang."),
        (("unsupported url", "no suitable"), "SOURCE_UNSUPPORTED", 5, "Bu havola qo‘llab-quvvatlanmaydi."),
    ):
        if any(hint in lowered for hint in hints):
            return DownloadError(text, code=code, priority=priority)
    return DownloadError(_human_error(stderr))


def format_for_mode(mode: Mode) -> str:
    if mode == "audio":
        return AUDIO_FORMAT
    if mode == "fast":
        return FAST_FORMAT
    return FORMAT


def _format_for_limit(max_bytes: int | None, estimated_filesize: int | None) -> str:
    """Cap resolution before downloading when a small upload cap would force heavy re-encoding."""
    if max_bytes and estimated_filesize and estimated_filesize > max_bytes * 4:
        return FAST_FORMAT
    return FORMAT


def _parse_print_field(raw: str) -> Any:
    raw = raw.strip()
    if not raw or raw == "NA":
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _optional_str(parts: list[str], index: int) -> str | None:
    if len(parts) <= index:
        return None
    value = _parse_print_field(parts[index])
    return str(value) if isinstance(value, str) and value else None


def _job_from_parts(
    parts: list[str],
    fallback_url: str,
    *,
    filepath: str | None = None,
) -> Job:
    title = _parse_print_field(parts[0]) or "media"
    dur_raw = _parse_print_field(parts[1])
    w_raw = _parse_print_field(parts[2])
    h_raw = _parse_print_field(parts[3])
    thumb = _parse_print_field(parts[4])
    extractor = _parse_print_field(parts[5])
    webpage = _parse_print_field(parts[6]) or fallback_url

    return Job(
        url=fallback_url,
        title=str(title),
        duration=int(dur_raw) if isinstance(dur_raw, (int, float)) else None,
        thumbnail=str(thumb) if isinstance(thumb, str) and thumb else None,
        ext=Path(filepath).suffix.lstrip(".") if filepath else None,
        filesize=None,
        webpage_url=str(webpage),
        width=int(w_raw) if isinstance(w_raw, (int, float)) and w_raw > 0 else None,
        height=int(h_raw) if isinstance(h_raw, (int, float)) and h_raw > 0 else None,
        extractor=str(extractor) if isinstance(extractor, str) and extractor else None,
        artist=_optional_str(parts, 7),
        track=_optional_str(parts, 8),
        uploader=_optional_str(parts, 9),
    )


def _parse_meta_line(line: str, fallback_url: str) -> Job | None:
    if not line.startswith(_META_PREFIX):
        return None
    parts = line[len(_META_PREFIX):].split("\t")
    if len(parts) < 7:
        return None
    return _job_from_parts(parts, fallback_url)


def _parse_item_line(line: str, fallback_url: str) -> tuple[int, Path, Job] | None:
    if not line.startswith(_ITEM_PREFIX):
        return None
    parts = line[len(_ITEM_PREFIX):].split("\t")
    if len(parts) < 7:
        return None
    filepath = _parse_print_field(parts[0])
    if not isinstance(filepath, str) or not filepath:
        return None
    index_raw = _parse_print_field(parts[10]) if len(parts) > 10 else None
    index = int(index_raw) if isinstance(index_raw, (int, float)) else 0
    job = _job_from_parts(parts[1:10], fallback_url, filepath=filepath)
    return index, Path(filepath), job


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    await processes.terminate(proc)


@contextmanager
def _request_cookie_copy(cmd: list[str]) -> Iterator[list[str]]:
    """Give yt-dlp a private copy because it writes back to the cookie file."""
    source = settings.ytdlp_youtube_cookies
    if "--cookies" not in cmd:
        yield cmd
        return
    cookie_index = cmd.index("--cookies") + 1
    source = Path(cmd[cookie_index])
    with TemporaryDirectory(prefix="savebot-youtube-") as directory:
        request_cookie = Path(directory) / "cookies.txt"
        copyfile(source, request_cookie)
        request_cookie.chmod(0o600)
        request_cmd = cmd.copy()
        request_cmd[cookie_index] = str(request_cookie)
        yield request_cmd


async def _run_ytdlp(
    cmd: list[str],
    on_line: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[int, str]:
    """Run yt-dlp, streaming stdout lines to `on_line`; always cleans up."""
    with _request_cookie_copy(cmd) as cmd:
        proc = await processes.spawn(cmd, env=_env())
        assert proc.stdout is not None
        assert proc.stderr is not None

        async def _read_stdout() -> None:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode(errors="replace").strip()
                if on_line is not None:
                    await on_line(line)

        reader = asyncio.create_task(_read_stdout())
        stderr_task = asyncio.create_task(proc.stderr.read())
        async def watch_disk():
            if "-o" not in cmd:
                return
            directory = Path(cmd[cmd.index("-o") + 1]).parent
            while proc.returncode is None:
                await asyncio.sleep(1)
                if directory.exists():
                    await asyncio.to_thread(limits.check_job_size, directory)
        disk_task = asyncio.create_task(watch_disk())
        work = asyncio.gather(reader, stderr_task)
        async def finish():
            done, _ = await asyncio.wait((work, disk_task), return_when=asyncio.FIRST_COMPLETED)
            if disk_task in done:
                await disk_task
            return await work
        try:
            _, stderr = await asyncio.wait_for(finish(), timeout=DOWNLOAD_TIMEOUT)
            await proc.wait()
        except asyncio.TimeoutError as exc:
            reader.cancel()
            stderr_task.cancel()
            disk_task.cancel()
            await _terminate(proc)
            raise DownloadError("Yuklash vaqti tugadi. Qisqaroq video yuborib ko‘ring.") from exc
        except asyncio.CancelledError:
            reader.cancel()
            stderr_task.cancel()
            disk_task.cancel()
            await _terminate(proc)
            raise
        except Exception:
            reader.cancel()
            stderr_task.cancel()
            disk_task.cancel()
            await _terminate(proc)
            raise
        finally:
            disk_task.cancel()
            await asyncio.gather(reader, stderr_task, disk_task, return_exceptions=True)
            await asyncio.gather(work, return_exceptions=True)

    return proc.returncode or 0, stderr.decode(errors="replace")


def _download_cmd(
    url: str,
    dest_dir: Path,
    mode: Mode,
    *,
    playlist: bool = False,
    use_aria2c: bool = True,
) -> list[str]:
    cmd = [
        *_base_cmd(playlist=playlist, use_aria2c=use_aria2c and mode != "audio", source=url),
        *(AUDIO_SPEED_FLAGS if mode == "audio" else SPEED_FLAGS),
        "-f", format_for_mode(mode),
        "--no-simulate",
        "--no-quiet",
        "--newline",
        "--no-mtime",
        "--max-filesize", str(settings.max_download_mb * 1024 * 1024),
    ]
    if mode == "audio":
        cmd += ["-x", "--audio-format", "m4a", "--audio-quality", "0"]
    else:
        cmd += ["--merge-output-format", "mp4"]
    if playlist:
        cmd += [
            "--yes-playlist",
            "--playlist-end", str(max(1, settings.playlist_limit)),
            "--ignore-errors",
            "--print", _ITEM_TEMPLATE,
        ]
    else:
        cmd += ["--print", _META_TEMPLATE]
    cmd += ["-o", str(dest_dir / "%(id)s.%(ext)s"), url]
    return cmd


def _collect_files(dest_dir: Path) -> list[Path]:
    candidates = [
        p for p in dest_dir.rglob("*")
        if p.is_file()
        and not p.name.endswith((".part", ".ytdl", ".json", ".tmp", ".aria2"))
        and ".part-Frag" not in p.name
    ]
    return sorted(candidates, key=lambda p: (p.stat().st_mtime, str(p)))


async def fetch_info(url: str) -> Job:
    """Probe a URL and return its metadata without downloading anything."""
    cmd = [*_base_cmd(source=url), "-4", "-J", url]
    with _request_cookie_copy(cmd) as cmd:
        try:
            code, stdout, stderr = await processes.run(cmd, timeout=PROBE_TIMEOUT, env=_env())
        except asyncio.TimeoutError as exc:
            raise DownloadError("Havolani tekshirish cho‘zilib ketdi. Qayta urinib ko‘ring.") from exc

    if code != 0:
        raise _download_error(stderr.decode(errors="replace"))

    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise DownloadError("Video ma’lumotlarini o‘qib bo‘lmadi.") from exc

    if not isinstance(data, dict):
        raise DownloadError("Video ma’lumotlarini o‘qib bo‘lmadi.")

    width = data.get("width")
    height = data.get("height")
    return Job(
        url=url,
        title=data.get("title") or "media",
        duration=data.get("duration"),
        thumbnail=data.get("thumbnail"),
        ext=data.get("ext"),
        filesize=data.get("filesize") or data.get("filesize_approx"),
        webpage_url=data.get("webpage_url") or url,
        width=int(width) if isinstance(width, (int, float)) and width > 0 else None,
        height=int(height) if isinstance(height, (int, float)) and height > 0 else None,
        extractor=data.get("extractor_key"),
        artist=data.get("artist"),
        track=data.get("track"),
        uploader=data.get("uploader"),
    )


async def _download_once(
    url: str,
    dest_dir: Path,
    mode: Mode,
    on_meta: MetaCb | None,
    on_progress: ProgressCb | None,
    *,
    playlist: bool,
    use_aria2c: bool = True,
    on_item: Callable[[Path, Job], Awaitable[None]] | None = None,
) -> tuple[list[tuple[Path, Job]], str]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    cmd = _download_cmd(url, dest_dir, mode, playlist=playlist, use_aria2c=use_aria2c)
    metas: list[Job] = []
    items: list[tuple[int, Path, Job]] = []

    async def _on_line(line: str) -> None:
        if playlist:
            parsed_item = _parse_item_line(line, url)
            if parsed_item is not None:
                items.append(parsed_item)
                if on_item is not None and parsed_item[1].is_file():
                    await on_item(parsed_item[1], parsed_item[2])
                return
        else:
            if not metas:
                parsed = _parse_meta_line(line, url)
                if parsed is not None:
                    metas.append(parsed)
                    if on_meta is not None:
                        await on_meta(parsed)
                    return
        if on_progress is None:
            return
        match = _PROGRESS_RE.search(line)
        if match:
            await on_progress(float(match.group("pct")), match.group("speed"), match.group("eta"))

    returncode, stderr = await _run_ytdlp(cmd, _on_line)

    if playlist:
        existing = [
            (index, path, job)
            for index, path, job in items
            if path.exists() and path.stat().st_size > 0
        ]
        if not existing:
            raise _download_error(stderr)
        existing.sort(key=lambda entry: (entry[0] or 10**9, str(entry[1])))
        return [(path, job) for _, path, job in existing], stderr

    if returncode != 0:
        raise _download_error(stderr)

    files = _collect_files(dest_dir)
    if not files:
        raise DownloadError("Yuklash tugadi, lekin fayl topilmadi.")

    path = max(files, key=lambda p: p.stat().st_size)
    job = metas[0] if metas else Job(
        url=url,
        title=path.stem,
        duration=None,
        thumbnail=None,
        ext=path.suffix.lstrip("."),
        filesize=path.stat().st_size,
        webpage_url=url,
    )
    job.ext = path.suffix.lstrip(".")
    job.filesize = path.stat().st_size
    return [(path, job)], stderr


async def download(
    url: str,
    dest_dir: Path,
    mode: Mode = "auto",
    on_meta: MetaCb | None = None,
    on_progress: ProgressCb | None = None,
) -> tuple[Path, Job]:
    """Extract metadata and download `url` in a single yt-dlp pass."""
    await check_youtube_route(url)
    provider = provider_key(url)
    providers.check(provider)
    try:
        items, _ = await _download_once(
            url, dest_dir, mode, on_meta, on_progress, playlist=False,
        )
    except DownloadError as exc:
        if settings.use_aria2c and "aria2" in str(exc).lower():
            log.warning("aria2c download failed; retrying without it")
            items, _ = await _download_once(
                url, dest_dir, mode, on_meta, on_progress, playlist=False, use_aria2c=False,
            )
        else:
            if isinstance(exc, YouTubeAuthenticationRequired) or exc.code == "SOURCE_RATE_LIMITED":
                providers.record(provider, exc)
            raise
    providers.healthy(provider)
    return items[0]


def provider_key(url: str) -> str:
    host = urlsplit(url).hostname or ""
    if host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com"):
        return "youtube:download"
    return host


async def check_youtube_route(source: str) -> None:
    proxy = settings.ytdlp_youtube_proxy
    if not proxy or not (source == "ytsearch" or provider_key(source) == "youtube:download"):
        return
    parsed = urlsplit(proxy)
    try:
        if parsed.scheme not in {"socks5", "socks5h", "http", "https"} or not parsed.hostname:
            raise ValueError("invalid route")
        port = parsed.port or (443 if parsed.scheme == "https" else 1080 if parsed.scheme.startswith("socks") else 80)
        _, writer = await asyncio.wait_for(asyncio.open_connection(parsed.hostname, port), timeout=1)
        writer.close()
        await writer.wait_closed()
    except (OSError, ValueError, asyncio.TimeoutError) as exc:
        raise DownloadError("YouTube chiqish yo‘li ulanmagan.", code="SOURCE_ROUTE_UNAVAILABLE") from exc


def _search_cmd(
    query: str,
    dest_dir: Path,
    mode: Mode,
    limit: int = SEARCH_LIMIT,
    prefix: str = "ytsearch",
) -> list[str]:
    """Command that downloads the first *playable* hit for `query`.

    Search tops are regularly private, region-locked, live or DRM-protected.
    Walking several results with `--ignore-errors --max-downloads 1` stops at
    the first one that actually downloads instead of failing the request.
    """
    cmd = [
        *_base_cmd(playlist=True, source=prefix, match_filter="!is_live", use_aria2c=mode != "audio"),
        *(AUDIO_SPEED_FLAGS if mode == "audio" else SPEED_FLAGS),
        "-f", format_for_mode(mode),
        "--no-simulate",
        "--no-quiet",
        "--newline",
        "--no-mtime",
        "--yes-playlist",
        "--playlist-end", str(limit),
        "--max-downloads", "1",
        "--ignore-errors",
    ]
    if mode == "audio":
        cmd += ["-x", "--audio-format", "m4a", "--audio-quality", "0"]
    else:
        cmd += ["--merge-output-format", "mp4"]
    cmd += [
        "--print", _ITEM_TEMPLATE,
        "-o", str(dest_dir / "%(id)s.%(ext)s"),
        f"{prefix}{limit}:{query}",
    ]
    return cmd


@dataclass(frozen=True)
class SearchResult:
    url: str
    title: str
    duration: int | None
    uploader: str = ""


async def search(query: str, limit: int = 12, prefix: str = "ytsearch") -> list[SearchResult]:
    """List search metadata without downloading the audio or video."""
    await check_youtube_route(prefix)
    limit = max(1, min(25, limit))
    results: list[SearchResult] = []
    seen: set[str] = set()

    async def on_line(line: str) -> None:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(entry, dict) or entry.get("is_live") or entry.get("live_status") == "is_live":
            return
        if entry.get("availability") in {"private", "premium_only", "subscriber_only", "needs_auth"}:
            return
        url = entry.get("webpage_url") or entry.get("url")
        title = entry.get("title")
        if not isinstance(url, str) or not isinstance(title, str) or not title.strip():
            return
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in {"www.youtube.com", "youtube.com", "youtu.be", "soundcloud.com", "www.soundcloud.com"}:
            return
        if url in seen:
            return
        seen.add(url)
        duration = entry.get("duration")
        results.append(SearchResult(
            url=url, title=title.strip(),
            duration=round(duration) if isinstance(duration, (int, float)) and duration > 0 else None,
            uploader=entry.get("uploader") or entry.get("channel") or "",
        ))

    cmd = [
        *_base_cmd(playlist=True, source=prefix, use_aria2c=False),
        "--flat-playlist", "--skip-download", "--dump-json", "--ignore-errors",
        "--socket-timeout", "8", "--retries", "1", "--extractor-retries", "1",
        "--playlist-end", str(limit), f"{prefix}{limit}:{query}",
    ]
    try:
        async with jobs.manager().searches:
            returncode, stderr = await asyncio.wait_for(_run_ytdlp(cmd, on_line), timeout=10)
    except asyncio.TimeoutError as exc:
        raise DownloadError("Musiqa qidiruvi cho‘zilib ketdi. Qayta urinib ko‘ring.") from exc
    if returncode and not results:
        raise _download_error(stderr)
    return results


async def search_and_download(
    query: str,
    dest_dir: Path,
    mode: Mode = "audio",
    limit: int = SEARCH_LIMIT,
    prefix: str = "ytsearch",
) -> tuple[Path, Job]:
    """Download the first result of `query` that is actually playable."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    items: list[tuple[int, Path, Job]] = []

    async def _on_line(line: str) -> None:
        parsed = _parse_item_line(line, query)
        if parsed is not None:
            items.append(parsed)

    cmd = _search_cmd(query, dest_dir, mode, limit, prefix)
    _, stderr = await _run_ytdlp(cmd, _on_line)

    existing = [
        entry for entry in items
        if entry[1].exists() and entry[1].stat().st_size > 0
    ]
    if not existing:
        if not stderr.strip():
            raise DownloadError("Bu manbada mos audio topilmadi.")
        raise _download_error(stderr)
    existing.sort(key=lambda entry: (entry[0] or 10**9, str(entry[1])))
    _, path, job = existing[0]
    return path, job


async def download_playlist(
    url: str,
    dest_dir: Path,
    mode: Mode = "auto",
    on_progress: ProgressCb | None = None,
    on_item: Callable[[Path, Job], Awaitable[None]] | None = None,
) -> list[tuple[Path, Job]]:
    """Download up to `PLAYLIST_LIMIT` items from a playlist URL."""
    await check_youtube_route(url)
    provider = provider_key(url) + ":playlist"
    providers.check(provider)
    try:
        items, _ = await _download_once(
            url, dest_dir, mode, None, on_progress, playlist=True, on_item=on_item,
        )
    except DownloadError as exc:
        if settings.use_aria2c and "aria2" in str(exc).lower():
            log.warning("aria2c playlist download failed; retrying without it")
            items, _ = await _download_once(
                url, dest_dir, mode, None, on_progress, playlist=True, use_aria2c=False, on_item=on_item,
            )
        else:
            if isinstance(exc, YouTubeAuthenticationRequired) or exc.code == "SOURCE_RATE_LIMITED":
                providers.record(provider, exc)
            raise
    providers.healthy(provider)
    return items
