"""Central configuration, loaded from environment / .env file."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _tool(name: str) -> str:
    """Prefer a binary bundled in ./bin, otherwise fall back to PATH."""
    local = BASE_DIR / "bin" / name
    if local.exists():
        return str(local)
    return shutil.which(name) or name


@dataclass(frozen=True)
class Settings:
    base_dir: Path = BASE_DIR
    bot_token: str = os.getenv("BOT_TOKEN", "").strip()
    admin_ids: frozenset[int] = frozenset(
        int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.strip().isdigit()
    )

    # limits
    max_upload_mb: int = _int("MAX_UPLOAD_MB", 50)
    global_concurrency: int = _int("GLOBAL_CONCURRENCY", 4)

    # paths
    data_dir: Path = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
    bin_dir: Path = BASE_DIR / "bin"

    # tools
    ffmpeg: str = _tool("ffmpeg")
    ffprobe: str = _tool("ffprobe")
    aria2c: str = _tool("aria2c")
    deno: str = _tool("deno")

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024


settings = Settings()
