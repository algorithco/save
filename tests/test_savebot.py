"""Unit tests for Local Bot API configuration, uploader, ytdlp, postprocess, and UI."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendPhoto

from bot import main as bot_main
from bot.config import Settings
from bot.keyboards.inline import cancel_keyboard, settings_keyboard, start_keyboard
from bot.prefs import get_mode, set_mode
from core import cache
from engines import postprocess, ytdlp
import uploader


class ConfigTests(unittest.TestCase):
    def test_cloud_defaults(self) -> None:
        with patch.dict("os.environ", {"BOT_TOKEN": "123:abc"}, clear=True):
            cfg = Settings.from_env()
        self.assertFalse(cfg.is_local_api)
        self.assertEqual(cfg.max_upload_mb, 50)
        self.assertEqual(cfg.upload_timeout, 120)

    def test_local_api_defaults_to_2000_mb(self) -> None:
        with patch.dict(
            "os.environ",
            {"BOT_TOKEN": "123:abc", "BOT_API_URL": "http://127.0.0.1:8082/"},
            clear=True,
        ):
            cfg = Settings.from_env()
        self.assertTrue(cfg.is_local_api)
        self.assertEqual(cfg.bot_api_url, "http://127.0.0.1:8082")
        self.assertTrue(cfg.bot_api_local)
        self.assertEqual(cfg.max_upload_mb, 2000)
        self.assertEqual(cfg.upload_timeout, 1800)

    def test_create_bot_uses_custom_api_when_configured(self) -> None:
        with patch.dict(
            "os.environ",
            {"BOT_TOKEN": "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11", "BOT_API_URL": "http://127.0.0.1:8082"},
            clear=True,
        ):
            cfg = Settings.from_env()
        with patch.object(bot_main, "settings", cfg):
            bot = bot_main._create_bot()
        try:
            self.assertTrue(bot.session.api.is_local)
            self.assertIn("http://127.0.0.1:8082", bot.session.api.base)
            self.assertEqual(bot.session.timeout, 1800.0)
        finally:
            asyncio.run(bot.session.close())


class UploaderTests(unittest.TestCase):
    def test_caption_only_has_bot_username(self) -> None:
        self.assertEqual(uploader.caption_for("savedumbvideoapp"), "@savedumbvideoapp")
        self.assertEqual(uploader.caption_for("@savedumbvideoapp"), "@savedumbvideoapp")
        self.assertEqual(uploader.caption_for(None), "")

    def test_send_photo_does_not_pass_thumbnail(self) -> None:
        with TemporaryDirectory() as tmp:
            img = Path(tmp) / "pic.jpg"
            img.write_bytes(b"fake-jpg")

            bot = MagicMock()
            bot.send_photo = AsyncMock(return_value="sent-msg")
            thumb = MagicMock()

            res = asyncio.run(
                uploader.send_media(
                    bot,
                    chat_id=1,
                    path=img,
                    caption="@savedumbvideoapp",
                    thumbnail=thumb,
                    request_timeout=300,
                )
            )
            self.assertEqual(res, "sent-msg")
            _, kwargs = bot.send_photo.call_args
            self.assertNotIn("thumbnail", kwargs)
            self.assertEqual(kwargs["request_timeout"], 300)
            self.assertEqual(kwargs["caption"], "@savedumbvideoapp")

    def test_send_video_passes_dimensions_and_retries_429(self) -> None:
        with TemporaryDirectory() as tmp:
            vid = Path(tmp) / "clip.mp4"
            vid.write_bytes(b"fake-mp4")

            bot = MagicMock()
            exc = TelegramRetryAfter(method=SendPhoto(chat_id=1, photo="x"), message="flood", retry_after=0)
            bot.send_video = AsyncMock(side_effect=[exc, "ok"])

            with patch("uploader.asyncio.sleep", new=AsyncMock()):
                res = asyncio.run(
                    uploader.send_media(
                        bot,
                        chat_id=1,
                        path=vid,
                        caption="@savedumbvideoapp",
                        duration=12,
                        width=720,
                        height=1280,
                        request_timeout=600,
                    )
                )
            self.assertEqual(res, "ok")
            self.assertEqual(bot.send_video.call_count, 2)
            _, kwargs = bot.send_video.call_args
            self.assertEqual(kwargs["width"], 720)
            self.assertEqual(kwargs["height"], 1280)
            self.assertEqual(kwargs["request_timeout"], 600)


class EngineAndUiTests(unittest.TestCase):
    def test_parse_meta_line_handles_na_and_json(self) -> None:
        line = '__META__:"Short Clip"\t15.2\t1080\t1920\tNA\t"TikTok"\t"https://tiktok.com/@u/1"'
        job = ytdlp._parse_meta_line(line, "https://tiktok.com/@u/1")
        assert job is not None
        self.assertEqual(job.title, "Short Clip")
        self.assertEqual(job.duration, 15)
        self.assertEqual(job.width, 1080)
        self.assertEqual(job.height, 1920)
        self.assertIsNone(job.thumbnail)
        self.assertEqual(job.extractor, "TikTok")

    def test_format_for_mode_variants(self) -> None:
        self.assertIn("b[ext=mp4][height>=720]", ytdlp.format_for_mode("auto"))
        self.assertIn("height<=720", ytdlp.format_for_mode("fast"))
        self.assertEqual(ytdlp.format_for_mode("audio"), ytdlp.AUDIO_FORMAT)

    def test_remux_skips_mp4_and_non_h264(self) -> None:
        with TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "a.mp4"
            mp4.write_bytes(b"x")
            self.assertEqual(asyncio.run(postprocess.remux_to_mp4(mp4)), mp4)

            webm = Path(tmp) / "a.webm"
            webm.write_bytes(b"x")
            with patch("engines.postprocess.probe_video_codec", new=AsyncMock(return_value="vp9")):
                self.assertEqual(asyncio.run(postprocess.remux_to_mp4(webm)), webm)

    def test_compress_audio_produces_m4a(self) -> None:
        with TemporaryDirectory() as tmp:
            src = Path(tmp) / "track.mp3"
            src.write_bytes(b"0" * 1000)
            dst = Path(tmp) / "track.fit.m4a"

            async def fake_run(cmd: list[str], timeout: int = 0) -> str:
                dst.write_bytes(b"1" * 100)
                return ""

            with patch("engines.postprocess._run", side_effect=fake_run):
                out = asyncio.run(postprocess.compress_audio_to_limit(src, target_bytes=500, duration=60))
            self.assertEqual(out, dst)

    def test_prefs_and_keyboards(self) -> None:
        with TemporaryDirectory() as tmp:
            with patch("bot.prefs._prefs_file", return_value=Path(tmp) / "prefs.json"):
                with patch("bot.prefs._loaded", False), patch("bot.prefs._prefs", {}):
                    self.assertEqual(get_mode(999), "auto")
                    set_mode(999, "fast")
                    self.assertEqual(get_mode(999), "fast")
        self.assertEqual(len(start_keyboard().inline_keyboard[0]), 2)
        self.assertEqual(len(settings_keyboard("fast").inline_keyboard), 3)
        self.assertEqual(cancel_keyboard(999).inline_keyboard[0][0].callback_data, "dl:cancel:999")

    def test_legacy_format_preferences_do_not_change_video_quality(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "prefs.json"
            path.write_text('{"1": "circle", "2": "audio", "3": "fast"}')
            with (
                patch("bot.prefs._prefs_file", return_value=path),
                patch("bot.prefs._loaded", False),
                patch("bot.prefs._prefs", {}),
            ):
                self.assertEqual(get_mode(1), "auto")
                self.assertEqual(get_mode(2), "auto")
                self.assertEqual(get_mode(3), "fast")
                self.assertEqual(set_mode(3, "circle"), "fast")

    def test_extract_file_id_video_note(self) -> None:
        msg = MagicMock()
        msg.video = None
        msg.audio = None
        msg.photo = None
        msg.document = None
        msg.video_note = MagicMock(file_id="VN_42")
        self.assertEqual(uploader.extract_file_id(msg), ("video_note", "VN_42"))


class CacheTests(unittest.TestCase):
    def test_url_normalization_strips_tracking_and_aliases_youtube(self) -> None:
        u1 = "https://youtu.be/dQw4w9WgXcQ?si=abc123&t=42"
        u2 = "https://m.youtube.com/watch?v=dQw4w9WgXcQ&feature=share"
        u3 = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        self.assertEqual(cache.normalize_url(u1), u3)
        self.assertEqual(cache.normalize_url(u2), u3)
        self.assertEqual(cache.make_key(u1, "auto"), cache.make_key(u2, "auto"))
        self.assertNotEqual(cache.make_key(u1, "auto"), cache.make_key(u1, "audio"))

    def test_cache_put_get_delete_and_extract(self) -> None:
        with TemporaryDirectory() as tmp:
            with patch("core.cache._db_path", return_value=Path(tmp) / "cache.db"):
                self.assertIsNone(cache.get("https://tiktok.com/@a/video/1", "auto"))
                cache.put("https://tiktok.com/@a/video/1?is_from_webapp=1", "auto", "video", "FILE_123")
                hit = cache.get("https://tiktok.com/@a/video/1", "auto")
                assert hit is not None
                self.assertEqual(hit.kind, "video")
                self.assertEqual(hit.file_id, "FILE_123")
                cache.delete("https://tiktok.com/@a/video/1", "auto")
                self.assertIsNone(cache.get("https://tiktok.com/@a/video/1", "auto"))

        msg = MagicMock()
        msg.video = MagicMock(file_id="VID_99")
        msg.audio = None
        msg.photo = None
        msg.document = None
        self.assertEqual(uploader.extract_file_id(msg), ("video", "VID_99"))

        bot = MagicMock()
        bot.send_video = AsyncMock(return_value="ok")
        res = asyncio.run(uploader.send_cached_media(bot, chat_id=1, kind="video", file_id="VID_99", caption="@bot"))
        self.assertEqual(res, "ok")
        _, kwargs = bot.send_video.call_args
        self.assertEqual(kwargs["video"], "VID_99")
        self.assertEqual(kwargs["caption"], "@bot")


if __name__ == "__main__":
    unittest.main()
