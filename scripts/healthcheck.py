"""Check the polling heartbeat without contacting Telegram or exposing a bot token."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bot.config import settings


def check() -> dict:
    try:
        state = json.loads((settings.data_dir / "health.json").read_text())
        age = time.time() - state["checked_at"]
        state["heartbeat_age_seconds"] = round(age, 1)
        state["ok"] = bool(state["ok"] and age < 20 and
                           state["last_poll_age_seconds"] is not None and state["last_poll_age_seconds"] + age < 60)
        return state
    except (OSError, ValueError, KeyError, TypeError):
        return {"ok": False, "reason": "heartbeat_unavailable"}


if __name__ == "__main__":
    result = check()
    print(json.dumps(result))
    raise SystemExit(0 if result["ok"] else 1)
