"""The one-time steps `heads_copied:knowledge_sources`, `heads_copied:knowledge_source_push`
and `heads_copied:knowledge_mirrors` of the first boot under the Postgres authority
(`boot.MODE_STEPS`, `server/core/mode_steps.py`).

Under the Postgres authority the document-source registry, its push setup and its mirrors
are Postgres rows (`server/knowledge/store/pg_sources.py`, `pg_source_push.py`,
`pg_knowledge_mirrors.py`). Each step walks its ClickHouse table, none of them
partitioned, in key order (`boot_copies.walk`) and writes each key's newest row to
Postgres, retired sources and forgotten mirrors included: a retired name still holds its
source id, and a forgotten mirror its name, until the namespace's erasure. A row holding
text Postgres cannot store is left in ClickHouse and counted in the log. A copied mirror
keeps its ClickHouse version's time as its `written_at`, so a restore's replay does not
count it as written after an erasure.

Each step copies the rows of an unfinished erasure's scope too, an abandoned one's included:
a resumed saga's `pg_knowledge_sources.retire`, `pg_source_push.delete` and
`pg_knowledge_mirrors.forget` reach them in Postgres, so a copy that left them out would
free a name that saga has not retired yet. A step leaves out the rows of an org whose
deletion has passed its Postgres batches (`past_batches`, read once): the deletion would
delete no row copied now, and its count would find it.

None clears anything. Under the Postgres authority no request reads the copied rows
again; the erasure steps still retire, delete or forget them there, and a Postgres restore
to before a step passed copies them again, in `loom reconcile` (`copy_after_restore`) or at
the next boot.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from server.core import boot_copies, mode_steps, pg
from server.knowledge.store import pg_knowledge_mirrors, pg_source_push, pg_sources

log = logging.getLogger("loom.knowledge.sources_boot")

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# Reads the orgs whose open deletion has passed its Postgres batches
# (`server.erasure.store.org_deletions.past_batches`).
PastBatches = Callable[[], Awaitable[frozenset[str]]]


class Table(NamedTuple):
    name: str
    key: tuple[str, str, str]  # its sort key, all Strings
    columns: tuple[str, ...]  # what a step reads of each row


SOURCES = Table(
    "loom.knowledge_sources",
    ("org", "namespace", "name"),
    tuple(
        "toString(source_id) AS source_id" if c == "source_id" else c for c in pg_sources.COLUMNS
    ),
)
PUSH = Table(
    "loom.knowledge_source_push",
    ("org", "namespace", "source_id"),
    (*pg_source_push.COLUMNS, "source_class", "updated_at"),
)
MIRRORS = Table(
    "loom.knowledge_mirrors",
    ("org", "namespace", "mirror"),
    ("org", "namespace", "mirror", "deleted", "version"),
)


def _step(
    what: str,
    table: Table,
    storable: Callable[[dict[str, Any]], bool],
    copy: Callable[[Any, list[dict[str, Any]]], Awaitable[int]],
    ch: Any,
    past_batches: PastBatches,
) -> mode_steps.Step:
    deleting: frozenset[str] | None = None

    async def page(after: Any) -> mode_steps.Page:
        nonlocal deleting
        if deleting is None:
            deleting = await past_batches()
        rows, last = await boot_copies.walk(ch, table.name, table.key, table.columns, after)
        rows = [r for r in rows if r["org"] not in deleting]
        kept = [r for r in rows if storable(r)]
        if len(kept) < len(rows):
            log.warning(
                "%s copy: %d row(s) Postgres cannot store left in ClickHouse",
                what,
                len(rows) - len(kept),
            )

        async def insert(conn: Any) -> int:
            return await copy(conn, kept)

        return mode_steps.Page(insert, last)

    return mode_steps.Step(page)


def _texts(row: dict[str, Any], columns: Sequence[str]) -> bool:
    return not any(pg.unstorable(row[c]) for c in columns)


async def _copy_push(conn: Any, rows: list[dict[str, Any]]) -> int:
    return await pg_source_push.copy(conn, [(r, r["updated_at"]) for r in rows])


async def _copy_mirrors(conn: Any, rows: list[dict[str, Any]]) -> int:
    # A mirror's version is its write time in nanoseconds since the epoch.
    found = [
        (
            r["org"],
            r["namespace"],
            r["mirror"],
            bool(r["deleted"]),
            _EPOCH + timedelta(microseconds=int(r["version"]) // 1000),
        )
        for r in rows
    ]
    return await pg_knowledge_mirrors.copy(conn, found)


def sources_step(ch: Any, past_batches: PastBatches) -> mode_steps.Step:
    """`heads_copied:knowledge_sources`: each source name's newest registry row."""
    return _step(
        "document sources", SOURCES, pg_sources.storable, pg_sources.copy, ch, past_batches
    )


def push_step(ch: Any, past_batches: PastBatches) -> mode_steps.Step:
    """`heads_copied:knowledge_source_push`: each source's newest push setup."""
    columns = (*pg_source_push.COLUMNS, "source_class")
    return _step(
        "source push setups",
        PUSH,
        lambda r: _texts(r, columns),
        _copy_push,
        ch,
        past_batches,
    )


def mirrors_step(ch: Any, past_batches: PastBatches) -> mode_steps.Step:
    """`heads_copied:knowledge_mirrors`: each mirror's newest row, live or forgotten."""
    return _step(
        "mirrors",
        MIRRORS,
        lambda r: _texts(r, ("org", "namespace", "mirror")),
        _copy_mirrors,
        ch,
        past_batches,
    )


# The steps above by their names in `boot.MODE_STEPS`, in its order.
STEPS: dict[str, Callable[[Any, PastBatches], mode_steps.Step]] = {
    "heads_copied:knowledge_sources": sources_step,
    "heads_copied:knowledge_source_push": push_step,
    "heads_copied:knowledge_mirrors": mirrors_step,
}


async def copy_after_restore(ch: Any, past_batches: PastBatches) -> int:
    """`loom reconcile --restored postgres --apply`, before it reads a source: each step
    whose record the restore took back runs again, as the next boot would run it, so the
    reconcile finds the sources ClickHouse kept. The rows copied."""
    copied = 0
    for name, make in STEPS.items():
        copied += await mode_steps.run_once(name, make(ch, past_batches))
    return copied
