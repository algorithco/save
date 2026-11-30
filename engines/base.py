"""Shared result types for download engines."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


class EngineError(Exception):
    """A user-facing download error raised by an engine."""

    code = "DOWNLOAD_FAILED"
    priority = 20

    def __init__(self, message: str, *, code: str | None = None, priority: int | None = None):
        super().__init__(message)
        if code is not None:
            self.code = code
        if priority is not None:
            self.priority = priority


@dataclass
class MediaItem:
    path: Path
    title: str = "media"
    duration: int | None = None
    width: int | None = None
    height: int | None = None
    thumbnail: str | None = None
    webpage_url: str | None = None
    extractor: str | None = None
    artist: str | None = None
    track: str | None = None
    extra: dict[str, object] = field(default_factory=dict)
