"""Pick the best download engine for a URL, with ordered fallbacks."""

from __future__ import annotations

from enum import Enum
import re
from urllib.parse import parse_qs, urlparse

from bot.config import settings


class Engine(str, Enum):
    COBALT = "cobalt"
    YTDLP = "ytdlp"
    GALLERY = "gallery"


# Domains where gallery-dl is normally the better first choice (images/albums),
# but which also serve videos. Path hints below decide the order.
GALLERY_DOMAINS = frozenset({
    "instagram.com",
    "www.instagram.com",
    "pinterest.com",
    "www.pinterest.com",
    "pin.it",
    "pixiv.net",
    "www.pixiv.net",
    "deviantart.com",
    "www.deviantart.com",
    "tumblr.com",
    "www.tumblr.com",
    "flickr.com",
    "www.flickr.com",
    "imgur.com",
    "i.imgur.com",
    "artstation.com",
    "www.artstation.com",
    "behance.net",
    "www.behance.net",
    "500px.com",
    "web.500px.com",
    "bsky.app",
    "reddit.com",
    "www.reddit.com",
    "old.reddit.com",
    "x.com",
    "www.x.com",
    "twitter.com",
    "www.twitter.com",
    "mobile.twitter.com",
    "vk.com",
    "www.vk.com",
    "m.vk.com",
    "facebook.com",
    "www.facebook.com",
    "m.facebook.com",
    "threads.net",
    "www.threads.net",
})

VIDEO_DOMAINS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "tiktok.com",
    "www.tiktok.com",
    "vm.tiktok.com",
    "vt.tiktok.com",
    "twitch.tv",
    "www.twitch.tv",
    "clips.twitch.tv",
    "vimeo.com",
    "www.vimeo.com",
    "dailymotion.com",
    "www.dailymotion.com",
    "dai.ly",
    "soundcloud.com",
    "www.soundcloud.com",
    "on.soundcloud.com",
    "vkvideo.ru",
    "bilibili.com",
    "www.bilibili.com",
    "b23.tv",
    "rumble.com",
    "www.rumble.com",
    "odysee.com",
    "www.odysee.com",
    "kick.com",
    "www.kick.com",
    "rutube.ru",
    "www.rutube.ru",
    "ok.ru",
    "www.ok.ru",
    "streamable.com",
    "www.streamable.com",
    "loom.com",
    "www.loom.com",
    "snapchat.com",
    "www.snapchat.com",
    "linkedin.com",
    "www.linkedin.com",
    "fb.watch",
})

# Cobalt is only used when a self-hosted instance is configured.
COBALT_DOMAINS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "tiktok.com",
    "www.tiktok.com",
    "vm.tiktok.com",
    "vt.tiktok.com",
    "instagram.com",
    "www.instagram.com",
    "x.com",
    "www.x.com",
    "twitter.com",
    "www.twitter.com",
    "facebook.com",
    "www.facebook.com",
    "reddit.com",
    "www.reddit.com",
    "vimeo.com",
    "www.vimeo.com",
    "soundcloud.com",
    "www.soundcloud.com",
})

_VIDEO_HINTS = (
    "/reel/",
    "/reels/",
    "/tv/",
    "/shorts/",
    "/watch",
    "/video/",
    "/videos/",
    "/clip",
    "/clips/",
    "/live/",
    "/embed/",
    "/v/",
)

_IMAGE_HINTS = (
    "/p/",
    "/photo/",
    "/photos/",
    "/pin/",
    "/gallery/",
    "/album/",
    "/albums/",
    "/sets/",
    "/stories/",
    "/status/",
)

_PLAYLIST_HINTS = (
    "/playlist",
    "/sets/",
    "/album/",
    "/albums/",
    "/gallery/",
    "/collections/",
)


def host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _has_hint(path: str, hints: tuple[str, ...]) -> bool:
    lowered = path.lower()
    return any(hint in lowered for hint in hints)


def choose(url: str) -> list[Engine]:
    """Return engines to try, in priority order."""
    host = host_of(url)
    path = urlparse(url).path

    gallery_first = host in GALLERY_DOMAINS
    if gallery_first and _has_hint(path, _VIDEO_HINTS):
        gallery_first = False
    if not gallery_first and host in VIDEO_DOMAINS and _has_hint(path, _IMAGE_HINTS):
        gallery_first = True

    order: list[Engine] = []
    if settings.cobalt_api_url and host in COBALT_DOMAINS:
        order.append(Engine.COBALT)
    if is_youtube(url):
        return [*order, Engine.YTDLP]
    order.append(Engine.GALLERY if gallery_first else Engine.YTDLP)
    order.append(Engine.YTDLP if gallery_first else Engine.GALLERY)

    # De-duplicate while preserving order.
    seen: set[Engine] = set()
    return [engine for engine in order if not (engine in seen or seen.add(engine))]


def is_playlist_url(url: str) -> bool:
    """Conservative check so a normal `watch?v=...&list=...` stays a single video."""
    host = host_of(url)
    parsed = urlparse(url)
    path = parsed.path.lower()
    if is_youtube(url) and path == "/playlist":
        return True
    if (host == "soundcloud.com" or host.endswith(".soundcloud.com")) and "/sets/" in path:
        return True
    return False


def is_youtube(url: str) -> bool:
    host = host_of(url)
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")


def mix_seed(url: str) -> str | None:
    if not is_youtube(url):
        return None
    playlist = parse_qs(urlparse(url).query).get("list", [""])[0]
    if re.fullmatch(r"RD[A-Za-z0-9_-]{11}", playlist):
        return "https://www.youtube.com/watch?v=" + playlist[2:]
    return None


def is_direct_media(url: str) -> bool:
    path = urlparse(url).path.lower()
    return path.endswith((
        ".mp4", ".mkv", ".webm", ".mov", ".m3u8", ".mp3", ".m4a", ".opus",
        ".jpg", ".jpeg", ".png", ".webp", ".gif", ".mpd",
    ))
