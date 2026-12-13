"""A Postgres head as its readers serve it (storage-authority.md, "The tables").

`loom.memory_current` keeps each head's identity, id, version and content hash in typed
columns beside `row`, the `loom.memory` row it serves. Every head reader lays the columns
over the row (`head_row`), so it serves the same row whether `row` repeats them or not.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# The typed columns of `loom.memory_current` that are also `loom.memory` fields.
HEAD_COLUMNS = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "memory_key",
    "memory_id",
    "version",
    "content_sha256",
)


def head_row(head: Mapping[str, Any]) -> dict[str, Any]:
    """The stored row of `head` (a read of `HEAD_COLUMNS` and `row`) with those columns laid
    over it, the id as text, as a row stores it."""
    row = dict(head["row"])
    row.update({col: head[col] for col in HEAD_COLUMNS})
    row["memory_id"] = str(row["memory_id"])
    return row
