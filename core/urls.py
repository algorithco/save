"""Translate public URL validation failures into stable engine errors."""
from core.netguard import ensure_public_url, UnsafeURLError, HostNotFoundError
from engines.base import EngineError


async def validate(url: str) -> None:
    try:
        await ensure_public_url(url)
    except HostNotFoundError as exc:
        raise EngineError(exc.user_message, code="SOURCE_UNAVAILABLE") from exc
    except UnsafeURLError as exc:
        raise EngineError(exc.user_message, code="INVALID_URL") from exc
