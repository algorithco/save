"""Short circuit for deterministic provider failures; successful cached sends bypass this."""

from __future__ import annotations

import time
from dataclasses import dataclass

from engines.base import EngineError


@dataclass
class Failure:
    until: float
    message: str
    code: str
    priority: int


_failures: dict[str, Failure] = {}


def check(provider: str) -> None:
    failure = _failures.get(provider)
    if failure and failure.until > time.monotonic():
        raise EngineError(failure.message, code=failure.code, priority=failure.priority)
    _failures.pop(provider, None)


def record(provider: str, error: EngineError) -> None:
    if error.code not in {"SOURCE_AUTH_REQUIRED", "SOURCE_RATE_LIMITED"}:
        return
    for name in list(_failures):
        if _failures[name].until <= time.monotonic():
            _failures.pop(name, None)
    if len(_failures) >= 256:
        _failures.pop(next(iter(_failures)))
    _failures[provider] = Failure(time.monotonic() + 60, str(error), error.code, error.priority)


def healthy(provider: str) -> None:
    _failures.pop(provider, None)


def status() -> dict[str, str]:
    return {name: failure.code for name, failure in _failures.items() if failure.until > time.monotonic()}
