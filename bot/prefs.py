"""Per-user video quality preferences persisted to DATA_DIR/prefs.json."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Literal

from bot.config import settings

log = logging.getLogger(__name__)

VideoQuality = Literal["auto", "fast"]
Mode = VideoQuality | Literal["audio"]

MODE_LABELS: dict[VideoQuality, str] = {
    "auto": "🚀 Auto (Tez + Yuqori sifat)",
    "fast": "⚡ Tezkor (720p gacha)",
}

_prefs: dict[int, VideoQuality] = {}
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
                if str(k).isdigit() and v in ("auto", "fast"):
                    _prefs[int(k)] = v
    except Exception:  # noqa: BLE001
        log.debug("could not load prefs.json", exc_info=True)


def _save() -> None:
    path = _prefs_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {str(k): v for k, v in _prefs.items()}
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        temporary.replace(path)
    except Exception:  # noqa: BLE001
        log.debug("could not save prefs.json", exc_info=True)


def get_mode(user_id: int) -> VideoQuality:
    _load()
    return _prefs.get(user_id, "auto")


def set_mode(user_id: int, mode: str) -> VideoQuality:
    _load()
    if mode not in ("auto", "fast"):
        return get_mode(user_id)
    _prefs[user_id] = mode
    _save()
    return mode
