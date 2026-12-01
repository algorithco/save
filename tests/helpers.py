"""Isolated configuration for the real media-tool regression tests."""
import dataclasses
import importlib
import shutil
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from bot.config import settings

HAVE_FFMPEG = bool(shutil.which(settings.ffmpeg) and shutil.which(settings.ffprobe))


@contextmanager
def use_settings(directory, **overrides):
    config = dataclasses.replace(settings, data_dir=directory,
                                 bot_api_data_dir=directory / "bot-api", **overrides)
    with ExitStack() as stack:
        for name in ("bot.config", "core.limits", "core.netguard", "core.transfers", "core.urls",
                     "engines.postprocess", "engines.ytdlp", "engines.gdl", "uploader"):
            module = importlib.import_module(name)
            if hasattr(module, "settings"):
                stack.enter_context(patch.object(module, "settings", config))
        yield config
