"""Subprocess lifetimes: every cancelled job owns and stops its entire process tree."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
from collections.abc import Awaitable, Callable, Mapping, Sequence


async def spawn(cmd: Sequence[str], *, env: Mapping[str, str] | None = None) -> asyncio.subprocess.Process:
    options = {"start_new_session": True} if os.name != "nt" else {
        "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP,
    }
    return await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env, **options,
    )


async def terminate(proc: asyncio.subprocess.Process) -> None:
    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif proc.returncode is None:
        killer = await asyncio.create_subprocess_exec(
            "taskkill", "/PID", str(proc.pid), "/T", "/F",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await killer.wait()
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    await proc.wait()


async def run(
    cmd: Sequence[str], *, timeout: float, env: Mapping[str, str] | None = None,
    monitor: Callable[[], Awaitable[None]] | None = None,
) -> tuple[int, bytes, bytes]:
    proc = await spawn(cmd, env=env)
    reader = asyncio.create_task(proc.communicate())
    async def supervise():
        while True:
            await asyncio.sleep(0.5)
            await monitor()
    watcher = asyncio.create_task(supervise()) if monitor else None
    async def result():
        if watcher:
            done, _ = await asyncio.wait((reader, watcher), return_when=asyncio.FIRST_COMPLETED)
            if watcher in done:
                await watcher
        return await asyncio.shield(reader)
    try:
        stdout, stderr = await asyncio.wait_for(result(), timeout)
        return proc.returncode or 0, stdout, stderr
    except BaseException:
        await terminate(proc)
        await asyncio.gather(reader, return_exceptions=True)
        raise
    finally:
        if watcher:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
