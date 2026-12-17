"""The one-time steps of a deployment's first boot under the Postgres authority. A step
carries the rows still owed of a table a full-stop release moved from ClickHouse to
Postgres: it copies them a page at a time and then empties the ClickHouse table or leaves
its rows frozen, or carries them its own way in one page call. `loom.mode_step_passes`
records each step (`boot.carry_moved_queues` runs them). Why a step is sound and what
holds the erasure sagas back while one runs: docs/architecture/storage-layout.md, "How a
table moves".
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, NamedTuple

from server.core import pg
from server.core.ch import sequential_reads

log = logging.getLogger("loom.mode_steps")

# Rows and bytes one page of a copy reads and commits; a larger row is a page alone.
PAGE_ROWS = 500  # not a setting: a bound on one statement and one transaction
PAGE_BYTES = 16 * 1024 * 1024  # not a setting: as above


def page_of[K](sized: Iterable[tuple[K, int]], limit: int = PAGE_BYTES) -> list[K]:
    """The leading keys of `sized`, (key, size) pairs, whose sizes add up to at most
    `limit`: the first key at least, however large it is."""
    page: list[K] = []
    total = 0
    for key, size in sized:
        if page and total + size > limit:
            break
        page.append(key)
        total += size
    return page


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
    start), and `clear()` submits the deletes of the ClickHouse tables the pages read.
    `read_ahead` reads the next page while the current one commits: only for a step whose
    page reads nothing an earlier page's insert writes."""

    page: Callable[[Any], Awaitable[Page]]
    clear: Callable[[], Awaitable[None]] | None = None
    read_ahead: bool = False


# ---- a copy of the newest version of each key of a ClickHouse table ----------------------

# Versions a page of `heads_step` reads at most, its bytes cut at PAGE_BYTES. Not PAGE_ROWS:
# 500 rows of 2 KB are a tenth of a granule, which each page's FINAL read decompresses
# whole, so the copy would read the table ten times over.
HEAD_PAGE_ROWS = 5000  # not a setting: a bound on one statement

Key = tuple[str, str, str]


class Frozen(NamedTuple):
    """A ClickHouse ReplacingMergeTree(version) whose newest version of each key
    `heads_step` copies to Postgres, leaving its rows frozen: its name, its sort key of
    three String columns, the size of a row's large columns (an expression: the part of a
    row's size that varies), the columns a copied row is read with, and what the log calls
    a row."""

    table: str
    key: Key
    size: str
    columns: str
    what: str


def _beyond(key: Key, cmp: str, last: str, name: str) -> str:
    """Where a row's key compares `cmp` to the key bound as `{name}0`..`{name}2` (`last` on
    the last column) in the sort key's order, spelled column by column, since ClickHouse's
    key analysis skips a tuple comparison."""
    a, b, c = key
    return (
        f"({a} {cmp} {{{name}0:String}} OR ({a} = {{{name}0:String}}"
        f" AND ({b} {cmp} {{{name}1:String}} OR ({b} = {{{name}1:String}}"
        f" AND {c} {last} {{{name}2:String}}))))"
    )


def _bound(name: str, key: Key) -> dict[str, str]:
    return {f"{name}{i}": part for i, part in enumerate(key)}


async def head_keys(ch: Any, frozen: Frozen, after: Key) -> list[tuple[Key, int]]:
    """The next keys past `after`, up to HEAD_PAGE_ROWS versions, in key order, each with
    its size. The read skips FINAL, so its LIMIT stops it once a page's rows are read; a
    key whose versions are not merged yet counts once, at the largest size read. The
    caller holds `sequential_reads`."""
    columns = ", ".join(frozen.key)
    rows = await ch.query_all(
        f"SELECT {columns}, {frozen.size} AS size FROM {frozen.table}"
        f" WHERE {_beyond(frozen.key, '>', '>', 'k')}"
        f" ORDER BY {columns} LIMIT {HEAD_PAGE_ROWS}",
        params=_bound("k", after),
    )
    sizes: dict[Key, int] = {}
    for r in rows:
        key = (str(r[frozen.key[0]]), str(r[frozen.key[1]]), str(r[frozen.key[2]]))
        sizes[key] = max(sizes.get(key, 0), int(r["size"]))
    return list(sizes.items())


async def head_rows(ch: Any, frozen: Frozen, first: Key, last: Key) -> list[dict[str, Any]]:
    """The newest version of each key from `first` to `last`, in key order: a FINAL read of
    that range of the sort key alone. The caller holds `sequential_reads`."""
    rows = await ch.query_all(
        f"SELECT {frozen.columns} FROM {frozen.table} FINAL"
        f" WHERE {_beyond(frozen.key, '>', '>=', 'a')} AND {_beyond(frozen.key, '<', '<=', 'b')}"
        f" ORDER BY {', '.join(frozen.key)}",
        params={**_bound("a", first), **_bound("b", last)},
    )
    return [dict(r) for r in rows]


def heads_step(
    ch: Any,
    frozen: Frozen,
    *,
    copyable: Callable[[Mapping[str, Any]], bool],
    encode: Callable[[list[dict[str, Any]]], list[list[Any]]],
    insert: Callable[[Any, list[list[Any]]], Awaitable[int]],
) -> Step:
    """A step that copies the newest version of each key of `frozen` to Postgres, a page
    per transaction: the next keys with their sizes, cut at HEAD_PAGE_ROWS versions and
    PAGE_BYTES (a larger row a page alone, `page_of`), then those keys' rows read FINAL
    over their range, each page read while the page before commits. `encode(rows)` builds
    what the page's `insert(conn, columns)` binds, with the read. A row `copyable` refuses
    (text Postgres cannot store, a number past bigint) gets no head: it is left in
    ClickHouse, logged by its key, and counted when the walk ends. The step clears
    nothing."""
    skipped = 0
    named = f"{frozen.what}s copy"

    async def page(after: Any) -> Page:
        nonlocal skipped
        org, namespace, ident = json.loads(after) if after else ("", "", "")
        keys = await head_keys(ch, frozen, (org, namespace, ident))
        if not keys:
            # A boot that resumed the walk counts the pages it read; an earlier boot logged
            # the keys of its own.
            if skipped:
                log.warning(
                    "%s: %d %s(s) Postgres cannot store left in ClickHouse",
                    named,
                    skipped,
                    frozen.what,
                )
            return Page(None, None)
        kept = page_of(keys)
        rows = []
        for row in await head_rows(ch, frozen, kept[0], kept[-1]):
            if copyable(row):
                rows.append(row)
                continue
            skipped += 1
            log.warning(
                "%s: %s %r holds text Postgres cannot store or a number past bigint; left in"
                " ClickHouse",
                named,
                frozen.what,
                tuple(str(row[c]) for c in frozen.key),
            )
        columns = encode(rows)
        # One JSON string: its ASCII escapes let the jsonb cursor hold any text of a key.
        return Page(lambda conn: insert(conn, columns), json.dumps(kept[-1]))

    # A page reads ClickHouse alone, so the next is read while this one commits.
    return Step(page, read_ahead=True)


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
        read = await _read(step, None if row is None else row["cursor"])
        while True:
            # The next page's read, run beside this page's commit; a failed commit drops it.
            ahead = None
            if step.read_ahead and read.last is not None:
                ahead = asyncio.create_task(_read(step, read.last))
            try:
                async with conn.transaction():
                    if read.insert is not None:
                        copied += await read.insert(conn)
                    if read.last is not None:
                        await conn.execute(_ADVANCE, name, read.last)
            except BaseException:
                if ahead is not None:
                    ahead.cancel()
                raise
            if read.last is None:
                break
            read = await ahead if ahead is not None else await _read(step, read.last)
        if step.clear is not None:
            await step.clear()
        await conn.execute(_PASS, name)
    # A step that carries outside its pages' inserts logs its own counts.
    if copied:
        log.info("one-time step %s passed: %d rows copied", name, copied)
    else:
        log.info("one-time step %s passed", name)
    return copied


async def _read(step: Step, after: Any) -> Page:
    with sequential_reads():
        return await step.page(after)


class StepOpen(RuntimeError):
    """A table a one-time step moves to Postgres was reached before the step passed."""

    def __init__(self, step: str) -> None:
        super().__init__(
            f"the first Postgres-mode boot has not passed its one-time step {step}: start a "
            "server of this build or run `loom migrate`, then try again"
        )


async def require_passed(step: str) -> None:
    """Raise StepOpen until `step` has passed, for code a command runs on the table the step
    copies: one record read."""
    if await open_steps([step]):
        raise StepOpen(step)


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
