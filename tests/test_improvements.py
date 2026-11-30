"""Regression coverage for reported failures and resource/job lifecycle behavior."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import time
import unittest
from dataclasses import asdict, replace
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.types import Message
from bot.handlers import download, recognize
from bot import ui
from bot.keyboards.inline import cancel_keyboard
from core import cache, health, jobs, limits, processes, providers, transfers, urls
from engines import gdl, music, shazam, ytdlp
from engines.base import EngineError, MediaItem
from engines.router import Engine, is_playlist_url, mix_seed


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_api_media_is_read_without_copying_or_writing_into_its_storage(self):
        from aiogram.client.telegram import SimpleFilesPathWrapper
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "bot-api"
            root.mkdir()
            media = root / "clip.mp4"
            media.write_bytes(b"original")
            bot = SimpleNamespace(get_file=AsyncMock(return_value=SimpleNamespace(file_path="/server/clip.mp4")),
                session=SimpleNamespace(api=SimpleNamespace(wrap_local_file=SimpleFilesPathWrapper(Path("/server"), root))))
            cfg = replace(transfers.settings, bot_api_url="http://127.0.0.1:8082", bot_api_local=True, bot_api_data_dir=root)
            with patch.object(transfers, "settings", cfg):
                self.assertEqual(await transfers.local_file(bot, "file"), media.resolve())
            work = Path(tmp) / "work"
            work.mkdir()
            async def encode(cmd, **kwargs):
                Path(cmd[-1]).write_bytes(b"circle")
                return ""
            with patch.object(shazam, "extract_audio_sample", return_value=True), \
                 patch("engines.postprocess._run", side_effect=encode):
                from engines import postprocess
                circle = await postprocess.convert_to_circle(media, dest_dir=work)
            self.assertEqual(circle.parent, work)
            self.assertEqual(media.read_bytes(), b"original")
            self.assertEqual(list(root.iterdir()), [media])

    async def test_aiogram_dispatches_decorated_handler_with_injected_bot(self):
        from aiogram import Bot, Dispatcher
        from aiogram.types import Chat, Update, User
        from datetime import datetime, timezone
        bot = Bot("123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
        dispatcher = Dispatcher()
        dispatcher.message.register(download.on_text)
        message = Message(message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=10, type="private"),
                          from_user=User(id=4, is_bot=False, first_name="Test"),
                          text="https://youtube.com/playlist?list=PL1")
        with TemporaryDirectory() as tmp, patch.object(cache, "settings", replace(cache.settings, data_dir=Path(tmp))), \
             patch.object(bot.session, "make_request", new=AsyncMock(return_value=message)) as request:
            await dispatcher.feed_update(bot, Update(update_id=1, message=message))
            self.assertTrue(request.await_args.args[1].reply_markup.inline_keyboard[0][0].callback_data.startswith("playlist:"))
        await bot.session.close()

    async def test_plain_playlist_offers_capped_download_and_validated_seed(self):
        with TemporaryDirectory() as tmp, patch.object(cache, "settings", replace(cache.settings, data_dir=Path(tmp))):
            message = SimpleNamespace(text="https://youtube.com/playlist?list=RD3i6a26dpfDA",
                from_user=SimpleNamespace(id=1), chat=SimpleNamespace(id=10), answer=AsyncMock())
            with patch.object(download, "_execute_link") as execute:
                await download.on_text(message, MagicMock())
            execute.assert_not_awaited()
            buttons = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertTrue(buttons[0][0].callback_data.startswith("playlist:"))
            self.assertTrue(buttons[1][0].callback_data.startswith("seed:"))

    async def test_watch_with_playlist_stays_one_video(self):
        message = SimpleNamespace(text="https://youtube.com/watch?v=abc&list=PL1",
            from_user=SimpleNamespace(id=1), chat=SimpleNamespace(id=10))
        with patch.object(download, "_execute_link") as execute:
            await download.on_text(message, MagicMock())
        self.assertEqual(execute.await_args.args[2], message.text)
        self.assertFalse(execute.await_args.kwargs.get("playlist", False))

    async def test_delivery_error_does_not_redownload_from_gallery(self):
        item = MediaItem(Path("clip.mp4"))
        error = EngineError("processing failed", code="MEDIA_PROCESSING_FAILED")
        with patch.object(download, "_download_with_ytdlp", return_value=[item]), \
             patch.object(download, "_deliver_items", side_effect=error), patch.object(gdl, "download") as gallery:
            with self.assertRaises(EngineError) as ctx:
                await download._run(MagicMock(), MagicMock(), "https://example.com/v", Path("tmp"),
                                    "auto", MagicMock(), [Engine.YTDLP, Engine.GALLERY])
            self.assertIs(ctx.exception, error)
            gallery.assert_not_awaited()

    async def test_403_is_not_overwritten_by_unsupported_gallery(self):
        error = ytdlp._download_error("HTTP Error 403: Forbidden")
        with patch.object(download, "_download_with_ytdlp", side_effect=error), \
             patch.object(download, "_edit"), patch.object(gdl, "download", side_effect=EngineError("unsupported", priority=5)):
            with self.assertRaises(EngineError) as ctx:
                await download._run(MagicMock(), MagicMock(), "https://example.com/v", Path("tmp"),
                                    "auto", MagicMock(), [Engine.YTDLP, Engine.GALLERY])
            self.assertEqual(ctx.exception.code, "SOURCE_ACCESS_DENIED")

    async def test_private_network_and_lookalike_playlist_are_rejected(self):
        loop = asyncio.get_running_loop()
        with patch.object(loop, "getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 80))]):
            with self.assertRaises(EngineError):
                await urls.validate("http://example.com/")
        self.assertFalse(is_playlist_url("https://youtube.com.evil.test/playlist?list=PL1"))
        self.assertIsNone(mix_seed("https://youtube.com/playlist?list=RDMM"))
        self.assertEqual(mix_seed("https://youtube.com/playlist?list=RD3i6a26dpfDA"),
                         "https://www.youtube.com/watch?v=3i6a26dpfDA")


class MusicRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_compilation_is_removed_and_recognized_version_comes_first(self):
        track = shazam.RecognizedTrack("Undress Rehearsal (Hardtekk - Super Slowed)", "VXLTAGE", "key")
        hits = [ytdlp.SearchResult("https://example.com/" + str(i), title, duration) for i, (title, duration) in enumerate([
            ("VXLTAGE Undress Rehearsal NORMAL | SPED | SLOWED | MOST POPULAR PHONK SONG", 1287),
            ("VXLTAGE Undress Rehearsal official audio", 105),
            ("VXLTAGE Undress Rehearsal Super Slowed", 119),
            ("VXLTAGE Undress Rehearsal sped up", 93),
        ])]
        choices = music.select(track, hits)
        self.assertNotIn(hits[0], choices.variants)
        self.assertEqual(choices.variants[0], hits[2])

    async def test_short_video_checks_later_audio_windows(self):
        client = SimpleNamespace(recognize=AsyncMock(side_effect=[{}, {}, {
            "track": {"title": "Song", "subtitle": "Artist", "key": "1"},
        }]))
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=client)
        context.__aexit__ = AsyncMock()
        with patch.object(shazam, "Shazam", return_value=context), patch.object(shazam, "probe_audio", return_value=True), \
             patch.object(shazam, "extract_audio_sample", return_value=True) as extract:
            result = await shazam.recognize_file(Path("clip.mp4"), Path("tmp"), duration=16)
        self.assertEqual(result.title, "Song")
        self.assertEqual([call.kwargs["start_sec"] for call in extract.await_args_list], [0.0, 2.0, 4.0])

    async def test_no_audio_and_provider_failure_are_not_no_match(self):
        with patch.object(shazam, "probe_audio", return_value=False):
            with self.assertRaises(EngineError) as ctx:
                await shazam.recognize_file(Path("silent.mp4"), Path("tmp"), 12)
            self.assertEqual(ctx.exception.code, "NO_AUDIO_STREAM")
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=SimpleNamespace(recognize=AsyncMock(side_effect=OSError())))
        context.__aexit__ = AsyncMock()
        with patch.object(shazam, "Shazam", return_value=context), patch.object(shazam, "probe_audio", return_value=True), \
             patch.object(shazam, "extract_audio_sample", return_value=True):
            with self.assertRaises(EngineError) as ctx:
                await shazam.recognize_file(Path("clip.mp4"), Path("tmp"), 12)
            self.assertEqual(ctx.exception.code, "RECOGNITION_PROVIDER_ERROR")

    async def test_recognition_deadline_is_bounded(self):
        async def slow(*args, **kwargs):
            await asyncio.sleep(30)
        with patch.object(shazam, "settings", replace(shazam.settings, recognition_timeout=0.03)), \
             patch.object(shazam, "_recognize_file", side_effect=slow):
            with self.assertRaises(EngineError) as ctx:
                await shazam.recognize_file(Path("clip.mp4"), Path("tmp"), 12)
        self.assertEqual(ctx.exception.code, "RECOGNITION_TIMEOUT")

    async def test_recognition_cache_reuses_matches_and_expires_misses(self):
        with TemporaryDirectory() as tmp, patch.object(cache, "settings", replace(cache.settings, data_dir=Path(tmp))):
            track = asdict(shazam.RecognizedTrack("Song", "Artist", "key"))
            cache.save_recognition("video", track)
            self.assertEqual(cache.get_recognition("video"), {"track": track})
            cache.save_recognition("miss", None)
            self.assertEqual(cache.get_recognition("miss"), {"track": None})
            with patch.object(cache.time, "time", return_value=time.time() + 61):
                self.assertIsNone(cache.get_recognition("miss"))
                self.assertIsNotNone(cache.get_recognition("video"))


class JobLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_ten_users_are_acknowledged_while_work_remains_bounded(self):
        acknowledgements = []
        peaks = {"downloads": 0, "processing": 0}
        active = {"downloads": 0, "processing": 0}
        began = time.monotonic()
        @jobs.managed("load_test")
        async def handle(message):
            await message.answer("received")
            acknowledgements.append(time.monotonic() - began)
            for name in ("downloads", "processing"):
                async with getattr(jobs.manager(), name):
                    active[name] += 1
                    peaks[name] = max(peaks[name], active[name])
                    await asyncio.sleep(0.01)
                    active[name] -= 1
        with TemporaryDirectory() as tmp:
            jobs.manager().path = Path(tmp) / "jobs.db"
            await asyncio.gather(*(handle(SimpleNamespace(from_user=SimpleNamespace(id=i),
                chat=SimpleNamespace(id=i), answer=AsyncMock())) for i in range(10)))
        self.assertEqual(len(acknowledgements), 10)
        self.assertLess(max(acknowledgements), 1)
        self.assertEqual(peaks, {"downloads": 2, "processing": 1})

    async def test_claim_is_atomic_and_old_or_foreign_cancel_cannot_stop_job(self):
        started = asyncio.Event()
        @jobs.managed("test")
        async def handler(message):
            started.set()
            await asyncio.sleep(30)
        message = SimpleNamespace(from_user=SimpleNamespace(id=4), chat=SimpleNamespace(id=10), answer=AsyncMock())
        first = asyncio.create_task(handler(message))
        await started.wait()
        owner = next(iter(jobs.manager().active.values()))
        await handler(message)
        message.answer.assert_awaited_once()
        self.assertFalse(jobs.manager().cancel("old-job", 4, 10))
        self.assertFalse(jobs.manager().cancel(owner.id, 5, 10))
        self.assertFalse(jobs.manager().cancel(owner.id, 4, 11))
        self.assertTrue(jobs.manager().cancel(owner.id, 4, 10))
        await asyncio.gather(first, return_exceptions=True)
        self.assertFalse(jobs.manager().active)
        self.assertFalse(jobs.manager().users)
        self.assertEqual(jobs.manager().outcomes[("test", "cancelled")], 1)

    async def test_queue_is_bounded_and_acknowledgement_failure_releases_claim(self):
        mgr = jobs.Manager()
        with patch.object(jobs, "settings", replace(jobs.settings, max_pending_jobs=1)):
            job = mgr.claim(1, 10, "test")
            with self.assertRaises(EngineError) as ctx:
                mgr.claim(2, 10, "test")
            self.assertEqual(ctx.exception.code, "QUEUE_FULL")
        @jobs.managed("broken")
        async def broken(message):
            raise OSError("Telegram response failed")
        message = SimpleNamespace(from_user=SimpleNamespace(id=8), chat=SimpleNamespace(id=10))
        with self.assertRaises(OSError):
            await broken(message)
        self.assertNotIn(8, jobs.manager().users)

    async def test_restart_marks_old_jobs_interrupted(self):
        with TemporaryDirectory() as tmp, patch.object(jobs, "settings", replace(jobs.settings, data_dir=Path(tmp))):
            mgr = jobs.Manager(Path(tmp) / "jobs.db")
            job = mgr.claim(1, 10, "test")
            await mgr.save(job)
            await jobs.initialize()
            with closing(sqlite3.connect(Path(tmp) / "jobs.db")) as conn:
                self.assertEqual(conn.execute("SELECT state FROM jobs").fetchone()[0], "interrupted")

    async def test_shared_lock_releases_after_cancellation(self):
        acquired = asyncio.Event()
        async def hold():
            async with jobs.shared("same-media"):
                acquired.set()
                await asyncio.sleep(30)
        task = asyncio.create_task(hold())
        await acquired.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        async with asyncio.timeout(0.2):
            async with jobs.shared("same-media"):
                pass

    async def test_process_timeout_terminates_promptly(self):
        start = time.monotonic()
        with self.assertRaises(asyncio.TimeoutError):
            await processes.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.1)
        self.assertLess(time.monotonic() - start, 5)

    @unittest.skipIf(os.name == "nt", "POSIX process groups are verified on the deployment host")
    async def test_process_tree_is_killed(self):
        script = "import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); print(p.pid,flush=True); time.sleep(60)"
        proc = await processes.spawn([sys.executable, "-c", script])
        child = int((await proc.stdout.readline()).decode().strip())
        await processes.terminate(proc)
        # A reaped process or a zombie is stopped; an executing child is not acceptable.
        status = Path(f"/proc/{child}/stat")
        if status.exists():
            self.assertEqual(status.read_text().split()[2], "Z")


class CacheAndCleanupTests(unittest.TestCase):
    def test_legacy_id_is_promoted_without_sharing_new_ids_between_bots(self):
        with TemporaryDirectory() as tmp, patch.object(cache, "settings", replace(cache.settings, data_dir=Path(tmp))), \
             patch.object(cache, "_bot_scope", ""):
            url = "https://www.youtube.com/watch?v=abc"
            cache.put(url, "auto", "video", "legacy")
            cache.set_bot_scope(1)
            self.assertEqual(cache.get(url, "auto").file_id, "legacy")
            cache.put(url, "auto", "video", "verified-by-bot-1")
            cache.set_bot_scope(2)
            self.assertIsNone(cache.get(url, "auto"))
            cache.set_bot_scope(1)
            self.assertEqual(cache.get(url, "auto").file_id, "verified-by-bot-1")

    def test_source_parameters_preserved_and_youtube_aliases_share_cache(self):
        self.assertEqual(cache.normalize_url("https://files.example/media.mp4?ref=license&s=signature"),
                         "https://files.example/media.mp4?ref=license&s=signature")
        self.assertEqual(cache.make_key("https://youtube.com/shorts/abc?si=x", "auto"),
                         cache.make_key("https://youtube.com/watch?v=abc&list=PL1", "auto"))

    def test_provider_cooldown_only_applies_to_repeated_auth_or_rate_failures(self):
        providers.record("test", EngineError("needs session", code="SOURCE_AUTH_REQUIRED"))
        with self.assertRaises(EngineError) as ctx:
            providers.check("test")
        self.assertEqual(ctx.exception.code, "SOURCE_AUTH_REQUIRED")
        providers.healthy("test")
        providers.check("test")
        providers.record("test", EngineError("missing song", code="SOURCE_UNAVAILABLE"))
        providers.check("test")

    def test_cleanup_handles_random_temp_names_and_respects_active_jobs(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            active = root / "job_active123"
            stale = root / "music_choice_abcd123"
            protected = root / "bot-api"
            for directory in (active, stale, protected):
                directory.mkdir()
                os.utime(directory, (0, 0))
            jobs._active_directories.add(active)
            try:
                self.assertEqual(limits.cleanup_stale_dirs(root, max_age_seconds=1), 1)
                self.assertTrue(active.exists())
                self.assertTrue(protected.exists())
                self.assertFalse(stale.exists())
            finally:
                jobs._active_directories.discard(active)


class HealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_poll_success_and_terminal_auth_failure_are_distinguished(self):
        from aiogram.exceptions import TelegramUnauthorizedError
        from aiogram.methods import GetUpdates
        method = GetUpdates()
        with patch.object(health, "state", health.State()):
            middleware = health.PollingHealth()
            await middleware(AsyncMock(return_value=[]), MagicMock(), method)
            self.assertTrue(health.snapshot()["ok"])
            with self.assertRaises(TelegramUnauthorizedError):
                await middleware(AsyncMock(side_effect=TelegramUnauthorizedError(method=method, message="Unauthorized")),
                                 MagicMock(), method)
            self.assertFalse(health.snapshot()["ok"])
            self.assertTrue(health.state.auth_failed)

    async def test_stale_heartbeat_is_not_healthy(self):
        from scripts import healthcheck
        with TemporaryDirectory() as tmp, patch.object(healthcheck, "settings", replace(healthcheck.settings, data_dir=Path(tmp))):
            (Path(tmp) / "health.json").write_text(json.dumps({"ok": True, "checked_at": time.time() - 30,
                                                               "last_poll_age_seconds": 2}))
            self.assertFalse(healthcheck.check()["ok"])


class QuietUiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        ui._messages.clear()
        ui._renders.clear()

    async def test_progress_updates_stay_one_icon_and_skip_duplicate_edits(self):
        message = SimpleNamespace(chat=SimpleNamespace(id=75), message_id=900, edit_text=AsyncMock())
        await download.edit_status(message, "Navbatdasiz — 1-o‘rin.")
        await download.edit_status(message, "Video siqilmoqda…")
        message.edit_text.assert_awaited_once_with("⏳", reply_markup=None)

    async def test_repeated_button_uses_one_unquoted_status_message(self):
        status = SimpleNamespace(chat=SimpleNamespace(id=75), message_id=901, edit_text=AsyncMock())
        menu = SimpleNamespace(chat=status.chat, message_id=900, answer=AsyncMock(return_value=status))
        first = await ui.pending(menu, 1)
        second = await ui.pending(menu, 1)
        third = await ui.pending(status, 1)
        self.assertIs(first, second)
        self.assertIs(first, third)
        menu.answer.assert_awaited_once()
        self.assertEqual(menu.answer.await_args.args[0], "⏳")

    async def test_technical_source_error_is_only_in_logs(self):
        status = SimpleNamespace(chat=SimpleNamespace(id=75), message_id=901, edit_text=AsyncMock())
        await recognize._error(status, ytdlp.YouTubeAuthenticationRequired("YouTube internal session failure"), "menu")
        status.edit_text.assert_awaited_once_with("Yuklab bo‘lmadi.", reply_markup=None)

    async def test_proxy_route_is_scoped_to_youtube_and_offline_route_fails_fast(self):
        cfg = replace(ytdlp.settings, ytdlp_youtube_proxy="socks5h://127.0.0.1:18765")
        with patch.object(ytdlp, "settings", cfg):
            self.assertIn("--proxy", ytdlp._base_cmd(source="https://youtube.com/watch?v=abc"))
            self.assertNotIn("--proxy", ytdlp._base_cmd(source="https://soundcloud.com/user/track"))
            with patch.object(asyncio, "open_connection", side_effect=OSError()):
                with self.assertRaises(EngineError) as ctx:
                    await ytdlp.check_youtube_route("https://youtube.com/watch?v=abc")
                self.assertEqual(ctx.exception.code, "SOURCE_ROUTE_UNAVAILABLE")
                await ytdlp.check_youtube_route("scsearch")
