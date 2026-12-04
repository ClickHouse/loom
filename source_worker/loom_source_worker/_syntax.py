"""Exact spelling checks shared by the worker's configuration and backends."""

from __future__ import annotations

import httpx

# Tokens are visible ASCII, so this is also their length in bytes.
MAX_TOKEN_CHARS = 8192
# Bytes of one resource identity and of each metadata string returned with a document.
MAX_METADATA_BYTES = 2048


def visible_ascii(value: str, maximum: int) -> bool:
    return 0 < len(value) <= maximum and all(33 <= ord(char) <= 126 for char in value)


def https_origin(value: str) -> bool:
    """Whether value is written exactly as an `https://host[:port]` origin."""
    if not visible_ascii(value, 2048) or any(char in value for char in "%\\?#@"):
        return False
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        return False
    return (
        url.scheme == "https"
        and bool(url.host)
        and (url.port is None or 1 <= url.port <= 65_535)
        and url.raw_path == b"/"
        and str(url).removesuffix("/") == value
    )
