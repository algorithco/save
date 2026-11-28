"""User registry + persistent blocklist backed by SQLite.

The registry powers `/stats` and `/broadcast`; the blocklist is checked by the
auth middleware before any handler runs.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Iterable

from bot.config import settings
from core import db

# A user's `last_seen` only feeds `/stats` and `/broadcast`, so recording it a
# couple of times a minute is plenty. The auth middleware runs on *every*
# update, and a disk write per update is pure waste.
TOUCH_INTERVAL_SECONDS = 120


def _db_path() -> Path:
    return settings.data_dir / "users.db"


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id    INTEGER PRIMARY KEY,
        username   TEXT,
        first_name TEXT,
        first_seen INTEGER NOT NULL,
        last_seen  INTEGER NOT NULL,
        updates    INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS blocked (
        user_id    INTEGER PRIMARY KEY,
        reason     TEXT,
        blocked_at INTEGER NOT NULL
    )
    """,
)


def _connect() -> sqlite3.Connection:
    return db.connect(_db_path(), _SCHEMA)


_seen_this_run: set[int] = set()
_blocked_cache: set[int] | None = None
_touched: dict[int, float] = {}


def claim_touch(user_id: int, interval: float = TOUCH_INTERVAL_SECONDS) -> bool:
    """In-memory gate: True only when `user_id` is due for a registry write.

    Called on every update, so it must never touch the database itself.
    """
    now = time.time()
    last = _touched.get(user_id)
    if last is not None and now - last < interval:
        return False
    if len(_touched) > 10_000:
        cutoff = now - interval
        for stale in [key for key, seen in _touched.items() if seen < cutoff]:
            _touched.pop(stale, None)
    _touched[user_id] = now
    return True


def touch(user_id: int, username: str | None = None, first_name: str | None = None) -> None:
    """Record a user. Cheap in-process guard keeps this to one write per run."""
    now = int(time.time())
    first = user_id not in _seen_this_run
    _seen_this_run.add(user_id)
    with closing(_connect()) as conn, conn:
        if first:
            conn.execute(
                """
                INSERT INTO users (user_id, username, first_name, first_seen, last_seen, updates)
                VALUES (?, ?, ?, ?, ?, 1)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    first_name = excluded.first_name,
                    last_seen = excluded.last_seen,
                    updates = users.updates + 1
                """,
                (user_id, username, first_name, now, now),
            )
        else:
            conn.execute(
                "UPDATE users SET last_seen = ?, updates = updates + 1 WHERE user_id = ?",
                (now, user_id),
            )


def count() -> int:
    with closing(_connect()) as conn:
        row = conn.execute("SELECT COUNT(*) FROM users").fetchone()
        return int(row[0]) if row else 0


def all_ids() -> list[int]:
    with closing(_connect()) as conn:
        rows = conn.execute("SELECT user_id FROM users ORDER BY user_id").fetchall()
        return [int(row[0]) for row in rows]


def recent_ids(limit: int = 100) -> list[int]:
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT user_id FROM users ORDER BY last_seen DESC LIMIT ?",
            (max(1, limit),),
        ).fetchall()
        return [int(row[0]) for row in rows]


def _load_blocked() -> set[int]:
    global _blocked_cache
    if _blocked_cache is None:
        with closing(_connect()) as conn:
            rows = conn.execute("SELECT user_id FROM blocked").fetchall()
            _blocked_cache = {int(row[0]) for row in rows}
    return _blocked_cache


def is_blocked(user_id: int) -> bool:
    return user_id in _load_blocked()


def block(user_id: int, reason: str = "") -> bool:
    with closing(_connect()) as conn, conn:
        cur = conn.execute(
            """
            INSERT INTO blocked (user_id, reason, blocked_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                reason = excluded.reason,
                blocked_at = excluded.blocked_at
            """,
            (user_id, reason, int(time.time())),
        )
        changed = cur.rowcount > 0
    _load_blocked().add(user_id)
    return changed


def unblock(user_id: int) -> bool:
    with closing(_connect()) as conn, conn:
        cur = conn.execute("DELETE FROM blocked WHERE user_id = ?", (user_id,))
        changed = cur.rowcount > 0
    _load_blocked().discard(user_id)
    return changed


def blocked_ids() -> list[int]:
    return sorted(_load_blocked())


def stats() -> dict[str, int]:
    with closing(_connect()) as conn:
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        blocked = conn.execute("SELECT COUNT(*) FROM blocked").fetchone()[0]
    return {"users": int(users), "blocked": int(blocked)}


def _reset_cache() -> None:
    """Test helper: forget cached blocklist/seen users."""
    global _blocked_cache
    _blocked_cache = None
    _seen_this_run.clear()
    _touched.clear()


def bulk_add(ids: Iterable[int]) -> None:  # pragma: no cover - utility
    for uid in ids:
        touch(int(uid))
