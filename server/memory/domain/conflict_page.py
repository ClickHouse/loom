"""Where a `conflicts.list` page ends within its version: the `row_cursor` it answers.

The listing is ordered by version, newest first, then by the rest of `loom.memory`'s sort
key after `org` (`ROW_ORDER`), which names one row of the table as read with `FINAL`: the
namespace the row is stored in (a namespace's own before its derived shadow), the writer's
agent, user and session, and the key. Rows of one batch write share a version, so the
version alone cannot say where a page cut inside it ends; the next page starts after the
row named by the version and this position. The position is that of the last row the page
located, one the caller's label and read scope admitted, as base64 of its JSON."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from typing import Any

from server.core.errors import ValidationError

# The columns after the version that order a page's rows, as the statement sorts them.
ROW_ORDER = ("namespace", "agent", "user_id", "session_id", "memory_key")


def row_cursor(row: Mapping[str, Any]) -> str:
    """The position of `row` within its version."""
    position = json.dumps(
        [str(row[c]) for c in ROW_ORDER], separators=(",", ":"), ensure_ascii=False
    )
    return base64.urlsafe_b64encode(position.encode()).decode("ascii")


def row_position(cursor: str) -> tuple[str, ...]:
    """The position `row_cursor` wrote, one value per `ROW_ORDER` column. Any other text is
    the caller's error: `ValidationError` (422)."""
    try:
        position = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
    except ValueError:
        position = None
    if not (
        isinstance(position, list)
        and len(position) == len(ROW_ORDER)
        and all(isinstance(v, str) for v in position)
    ):
        raise ValidationError("row_cursor is not one conflicts.list answered")
    return tuple(position)
