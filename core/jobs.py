"""Bounded admission, workload pools, durable job outcomes, and ownership-safe cancellation."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import logging
import secrets
import time
from collections import Counter
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary, WeakValueDictionary

from bot.config import settings
from core import db
from engines.base import EngineError

log = logging.getLogger(__name__)
_current: contextvars.ContextVar[Job | None] = contextvars.ContextVar("savebot_job", default=None)
_managers: WeakKeyDictionary = WeakKeyDictionary()
_active_directories: set[Path] = set()
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, kind TEXT NOT NULL, "
    "user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, state TEXT NOT NULL, "
    "error_code TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL, elapsed REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS jobs_recent ON jobs(updated_at, kind, state)",
)


@dataclass
class Job:
    id: str
    user_id: int
    chat_id: int
    kind: str
    task: asyncio.Task
    state: str = "queued"
    error_code: str | None = None
    started: float = field(default_factory=time.monotonic)
    created_at: float = field(default_factory=time.time)
    cancelled: bool = False
    status: Any = None
    stage: str = "received"
    directories: set[Path] = field(default_factory=set)

    def event(self, stage: str, **fields: Any) -> None:
        self.stage = stage
        log.info(json.dumps({"job_id": self.id, "kind": self.kind, "stage": stage,
                             "elapsed_ms": round((time.monotonic() - self.started) * 1000), **fields}))


class Pool:
    def __init__(self, size: int, name: str) -> None:
        self.semaphore = asyncio.Semaphore(size)
        self.name = name

    @property
    def _value(self) -> int:
        return self.semaphore._value

    async def __aenter__(self):
        job = current()
        started = time.monotonic()
        try:
            await asyncio.wait_for(self.semaphore.acquire(), settings.queue_wait_seconds)
        except asyncio.TimeoutError as exc:
            raise EngineError("Navbatda kutish vaqti tugadi. Birozdan so‘ng qayta urinib ko‘ring.",
                              code="QUEUE_TIMEOUT") from exc
        if job:
            job.state = "running"
            job.event(self.name, queue_ms=round((time.monotonic() - started) * 1000))
        return self

    async def __aexit__(self, *args):
        self.semaphore.release()


class Manager:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.active: dict[str, Job] = {}
        self.users: dict[int, str] = {}
        self.downloads = Pool(min(settings.global_concurrency, settings.download_concurrency), "download")
        self.processing = Pool(settings.processing_concurrency, "processing")
        self.searches = Pool(settings.search_concurrency, "search")
        self.recognition = Pool(2, "recognition")
        self.uploads = Pool(2, "upload")
        self.locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.outcomes: Counter = Counter()

    def claim(self, user_id: int, chat_id: int, kind: str) -> Job:
        if user_id in self.users:
            raise EngineError("Biroz kuting.", code="USER_BUSY")
        if len(self.active) >= settings.max_pending_jobs:
            raise EngineError("Birozdan so‘ng urinib ko‘ring.", code="QUEUE_FULL")
        task = asyncio.current_task()
        assert task is not None
        job = Job(secrets.token_hex(6), user_id, chat_id, kind, task)
        self.active[job.id] = job
        self.users[user_id] = job.id
        job.event("received")
        return job

    def _save(self, job: Job) -> None:
        if self.path is None:
            return
        with closing(db.connect(self.path, _SCHEMA)) as conn, conn:
            conn.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                         "ON CONFLICT(id) DO UPDATE SET state=excluded.state, error_code=excluded.error_code, "
                         "updated_at=excluded.updated_at, elapsed=excluded.elapsed",
                         (job.id, job.kind, job.user_id, job.chat_id, job.state, job.error_code,
                          job.created_at, time.time(), time.monotonic() - job.started))

    async def save(self, job: Job) -> None:
        if self.path is None:
            return
        try:
            await asyncio.to_thread(self._save, job)
        except Exception:
            log.exception("job outcome persistence failed")

    def cancel(self, job_id: str, user_id: int, chat_id: int) -> bool:
        job = self.active.get(job_id)
        if job is None or job.user_id != user_id or job.chat_id != chat_id or job.task.done():
            return False
        job.cancelled = True
        job.task.cancel()
        return True

    def lock(self, key: str) -> asyncio.Lock:
        return self.locks.setdefault(key, asyncio.Lock())

    async def close(self) -> None:
        tasks = []
        for job in list(self.active.values()):
            job.cancelled = True
            job.task.cancel()
            tasks.append(job.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def manager() -> Manager:
    loop = asyncio.get_running_loop()
    if loop not in _managers:
        _managers[loop] = Manager()
    return _managers[loop]


async def initialize() -> None:
    mgr = Manager(settings.data_dir / "jobs.db")
    _managers[asyncio.get_running_loop()] = mgr
    def recover():
        with closing(db.connect(mgr.path, _SCHEMA)) as conn, conn:
            conn.execute("UPDATE jobs SET state='interrupted', error_code='RESTARTED', updated_at=? "
                         "WHERE state IN ('queued','running')", (time.time(),))
            conn.execute("DELETE FROM jobs WHERE updated_at < ?", (time.time() - 30 * 86400,))
    await asyncio.to_thread(recover)


def current() -> Job | None:
    return _current.get()


def attach(status: Any) -> None:
    if job := current():
        job.status = status


def protect(directory: Path) -> None:
    if job := current():
        _active_directories.add(directory)
        job.directories.add(directory)


def is_active_directory(directory: Path) -> bool:
    return directory in _active_directories


def failed(exc: BaseException | str) -> None:
    if job := current():
        job.error_code = getattr(exc, "code", "INTERNAL_ERROR") if not isinstance(exc, str) else exc


def stage(name: str, **fields: Any) -> None:
    if job := current():
        if job.stage != name:
            job.event(name, **fields)


def managed(kind: str):
    """Claim before the handler's first await; tests/default use an in-memory manager."""
    def decorate(handler):
        @functools.wraps(handler)
        async def wrapper(*args, **kwargs):
            if current() is not None:
                return await handler(*args, **kwargs)
            event = args[0] if args else kwargs.get("message", kwargs.get("call"))
            user = getattr(event, "from_user", None)
            message = getattr(event, "message", None) or event
            if user is None:
                return await handler(*args, **kwargs)
            mgr = manager()
            try:
                job = mgr.claim(user.id, message.chat.id, kind)
            except EngineError as exc:
                if hasattr(event, "data"):
                    await event.answer(str(exc), show_alert=True)
                else:
                    await event.answer(str(exc))
                return
            token = _current.set(job)
            try:
                await mgr.save(job)
                return await handler(*args, **kwargs)
            except asyncio.CancelledError:
                job.cancelled = True
                if job.status is not None:
                    try:
                        await job.status.edit_text("🚫 <b>Bekor qilindi.</b>", reply_markup=None)
                    except Exception:
                        pass
                raise
            except BaseException as exc:
                failed(exc)
                raise
            finally:
                job.state = "cancelled" if job.cancelled else "failed" if job.error_code else "succeeded"
                job.event(job.state, error_code=job.error_code)
                mgr.outcomes[(kind, job.state)] += 1
                mgr.active.pop(job.id, None)
                mgr.users.pop(job.user_id, None)
                _active_directories.difference_update(job.directories)
                _current.reset(token)
                await mgr.save(job)
        return wrapper
    return decorate


def limited(pool: str):
    def decorate(handler):
        @functools.wraps(handler)
        async def wrapper(*args, **kwargs):
            async with getattr(manager(), pool):
                return await handler(*args, **kwargs)
        return wrapper
    return decorate


@asynccontextmanager
async def shared(key: str):
    lock = manager().lock(key)
    try:
        await asyncio.wait_for(lock.acquire(), settings.queue_wait_seconds)
    except asyncio.TimeoutError as exc:
        raise EngineError("Bir xil fayl uchun kutish vaqti tugadi. Qayta urinib ko‘ring.", code="QUEUE_TIMEOUT") from exc
    try:
        yield
    finally:
        lock.release()
