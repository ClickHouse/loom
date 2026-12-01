"""A cell's identity bounds, importable without loading server configuration."""

from __future__ import annotations

import re
from typing import Any

# A cell's name: compared exactly, unique in the directory, and the middle field
# of the cell's SCIM tokens, so it holds no `_`.
NAME = re.compile(r"[a-z0-9-]{1,32}")
# The most UTF-8 bytes in a cell's deployment id (a uuid4, checked at registration)
# and in a bot's name.
IDENTITY_BYTES = 64


def is_text(value: Any, maximum: int, *, empty: bool = False, controls: bool = False) -> bool:
    """Whether `value` is UTF-8 text of at most `maximum` bytes, not empty unless
    `empty`, with no NUL and, unless `controls`, no other control character."""
    if type(value) is not str:
        return False
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:  # a lone surrogate
        return False
    if (not empty and not value) or size > maximum or "\0" in value:
        return False
    return controls or not any(ord(char) < 32 or ord(char) == 127 for char in value)
