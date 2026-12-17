"""The one-time steps of a deployment's first boot under the Postgres authority. A step
carries the rows still owed of a table a full-stop release moved from ClickHouse to
Postgres: it copies them a page at a time and then empties the ClickHouse table, leaves it
as the head's mirror (`server.core.pg_registry`) or leaves it as it was (`org_copy_step`),
or carries them its own way in one page call. `loom.mode_step_passes` records each step
(`boot.carry_moved_queues` runs them). Why a step is sound and what holds the erasure sagas
back while one runs: docs/architecture/storage-layout.md, "How a table moves".
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, NamedTuple

from server.core import pg
from server.core.ch import sequential_reads
from server.core.logging_config import log_value

log = logging.getLogger("loom.mode_steps")


class Page(NamedTuple):
    """One page of a step: `insert(conn)` runs in the transaction that advances the
    cursor and returns the rows it inserted; `last` is the last key the page read, which
    must be JSON (a tuple comes back as a list), or None once nothing is left. A page
    with no key ends the step, and its insert, if any, may run again after a stop, so it
    inserts nothing twice (`ON CONFLICT DO NOTHING`)."""

    insert: Callable[[Any], Awaitable[int]] | None
    last: Any


class Step(NamedTuple):
    """What a step does: `page(after)` reads the page past the key `after` (None at the
    start), and `clear()` submits the deletes of the ClickHouse tables the pages read."""

    page: Callable[[Any], Awaitable[Page]]
    clear: Callable[[], Awaitable[None]] | None = None


_COPY_PAGE = 1000  # not a setting: rows a page of an org table's copy reads and inserts

_LOCK = "SELECT pg_advisory_lock(hashtextextended('loom.mode_step/' || $1::text, 0))"
_READ = "SELECT cursor, passed_at FROM loom.mode_step_passes WHERE step = $1"
_ADVANCE = (
    "INSERT INTO loom.mode_step_passes (step, cursor) VALUES ($1, $2) "
    "ON CONFLICT (step) DO UPDATE SET cursor = EXCLUDED.cursor"
)
_PASS = (
    "INSERT INTO loom.mode_step_passes (step, passed_at) VALUES ($1, now()) "
    "ON CONFLICT (step) DO UPDATE SET cursor = NULL, passed_at = EXCLUDED.passed_at"
)
_PASSED = (
    "SELECT step FROM loom.mode_step_passes WHERE step = ANY($1::text[]) AND passed_at IS NOT NULL"
)


async def run_once(name: str, step: Step) -> int:
    """Run the step `name` from its recorded cursor, under a session advisory lock on its
    name, unless it has passed; the rows it inserted."""
    copied = 0
    async with pg.migration_session() as conn:
        # Held until the session ends: a process booting beside this one waits here and
        # then finds the step passed.
        await conn.execute(_LOCK, name)
        row = await conn.fetchrow(_READ, name)
        if row is not None and row["passed_at"] is not None:
            return 0
        after = None if row is None else row["cursor"]
        while True:
            with sequential_reads():
                read = await step.page(after)
            async with conn.transaction():
                if read.insert is not None:
                    copied += await read.insert(conn)
                if read.last is not None:
                    await conn.execute(_ADVANCE, name, read.last)
            if read.last is None:
                break
            after = read.last
        if step.clear is not None:
            await step.clear()
        await conn.execute(_PASS, name)
    # A step that carries outside its pages' inserts logs its own counts.
    if copied:
        log.info("one-time step %s passed: %d rows copied", name, copied)
    else:
        log.info("one-time step %s passed", name)
    return copied


async def open_steps(steps: Sequence[str]) -> list[str]:
    """The steps of `steps` with no passed record, in their order: every one while
    `loom.mode_step_passes` is not migrated yet."""
    import asyncpg

    if not steps:
        return []
    try:
        rows = await pg.fetch(_PASSED, list(steps))
    except asyncpg.exceptions.UndefinedTableError:
        return list(steps)
    passed = {r["step"] for r in rows}
    return [s for s in steps if s not in passed]


def org_copy_step(
    ch: Any,
    table: str,
    key: Sequence[str],
    columns: Sequence[str],
    copy_rows: Callable[[Any, list[dict[str, Any]]], Awaitable[int]],
    retired: Callable[[list[str]], Awaitable[list[str]]],
) -> Step:
    """The step that copies the ClickHouse `table` of org rows into the Postgres table of
    the same name a page at a time in the order of `key`, which leads with org:
    `copy_rows(conn, rows)` inserts a page's `columns`, leaving a row already copied as it
    is. It skips the orgs deleting or deleted (`retired`), whose names are never used
    again, and an org whose name Postgres cannot store. No erasure saga reaches such a
    table, which holds no memory content, so no saga's scope is left out. The ClickHouse
    table stays as it was."""
    names = ", ".join(key)
    bounds = ", ".join(f"{{k{i}:String}}" for i in range(len(key)))
    sql = (
        f"SELECT {', '.join(columns)} FROM {table} FINAL WHERE ({names}) > ({bounds}) "
        f"ORDER BY {names} LIMIT {{n:UInt32}}"
    )

    async def page(after: str | None) -> Page:
        # The cursor holds the key as JSON text: a jsonb value holds no NUL, and a key
        # ClickHouse stored may.
        start = json.loads(after) if after else [""] * len(key)
        params: dict[str, Any] = {f"k{i}": value for i, value in enumerate(start)}
        found = await ch.query_all(sql, params={**params, "n": _COPY_PAGE})
        if not found:
            return Page(None, None)
        orgs = []
        for org in sorted({str(r["org"]) for r in found}):
            if pg.unstorable(org):
                log.warning(
                    "the copy of %s skips org %s: Postgres cannot store its name",
                    table,
                    log_value(org),
                )
            else:
                orgs.append(org)
        kept = set(orgs) - set(await retired(orgs))

        async def insert(conn: Any) -> int:
            return await copy_rows(conn, [r for r in found if str(r["org"]) in kept])

        last = json.dumps([str(found[-1][k]) for k in key])
        return Page(insert, last if len(found) == _COPY_PAGE else None)

    return Step(page)
