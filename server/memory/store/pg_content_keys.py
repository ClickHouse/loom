"""The content keys a commit seals memory rows under, and the memory tables the boot seals
(storage-authority.md, "Content keys").

A commit makes each memory's key in Postgres (`server/core/content_keys.py`) after it holds
the memories' head locks, and stores its heads and revisions sealed under it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from server.core.seal import KeyRef, Plain, row_sealed_sql
from server.memory.domain.content_keys import seal_row


def key_ref(row: Any) -> KeyRef:
    """The key of a memory row: its org, namespace and memory_id."""
    return (str(row["org"]), str(row["namespace"]), UUID(str(row["memory_id"])))


def sealed_rows(
    stored: Sequence[Any], rows: Sequence[dict[str, Any]], keys: dict[KeyRef, bytes]
) -> list[dict[str, Any]]:
    """Each of `rows` (the sparse form of `stored[i]`) sealed under its memory's key."""
    return [seal_row(row, keys[key_ref(s)]) for s, row in zip(stored, rows, strict=True)]


# The memory tables the boot seals, in key order as a commit locks them.
HEADS = Plain(
    "memory_current",
    tuple(
        (c, "text") for c in ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
    ),
    "row",
    row_sealed_sql("row"),
    key_ref,
    seal_row,
    extra=("memory_id",),
)
# Only the revisions whose payload is kept.
REVISIONS = Plain(
    "memory_revisions",
    (("org", "text"), ("namespace", "text"), ("seq", "bigint")),
    "row",
    row_sealed_sql("row"),
    key_ref,
    seal_row,
    extra=("memory_id",),
)
