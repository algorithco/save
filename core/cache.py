"""Persistent URL -> Telegram file_id cache backed by SQLite.

When a media file is uploaded to Telegram once, Telegram returns a `file_id`.
Resending by `file_id` is instantaneous (no download, no ffmpeg, no upload).
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from bot.config import settings
from core import db

# Query parameters that are purely tracking/sharing noise and don't change the media.
_TRACKING_PARAMS = frozenset({
    "si",
    "igsh",
    "igshid",
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "feature",
    "ref",
    "ref_src",
    "ref_url",
    "s",
    "_r",
    "_t",
    "is_from_webapp",
    "sender_device",
})
_bot_scope = ""


def set_bot_scope(bot_id: int) -> None:
    global _bot_scope
    _bot_scope = str(bot_id)


@dataclass(frozen=True)
class CachedMedia:
    file_id: str
    kind: str  # "video" | "audio" | "photo" | "document" | "video_document" | "video_note"


def normalize_url(url: str) -> str:
    """Normalize a media URL so tracking params / trailing slashes match the same entry."""
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower() or "https"
    netloc = parsed.netloc.lower()

    # Canonicalize youtu.be/<id> -> www.youtube.com/watch?v=<id>
    if netloc in {"youtu.be", "www.youtu.be"} and parsed.path.strip("/"):
        video_id = parsed.path.strip("/").split("/")[0]
        return f"https://www.youtube.com/watch?v={video_id}"

    # Canonicalize mobile/bare youtube hosts
    if netloc in {"m.youtube.com", "youtube.com"}:
        netloc = "www.youtube.com"

    path = parsed.path.rstrip("/") or "/"
    social = any(netloc == domain or netloc.endswith("." + domain) for domain in (
        "youtube.com", "tiktok.com", "instagram.com", "twitter.com", "x.com", "facebook.com",
    ))
    drop_params = set(_TRACKING_PARAMS) if social else {"fbclid", "gclid"}
    if netloc == "www.youtube.com":
        drop_params.add("t")
        video_id = None
        if path.startswith(("/shorts/", "/embed/", "/live/")):
            video_id = path.split("/")[2]
        elif path == "/watch":
            video_id = dict(parse_qsl(parsed.query)).get("v")
        if video_id:
            return "https://www.youtube.com/watch?" + urlencode({"v": video_id})

    query_items = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in drop_params
    ]
    query_items.sort()
    query = urlencode(query_items)

    return urlunparse((scheme, netloc, path, "", query, ""))


def make_key(url: str, mode: str) -> str:
    norm = normalize_url(url)
    prefix = f"{_bot_scope}:v2:" if _bot_scope else ""
    return hashlib.sha256(f"{prefix}{mode}:{norm}".encode("utf-8")).hexdigest()


def _db_path() -> Path:
    return settings.data_dir / "cache.db"


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS media_cache (
        cache_key   TEXT PRIMARY KEY,
        url         TEXT NOT NULL,
        mode        TEXT NOT NULL,
        kind        TEXT NOT NULL,
        file_id     TEXT NOT NULL,
        hits        INTEGER NOT NULL DEFAULT 0,
        created_at  INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS video_music (
        video_file_id TEXT PRIMARY KEY,
        music_kind    TEXT NOT NULL,
        music_file_id TEXT NOT NULL,
        created_at    INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS music_menus (
        menu_id       TEXT PRIMARY KEY,
        chat_id       INTEGER NOT NULL,
        source_file_id TEXT,
        payload       TEXT NOT NULL,
        created_at    INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS music_catalog (
        track_key TEXT PRIMARY KEY,
        payload TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS music_menus_source ON music_menus(chat_id, source_file_id, created_at)",
    "CREATE INDEX IF NOT EXISTS media_file_id ON media_cache(file_id)",
    "CREATE TABLE IF NOT EXISTS recognition_cache (source_key TEXT PRIMARY KEY, payload TEXT NOT NULL, expires_at INTEGER NOT NULL)",
)


def _connect() -> sqlite3.Connection:
    return db.connect(_db_path(), _SCHEMA)


def get(url: str, mode: str) -> CachedMedia | None:
    """Look up a cached Telegram `file_id` for `(url, mode)`."""
    key = make_key(url, mode)
    with closing(_connect()) as conn, conn:
        row = conn.execute(
            "SELECT kind, file_id FROM media_cache WHERE cache_key = ?",
            (key,),
        ).fetchone()
        if row is None and _bot_scope:
            # Telegram verifies old IDs on resend before they are promoted into this bot's namespace.
            legacy_key = hashlib.sha256(f"{mode}:{normalize_url(url)}".encode()).hexdigest()
            row = conn.execute("SELECT kind, file_id FROM media_cache WHERE cache_key=?", (legacy_key,)).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE media_cache SET hits = hits + 1 WHERE cache_key = ?",
            (key,),
        )
        return CachedMedia(kind=row[0], file_id=row[1])


def put(url: str, mode: str, kind: str, file_id: str) -> None:
    """Store or update the `file_id` for `(url, mode)`."""
    key = make_key(url, mode)
    norm = normalize_url(url)
    with closing(_connect()) as conn, conn:
        conn.execute(
            """
            INSERT INTO media_cache (cache_key, url, mode, kind, file_id, hits, created_at)
            VALUES (?, ?, ?, ?, ?, 0, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                kind = excluded.kind,
                file_id = excluded.file_id,
                created_at = excluded.created_at
            """,
            (key, norm, mode, kind, file_id, int(time.time())),
        )
        if _bot_scope:
            legacy_key = hashlib.sha256(f"{mode}:{norm}".encode()).hexdigest()
            conn.execute("DELETE FROM media_cache WHERE cache_key=?", (legacy_key,))


def delete(url: str, mode: str) -> None:
    """Remove a stale cache entry (e.g., if Telegram rejects an expired file_id)."""
    key = make_key(url, mode)
    with closing(_connect()) as conn, conn:
        conn.execute("DELETE FROM media_cache WHERE cache_key = ?", (key,))
        if _bot_scope:
            legacy_key = hashlib.sha256(f"{mode}:{normalize_url(url)}".encode()).hexdigest()
            conn.execute("DELETE FROM media_cache WHERE cache_key=?", (legacy_key,))


def get_url_by_file_id(file_id: str) -> str | None:
    """Find the original source URL for a cached `file_id`."""
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT url FROM media_cache WHERE file_id = ? LIMIT 1",
            (file_id,),
        ).fetchone()
        return row[0] if row else None


def get_music_for_video(video_file_id: str) -> CachedMedia | None:
    """Return the cached official track `file_id` previously matched for `video_file_id`."""
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT music_kind, music_file_id FROM video_music WHERE video_file_id = ?",
            (video_file_id,),
        ).fetchone()
        return CachedMedia(kind=row[0], file_id=row[1]) if row else None


def link_video_music(video_file_id: str, music_kind: str, music_file_id: str) -> None:
    """Associate a video `file_id` with its recognized official track `file_id`."""
    with closing(_connect()) as conn, conn:
        conn.execute(
            """
            INSERT INTO video_music (video_file_id, music_kind, music_file_id, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(video_file_id) DO UPDATE SET
                music_kind = excluded.music_kind,
                music_file_id = excluded.music_file_id,
                created_at = excluded.created_at
            """,
            (video_file_id, music_kind, music_file_id, int(time.time())),
        )


def delete_music_for_video(video_file_id: str) -> None:
    with closing(_connect()) as conn, conn:
        conn.execute("DELETE FROM video_music WHERE video_file_id = ?", (video_file_id,))


def get_music_catalog(track_key: str) -> dict | None:
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT payload FROM music_catalog WHERE track_key = ? AND created_at >= ?",
            (track_key, int(time.time()) - 21600),
        ).fetchone()
    return json.loads(row[0]) if row else None


def get_recognition(source_key: str) -> dict | None:
    key = hashlib.sha256(("recognition:v3:" + source_key).encode()).hexdigest()
    with closing(_connect()) as conn:
        row = conn.execute("SELECT payload FROM recognition_cache WHERE source_key=? AND expires_at>?",
                           (key, int(time.time()))).fetchone()
    return json.loads(row[0]) if row else None


def save_recognition(source_key: str, track: dict | None) -> None:
    key = hashlib.sha256(("recognition:v3:" + source_key).encode()).hexdigest()
    expires = int(time.time()) + (30 * 86400 if track else 60)
    with closing(_connect()) as conn, conn:
        conn.execute("INSERT INTO recognition_cache VALUES (?, ?, ?) ON CONFLICT(source_key) "
                     "DO UPDATE SET payload=excluded.payload, expires_at=excluded.expires_at",
                     (key, json.dumps({"track": track}), expires))


def save_music_catalog(track_key: str, payload: dict) -> None:
    with closing(_connect()) as conn, conn:
        conn.execute(
            "INSERT INTO music_catalog VALUES (?, ?, ?) "
            "ON CONFLICT(track_key) DO UPDATE SET payload=excluded.payload, created_at=excluded.created_at",
            (track_key, json.dumps(payload, ensure_ascii=False), int(time.time())),
        )


def save_music_menu(chat_id: int, payload: dict, source_file_id: str | None = None) -> str:
    menu_id = secrets.token_hex(8)
    with closing(_connect()) as conn, conn:
        conn.execute(
            "INSERT INTO music_menus VALUES (?, ?, ?, ?, ?)",
            (menu_id, chat_id, source_file_id, json.dumps(payload, ensure_ascii=False), int(time.time())),
        )
    return menu_id


def get_music_menu(menu_id: str, chat_id: int) -> dict | None:
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT payload FROM music_menus WHERE menu_id = ? AND chat_id = ?",
            (menu_id, chat_id),
        ).fetchone()
    return json.loads(row[0]) if row else None


def get_video_music_menu(source_file_id: str, chat_id: int) -> tuple[str, dict] | None:
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT menu_id, payload FROM music_menus WHERE source_file_id = ? AND chat_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (source_file_id, chat_id),
        ).fetchone()
    return (row[0], json.loads(row[1])) if row else None


def stats() -> dict[str, int]:
    """Return cache counters used by `/stats`."""
    with closing(_connect()) as conn:
        media = conn.execute("SELECT COUNT(*), COALESCE(SUM(hits), 0) FROM media_cache").fetchone()
        music = conn.execute("SELECT COUNT(*) FROM video_music").fetchone()
    return {
        "media": int(media[0]) if media else 0,
        "hits": int(media[1]) if media else 0,
        "music": int(music[0]) if music else 0,
    }


def purge(older_than_days: int) -> int:
    """Delete cache rows older than `older_than_days`; returns rows removed."""
    if older_than_days <= 0:
        return 0
    cutoff = int(time.time()) - older_than_days * 86400
    with closing(_connect()) as conn, conn:
        cur = conn.execute("DELETE FROM media_cache WHERE created_at < ?", (cutoff,))
        removed = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        cur = conn.execute("DELETE FROM video_music WHERE created_at < ?", (cutoff,))
        removed += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        cur = conn.execute("DELETE FROM music_menus WHERE created_at < ?", (cutoff,))
        removed += max(0, cur.rowcount)
        conn.execute("DELETE FROM music_catalog WHERE created_at < ?", (int(time.time()) - 21600,))
        conn.execute("DELETE FROM recognition_cache WHERE expires_at < ?", (int(time.time()),))
    return removed
