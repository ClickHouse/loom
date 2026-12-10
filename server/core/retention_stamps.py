"""The retention stamps every row of a table under namespace retention carries.

A row of these tables stores the retention its namespace set (`retention_days`,
`warm_days`) and its org's default (`org_retention_days`) at the moment it was written,
so a table TTL can read the row's own value instead of naming every namespace.
`ch.insert` calls the stamper `server/wiring.py` registers before each batch into one of
these tables; the stamper overwrites the three columns from each row's own
(org, namespace), so a row copied from another scope carries its target's values. Core
never reads the namespace directory itself: identity fills the seam.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from server.core.ch_names import logical, split_table

STAMPED_TABLES: frozenset[str] = frozenset(
    {
        "loom.agent_events",
        "loom.agent_events_private",
        "loom.memory",
        "loom.memory_versions",
        "loom.memory_embeddings",
        "loom.memory_vectors",
        "loom.conversations",
        "loom.chunks",
        "loom.documents",
    }
)

STAMP_COLUMNS: tuple[str, ...] = ("retention_days", "org_retention_days", "warm_days")

# What a retention change time (`loom.namespaces.retention_changed_at`) reads before any.
EPOCH = datetime(1970, 1, 1)

# (client, table, rows): sets STAMP_COLUMNS on every row, or raises.
RowStamper = Callable[[Any, str, list[dict[str, Any]]], Awaitable[None]]

_stamper: RowStamper | None = None


def set_row_stamper(fn: RowStamper) -> None:
    global _stamper
    _stamper = fn


def stamped(table: str) -> bool:
    db, name = split_table(table)
    return f"{logical(db)}.{name}" in STAMPED_TABLES


async def stamp_rows(ch: Any, table: str, rows: list[dict[str, Any]]) -> None:
    """Stamp `rows` bound for `table`; nothing for a table outside STAMPED_TABLES.
    Raises when no stamper is registered: a row stamped 0 would follow the table
    default, which can delete it sooner than its namespace asked."""
    if not rows or not stamped(table):
        return
    if _stamper is None:
        raise RuntimeError(f"{table}: no retention stamper is registered (server.wiring.wire)")
    await _stamper(ch, table, rows)


__all__ = ["EPOCH", "STAMPED_TABLES", "STAMP_COLUMNS", "set_row_stamper", "stamp_rows", "stamped"]
