"""Tests that run the real tools (ffmpeg, yt-dlp, aria2c) against a local media server.

They are skipped automatically where a tool is not installed.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import socketserver
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch


from bot.config import settings
from core import netguard
from engines import postprocess, proc, ytdlp
from tests.helpers import HAVE_FFMPEG, use_settings

BIG = 300 * 1024 * 1024
SMALL_BYTES = b"\0" * 65536
PNG_BYTES = b""  # filled lazily (needs ffmpeg)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    png: bytes = b""

    def log_message(self, *args) -> None:  # noqa: ANN002
        pass

    def _head(self, length: int | None, ctype: str = "video/mp4", chunked: bool = False) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        else:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def do_HEAD(self) -> None:  # noqa: N802
        if self.path.startswith("/small"):
            self._head(len(SMALL_BYTES))
        else:
            self._head(BIG, chunked=self.path.startswith("/slow-chunked"))

    def do_GET(self) -> None:  # noqa: N802
        try:
            if self.path.startswith("/redirect"):
                self.send_response(302)
                self.send_header("Location", "/thumb.png")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path.startswith("/thumb.png"):
                self._head(len(self.png), "image/png")
                self.wfile.write(self.png)
            elif self.path.startswith("/small"):
                self._head(len(SMALL_BYTES))
                self.wfile.write(SMALL_BYTES)
            else:  # slow, practically endless download
                chunked = self.path.startswith("/slow-chunked")
                self._head(BIG, chunked=chunked)
                sent, chunk = 0, b"\0" * 65536
                while sent < BIG:
                    if chunked:
                        self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                    else:
                        self.wfile.write(chunk)
                    sent += len(chunk)
                    time.sleep(0.01)
        except (BrokenPipeError, ConnectionResetError):
            pass


class _Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address) -> None:  # noqa: ANN001
        pass  # clients abort slow downloads on purpose; that is not an error here


def _running(*needles: str) -> list[str]:
    out = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True).stdout.splitlines()
    me = str(os.getpid())
    return [
        line.strip() for line in out
        if any(needle in line for needle in needles)
        and line.split()[0] != me and "ps -eo" not in line and "<defunct>" not in line
    ]


def _ffmpeg(*args: str) -> None:
    subprocess.run([settings.ffmpeg, "-v", "error", "-y", *args], check=True)


def _probe(path: Path) -> list[str]:
    out = subprocess.run(
        [settings.ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=codec_name,width,height", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return out.split(",")


class LocalServerCase(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._srv = _Server(("127.0.0.1", 0), _Handler)
        cls.base = f"http://127.0.0.1:{cls._srv.server_address[1]}"
        threading.Thread(target=cls._srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._srv.shutdown()
        cls._srv.server_close()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    async def asyncTearDown(self) -> None:
        from uploader import close_shared_session
        await close_shared_session()


class YtdlpIntegrationTests(LocalServerCase):
    """The real yt-dlp (and aria2c, if installed) with every new flag."""

    async def test_download_works_with_limits_filter_and_option_terminator(self) -> None:
        with use_settings(self.dir):
            path, job = await ytdlp.download(f"{self.base}/small.mp4", self.dir / "job")
        self.assertEqual(path.stat().st_size, len(SMALL_BYTES))
        self.assertEqual(job.extractor, "Generic")

    async def test_duration_filter_rejection_becomes_a_clear_limit_error(self) -> None:
        with use_settings(self.dir), patch.object(ytdlp, "_match_filter", return_value="duration<30"):
            with self.assertRaises(ytdlp.DownloadLimitError) as ctx:
                await ytdlp.download(f"{self.base}/small.mp4", self.dir / "job")
        self.assertIn("juda uzun", str(ctx.exception))

    async def test_size_limit_stops_the_download_and_kills_every_helper(self) -> None:
        for path in ("/slow.mp4", "/slow-chunked.mp4"):  # known and unknown length
            with self.subTest(path=path), use_settings(self.dir, max_download_mb=20):
                with self.assertRaises(ytdlp.DownloadLimitError):
                    await ytdlp.download(f"{self.base}{path}", self.dir / f"job{path[1:5]}")
                await asyncio.sleep(0.3)
                self.assertEqual(_running("yt_dlp", "aria2c"), [])

    async def test_timeout_leaves_no_process_behind(self) -> None:
        with use_settings(self.dir), patch.object(ytdlp, "DOWNLOAD_TIMEOUT", 3):
            with self.assertRaises(ytdlp.DownloadError):
                await ytdlp.download(f"{self.base}/slow.mp4", self.dir / "job")
        await asyncio.sleep(0.3)
        self.assertEqual(_running("yt_dlp", "aria2c"), [])

    @unittest.skipUnless(shutil.which("aria2c"), "aria2c is not installed")
    async def test_cancelling_a_real_aria2c_download_stops_everything_at_once(self) -> None:
        with use_settings(self.dir):
            self.assertTrue(ytdlp._aria2c_available())
            task = asyncio.create_task(ytdlp.download(f"{self.base}/slow.mp4", self.dir / "job"))
            for _ in range(80):  # wait until aria2c really is downloading
                await asyncio.sleep(0.25)
                if _running("aria2c"):
                    break
            self.assertTrue(_running("aria2c"), "aria2c never started - the test would prove nothing")
            started = time.perf_counter()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertLess(time.perf_counter() - started, 3, "cancel must not wait for aria2c")
            await asyncio.sleep(0.3)
            self.assertEqual(_running("yt_dlp", "aria2c"), [], "aria2c survived the cancel")


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe are not installed")
class FfmpegTests(LocalServerCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._src = tempfile.TemporaryDirectory()
        cls.src = Path(cls._src.name)
        for name, size in (("land.mp4", "1280x720"), ("port.mp4", "720x1280")):
            _ffmpeg(
                "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=25,noise=alls=30:allf=t",
                "-f", "lavfi", "-i", "sine=frequency=440", "-t", "4", "-c:v", "libx264", "-crf", "20",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(cls.src / name),
            )
        _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=800x600", "-frames:v", "1", str(cls.src / "t.png"))
        _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=1280x720", "-frames:v", "1", "-q:v", "1",
                str(cls.src / "t.jpg"))
        _Handler.png = (cls.src / "t.png").read_bytes()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._src.cleanup()
        super().tearDownClass()

    async def test_tight_budgets_shrink_the_picture_instead_of_blocking_it(self) -> None:
        # 400 KB over 4 s leaves ~650 kbit/s of video: the ladder allows 480 px on the short side.
        target = 400 * 1024
        for name, expected in (("land.mp4", ["h264", "854", "480"]), ("port.mp4", ["h264", "480", "854"])):
            with self.subTest(source=name):
                out = await postprocess.compress_to_limit(self.src / name, target, duration=4)
                self.assertLessEqual(out.stat().st_size, target)
                codec, width, height = _probe(out)
                self.assertEqual(codec, "h264")
                self.assertLessEqual(min(int(width), int(height)), 480)
                # A retry may select a smaller ladder step. Preserve the source aspect.
                self.assertAlmostEqual(int(width) / int(height), int(expected[1]) / int(expected[2]), delta=0.01)
                out.unlink()

    async def test_a_hopeless_target_is_refused_instantly(self) -> None:
        started = time.perf_counter()
        with self.assertRaises(RuntimeError) as ctx:
            await postprocess.compress_to_limit(self.src / "land.mp4", 20 * 1024, duration=3 * 3600)
        self.assertLess(time.perf_counter() - started, 1)
        self.assertIn("juda uzun", str(ctx.exception))

    async def test_remux_and_circle(self) -> None:
        mkv = self.dir / "clip.mkv"
        _ffmpeg("-i", str(self.src / "land.mp4"), "-t", "2", "-c", "copy", str(mkv))
        remuxed = await postprocess.remux_to_mp4(mkv)
        self.assertEqual((remuxed.suffix, _probe(remuxed)[0]), (".mp4", "h264"))

        circle = await postprocess.convert_to_circle(self.src / "land.mp4", max_sec=2)
        assert circle is not None
        self.assertEqual(_probe(circle)[1:], ["384", "384"])
        self.assertLessEqual(await postprocess.probe_duration(circle) or 99, 2.2)

    async def test_any_image_becomes_a_telegram_valid_thumbnail(self) -> None:
        from uploader import _is_valid_thumbnail

        for name in ("t.png", "t.jpg"):
            with self.subTest(image=name):
                jpeg = await postprocess.thumbnail_to_jpeg((self.src / name).read_bytes())
                assert jpeg is not None
                self.assertTrue(_is_valid_thumbnail(jpeg))
        with self.assertLogs("engines.postprocess", "WARNING"):
            self.assertIsNone(await postprocess.thumbnail_to_jpeg(b"definitely not an image"))

    async def test_cancelling_an_encode_kills_ffmpeg(self) -> None:
        marker = "testsrc2=size=1920x1080:rate=30"
        cmd = [settings.ffmpeg, "-v", "error", "-f", "lavfi", "-i", marker,
               "-t", "900", "-c:v", "libx264", "-preset", "slow", "-f", "null", "-"]
        task = asyncio.create_task(postprocess._run(cmd, timeout=120))
        await asyncio.sleep(1.5)
        self.assertTrue(_running(marker))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.3)
        self.assertEqual(_running(marker), [], "ffmpeg kept running after the cancel")

    async def test_thumbnail_download_converts_follows_redirects_and_respects_the_guard(self) -> None:
        from uploader import _is_valid_thumbnail, fetch_thumbnail

        with use_settings(self.dir, block_private_urls=False):
            for path in ("/thumb.png", "/redirect"):
                with self.subTest(path=path):
                    thumb = await fetch_thumbnail(f"{self.base}{path}")
                    assert thumb is not None
                    self.assertTrue(_is_valid_thumbnail(thumb.data))

        with use_settings(self.dir):  # guard on: the server lives on 127.0.0.1
            self.assertIsNone(await fetch_thumbnail(f"{self.base}/thumb.png"))

        # a public-looking first hop that redirects to an internal address must be stopped
        with use_settings(self.dir):
            with patch.object(
                netguard, "ensure_public_url",
                side_effect=[None, netguard.UnsafeURLError("internal redirect target")],
            ):
                self.assertIsNone(await fetch_thumbnail(f"{self.base}/redirect"))


class ProcessGroupRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_dir_size_ignores_symlinks_and_missing_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.bin").write_bytes(b"x" * 10)
            (root / "sub").mkdir()
            (root / "sub" / "b.bin").write_bytes(b"x" * 5)
            (root / "link").symlink_to(root / "a.bin")
            self.assertEqual(proc.dir_size(root), 15)
            self.assertEqual(proc.dir_size(root / "nope"), 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
