"""Subprocess supervision shared by every engine (yt-dlp, gallery-dl, ffmpeg, ...).

Why this module exists
----------------------
* yt-dlp launches helpers such as ``aria2c`` and ``ffmpeg``.  Killing only the parent
  leaves them running, and because they inherit our stdout pipe, ``Process.wait()`` can
  then block until the helper finishes on its own.  Every child therefore starts in its
  **own process group** and is stopped with ``killpg`` so the whole tree dies together.
* A cancelled job (user pressed cancel, bot shutdown) must stop all work immediately.
* Runaway downloads are bounded: while a process runs, its working directory is watched
  and the whole group is killed when it grows past ``max_bytes`` or the disk runs low.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import signal
import subprocess
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

LineCallback = Callable[[str], Awaitable[None]]

#: How long we wait for a killed process to be reaped before giving up on it.
KILL_WAIT = 5.0
#: After the main process exited, how long we keep draining pipes that a stray
#: descendant may still hold open before we kill the group and move on.
EXIT_GRACE = 2.0
#: Poll interval of the size / disk watchdog.
WATCH_INTERVAL = 1.0
#: Poll interval of the supervision loop (timeout and exit-grace checks).
POLL_INTERVAL = 0.25
#: Only the tail of stderr is kept (errors are at the end, noisy tools print a lot).
STDERR_TAIL = 256 * 1024
#: Hard cap for captured stdout (e.g. ``yt-dlp -J`` output).
STDOUT_LIMIT = 32 * 1024 * 1024
_STREAM_LIMIT = 1 << 20


class ProcessTimeout(asyncio.TimeoutError):
    """The process exceeded its time budget and was killed."""


class ProcessLimitExceeded(Exception):
    """The watched directory grew too large (``size``) or the disk ran low (``disk``)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: bytes
    stderr: bytes


def kill_group(proc: asyncio.subprocess.Process) -> None:
    """Hard-kill the whole process group of *proc* (best effort, never raises)."""
    pid = proc.pid
    if not pid:
        return
    try:
        if hasattr(os, "killpg"):
            os.killpg(pid, signal.SIGKILL)  # group id == pid thanks to start_new_session
        else:  # pragma: no cover - non-POSIX
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=KILL_WAIT, check=False)
    except ProcessLookupError:
        return
    except (OSError, subprocess.TimeoutExpired):  # pragma: no cover - platform fallback
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()


async def _reap(proc: asyncio.subprocess.Process) -> int | None:
    """Return the exit code, waiting a bounded time for a killed process."""
    if proc.returncode is not None:
        return proc.returncode
    try:
        return await asyncio.wait_for(proc.wait(), KILL_WAIT)
    except TimeoutError:
        log.warning("process %s did not exit after SIGKILL", proc.pid)
        return proc.returncode


async def terminate(proc: asyncio.subprocess.Process) -> None:
    kill_group(proc)
    await _reap(proc)


def dir_size(path: Path) -> int:
    """Total size in bytes of all regular files below *path* (symlinks not followed)."""
    total = 0
    stack = [str(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def free_bytes(path: Path) -> int:
    """Free disk space for *path* (uses the nearest existing parent)."""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free


async def _watch(
    proc: asyncio.subprocess.Process,
    watch_dir: Path,
    max_bytes: int | None,
    min_free_bytes: int,
    breach: list,
    monitor: Callable[[], Awaitable[None]] | None = None,
) -> None:
    while True:
        await asyncio.sleep(WATCH_INTERVAL)
        if monitor:
            try:
                await monitor()
            except Exception as exc:
                breach.append(exc)
                kill_group(proc)
                return
        if max_bytes:
            size = await asyncio.to_thread(dir_size, watch_dir)
            if size > max_bytes:
                breach.append("size")
                kill_group(proc)
                return
        if min_free_bytes:
            try:
                free = await asyncio.to_thread(free_bytes, watch_dir)
            except OSError:
                continue
            if free < min_free_bytes:
                breach.append("disk")
                kill_group(proc)
                return


async def _read_lines(stream: asyncio.StreamReader, on_line: LineCallback) -> None:
    while True:
        try:
            raw = await stream.readline()
        except ValueError:  # a line longer than the stream limit was discarded
            continue
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            await on_line(line)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a broken progress callback must not kill a download
            log.debug("line callback failed", exc_info=True)


async def _read_all(stream: asyncio.StreamReader, sink: bytearray, limit: int) -> None:
    """Collect up to *limit* bytes into *sink* (kept even if this task is cancelled)."""
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return
        room = limit - len(sink)
        if room > 0:
            sink.extend(chunk[:room])


async def _read_tail(stream: asyncio.StreamReader, sink: bytearray, limit: int) -> None:
    """Keep roughly the last *limit* bytes of the stream in *sink*."""
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return
        sink.extend(chunk)
        if len(sink) > 2 * limit:
            del sink[:-limit]


async def run_process(
    cmd: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    on_line: LineCallback | None = None,
    watch_dir: Path | None = None,
    max_bytes: int | None = None,
    min_free_bytes: int = 0,
    stdout_limit: int = STDOUT_LIMIT,
    monitor: Callable[[], Awaitable[None]] | None = None,
) -> ProcessResult:
    """Run *cmd* in its own process group and supervise it.

    * ``on_line`` streams stdout line by line (``ProcessResult.stdout`` is then empty);
      without it stdout is captured (up to ``stdout_limit`` bytes).
    * stderr is always captured, keeping only its tail.
    * Raises :class:`ProcessTimeout` / :class:`ProcessLimitExceeded` after killing the
      whole group.  ``asyncio.CancelledError`` also kills the group before propagating.
    """
    proc = await spawn(cmd, env=env)
    stdout_stream, stderr_stream = proc.stdout, proc.stderr
    if stdout_stream is None or stderr_stream is None:  # pragma: no cover - PIPE was requested
        kill_group(proc)
        raise RuntimeError("subprocess pipes were not created")

    loop = asyncio.get_running_loop()
    stdout_sink = bytearray()
    stderr_sink = bytearray()
    if on_line is not None:
        out_task = asyncio.create_task(_read_lines(stdout_stream, on_line))
    else:
        out_task = asyncio.create_task(_read_all(stdout_stream, stdout_sink, stdout_limit))
    err_task = asyncio.create_task(_read_tail(stderr_stream, stderr_sink, STDERR_TAIL))
    readers: list[asyncio.Task] = [out_task, err_task]

    breach: list = []
    watchdog = None
    if monitor or (watch_dir is not None and (max_bytes or min_free_bytes)):
        watchdog = asyncio.create_task(_watch(proc, watch_dir or Path('.'), max_bytes, min_free_bytes, breach, monitor))

    deadline = None if timeout is None else loop.time() + timeout
    timed_out = False
    stray = False
    try:
        exited_at: float | None = None
        while True:
            step = POLL_INTERVAL
            if deadline is not None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    timed_out = True
                    break
                step = min(step, remaining)
            _, pending = await asyncio.wait(readers, timeout=step)
            if not pending and proc.returncode is not None:
                break
            if not pending:
                await asyncio.sleep(step)
            if proc.returncode is not None:
                now = loop.time()
                exited_at = exited_at if exited_at is not None else now
                if now - exited_at >= EXIT_GRACE:
                    stray = True
                    break
    except BaseException:
        kill_group(proc)
        await _finish(proc, readers, watchdog)
        raise

    if timed_out or stray or breach:
        kill_group(proc)
    returncode = await _finish(proc, readers, watchdog)
    if breach:
        if isinstance(breach[0], Exception):
            raise breach[0]
        raise ProcessLimitExceeded(breach[0])
    if timed_out:
        raise ProcessTimeout(f"timed out after {timeout}s: {cmd[0]}")
    for task in readers:
        if task.done() and not task.cancelled() and task.exception() is not None:
            raise task.exception()
    return ProcessResult(returncode if returncode is not None else -1, bytes(stdout_sink), bytes(stderr_sink[-STDERR_TAIL:]))


async def spawn(cmd: Sequence[str], *, env: Mapping[str, str] | None = None) -> asyncio.subprocess.Process:
    options = {"start_new_session": True} if os.name != "nt" else {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=dict(env) if env is not None else None,
        **options,
        limit=_STREAM_LIMIT,
    )


async def _finish(
    proc: asyncio.subprocess.Process,
    readers: list[asyncio.Task],
    watchdog: asyncio.Task[None] | None,
) -> int | None:
    for task in [*readers, *([watchdog] if watchdog else [])]:
        if not task.done():
            task.cancel()
    await asyncio.gather(*readers, *([watchdog] if watchdog else []), return_exceptions=True)
    return await _reap(proc)
