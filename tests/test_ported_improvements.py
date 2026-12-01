"""Failures reported while comparing save-fixed with the current bot."""
import asyncio
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.types import Message

from bot.config import Settings
from bot.handlers import recognize
from bot.middlewares.auth import AuthMiddleware
from core import cache, transfers, users
from engines import shazam, ytdlp
from engines.base import EngineError


class AccessAndLimitsTests(unittest.IsolatedAsyncioTestCase):
    async def test_subprocess_output_capture_is_bounded(self):
        from engines import proc
        result = await proc.run_process([sys.executable, "-c",
            "import sys; sys.stdout.write('x'*100000); sys.stderr.write('y'*400000)"], timeout=10, stdout_limit=128)
        self.assertEqual(result.stdout, b"x"*128)
        self.assertEqual(result.stderr, b"y"*proc.STDERR_TAIL)

    def test_upload_cap_is_clamped_in_cloud_and_local_modes(self):
        for endpoint, expected in (("", 50), ("http://127.0.0.1:8082", 2000)):
            with patch.dict("os.environ", {"BOT_API_URL": endpoint, "MAX_UPLOAD_MB": "9999"}, clear=True):
                config = Settings.from_env()
            self.assertEqual(config.max_upload_mb, expected)
            self.assertTrue(config.warnings)

    async def test_allowlist_refuses_before_registry_and_admins_still_pass(self):
        from bot.middlewares import auth
        message = Message.model_validate({"message_id": 1, "date": 1,
            "chat": {"id": 7, "type": "private"},
            "from": {"id": 7, "is_bot": False, "first_name": "Test"}, "text": "/start"})
        config = replace(auth.settings, allowed_user_ids=frozenset({8}), admin_ids=frozenset())
        handler = AsyncMock()
        with patch.object(auth, "settings", config), patch.object(Message, "answer", new=AsyncMock()) as answer, \
             patch.object(users, "claim_touch") as registry:
            await AuthMiddleware()(handler, message, {})
            answer.assert_awaited_once()
            registry.assert_not_called()
            handler.assert_not_awaited()
        with patch.object(auth, "settings", replace(config, admin_ids=frozenset({7}))), \
             patch.object(users, "claim_touch", return_value=False):
            await AuthMiddleware()(handler, message, {})
        handler.assert_awaited_once()

    async def test_recognition_byte_limit_also_checks_unknown_size_downloads(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "input.media"
            async def download(*args, **kwargs):
                target.write_bytes(b"123456")
            bot = SimpleNamespace(download=AsyncMock(side_effect=download))
            with self.assertRaises(EngineError) as caught:
                await transfers.download_telegram(bot, "file", target, max_bytes=5)
            self.assertEqual(caught.exception.code, "MEDIA_TOO_LARGE")

    def test_engine_limits_and_option_terminator_are_present(self):
        from engines import gdl
        with TemporaryDirectory() as tmp:
            command = ytdlp._download_cmd("https://example.com/video", Path(tmp), "auto")
            self.assertEqual(command[-2:], ["--", "https://example.com/video"])
            self.assertIn("!is_live", command[command.index("--match-filter") + 1])
            self.assertIn("duration<=?", command[command.index("--match-filter") + 1])
            gallery = gdl.build_command("https://example.com/post", Path(tmp), 1)
            self.assertIn("--filesize-max", gallery)
            self.assertEqual(gallery[-2:], ["--", "https://example.com/post"])


class RecognitionRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_identified_reel_keeps_its_song_when_choices_time_out(self):
        track = shazam.RecognizedTrack("Golden Brown x Love Story", "iCraveYou!", "850369431")
        status = MagicMock(spec=Message)
        with TemporaryDirectory() as tmp, \
             patch.object(cache, "settings", replace(cache.settings, data_dir=Path(tmp))), \
             patch.object(shazam, "recognize_file", return_value=track), \
             patch.object(recognize.music, "find_choices", side_effect=EngineError("timeout")), \
             patch.object(recognize, "edit_status") as edit:
            await recognize._recognize_and_send(MagicMock(), status, 10, Path(tmp)/"reel.mp4", 49,
                                                 Path(tmp), "reel-file", recognition_key="reel-unique")
            text = edit.await_args.args[1]
            self.assertIn(track.title, text)
            self.assertIn(track.artist, text)
            menu_id, payload = cache.get_video_music_menu("reel-file", 10)
            self.assertEqual(payload["track_key"], track.shazam_key)
            buttons = edit.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual(buttons[0][0].callback_data, f"music:{menu_id}:search")
            self.assertEqual(cache.get_recognition("reel-unique")["track"]["title"], track.title)

    async def test_recognized_download_tries_another_provider(self):
        with TemporaryDirectory() as tmp:
            expected = (Path(tmp)/"track.m4a", SimpleNamespace(duration=60))
            with patch.object(ytdlp, "search_and_download",
                              side_effect=[EngineError("source unavailable"), expected]) as search:
                self.assertEqual(await recognize._download_recognized("Artist - Song", Path(tmp)), expected)
            self.assertEqual([call.kwargs["prefix"] for call in search.await_args_list], ["ytsearch", "scsearch"])
            self.assertNotEqual(search.await_args_list[0].args[1], search.await_args_list[1].args[1])

    async def test_recovered_download_button_delivers_the_identified_song(self):
        message = MagicMock(spec=Message)
        message.chat = SimpleNamespace(id=10)
        message.message_id = 20
        message.answer = AsyncMock(return_value=SimpleNamespace(delete=AsyncMock()))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            song = root / "track.m4a"
            song.write_bytes(b"audio")
            payload = {"artist": "iCraveYou!", "title": "Golden Brown x Love Story", "variants": [],
                       "clip": None, "track_key": "850369431", "search_query": "iCraveYou! - Golden Brown x Love Story"}
            with patch.object(cache, "settings", replace(cache.settings, data_dir=root)), \
                 patch.object(recognize, "settings", replace(recognize.settings, data_dir=root)), \
                 patch.object(recognize, "_bot_username", "savebot"), \
                 patch.object(recognize, "_download_recognized", return_value=(song, SimpleNamespace(duration=60, width=None, height=None))) as download, \
                 patch.object(recognize, "send_media", return_value=MagicMock()) as send, \
                 patch.object(recognize, "extract_file_id", return_value=None):
                token = cache.save_music_menu(10, payload)
                call = SimpleNamespace(data=f"music:{token}:search", message=message,
                                       from_user=SimpleNamespace(id=1), answer=AsyncMock())
                await recognize.cb_music_choice(call, MagicMock())
                self.assertEqual(download.await_args.args[0], payload["search_query"])
                self.assertEqual(send.await_args.kwargs["title"], payload["title"])

    async def test_cancelled_recognition_propagates_cancellation(self):
        entered = asyncio.Event()
        async def lookup(*args, **kwargs):
            entered.set()
            await asyncio.sleep(30)
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=SimpleNamespace(recognize=lookup))
        context.__aexit__ = AsyncMock(return_value=False)
        with patch.object(shazam, "Shazam", return_value=context), \
             patch.object(shazam, "probe_audio", return_value=True), \
             patch.object(shazam, "extract_audio_sample", return_value=True):
            task = asyncio.create_task(shazam.recognize_file(Path("reel.mp4"), Path("tmp"), 49))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
