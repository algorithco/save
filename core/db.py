"""Shared SQLite plumbing.

Opening a connection is cheap; re-running `PRAGMA journal_mode=WAL` and the
`CREATE TABLE IF NOT EXISTS` statements on *every* query is not. Both are
properties of the database file, so they only need to happen once per process.

The hot paths (`users.touch` and `cache.get/put` on every update) used to pay
those three extra round-trips per call; here they pay them once.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Sequence

_lock = threading.Lock()
_prepared: set[str] = set()
_ready_dirs: set[str] = set()


def connect(path: Path, schema: Sequence[str]) -> sqlite3.Connection:
    """Open `path`, applying the pragma and schema at most once per file."""
    key = str(path)
    if key not in _ready_dirs:
        with _lock:
            if key not in _ready_dirs:
                path.parent.mkdir(parents=True, exist_ok=True)
                _ready_dirs.add(key)

    existed = path.exists()
    conn = sqlite3.connect(path, timeout=10)
    if not existed or key not in _prepared:
        with _lock:
            if key not in _prepared:
                conn.execute("PRAGMA journal_mode=WAL")
                for statement in schema:
                    conn.execute(statement)
                conn.commit()
                _prepared.add(key)
    return conn


def reset() -> None:
    """Test helper: forget which databases have been prepared."""
    with _lock:
        _prepared.clear()
        _ready_dirs.clear()
