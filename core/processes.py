"""Shared subprocess API with bounded output, cleanup, and process-tree cancellation."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence

from engines.proc import spawn as spawn, terminate as terminate, run_process


async def run(
    cmd: Sequence[str], *, timeout: float, env: Mapping[str, str] | None = None,
    monitor: Callable[[], Awaitable[None]] | None = None,
    on_line: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[int, bytes, bytes]:
    result = await run_process(cmd, timeout=timeout, env=env, monitor=monitor, on_line=on_line)
    return result.returncode, result.stdout, result.stderr
