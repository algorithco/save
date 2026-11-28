"""Per-user download mode preferences persisted to DATA_DIR/prefs.json."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Literal

from bot.config import settings

log = logging.getLogger(__name__)

Mode = Literal["auto", "fast", "audio", "circle"]

# Maximum Telegram video_note duration is 60 seconds
CIRCLE_MAX_SECONDS: int = 60
CIRCLE_SIZE: int = 384  # px — standard Telegram circle video diameter

MODE_LABELS: dict[Mode, str] = {
    "auto":   "🚀 Auto (Tez + Yuqori sifat)",
    "fast":   "⚡ Tezkor (720p gacha)",
    "audio":  "🎵 Faqat audio (M4A)",
    "circle": f"⭕ Aylana video (max {CIRCLE_MAX_SECONDS}s)",
}

_MODES: set[str] = set(MODE_LABELS)
_prefs: dict[int, Mode] = {}
_loaded = False


def _prefs_file() -> Path:
    return settings.data_dir / "prefs.json"


def _load() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    path = _prefs_file()
    if not path.exists():
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k, v in raw.items():
                if str(k).isdigit() and v in _MODES:
                    _prefs[int(k)] = v
    except Exception:  # noqa: BLE001
        log.debug("could not load prefs.json", exc_info=True)


def _save() -> None:
    path = _prefs_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {str(k): v for k, v in _prefs.items()}
        path.write_text(json.dumps(payload), encoding="utf-8")
    except Exception:  # noqa: BLE001
        log.debug("could not save prefs.json", exc_info=True)


def get_mode(user_id: int) -> Mode:
    _load()
    return _prefs.get(user_id, "auto")


def set_mode(user_id: int, mode: Mode) -> Mode:
    _load()
    if mode not in _MODES:
        mode = "auto"
    _prefs[user_id] = mode
    _save()
    return mode
