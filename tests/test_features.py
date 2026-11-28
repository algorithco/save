"""Tests for the engine router, gallery/cobalt engines, admin helpers, and new limits."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendPhoto
from aiogram.types import Chat, Message, User

from bot.handlers import admin
from bot.middlewares.throttle import ThrottleMiddleware
from core import cache, limits, users
from engines import cobalt, gdl, postprocess, ytdlp
from engines import router as engine_router
from engines.base import EngineError
from engines.router import Engine
import uploader


class RouterTests(unittest.TestCase):
    def _choose(self, url: str, cobalt_url: str = "") -> list[Engine]:
        with patch("engines.router.settings", SimpleNamespace(cobalt_api_url=cobalt_url)):
            return engine_router.choose(url)

    def test_youtube_uses_ytdlp_first(self) -> None:
        self.assertEqual(
            self._choose("https://www.youtube.com/watch?v=abc")[:2],
            [Engine.YTDLP, Engine.GALLERY],
        )

    def test_instagram_post_uses_gallery_first(self) -> None:
        self.assertEqual(
            self._choose("https://www.instagram.com/p/ABC123/")[:2],
            [Engine.GALLERY, Engine.YTDLP],
        )

    def test_instagram_reel_uses_ytdlp_first(self) -> None:
        self.assertEqual(
            self._choose("https://www.instagram.com/reel/ABC123/")[:2],
            [Engine.YTDLP, Engine.GALLERY],
        )

    def test_pinterest_uses_gallery_first(self) -> None:
        self.assertEqual(self._choose("https://www.pinterest.com/pin/123/")[0], Engine.GALLERY)

    def test_unknown_url_has_both_fallbacks(self) -> None:
        engines = self._choose("https://example.com/some/video")
        self.assertEqual(engines, [Engine.YTDLP, Engine.GALLERY])

    def test_cobalt_is_optional_fast_path(self) -> None:
        self.assertEqual(
            self._choose("https://youtu.be/abc", cobalt_url="http://cobalt:9000")[:2],
            [Engine.COBALT, Engine.YTDLP],
        )
        self.assertNotIn(Engine.COBALT, self._choose("https://youtu.be/abc"))

    def test_playlist_detection(self) -> None:
        self.assertTrue(engine_router.is_playlist_url("https://www.youtube.com/playlist?list=PL1"))
        self.assertFalse(engine_router.is_playlist_url("https://www.youtube.com/watch?v=abc&list=PL1"))
        self.assertTrue(engine_router.is_playlist_url("https://soundcloud.com/user/sets/album"))


class YtdlpCommandTests(unittest.TestCase):
    def test_audio_mode_extracts_m4a(self) -> None:
        cmd = ytdlp._download_cmd("https://x.test/v", Path("/tmp/job"), "audio")
        self.assertIn("-x", cmd)
        self.assertIn("--audio-format", cmd)
        self.assertIn("m4a", cmd)
        self.assertNotIn("--merge-output-format", cmd)

    def test_playlist_command_limits_items(self) -> None:
        cmd = ytdlp._download_cmd("https://x.test/list", Path("/tmp/job"), "auto", playlist=True)
        self.assertIn("--yes-playlist", cmd)
        self.assertIn("--playlist-end", cmd)
        self.assertIn("--ignore-errors", cmd)
        self.assertIn("after_move:", " ".join(cmd))
        self.assertNotIn("--no-playlist", cmd)

    def test_parse_meta_line_with_artist_and_track(self) -> None:
        line = (
            '__META__:"Song"\t212\t1920\t1080\t"https://thumb"'
            '\t"YouTube"\t"https://youtu.be/x"\t"Artist"\t"Track"\t"Uploader"'
        )
        job = ytdlp._parse_meta_line(line, "https://youtu.be/x")
        assert job is not None
        self.assertEqual(job.artist, "Artist")
        self.assertEqual(job.track, "Track")
        self.assertEqual(job.uploader, "Uploader")

    def test_parse_item_line(self) -> None:
        line = (
            '__ITEM__:"/tmp/job/1.mp4"\t"Title"\t12\t640\t360\tNA'
            '\t"TikTok"\t"https://tiktok.com/1"\tNA\tNA\t1'
        )
        parsed = ytdlp._parse_item_line(line, "https://tiktok.com/1")
        assert parsed is not None
        index, path, job = parsed
        self.assertEqual(index, 1)
        self.assertEqual(path, Path("/tmp/job/1.mp4"))
        self.assertEqual(job.title, "Title")
        self.assertEqual(job.width, 640)

    def test_collect_files_skips_control_files(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.mp4").write_bytes(b"video")
            (root / "a.mp4.part").write_bytes(b"partial")
            (root / "a.mp4.aria2").write_bytes(b"control")
            (root / "a.info.json").write_text("{}")
            files = ytdlp._collect_files(root)
            self.assertEqual(files, [root / "a.mp4"])

    def test_search_command_walks_results_until_one_plays(self) -> None:
        cmd = ytdlp._search_cmd("Artist - Title", Path("/tmp/job"), "audio")
        self.assertIn("--max-downloads", cmd)
        self.assertIn("1", cmd)
        self.assertIn("--ignore-errors", cmd)
        self.assertIn("ytsearch5:Artist - Title", cmd)
        self.assertIn("after_move:", " ".join(cmd))

    def test_official_audio_falls_back_across_sources(self) -> None:
        from bot.handlers import recognize

        track = SimpleNamespace(artist="Artist", title="Title")
        calls: list[str] = []

        async def fake_search(query, out_dir, mode="audio", limit=5, prefix="ytsearch"):
            calls.append(prefix)
            if prefix != "scsearch":
                raise ytdlp.DownloadError("Bu kontent yopiq yoki akkauntga kirishni talab qiladi.")
            return Path("/tmp/found.m4a"), MagicMock()

        with patch("bot.handlers.recognize.ytdlp.search_and_download", side_effect=fake_search):
            path, _job = asyncio.run(recognize._download_official_audio(track, Path("/tmp")))
        self.assertEqual(path, Path("/tmp/found.m4a"))
        self.assertEqual(calls, ["ytsearch", "ytsearch", "scsearch"])

    def test_base_cmd_can_disable_aria2c(self) -> None:
        with patch("engines.ytdlp._aria2c_available", return_value=True):
            with_aria2 = ytdlp._base_cmd()
            without_aria2 = ytdlp._base_cmd(use_aria2c=False)
        self.assertIn("--downloader", with_aria2)
        self.assertNotIn("--downloader", without_aria2)


class GalleryTests(unittest.TestCase):
    def test_build_command_has_range_and_destination(self) -> None:
        with TemporaryDirectory() as tmp:
            cmd = gdl.build_command("https://pinterest.com/pin/1", Path(tmp), 7)
        joined = " ".join(cmd)
        self.assertIn("--destination", cmd)
        self.assertIn("--range", cmd)
        self.assertIn("1-7", cmd)
        self.assertIn("https://pinterest.com/pin/1", cmd)

    def test_collect_files_ignores_json_and_parts(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "one.jpg").write_bytes(b"jpg")
            (root / "two.png").write_bytes(b"png")
            (root / "meta.json").write_text("{}")
            (root / "three.jpg.part").write_bytes(b"part")
            files = gdl._collect_files(root, 10)
            self.assertEqual({p.name for p in files}, {"one.jpg", "two.png"})

    def test_safe_filename_and_extraction(self) -> None:
        self.assertEqual(cobalt._safe_filename("../../evil.mp4", "x"), "evil.mp4")
        self.assertEqual(cobalt._safe_filename(None, "clip", "video/webm"), "clip.webm")
        self.assertEqual(
            cobalt._extract_urls({"status": "tunnel", "url": "https://cdn/x.mp4"}),
            ["https://cdn/x.mp4"],
        )
        self.assertEqual(
            cobalt._extract_urls({"status": "picker", "picker": [{"url": "https://a"}, {"url": "https://b"}]}),
            ["https://a", "https://b"],
        )


class UploaderGalleryTests(unittest.TestCase):
    def test_send_gallery_groups_photos(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            one = root / "one.jpg"
            two = root / "two.jpg"
            one.write_bytes(b"1")
            two.write_bytes(b"2")

            bot = MagicMock()
            msg_one = MagicMock()
            msg_two = MagicMock()
            bot.send_media_group = AsyncMock(return_value=[msg_one, msg_two])

            sent = asyncio.run(
                uploader.send_gallery(bot, chat_id=1, paths=[one, two], caption="@bot")
            )
            self.assertEqual(sent, [msg_one, msg_two])
            _, kwargs = bot.send_media_group.call_args
            media = kwargs["media"]
            self.assertEqual(len(media), 2)
            self.assertEqual(media[0].caption, "@bot")
            self.assertIsNone(media[1].caption)

    def test_send_gallery_single_item_uses_send_media(self) -> None:
        with TemporaryDirectory() as tmp:
            one = Path(tmp) / "one.jpg"
            one.write_bytes(b"1")
            bot = MagicMock()
            bot.send_photo = AsyncMock(return_value="sent")
            sent = asyncio.run(
                uploader.send_gallery(bot, chat_id=1, paths=[one], caption="@bot")
            )
            self.assertEqual(sent, ["sent"])
            bot.send_photo.assert_awaited_once()

    def test_media_group_falls_back_to_individual(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            one = root / "one.jpg"
            two = root / "two.jpg"
            one.write_bytes(b"1")
            two.write_bytes(b"2")
            bot = MagicMock()
            exc = TelegramBadRequest(method=SendPhoto(chat_id=1, photo="x"), message="bad")
            bot.send_media_group = AsyncMock(side_effect=exc)
            bot.send_photo = AsyncMock(side_effect=["a", "b"])
            sent = asyncio.run(
                uploader.send_gallery(bot, chat_id=1, paths=[one, two], caption="@bot")
            )
            self.assertEqual(sent, ["a", "b"])
            self.assertEqual(bot.send_photo.await_count, 2)


class LimitsAndUsersTests(unittest.TestCase):
    def test_human_size(self) -> None:
        self.assertEqual(limits.human_size(0), "0 B")
        self.assertEqual(limits.human_size(1024), "1.0 KB")
        self.assertEqual(limits.human_size(1024 * 1024), "1.0 MB")

    def test_cleanup_stale_dirs(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = root / "123_1700000000"
            fresh = root / "456_1700000000"
            protected = root / "bot-api"
            old.mkdir()
            fresh.mkdir()
            protected.mkdir()
            old_time = time.time() - 48 * 3600
            os.utime(old, (old_time, old_time))
            removed = limits.cleanup_stale_dirs(root, max_age_seconds=3600)
            self.assertEqual(removed, 1)
            self.assertFalse(old.exists())
            self.assertTrue(fresh.exists())
            self.assertTrue(protected.exists())

    def test_claim_touch_gates_registry_writes(self) -> None:
        users._reset_cache()
        self.assertTrue(users.claim_touch(5, interval=60))
        self.assertFalse(users.claim_touch(5, interval=60))
        self.assertTrue(users.claim_touch(5, interval=0))
        users._reset_cache()

    def test_user_registry_and_blocklist(self) -> None:
        with TemporaryDirectory() as tmp:
            with patch("core.users._db_path", return_value=Path(tmp) / "users.db"):
                users._reset_cache()
                users.touch(1, "alice", "Alice")
                users.touch(2, "bob", "Bob")
                self.assertEqual(users.count(), 2)
                self.assertEqual(users.all_ids(), [1, 2])
                self.assertFalse(users.is_blocked(1))
                users.block(1, "spam")
                self.assertTrue(users.is_blocked(1))
                self.assertEqual(users.blocked_ids(), [1])
                self.assertEqual(users.stats()["blocked"], 1)
                users.unblock(1)
                self.assertFalse(users.is_blocked(1))
                users._reset_cache()


class ThrottleTests(unittest.TestCase):
    def _message(self, text: str) -> Message:
        return Message(
            message_id=1,
            date=datetime.now(),
            chat=Chat(id=1, type="private"),
            from_user=User(id=7, is_bot=False, first_name="A"),
            text=text,
        )

    def test_second_expensive_update_is_throttled(self) -> None:
        middleware = ThrottleMiddleware(interval=10)
        handler = AsyncMock(return_value="ok")
        msg = self._message("https://youtu.be/abc")
        with patch.object(Message, "answer", new=AsyncMock()) as answer:
            first = asyncio.run(middleware(handler, msg, {}))
            second = asyncio.run(middleware(handler, msg, {}))
        self.assertEqual(first, "ok")
        self.assertIsNone(second)
        answer.assert_awaited_once()

    def test_commands_are_not_throttled(self) -> None:
        middleware = ThrottleMiddleware(interval=10)
        handler = AsyncMock(return_value="ok")
        msg = self._message("/start")
        self.assertEqual(asyncio.run(middleware(handler, msg, {})), "ok")
        self.assertEqual(asyncio.run(middleware(handler, msg, {})), "ok")


class AdminTests(unittest.TestCase):
    def test_parse_target(self) -> None:
        msg = Message(
            message_id=1,
            date=datetime.now(),
            chat=Chat(id=1, type="private"),
            from_user=User(id=1, is_bot=False, first_name="A"),
            text="/block 123 spam",
        )
        self.assertEqual(admin._parse_target(msg), (123, "spam"))
        msg2 = Message(
            message_id=1,
            date=datetime.now(),
            chat=Chat(id=1, type="private"),
            from_user=User(id=1, is_bot=False, first_name="A"),
            text="/block nope",
        )
        self.assertEqual(admin._parse_target(msg2), (None, ""))

    def test_admin_check(self) -> None:
        with patch("bot.handlers.admin.settings", SimpleNamespace(admin_ids=frozenset({42}))):
            self.assertTrue(admin._is_admin(42))
            self.assertFalse(admin._is_admin(7))


class CircleCommandTests(unittest.TestCase):
    def test_circle_always_trims_to_max(self) -> None:
        with TemporaryDirectory() as tmp:
            src = Path(tmp) / "clip.mp4"
            src.write_bytes(b"video")
            captured: list[list[str]] = []

            async def fake_run(cmd: list[str], timeout: int = 0) -> str:
                captured.append(cmd)
                Path(cmd[-1]).write_bytes(b"circle")
                return ""

            with patch("engines.postprocess._run", side_effect=fake_run):
                out = asyncio.run(postprocess.convert_to_circle(src, duration=None, max_sec=60))
            self.assertIsNotNone(out)
            self.assertIn("-t", captured[0])
            self.assertIn("60", captured[0])


class CacheStatsTests(unittest.TestCase):
    def test_stats_counts_entries_and_hits(self) -> None:
        with TemporaryDirectory() as tmp:
            with patch("core.cache._db_path", return_value=Path(tmp) / "cache.db"):
                cache.put("https://x.test/1", "auto", "video", "F1")
                cache.get("https://x.test/1", "auto")
                stats = cache.stats()
                self.assertEqual(stats["media"], 1)
                self.assertEqual(stats["hits"], 1)
                self.assertEqual(cache.purge(0), 0)


if __name__ == "__main__":
    unittest.main()
