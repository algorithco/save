"""Central configuration, loaded from environment / .env file."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

CLOUD_MAX_UPLOAD_MB = 50
LOCAL_MAX_UPLOAD_MB = 2000


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def _float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def _path(name: str, default: Path) -> Path:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    path = Path(raw).expanduser()
    return path if path.is_absolute() else BASE_DIR / path


def _id_set(name: str) -> frozenset[int]:
    return frozenset(int(value) for value in os.getenv(name, "").replace(" ", ",").split(",")
                     if value.strip().isdigit())


def _tool(name: str) -> str:
    """Prefer a binary bundled in ./bin, otherwise fall back to PATH."""
    local = BASE_DIR / "bin" / name
    if local.exists():
        return str(local)
    return shutil.which(name) or name


@dataclass(frozen=True)
class Settings:
    base_dir: Path
    bot_token: str
    admin_ids: frozenset[int]

    # Telegram Bot API endpoint (empty = official cloud api.telegram.org)
    bot_api_url: str
    bot_api_local: bool

    # limits & timeouts
    max_upload_mb: int
    global_concurrency: int
    upload_timeout: int
    user_rate_limit: float
    playlist_limit: int
    gallery_limit: int
    min_free_disk_mb: int
    cleanup_ttl_hours: int
    cache_ttl_days: int
    maintenance_interval: int

    # optional engine integrations
    cobalt_api_url: str
    cobalt_api_key: str
    ytdlp_cookies: Path | None
    ytdlp_youtube_cookies: Path | None
    ytdlp_impersonate: str
    use_aria2c: bool

    # paths
    data_dir: Path
    bot_api_data_dir: Path
    bin_dir: Path

    # tools
    ffmpeg: str
    ffprobe: str
    aria2c: str
    deno: str
    log_level: str
    download_concurrency: int = 2
    processing_concurrency: int = 1
    search_concurrency: int = 2
    max_pending_jobs: int = 20
    queue_wait_seconds: int = 180
    recognition_timeout: int = 120
    max_download_mb: int = 2500
    ytdlp_youtube_proxy: str = ""
    allowed_user_ids: frozenset[int] = frozenset()
    max_duration_min: int = 240
    max_recognize_mb: int = 50
    block_private_urls: bool = True
    warnings: tuple[str, ...] = ()

    @classmethod
    def from_env(cls) -> Settings:
        bot_api_url = os.getenv("BOT_API_URL", "").strip().rstrip("/")
        using_local_api = bool(bot_api_url)
        default_upload_mb = LOCAL_MAX_UPLOAD_MB if using_local_api else CLOUD_MAX_UPLOAD_MB
        default_timeout = 1800 if using_local_api else 120

        max_upload_mb = _int("MAX_UPLOAD_MB", default_upload_mb)
        warnings = []
        if max_upload_mb <= 0:
            max_upload_mb = default_upload_mb
        elif max_upload_mb > default_upload_mb:
            warnings.append(f"MAX_UPLOAD_MB={max_upload_mb} exceeds the Bot API limit; using {default_upload_mb}")
            max_upload_mb = default_upload_mb

        data_dir = _path("DATA_DIR", BASE_DIR / "data")
        bot_api_data_dir = _path("BOT_API_DATA_DIR", data_dir / "bot-api")
        cookies = os.getenv("YTDLP_COOKIES", "").strip()
        cookies_path = _path("YTDLP_COOKIES", BASE_DIR) if cookies else None
        youtube_cookies = os.getenv("YTDLP_YOUTUBE_COOKIES", "").strip()
        youtube_cookies_path = _path("YTDLP_YOUTUBE_COOKIES", BASE_DIR) if youtube_cookies else None
        aria2c_available = (BASE_DIR / "bin" / "aria2c").exists() or bool(shutil.which("aria2c"))

        return cls(
            base_dir=BASE_DIR,
            bot_token=os.getenv("BOT_TOKEN", "").strip(),
            admin_ids=_id_set("ADMIN_IDS"),
            allowed_user_ids=_id_set("ALLOWED_USER_IDS"),
            bot_api_url=bot_api_url,
            bot_api_local=_bool("BOT_API_LOCAL", using_local_api),
            max_upload_mb=max_upload_mb,
            global_concurrency=max(1, _int("GLOBAL_CONCURRENCY", 4)),
            upload_timeout=max(30, _int("UPLOAD_TIMEOUT", default_timeout)),
            user_rate_limit=max(0.0, _float("USER_RATE_LIMIT", 0.7)),
            playlist_limit=min(50, max(1, _int("PLAYLIST_LIMIT", 50))),
            gallery_limit=max(1, min(50, _int("GALLERY_LIMIT", 10))),
            min_free_disk_mb=max(0, _int("MIN_FREE_DISK_MB", 500)),
            cleanup_ttl_hours=max(1, _int("CLEANUP_TTL_HOURS", 6)),
            cache_ttl_days=max(0, _int("CACHE_TTL_DAYS", 30)),
            maintenance_interval=max(60, _int("MAINTENANCE_INTERVAL", 3600)),
            cobalt_api_url=os.getenv("COBALT_API_URL", "").strip().rstrip("/"),
            cobalt_api_key=os.getenv("COBALT_API_KEY", "").strip(),
            ytdlp_cookies=cookies_path,
            ytdlp_youtube_cookies=youtube_cookies_path,
            ytdlp_impersonate=os.getenv("YTDLP_IMPERSONATE", "").strip(),
            use_aria2c=_bool("USE_ARIA2C", aria2c_available),
            data_dir=data_dir,
            bot_api_data_dir=bot_api_data_dir,
            bin_dir=BASE_DIR / "bin",
            ffmpeg=_tool("ffmpeg"),
            ffprobe=_tool("ffprobe"),
            aria2c=_tool("aria2c"),
            deno=_tool("deno"),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
            download_concurrency=max(1, _int("DOWNLOAD_CONCURRENCY", 2)),
            processing_concurrency=max(1, _int("PROCESSING_CONCURRENCY", 1)),
            search_concurrency=max(1, _int("SEARCH_CONCURRENCY", 2)),
            max_pending_jobs=max(1, _int("MAX_PENDING_JOBS", 20)),
            queue_wait_seconds=max(5, _int("QUEUE_WAIT_SECONDS", 180)),
            recognition_timeout=max(5, _int("RECOGNITION_TIMEOUT", 120)),
            max_download_mb=max(1, _int("MAX_DOWNLOAD_MB", 2500)),
            ytdlp_youtube_proxy=os.getenv("YTDLP_YOUTUBE_PROXY", "").strip(),
            max_duration_min=max(0, _int("MAX_DURATION_MIN", 240)),
            max_recognize_mb=max(1, _int("MAX_RECOGNIZE_MB", 50)),
            block_private_urls=_bool("BLOCK_PRIVATE_URLS", True),
            warnings=tuple(warnings),
        )

    @property
    def is_local_api(self) -> bool:
        return bool(self.bot_api_url)

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def max_download_bytes(self) -> int:
        return self.max_download_mb * 1024 * 1024

    @property
    def max_recognize_bytes(self) -> int:
        return self.max_recognize_mb * 1024 * 1024

    @property
    def max_duration_seconds(self) -> int:
        return self.max_duration_min * 60


settings = Settings.from_env()
