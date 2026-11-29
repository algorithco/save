"""Tests for the engine router, gallery/cobalt engines, admin helpers, and new limits."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText, SendPhoto
from aiogram.types import Chat, FSInputFile, Message, User, Video

from bot.handlers import admin, download, recognize, start
from bot.middlewares.throttle import ThrottleMiddleware
from core import cache, limits, users
from engines import cobalt, gdl, postprocess, ytdlp
from engines import router as engine_router
from engines.base import EngineError, MediaItem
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


    def test_youtube_session_and_filter_are_scoped_to_youtube(self) -> None:
        with TemporaryDirectory() as tmp:
            cookie_file = Path(tmp) / "youtube.txt"
            cookie_file.touch()
            configured = replace(ytdlp.settings, ytdlp_cookies=None, ytdlp_youtube_cookies=cookie_file)
            with patch.object(ytdlp, "settings", configured):
                youtube = ytdlp._base_cmd(source="https://www.youtube.com/watch?v=123")
                lookalike = ytdlp._base_cmd(source="https://youtube.com.example.com/watch?v=123")
                youtube_search = ytdlp._search_cmd("music", Path(tmp), "audio")
                soundcloud = ytdlp._search_cmd("music", Path(tmp), "audio", prefix="scsearch")
        self.assertIn(str(cookie_file), youtube)
        self.assertIn("availability~='^(public|unlisted)$'", youtube)
        self.assertNotIn("--cookies", lookalike)
        self.assertNotIn("--match-filter", lookalike)
        self.assertIn("availability~='^(public|unlisted)$' & !is_live", youtube_search)
        self.assertEqual(youtube_search.count("--match-filter"), 1)
        self.assertNotIn("--cookies", soundcloud)
        self.assertIn("!is_live", soundcloud)

    def test_youtube_subprocess_cannot_overwrite_the_source_cookie_file(self) -> None:
        with TemporaryDirectory() as tmp:
            cookie_file = Path(tmp) / "youtube.txt"
            cookie_file.write_text("original")
            configured = replace(ytdlp.settings, ytdlp_youtube_cookies=cookie_file)
            with patch.object(ytdlp, "settings", configured):
                command = ytdlp._base_cmd(source="https://youtu.be/123")
                with ytdlp._request_cookie_copy(command) as request:
                    request_cookie = Path(request[request.index("--cookies") + 1])
                    self.assertEqual(request_cookie.read_text(), "original")
                    request_cookie.write_text("updated")
                self.assertFalse(request_cookie.exists())
                self.assertEqual(cookie_file.read_text(), "original")

    def test_youtube_bot_challenge_has_a_distinct_error(self) -> None:
        error = ytdlp._download_error("ERROR: [youtube] abc: Sign in to confirm you’re not a bot.")
        self.assertIsInstance(error, ytdlp.YouTubeAuthenticationRequired)
        self.assertNotIsInstance(
            ytdlp._download_error("ERROR: [youtube] abc: This video is private."),
            ytdlp.YouTubeAuthenticationRequired,
        )

    def test_empty_audio_search_reports_no_match(self) -> None:
        with TemporaryDirectory() as tmp, patch.object(ytdlp, "_run_ytdlp", return_value=(0, "")):
            with self.assertRaisesRegex(ytdlp.DownloadError, "mos audio topilmadi"):
                asyncio.run(ytdlp.search_and_download("missing", Path(tmp), prefix="scsearch"))

    def test_music_search_skips_blocked_youtube_and_preserves_challenge(self) -> None:
        track = SimpleNamespace(artist="Artist", title="Title")
        challenge = ytdlp.YouTubeAuthenticationRequired("YouTube sign-in required")
        with patch.object(
            ytdlp, "search_and_download",
            side_effect=[challenge, ytdlp.DownloadError("No SoundCloud results")],
        ) as search:
            with self.assertRaises(ytdlp.YouTubeAuthenticationRequired) as ctx:
                asyncio.run(recognize._download_official_audio(track, Path("/tmp")))
        self.assertIs(ctx.exception, challenge)
        self.assertEqual([call.kwargs["prefix"] for call in search.await_args_list], ["ytsearch", "scsearch"])

    def test_gallery_fallback_does_not_hide_youtube_challenge(self) -> None:
        challenge = ytdlp.YouTubeAuthenticationRequired("YouTube sign-in required")
        with (
            patch.object(download, "_edit"),
            patch.object(download, "_download_with_ytdlp", side_effect=challenge),
            patch.object(gdl, "download", side_effect=EngineError("Unsupported gallery")),
        ):
            with self.assertRaises(ytdlp.YouTubeAuthenticationRequired) as ctx:
                asyncio.run(download._run(
                    MagicMock(), MagicMock(), "https://youtu.be/abc", Path("/tmp"),
                    "auto", MagicMock(), [Engine.YTDLP, Engine.GALLERY],
                ))
        self.assertIs(ctx.exception, challenge)


class SettingsCallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_selecting_current_mode_acknowledges_unchanged_message(self) -> None:
        message = MagicMock(spec=Message)
        message.edit_text = AsyncMock(side_effect=TelegramBadRequest(
            method=EditMessageText(text="settings"),
            message="Bad Request: message is not modified",
        ))
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=42), data="ui:mode:fast", message=message, answer=AsyncMock(),
        )
        with patch.object(start, "set_mode", return_value="fast"), patch.object(start, "get_mode", return_value="fast"):
            await start.cb_set_mode(callback)
        callback.answer.assert_awaited_once_with(f"Tanlandi: {start.MODE_LABELS['fast']}")


class VideoActionTests(unittest.IsolatedAsyncioTestCase):
    def _video(self) -> Video:
        return Video(file_id="source-file", file_unique_id="unique-video", width=640, height=360, duration=110)

    def _callback(self) -> tuple[SimpleNamespace, MagicMock]:
        message = MagicMock(spec=Message)
        message.chat = SimpleNamespace(id=899)
        message.message_id = 75
        message.video = self._video()
        message.document = None
        status = MagicMock(spec=Message)
        status.delete = AsyncMock()
        message.reply = AsyncMock(return_value=status)
        return SimpleNamespace(message=message, answer=AsyncMock()), status

    async def test_fresh_and_cached_videos_have_both_actions(self) -> None:
        url = "https://youtu.be/example"
        sent = SimpleNamespace(video=self._video())
        bot = MagicMock()
        message = SimpleNamespace(text=url, chat=SimpleNamespace(id=899), from_user=SimpleNamespace(id=42))
        status = SimpleNamespace(chat=message.chat, delete=AsyncMock())
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "clip.mp4"
            path.write_bytes(b"video")
            item = MediaItem(path=path, width=640, height=360)
            with (
                patch.object(cache, "settings", replace(cache.settings, data_dir=Path(tmp))),
                patch.object(download, "_bot_username", "savebot"),
                patch.object(download, "_edit"),
                patch.object(download, "send_media", return_value=sent) as fresh,
                patch.object(download, "send_cached_media", return_value=sent) as cached,
                patch.object(download, "get_mode", return_value="auto"),
            ):
                await download._deliver_items(bot, status, url, [item], "auto", MagicMock())
                await download.on_text(message, bot)

        for send in (fresh, cached):
            keyboard = send.await_args.kwargs["reply_markup"]
            self.assertEqual([button.callback_data for button in keyboard.inline_keyboard[0]], ["dl:music", "dl:circle"])

    async def test_circle_button_replies_to_its_video_and_reuses_result(self) -> None:
        callback, status = self._callback()
        bot = MagicMock()
        bot.send_video_note = AsyncMock(return_value=SimpleNamespace(video_note=SimpleNamespace(file_id="circle-file")))

        async def fetch(_, video, directory, *, fallback_mode):
            self.assertEqual(video.file_id, "source-file")
            self.assertEqual(fallback_mode, "fast")
            clip = directory / "source.mp4"
            clip.write_bytes(b"source")
            return clip

        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "circle.mp4"
            output.write_bytes(b"circle")
            with (
                patch.object(cache, "settings", replace(cache.settings, data_dir=Path(tmp))),
                patch.object(download, "settings", replace(download.settings, data_dir=Path(tmp))),
                patch.object(download, "_edit"),
                patch.object(download, "_check_disk", return_value=None),
                patch.object(download, "fetch_video_for_action", side_effect=fetch),
                patch.object(postprocess, "convert_to_circle", return_value=output) as convert,
                patch.object(postprocess, "probe_duration", return_value=61.0),
            ):
                await download.cb_video_circle(callback, bot)
                await download.cb_video_circle(callback, bot)
            self.assertFalse(list(Path(tmp).glob("circle_*")))

        convert.assert_awaited_once()
        status.delete.assert_awaited_once()
        first, second = [request.kwargs for request in bot.send_video_note.await_args_list]
        self.assertIsInstance(first["video_note"], FSInputFile)
        self.assertEqual(first["duration"], 60)
        self.assertEqual(first["reply_parameters"].message_id, 75)
        self.assertEqual(second["video_note"], "circle-file")
        self.assertEqual(second["reply_parameters"].message_id, 75)

    async def test_music_button_reads_the_selected_video(self) -> None:
        callback, _ = self._callback()
        bot = MagicMock()
        with TemporaryDirectory() as tmp:
            with (
                patch.object(cache, "settings", replace(cache.settings, data_dir=Path(tmp))),
                patch.object(recognize, "settings", replace(recognize.settings, data_dir=Path(tmp))),
                patch.object(recognize, "fetch_video_for_action", return_value=Path(tmp) / "original.mp4") as fetch,
                patch.object(recognize, "_recognize_and_send") as recognize_and_send,
            ):
                await recognize.cb_video_music(callback, bot)
            self.assertFalse(list(Path(tmp).glob("vshazam_*")))

        self.assertEqual(fetch.await_args.args[1].file_id, "source-file")
        self.assertEqual(fetch.await_args.kwargs["fallback_mode"], "audio")
        self.assertEqual(recognize_and_send.await_args.kwargs["video_file_id"], "source-file")
        callback.answer.assert_awaited_once()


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
                out = asyncio.run(postprocess.convert_to_circle(src, max_sec=60))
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
