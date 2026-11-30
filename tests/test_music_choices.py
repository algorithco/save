"""Music menus keep the displayed recordings tied to their download buttons."""

from __future__ import annotations

import asyncio
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.types import Message
from bot.handlers import recognize
from bot.keyboards.inline import music_choices_keyboard
from core import cache, db
from engines import music, shazam, ytdlp

TRACK = shazam.RecognizedTrack(title="Караван", artist="BODIEV", shazam_key="track")
CANDIDATES = [
    ytdlp.SearchResult("https://www.youtube.com/watch?v=original", "BODIEV — Караван (ПРЕМЬЕРА КЛИПА)", 142),
    ytdlp.SearchResult("https://www.youtube.com/watch?v=another", "BODIEV — Караван (official audio)", 142),
    ytdlp.SearchResult("https://www.youtube.com/watch?v=sped", "BODIEV — Караван (sped up)", 129),
    ytdlp.SearchResult("https://www.youtube.com/watch?v=slow", "BODIEV — Караван slowed", 162),
    ytdlp.SearchResult("https://www.youtube.com/watch?v=acoustic", "BODIEV — Караван Acoustic version", 136),
    ytdlp.SearchResult("https://www.youtube.com/watch?v=remix", "BODIEV — Караван Remix", 150),
    ytdlp.SearchResult("https://www.youtube.com/watch?v=wrong", "BODIEV — Другая песня", 142),
    ytdlp.SearchResult("https://www.youtube.com/watch?v=artist", "Другой артист — Караван", 142),
]


class ChoicesTests(unittest.TestCase):
    def test_five_distinct_recordings_of_the_same_song_and_clip(self):
        result = music.select(TRACK, CANDIDATES + CANDIDATES)
        self.assertEqual(len(result.variants), 5)
        self.assertEqual(len({entry.url for entry in result.variants}), 5)
        self.assertEqual({music._version(entry.title) for entry in result.variants}, {"original","sped","slowed","acoustic","remix"})
        self.assertEqual(result.clip, CANDIDATES[0])
        self.assertNotIn(CANDIDATES[-1], result.variants)
        self.assertNotIn(CANDIDATES[-2], result.variants)

    def test_menu_persists_across_restart_and_is_scoped_to_chat(self):
        payload = asdict(music.select(TRACK, CANDIDATES))
        with TemporaryDirectory() as tmp, patch.object(cache, "settings", replace(cache.settings, data_dir=Path(tmp))):
            menu_id = cache.save_music_menu(10, payload, "source-video")
            db.reset()
            self.assertEqual(cache.get_music_menu(menu_id, 10), payload)
            self.assertIsNone(cache.get_music_menu(menu_id, 11))
            self.assertEqual(cache.get_video_music_menu("source-video", 10), (menu_id, payload))
        keyboard = music_choices_keyboard(menu_id, 5, True)
        self.assertEqual([item.text for item in keyboard.inline_keyboard[1]], ["1","2","3","4","5"])
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, f"music:{menu_id}:video")

    def test_no_fabricated_results_or_video_for_an_audio_only_match(self):
        only_audio = CANDIDATES[1]
        result = music.select(TRACK, [only_audio])
        self.assertEqual(result.variants, [only_audio])
        self.assertIsNone(result.clip)
        self.assertEqual(len(music_choices_keyboard("id", 1, False).inline_keyboard), 1)


class MenuFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_plain_song_name_displays_the_existing_five_option_picker(self):
        message = MagicMock(spec=Message)
        message.text = "BODIEV Karavan"
        message.from_user = SimpleNamespace(id=987)
        message.chat = SimpleNamespace(id=10)
        status = MagicMock(spec=Message)
        message.answer = AsyncMock(return_value=status)
        with (
            TemporaryDirectory() as tmp,
            patch.object(cache, "settings", replace(cache.settings, data_dir=Path(tmp))),
            patch.object(music, "find_by_name", return_value=music.select(TRACK, CANDIDATES)) as find,
            patch.object(recognize, "edit_status") as edit,
            patch.object(shazam, "recognize_file") as identify,
            patch.object(ytdlp, "download") as download,
        ):
            await recognize.on_music_text(message)
        find.assert_awaited_once_with("BODIEV Karavan")
        identify.assert_not_awaited()
        download.assert_not_awaited()
        keyboard = edit.await_args.kwargs["reply_markup"]
        self.assertEqual(len(keyboard.inline_keyboard[1]), 5)
        self.assertNotIn(987, recognize._active_users)

    async def test_name_search_handles_title_only_artist_names_and_typos(self):
        with (
            TemporaryDirectory() as tmp,
            patch.object(cache, "settings", replace(cache.settings, data_dir=Path(tmp))),
            patch.object(ytdlp, "search", return_value=CANDIDATES) as search,
        ):
            for query in ("Karavan", "Караван", "BODIEV Karavon", "BODIEV"):
                choices = await music.find_by_name(query)
                self.assertEqual(len(choices.variants), 5)
                self.assertIsNotNone(choices.clip)
            before = search.await_count
            await music.find_by_name("  bodiev  karavon ")
            self.assertEqual(search.await_count, before)

    async def test_plain_text_does_not_capture_links_or_commands(self):
        for text in ("https://youtu.be/id", "Mana video https://youtu.be/id", "/playlist https://example.com", "/start", "   "):
            self.assertFalse(recognize.is_music_text(SimpleNamespace(text=text)))
        for text in ("Караван", "Shape of You", "O‘zbekiston", "  BODIEV  "):
            self.assertTrue(recognize.is_music_text(SimpleNamespace(text=text)))

    async def test_recognition_displays_choices_without_downloading(self):
        status = MagicMock(spec=Message)
        choices = music.select(TRACK, CANDIDATES)
        with (
            TemporaryDirectory() as tmp,
            patch.object(cache, "settings", replace(cache.settings, data_dir=Path(tmp))),
            patch.object(shazam, "recognize_file", return_value=TRACK),
            patch.object(music, "find_choices", return_value=choices),
            patch.object(recognize, "edit_status") as edit,
            patch.object(ytdlp, "download") as download,
        ):
            await recognize._recognize_and_send(MagicMock(), status, 10, Path(tmp)/"input.mp4", 10, Path(tmp), "source")
        download.assert_not_awaited()
        menu = edit.await_args.kwargs["reply_markup"]
        self.assertEqual(len(menu.inline_keyboard[1]), 5)
        self.assertIn("1. BODIEV", edit.await_args.args[1])

    async def test_numbers_download_the_displayed_url_and_video_downloads_clip(self):
        message = MagicMock(spec=Message)
        message.chat = SimpleNamespace(id=10)
        message.message_id = 20
        status = MagicMock(spec=Message)
        status.delete = AsyncMock()
        message.reply = AsyncMock(return_value=status)
        message.answer = message.reply
        bot = MagicMock()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "chosen.m4a"
            audio.write_bytes(b"audio")
            job = SimpleNamespace(duration=129, width=640, height=360)
            with (
                patch.object(cache, "settings", replace(cache.settings, data_dir=root)),
                patch.object(recognize, "settings", replace(recognize.settings, data_dir=root)),
                patch.object(recognize, "_bot_username", "savebot"),
                patch.object(recognize, "edit_status"),
                patch.object(ytdlp, "download", return_value=(audio, job)) as download,
                patch.object(recognize, "send_media", return_value=MagicMock()) as send,
                patch.object(recognize, "extract_file_id", return_value=None),
            ):
                choices = music.select(TRACK, CANDIDATES)
                menu_id = cache.save_music_menu(10, asdict(choices))
                callback = SimpleNamespace(data=f"music:{menu_id}:2", message=message, from_user=SimpleNamespace(id=1), answer=AsyncMock())
                await recognize.cb_music_choice(callback, bot)
                self.assertEqual(download.await_args.args[0], choices.variants[1].url)
                self.assertEqual(download.await_args.kwargs["mode"], "audio")
                callback.data = f"music:{menu_id}:video"
                await recognize.cb_music_choice(callback, bot)
                self.assertEqual(download.await_args.args[0], choices.clip.url)
                self.assertEqual(download.await_args.kwargs["mode"], "auto")
                self.assertIsNotNone(send.await_args.kwargs["reply_markup"])

    async def test_concurrent_users_share_one_download_and_then_telegram_cache(self):
        message = MagicMock(spec=Message)
        message.chat = SimpleNamespace(id=10)
        message.message_id = 20
        message.reply = AsyncMock(return_value=SimpleNamespace(delete=AsyncMock()))
        message.answer = message.reply
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "track.m4a"
            audio.write_bytes(b"audio")
            job = SimpleNamespace(duration=129, width=None, height=None)

            async def fetch(*args, **kwargs):
                await asyncio.sleep(0)
                return audio, job

            with (
                patch.object(cache, "settings", replace(cache.settings, data_dir=root)),
                patch.object(recognize, "settings", replace(recognize.settings, data_dir=root)),
                patch.object(recognize, "_bot_username", "savebot"),
                patch.object(ytdlp, "download", side_effect=fetch) as download,
                patch.object(recognize, "send_media", return_value=MagicMock()) as upload,
                patch.object(recognize, "extract_file_id", return_value=("audio", "uploaded")),
                patch.object(recognize, "send_cached_media") as cached_send,
            ):
                token = cache.save_music_menu(10, asdict(music.select(TRACK, CANDIDATES)))
                callbacks = [
                    SimpleNamespace(data=f"music:{token}:2", message=message, from_user=SimpleNamespace(id=user), answer=AsyncMock())
                    for user in (1, 2)
                ]
                await asyncio.gather(*(recognize.cb_music_choice(callback, MagicMock()) for callback in callbacks))
            download.assert_awaited_once()
            upload.assert_awaited_once()
            cached_send.assert_awaited_once()

    async def test_concurrent_song_searches_share_the_catalog_and_reuse_it(self):
        choices = music.select(TRACK, CANDIDATES)
        with (
            TemporaryDirectory() as tmp,
            patch.object(cache, "settings", replace(cache.settings, data_dir=Path(tmp))),
            patch.object(music, "_search_choices", return_value=choices) as search,
        ):
            first, second = await asyncio.gather(music.find_choices(TRACK), music.find_choices(TRACK))
            third = await music.find_choices(TRACK)
        self.assertEqual(first, choices)
        self.assertEqual(second, choices)
        self.assertEqual(third, choices)
        search.assert_awaited_once()

    async def test_malformed_or_wrong_chat_callbacks_do_not_download(self):
        message = MagicMock(spec=Message)
        message.chat = SimpleNamespace(id=11)
        with (
            TemporaryDirectory() as tmp,
            patch.object(cache, "settings", replace(cache.settings, data_dir=Path(tmp))),
            patch.object(ytdlp, "download") as download,
        ):
            token = cache.save_music_menu(10, asdict(music.select(TRACK, CANDIDATES)))
            for data in (f"music:{token}:1", "music:broken"):
                callback = SimpleNamespace(data=data, message=message, answer=AsyncMock())
                await recognize.cb_music_choice(callback, MagicMock())
            download.assert_not_awaited()
