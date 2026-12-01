"""Regression coverage ported from save-fixed for network and process safety."""
import asyncio
import os
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from core import netguard
from engines import proc
from tests.helpers import use_settings


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[-1].split()[0] != "Z"  # zombies are dead
    except (ProcessLookupError, FileNotFoundError):
        return False

class ProcSupervisorTests(unittest.IsolatedAsyncioTestCase):
    """engines.proc: every child runs in its own group and dies with its job."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def _spawned_pid(self, pidfile: Path) -> int:
        pid = int(pidfile.read_text())

        def _kill() -> None:
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass

        self.addCleanup(_kill)
        return pid

    async def test_timeout_kills_the_whole_group(self) -> None:
        pidfile = self.dir / "child.pid"
        with self.assertRaises(proc.ProcessTimeout):
            await proc.run_process(
                ["sh", "-c", f"sleep 301 & echo $! > {pidfile}; wait"], timeout=1
            )
        await asyncio.sleep(0.2)
        self.assertFalse(_alive(self._spawned_pid(pidfile)), "grandchild survived the timeout")

    async def test_cancel_kills_the_whole_group(self) -> None:
        pidfile = self.dir / "child.pid"
        task = asyncio.create_task(
            proc.run_process(["sh", "-c", f"sleep 302 & echo $! > {pidfile}; wait"], timeout=60)
        )
        await asyncio.sleep(0.6)
        started = time.perf_counter()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertLess(time.perf_counter() - started, 3, "cancel must not wait for the child")
        await asyncio.sleep(0.2)
        self.assertFalse(_alive(self._spawned_pid(pidfile)), "grandchild survived the cancel")

    async def test_size_watchdog_stops_a_runaway_writer(self) -> None:
        watched = self.dir / "dl"
        watched.mkdir()
        with self.assertRaises(proc.ProcessLimitExceeded) as ctx:
            await proc.run_process(
                ["sh", "-c", f"dd if=/dev/zero of={watched}/big bs=1M count=400 2>/dev/null; sleep 20"],
                timeout=30,
                watch_dir=watched,
                max_bytes=20 * 1024 * 1024,
            )
        self.assertEqual(ctx.exception.reason, "size")

    async def test_stray_pipe_holder_does_not_hang_the_caller(self) -> None:
        pidfile = self.dir / "stray.pid"
        result = await proc.run_process(
            ["sh", "-c", f"(sleep 303 & echo $! > {pidfile}); echo hello"], timeout=30
        )
        self.assertEqual(result.stdout, b"hello\n")
        self.assertEqual(result.returncode, 0)
        await asyncio.sleep(0.2)
        self.assertFalse(_alive(self._spawned_pid(pidfile)), "stray descendant was not cleaned up")

    async def test_line_callback_errors_do_not_break_the_run(self) -> None:
        seen: list[str] = []

        async def callback(line: str) -> None:
            seen.append(line)
            raise RuntimeError("boom")

        result = await proc.run_process(
            ["sh", "-c", "echo a; echo b; echo err >&2"], on_line=callback, timeout=10
        )
        self.assertEqual(seen, ["a", "b"])
        self.assertEqual((result.returncode, result.stderr), (0, b"err\n"))

    async def test_capture_exit_code_and_stderr(self) -> None:
        result = await proc.run_process(["sh", "-c", "echo out; echo oops >&2; exit 3"], timeout=10)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (3, b"out\n", b"oops\n"))

    async def test_missing_binary_raises_file_not_found(self) -> None:
        with self.assertRaises(FileNotFoundError):
            await proc.run_process(["definitely-not-a-binary-xyz"], timeout=5)

class NetGuardTests(unittest.IsolatedAsyncioTestCase):
    BLOCKED = (
        "http://127.0.0.1:8082/", "http://[::1]/", "http://169.254.169.254/latest/meta-data/",
        "http://localhost/", "http://LOCALHOST.:8080/", "http://foo.internal/",
        "http://metadata.google.internal/", "http://2130706433/", "http://0x7f.0.0.1/",
        "http://127.1/", "http://017700000001/", "http://user:pass@example.com/",
        "http://evil@127.0.0.1/", "ftp://example.com/x", "file:///etc/passwd",
        "http://10.0.0.5/", "http://192.168.1.1", "http://172.16.0.9/",
        "http://[::ffff:127.0.0.1]/", "http://[64:ff9b::7f00:1]/", "http://[2002:7f00:1::1]/",
        "http://[::7f00:1]/", "http://0.0.0.0/", "http://100.64.0.1/", "http://[fe80::1]/",
        "http://[fc00::1]/", "http://224.0.0.1/", "http://", "http://example.com:99999/",
    )
    ALLOWED = (
        "http://8.8.8.8/", "https://1.1.1.1/x", "https://[2606:4700:4700::1111]/",
        "http://[::ffff:8.8.8.8]/",
    )

    async def test_hostile_urls_are_blocked(self) -> None:
        for url in self.BLOCKED:
            with self.subTest(url=url), self.assertRaises(netguard.UnsafeURLError):
                await netguard.ensure_public_url(url)

    async def test_public_addresses_are_allowed(self) -> None:
        for url in self.ALLOWED:
            with self.subTest(url=url):
                await netguard.ensure_public_url(url)

    async def _resolve(self, host: str, answers: list[str]) -> str:
        loop = asyncio.get_running_loop()

        async def fake_getaddrinfo(name, port, **kwargs):  # noqa: ANN001, ANN003
            if not answers:
                raise socket.gaierror("no such host")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in answers]

        with patch.object(loop, "getaddrinfo", fake_getaddrinfo):
            try:
                await netguard.ensure_public_url(f"https://{host}/video")
            except netguard.HostNotFoundError:
                return "not-found"
            except netguard.UnsafeURLError:
                return "blocked"
        return "allowed"

    async def test_hostnames_are_judged_by_what_they_resolve_to(self) -> None:
        self.assertEqual(await self._resolve("ok.example", ["93.184.216.34"]), "allowed")
        self.assertEqual(await self._resolve("rebind.example", ["10.0.0.7"]), "blocked")
        self.assertEqual(await self._resolve("mixed.example", ["93.184.216.34", "127.0.0.1"]), "blocked")
        self.assertEqual(await self._resolve("gone.example", []), "not-found")

    async def test_guard_can_be_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, use_settings(Path(tmp), block_private_urls=False):
            await netguard.ensure_public_url("http://127.0.0.1/")  # no exception

    async def test_resolver_refuses_private_addresses_at_connect_time(self) -> None:
        resolver = netguard.SafeResolver()
        try:
            for host in ("localhost", "127.0.0.1"):
                with (
                    self.subTest(host=host),
                    self.assertLogs("core.netguard", "WARNING"),
                    self.assertRaises(OSError),
                ):
                    await resolver.resolve(host, 80)
        finally:
            await resolver.close()

    def test_user_messages_are_uzbek_and_leak_nothing(self) -> None:
        self.assertIn("xavfsizlik", netguard.UnsafeURLError.user_message)
        self.assertIn("topilmadi", netguard.HostNotFoundError.user_message)
