"""Reject local-network targets before passing user links to generic extractors."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

from engines.base import EngineError


async def validate(url: str) -> None:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
            raise ValueError
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if port not in {80, 443}:
            raise ValueError
    except ValueError as exc:
        raise EngineError("To‘g‘ri http yoki https havola yuboring.", code="INVALID_URL") from exc
    try:
        addresses = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM,
        ), timeout=5)
    except (OSError, asyncio.TimeoutError) as exc:
        raise EngineError("Havola manzili topilmadi. Havolani tekshirib yuboring.", code="SOURCE_UNAVAILABLE") from exc
    if not addresses or any(not ipaddress.ip_address(address[4][0].split("%")[0]).is_global for address in addresses):
        raise EngineError("Bu manzilga havola orqali kirish mumkin emas.", code="INVALID_URL")
