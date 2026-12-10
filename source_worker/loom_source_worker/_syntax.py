"""Exact spelling checks shared by the worker's configuration and backends."""

from __future__ import annotations

import re

import httpx

# Tokens are visible ASCII, so this is also their length in bytes.
MAX_TOKEN_CHARS = 8192
# Bytes of one resource identity and of each metadata string returned with a document.
MAX_METADATA_BYTES = 2048
# Bytes of one paging cursor, sent or returned.
MAX_CURSOR_BYTES = 2048
# Unicode category Cc: the C0 controls, DEL and the C1 controls.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def has_cc_control(value: str) -> bool:
    """Whether value holds a character of Unicode category Cc: C0, DEL or C1."""
    return _CONTROL.search(value) is not None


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
