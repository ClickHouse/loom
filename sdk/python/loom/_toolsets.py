"""A toolset value as the server's MCP listing names it (`server/operations/toolsets.py`),
held with the TypeScript SDK's copy to `sdk/testdata/toolset_vectors.json`."""

from __future__ import annotations

import re
from typing import Final

#: The longest toolset value a token mint takes; a union of every curated roster is shorter.
TOOLSET_MAX_CHARS: Final = 64


def canonical_toolset(value: str) -> str:
    """Lower-cased parts split on `+`, space or comma, de-duplicated in order, joined with
    `+` (`Coding context` is `coding+context`)."""
    parts = (part.strip() for part in re.split(r"[+ ,]+", value.lower()))
    return "+".join(dict.fromkeys(part for part in parts if part))
