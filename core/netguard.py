"""Outbound URL validation - protects the bot (and its network) from SSRF.

The bot fetches whatever link a stranger sends it (through yt-dlp, gallery-dl and a
thumbnail downloader).  Without a guard, "send me http://127.0.0.1:8082/..." or
"http://169.254.169.254/latest/meta-data/" turns the bot into a proxy for the host's
own network.  This module:

* rejects non-http(s) URLs, URLs with embedded credentials and well-known internal
  host names;
* resolves the host and rejects it unless **every** address is publicly routable
  (loopback, private, link-local, CGNAT, multicast, reserved, IPv4-mapped / NAT64 /
  6to4 / Teredo wrappers of those, ... are all refused);
* provides :class:`SafeResolver`, an aiohttp resolver that enforces the same policy
  at *connection* time, so DNS rebinding cannot slip a private address in between the
  check and the request.

Limits (be honest): yt-dlp and gallery-dl do their own networking, so a hostile site
that redirects *from* a public address *to* an internal one, or rebinds its DNS inside
yt-dlp, can still bypass the pre-flight check.  For a hard guarantee also block the
container's egress to private ranges - see the "Security" section of the README.

Set ``BLOCK_PRIVATE_URLS=false`` to disable the guard (e.g. for local testing).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from urllib.parse import urlsplit

from aiohttp import ThreadedResolver
from aiohttp.abc import AbstractResolver, ResolveResult

from bot.config import settings

log = logging.getLogger(__name__)

DNS_TIMEOUT = 5.0

_BLOCKED_NAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata",
    "instance-data",
})
_BLOCKED_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".intranet",
    ".lan",
    ".home",
    ".home.arpa",
    ".corp",
    ".private",
)
# 0000::/8 is reserved by IANA and also contains the deprecated IPv4-compatible form
# "::a.b.c.d"; the stdlib does not flag every address in it.
_RESERVED_V6 = ipaddress.ip_network("::/8")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class UnsafeURLError(ValueError):
    """The URL points somewhere the bot must never fetch from."""

    user_message = "🚫 Bu havola xavfsizlik sababli qabul qilinmaydi."


class HostNotFoundError(UnsafeURLError):
    """The host name does not resolve."""

    user_message = "❌ Sayt topilmadi. Havolani tekshirib ko‘ring."


def is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True only for globally routable unicast addresses."""
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped
        if mapped is not None:
            return is_public_ip(mapped)
        if ip.sixtofour is not None and not is_public_ip(ip.sixtofour):
            return False
        if ip.teredo is not None and not all(is_public_ip(part) for part in ip.teredo):
            return False
        if ip in _NAT64 and not is_public_ip(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)):
            return False
        if ip in _RESERVED_V6:
            return False
    return ip.is_global and not ip.is_multicast


def _parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _check_host_name(host: str) -> None:
    if host in _BLOCKED_NAMES or host.endswith(_BLOCKED_SUFFIXES):
        raise UnsafeURLError(f"blocked host name: {host}")


async def ensure_public_url(url: str) -> None:
    """Raise :class:`UnsafeURLError` unless *url* may be fetched.

    Cheap enough to call for every request (one DNS lookup, usually cached by the OS).
    """
    if not settings.block_private_urls:
        return

    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UnsafeURLError("malformed URL") from exc

    if parts.scheme.lower() not in {"http", "https"}:
        raise UnsafeURLError("only http(s) URLs are allowed")
    if parts.username is not None or parts.password is not None:
        raise UnsafeURLError("URLs with embedded credentials are not allowed")

    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise UnsafeURLError("URL has no host")
    _check_host_name(host)

    literal = _parse_ip(host)
    if literal is not None:
        if not is_public_ip(literal):
            raise UnsafeURLError(f"non-public address: {host}")
        return

    # Not a canonical IP literal.  Legacy spellings ("2130706433", "0x7f.1", "127.1") are
    # understood by the system resolver, so they are caught by the address check below.
    default_port = 443 if parts.scheme.lower() == "https" else 80
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, port or default_port, type=socket.SOCK_STREAM),
            DNS_TIMEOUT,
        )
    except (OSError, TimeoutError) as exc:
        raise HostNotFoundError(f"cannot resolve {host}") from exc
    if not infos:
        raise HostNotFoundError(f"cannot resolve {host}")

    for info in infos:
        address = _parse_ip(str(info[4][0]).split("%", 1)[0])
        if address is None or not is_public_ip(address):
            raise UnsafeURLError(f"{host} resolves to a non-public address")


class SafeResolver(AbstractResolver):
    """aiohttp resolver that refuses non-public addresses when the connection is made.

    aiohttp skips resolvers for IP-literal URLs, so callers must still run
    :func:`ensure_public_url` on every URL (including redirect targets).
    """

    def __init__(self) -> None:
        self._inner = ThreadedResolver()

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_INET,
    ) -> list[ResolveResult]:
        results = await self._inner.resolve(host, port, family)
        if not settings.block_private_urls:
            return results
        for result in results:
            address = _parse_ip(str(result["host"]).split("%", 1)[0])
            if address is None or not is_public_ip(address):
                log.warning("blocked connection to %s -> %s", host, result["host"])
                raise OSError(f"{host} resolves to a non-public address")
        return results

    async def close(self) -> None:
        await self._inner.close()
