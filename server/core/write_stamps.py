"""loom.namespace_write_stamps — when a namespace last received ClickHouse rows, on the
Postgres clock every replica shares.

Under the Postgres authority each namespace has one stamp row, only ever raised. The
transaction that clears a searched delivery raises it before its commit, as does a
transaction that holds a direct write (a ClickHouse insert no delivery publishes); a
direct write outside any transaction raises it in a transaction of its own before the
write returns. A search reads it to tell whether its legs must read sequentially.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from server.core.namespace_write_marks import ORG_WIDE, PLANE_BY_TABLE

TABLE = "loom.namespace_write_stamps"

# Every row of these is a direct write. A loom.memory row is a delivery's publication,
# and a loom.memory_embeddings row is one too, but for the shared mirror (`direct_pairs`).
DIRECT_TABLES = frozenset(PLANE_BY_TABLE) - {"loom.memory"}
EMBEDDINGS = "loom.memory_embeddings"

# Sorted and raised in one statement, so stamp row locks are taken in byte order (the
# columns are COLLATE "C"). statement_timestamp(), not now(): the transaction's start
# may come before ClickHouse acknowledged the rows.
RAISE_SQL = (
    f"INSERT INTO {TABLE} AS s (org, namespace, stamp) "
    "SELECT k.org, k.namespace, statement_timestamp() "
    "FROM unnest($1::text[], $2::text[]) AS k(org, namespace) "
    "ORDER BY k.org, k.namespace "
    "ON CONFLICT (org, namespace) DO UPDATE SET stamp = GREATEST(s.stamp, EXCLUDED.stamp)"
)

Pair = tuple[str, str]


class Noted:
    """The stamps of one open `pg.transaction()` block, raised once before its commit."""

    def __init__(self) -> None:
        self.pairs: set[Pair] = set()
        self.open = True


_noted: ContextVar[Noted | None] = ContextVar("write_stamps_noted", default=None)


def _valid(pairs: Iterable[Pair]) -> list[Pair]:
    return sorted({(org, ns) for org, ns in pairs if org and ns and ns != ORG_WIDE})


async def raise_stamps(conn: Any, pairs: Iterable[Pair]) -> None:
    """Raise the stamp of each (org, namespace) to the statement's time, on `conn`."""
    keys = _valid(pairs)
    if keys:
        await conn.execute(RAISE_SQL, [k[0] for k in keys], [k[1] for k in keys])


def direct_pairs(table: str, rows: Sequence[Mapping[str, Any]]) -> set[Pair]:
    """The (org, namespace) pairs a direct write into `table` stamps."""
    if table == EMBEDDINGS:
        rows = [r for r in rows if r.get("scope") == "shared"]
    elif table not in DIRECT_TABLES:
        return set()
    return {(str(r.get("org") or ""), str(r.get("namespace") or "")) for r in rows}


@contextmanager
def collecting() -> Iterator[Noted]:
    """Open the stamp set of a `pg.transaction()` block for its body."""
    noted = Noted()
    token = _noted.set(noted)
    try:
        yield noted
    finally:
        noted.open = False
        _noted.reset(token)


def note(pairs: Iterable[Pair]) -> bool:
    """Add pairs to the innermost open block's set. False when there is none, or its set
    was already raised (a task that outlived its block)."""
    noted = _noted.get()
    if noted is None or not noted.open:
        return False
    noted.pairs.update(pairs)
    return True


async def raise_noted(conn: Any, noted: Noted) -> None:
    """Close the block's set and raise it on the block's connection."""
    noted.open = False
    await raise_stamps(conn, noted.pairs)


async def stamp_direct(table: str, rows: Sequence[Mapping[str, Any]]) -> None:
    """After a direct write returned: note its stamps into the open block, which raises
    them before its commit, else raise them now in a transaction of their own."""
    from server.core import pg

    if not pg.enabled():
        return
    pairs = direct_pairs(table, rows)
    if not _valid(pairs) or note(pairs):
        return
    async with pg.transaction():
        note(pairs)  # raised as every block's are, before the commit
