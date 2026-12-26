"""A router request's body, read up to a size limit and parsed as JSON, for every module
that serves the router's routes."""

from __future__ import annotations

import json
from typing import Any

from starlette.requests import Request

from server.router.limits import MAX_BODY_BYTES

# The digits of the longest Content-Length read as a number: one of more is past any limit.
_SIZE_DIGITS = 19


async def bounded(request: Request, limit: int = MAX_BODY_BYTES) -> bytes | None:
    """The request body, or None past `limit` bytes (refused without reading it all). A
    Content-Length that is not ASCII digits, or has more of them than a size holds, is
    past it."""
    size = request.headers.get("content-length")
    if size is not None and (
        not (size.isascii() and size.isdigit()) or len(size) > _SIZE_DIGITS or int(size) > limit
    ):
        return None
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > limit:
            return None
    return raw


def parsed(raw: bytes | None) -> Any:
    """`raw` as JSON, or None when it is absent or not JSON."""
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):  # not JSON, or nested past the parser's depth
        return None


async def json_body(request: Request) -> Any:
    """The request body as JSON, or None past `MAX_BODY_BYTES` or when it is not JSON."""
    return parsed(await bounded(request))
