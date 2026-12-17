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
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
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
        page = await _read_page(step, None if row is None else row["cursor"])
        while True:
            # The next page's read, run beside this page's commit; a failed commit drops it.
            ahead = None
            if step.read_ahead and page.last is not None:
                ahead = asyncio.create_task(_read_page(step, page.last))
            try:
                async with conn.transaction():
                    if page.insert is not None:
                        copied += await page.insert(conn)
                    if page.last is not None:
                        await conn.execute(_ADVANCE, name, page.last)
            except BaseException:
                if ahead is not None:
                    ahead.cancel()
                    # Wait for it: it does not outlive the step, and an error it raised is read.
                    await asyncio.gather(ahead, return_exceptions=True)
                raise
            if page.last is None:
                break
            page = await ahead if ahead is not None else await _read_page(step, page.last)
        if step.clear is not None:
            await step.clear()
        await conn.execute(_PASS, name)
    # A step that carries outside its pages' inserts logs its own counts.
    if copied:
        log.info("one-time step %s passed: %d rows copied", name, copied)
    else:
        log.info("one-time step %s passed", name)
    return copied


async def _read_page(step: Step, after: Any) -> Page:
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
