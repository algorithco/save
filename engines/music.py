"""Find selectable recordings and a music video for a recognized song."""

from __future__ import annotations

import asyncio
import re
import unicodedata
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from typing import Awaitable, Callable
from weakref import WeakValueDictionary

from core import cache

from engines import shazam, ytdlp

_CYRILLIC = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "",
    "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    "қ": "q", "ғ": "g", "ў": "o", "ҳ": "h", "ң": "ng", "ү": "u", "ұ": "u", "ө": "o", "і": "i",
})
_search_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

_CLIP = re.compile(r"music video|official video|клип|klip|премьера|premiere", re.I)
_AUDIO_ONLY = re.compile(r"audio|lyrics?|lyric video|sped|speed|slowed|remix|acoustic|акуст|караоке|karaoke", re.I)


@dataclass(frozen=True)
class MusicChoices:
    artist: str
    title: str
    variants: list[ytdlp.SearchResult]
    clip: ytdlp.SearchResult | None


def _words(text: str) -> set[str]:
    normalized = unicodedata.normalize("NFKD", text.casefold().translate(_CYRILLIC))
    return set(re.findall(r"[^\W_]+", "".join(c for c in normalized if not unicodedata.combining(c))))


def _matches(track: shazam.RecognizedTrack, result: ytdlp.SearchResult) -> bool:
    title = re.split(r"\(|\[|\bfeat\.?|\bft\.", track.title, maxsplit=1, flags=re.I)[0]
    title_words = _words(title)
    artist = re.split(r"\bfeat\.?|\bft\.|,|&", track.artist, maxsplit=1, flags=re.I)[0]
    artist_words = _words(artist)
    title_match = _words(result.title)
    artist_match = title_match | _words(result.uploader)
    if not artist_words:
        title_match = artist_match
    matched = sum(
        any(word == candidate or (len(word) >= 5 and SequenceMatcher(None, word, candidate).ratio() >= 0.84)
            for candidate in title_match)
        for word in title_words
    )
    return (
        bool(title_words) and matched / len(title_words) >= 0.75
        and (not artist_words or bool(artist_words & artist_match))
        and (result.duration is None or result.duration > 0)
    )


def _version(title: str) -> str:
    title = title.casefold()
    for label, pattern in (
        ("sped", r"sped|speed up|speedup|nightcore"),
        ("slowed", r"slowed|slow(ed)? (down|reverb)"),
        ("acoustic", r"acoustic|акуст"),
        ("remix", r"remix|ремикс"),
        ("live", r"\blive\b|концерт"),
    ):
        if re.search(pattern, title):
            return label
    return "original"


def select(track: shazam.RecognizedTrack, candidates: list[ytdlp.SearchResult]) -> MusicChoices:
    matches: list[ytdlp.SearchResult] = []
    seen: set[str] = set()
    for candidate in candidates:
        if candidate.url not in seen and _matches(track, candidate):
            matches.append(candidate)
            seen.add(candidate.url)

    clip = next((item for item in matches if _CLIP.search(item.title) and not _AUDIO_ONLY.search(item.title)), None)
    if clip is not None:
        matches.remove(clip)
        matches.insert(0, clip)
    variants: list[ytdlp.SearchResult] = []
    kinds: set[str] = set()
    for item in matches:
        kind = _version(item.title)
        if kind not in kinds:
            variants.append(item)
            kinds.add(kind)
        if len(variants) == 5:
            break
    for item in matches:
        if len(variants) == 5:
            break
        if item not in variants:
            variants.append(item)
    version_order = ("original", "sped", "slowed", "acoustic", "remix", "live")
    variants.sort(key=lambda item: version_order.index(_version(item.title)))
    return MusicChoices(track.artist, track.title, variants, clip)


async def _search_choices(track: shazam.RecognizedTrack, *, name_only: bool = False) -> MusicChoices:
    base = f"{track.artist} - {track.title}".strip(" -")
    queries = (base, f"{base} official music video")
    if not name_only:
        queries += (f"{base} sped up slowed", f"{base} acoustic remix")
    tasks = [asyncio.create_task(ytdlp.search(query, limit=12)) for query in queries]
    candidates: list[ytdlp.SearchResult] = []
    errors: list[ytdlp.DownloadError] = []
    try:
        for completed in asyncio.as_completed(tasks):
            try:
                candidates.extend(await completed)
            except ytdlp.DownloadError as exc:
                errors.append(exc)
            choices = select(track, candidates)
            if len(choices.variants) == 5 and choices.clip is not None:
                if name_only or len({_version(item.title) for item in choices.variants}) == 5:
                    break
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    choices = select(track, candidates)
    if len(choices.variants) < 5:
        try:
            candidates.extend(await ytdlp.search(base, limit=12, prefix="scsearch"))
        except ytdlp.DownloadError:
            pass
        choices = select(track, candidates)
    if not choices.variants:
        raise errors[0] if errors else ytdlp.DownloadError("Shu qo‘shiqning yuklanadigan variantlari topilmadi.")
    return choices


async def _cached_choices(key: str, search: Callable[[], Awaitable[MusicChoices]]) -> MusicChoices:
    lock = _search_locks.setdefault(key, asyncio.Lock())
    async with lock:
        saved = cache.get_music_catalog(key)
        if saved is not None:
            return MusicChoices(
                saved["artist"], saved["title"],
                [ytdlp.SearchResult(**item) for item in saved["variants"]],
                ytdlp.SearchResult(**saved["clip"]) if saved["clip"] is not None else None,
            )
        choices = await search()
        cache.save_music_catalog(key, asdict(choices))
        return choices


async def find_choices(track: shazam.RecognizedTrack) -> MusicChoices:
    key = f"{track.artist.casefold()}:{track.title.casefold()}"
    return await _cached_choices(key, lambda: _search_choices(track))


async def find_by_name(query: str) -> MusicChoices:
    query = " ".join(query.split())
    if not _words(query):
        raise ytdlp.DownloadError("Qo‘shiq yoki ijrochi nomini yozing.")
    if len(query) > 200:
        raise ytdlp.DownloadError("Qidiruvni qisqaroq yozing: qo‘shiq va ijrochi nomi yetarli.")
    key = "name:" + " ".join(sorted(_words(query)))
    track = shazam.RecognizedTrack(artist="", title=query, shazam_key=key)
    return await _cached_choices(key, lambda: _search_choices(track, name_only=True))
