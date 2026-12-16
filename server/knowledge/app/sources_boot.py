"""The one-time steps of the first boot under the Postgres authority that copy the
document-source registry (`STEPS`; `boot.MODE_STEPS`, `server/core/mode_steps.py`).

Under the Postgres authority the document-source registry, its push setup, its mirrors, its
retirement queue and its exclusion lists are Postgres rows
(`server/knowledge/store/pg_sources.py`, `pg_source_push.py`, `pg_mirrors.py`,
`pg_source_retirements.py`, `pg_source_exclusions.py`). Each step walks its ClickHouse
table, or the queue's or the lists' key prefix of `loom.code_index_state`, in key order and
writes each key's newest row to Postgres, retired sources and forgotten mirrors included: a
retired name still holds its source id, and a forgotten mirror its name, until the
namespace's erasure. The queue's step copies only the pending entries. A row holding text
Postgres cannot store is left in ClickHouse, and the page's log line names its key and
counts it. A copied mirror keeps its ClickHouse version's time as its `written_at`, so a
restore's replay does not count it as written after an erasure. A page holds 1000 keys, and
the lists' page up to 16 MiB of lists, read as the sync rows' copy reads the same table
(`source_state_copies`), since a list holds up to 256 KiB.

Each step copies the rows of an unfinished erasure's scope too, an abandoned one's
included: a resumed saga's `pg_knowledge_sources.retire` (which also deletes the queue's
entries and the lists), `pg_source_push.delete` and `pg_knowledge_mirrors.forget` reach
them in Postgres, so a copy that left them out would free a name that saga has not retired
yet.

None clears anything. Under the Postgres authority no request reads the copied rows
again; the erasure steps still retire, delete or forget them there, and a Postgres restore
to before a step passed copies them again, in `loom reconcile` (`copy_after_restore`) or at
the next boot.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core import mode_steps, pg
from server.core.errors import ValidationError
from server.erasure.domain.scopes import Unfinished
from server.knowledge.domain.source_exclusions import STATE_KEY_PREFIX as EXCLUSIONS_PREFIX
from server.knowledge.store import (
    pg_mirrors,
    pg_source_exclusions,
    pg_source_push,
    pg_source_retirements,
    pg_sources,
    registry_copies,
    source_retirements,
)
from server.knowledge.store import source_state_copies as state_copies

log = logging.getLogger("loom.knowledge.sources_boot")

# Rows per page: a page is two ClickHouse reads and one Postgres transaction.
_PAGE = 1000  # not a setting: a one-time copy's page


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _step(
    table: registry_copies.Table,
    prepare: Callable[[list[dict[str, Any]]], list[Any]],
    copy: Callable[[Any, list[Any]], Awaitable[int]],
    ch: Any,
) -> mode_steps.Step:
    """Walks `table` a page at a time: `prepare` turns a page's rows into what `copy`
    writes, and logs each row it leaves in ClickHouse."""

    async def page(after: Any) -> mode_steps.Page:
        org, namespace, key = json.loads(after) if after else ("", "", "")
        read = await registry_copies.page(table, (org, namespace, key), _PAGE, ch=ch)
        found = prepare(read.rows)

        async def insert(conn: Any) -> int:
            return await copy(conn, found)

        # JSON text inside the jsonb cursor, since jsonb refuses the escape of a NUL.
        last = None if read.last is None else json.dumps(list(read.last))
        return mode_steps.Page(insert, last)

    return mode_steps.Step(page)


def _kept(
    what: str, rows: list[dict[str, Any]], storable: Callable[[dict[str, Any]], bool], key: str
) -> list[dict[str, Any]]:
    """The `rows` Postgres can store; each other row's key, its third column `key`, is
    logged."""
    kept, left = [], []
    for r in rows:
        if storable(r):
            kept.append(r)
        else:
            left.append((r["org"], r["namespace"], r[key]))
    _log_left(what, left)
    return kept


def _log_left(
    what: str, keys: list[tuple[str, str, str]], why: str = "Postgres cannot store"
) -> None:
    # repr, as a key may hold the NUL character that kept its row out.
    if keys:
        log.warning("%s copy: %d row(s) %s left in ClickHouse: %r", what, len(keys), why, keys)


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
    return await pg_mirrors.copy(conn, found)


def sources_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """`heads_copied:knowledge_sources`: each source name's newest registry row."""
    del unfinished  # copied too: see the module's docstring
    table = registry_copies.SOURCES
    return _step(
        table,
        lambda rows: _kept("document sources", rows, pg_sources.storable, table.key),
        pg_sources.copy,
        ch,
    )


def push_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """`heads_copied:knowledge_source_push`: each source's newest push setup."""
    del unfinished  # copied too: see the module's docstring
    table = registry_copies.PUSH
    columns = (*pg_source_push.COLUMNS, "source_class")
    return _step(
        table,
        lambda rows: _kept("source push setups", rows, lambda r: _texts(r, columns), table.key),
        _copy_push,
        ch,
    )


def mirrors_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """`heads_copied:knowledge_mirrors`: each mirror's newest row, live or forgotten."""
    del unfinished  # copied too: see the module's docstring
    table = registry_copies.MIRRORS
    columns = ("org", "namespace", "mirror")
    return _step(
        table,
        lambda rows: _kept("mirrors", rows, lambda r: _texts(r, columns), table.key),
        _copy_mirrors,
        ch,
    )


async def _copy_exclusions(conn: Any, rows: list[dict[str, Any]]) -> int:
    found = [
        (
            r["org"],
            r["namespace"],
            str(r["state_key"]).removeprefix(EXCLUSIONS_PREFIX),
            r["state_value"],
            r["detail"],
            r["updated_at"],
        )
        for r in rows
    ]
    return await pg_source_exclusions.copy(conn, found)


def _pending_entries(rows: list[dict[str, Any]]) -> list[list[Any]]:
    """The column values of each pending entry in `rows`; each one that does not parse or
    Postgres cannot store is logged."""
    found, left = [], []
    # A finished entry is no row of the Postgres queue, so nothing of it is left behind.
    for r in rows:
        if r["state_value"] != "pending":
            continue
        try:
            found.append(pg_source_retirements.values_of(source_retirements.from_row(r)))
        except (ValidationError, ValueError, KeyError, TypeError):
            left.append((r["org"], r["namespace"], r["state_key"]))
    _log_left("source retirement entries", left, "that do not parse or Postgres cannot store")
    return found


def retirements_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """`heads_copied:knowledge_source_retirements`: each pending entry of the retirement
    queue. An entry that does not parse, which the retirement worker could never act on,
    is left in ClickHouse and logged with the rows Postgres cannot store."""
    del unfinished  # copied too: see the module's docstring
    return _step(registry_copies.RETIREMENTS, _pending_entries, pg_source_retirements.copy, ch)


def exclusions_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """`heads_copied:knowledge_source_exclusions`: each source name's exclusion list."""
    del unfinished  # copied too: see the module's docstring
    columns = ("org", "namespace", "state_key", "state_value", "detail")

    async def page(after: Any) -> mode_steps.Page:
        org, namespace, key = json.loads(after) if after else ("", "", "")
        keys = await state_copies.page_keys((org, namespace, key), prefix=EXCLUSIONS_PREFIX, ch=ch)
        if not keys:
            return mode_steps.Page(None, None)
        taken = state_copies.page_of(keys)
        rows = await state_copies.page_rows(taken[0], taken[-1], prefix=EXCLUSIONS_PREFIX, ch=ch)
        kept = _kept("source exclusion lists", rows, lambda r: _texts(r, columns), "state_key")

        async def insert(conn: Any) -> int:
            return await _copy_exclusions(conn, kept)

        last = taken[-1]
        return mode_steps.Page(insert, json.dumps([last.org, last.namespace, last.state_key]))

    return mode_steps.Step(page)


# The steps above by their names in `boot.MODE_STEPS`, in its order.
STEPS: dict[str, Callable[[Any, Unfinished], mode_steps.Step]] = {
    "heads_copied:knowledge_sources": sources_step,
    "heads_copied:knowledge_source_push": push_step,
    "heads_copied:knowledge_mirrors": mirrors_step,
    "heads_copied:knowledge_source_retirements": retirements_step,
    "heads_copied:knowledge_source_exclusions": exclusions_step,
}


async def copy_after_restore(ch: Any) -> int:
    """`loom reconcile --restored postgres --apply`, before it reads a source: each step
    whose record the restore took back runs again, as the next boot would run it, so the
    reconcile finds the sources ClickHouse kept. The rows copied."""
    copied = 0
    for name, make in STEPS.items():
        copied += await mode_steps.run_once(name, make(ch, Unfinished()))
    return copied
