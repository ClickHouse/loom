"""Pages of the audit reads that serve their caller only some of the rows they read.

`audit.list`, `memory.auto_retirements` and a namespace snapshot's audit tail leave out the
rows the caller's label scope does not admit (`served`), and `memory.auto_retirements` the
records whose every entry its read scope leaves out. A row left out tells its caller
nothing: not its content, its time, its request id or how many there are. So a page reads on
past the rows it leaves out until it holds its rows and one more served row, or the rows
end (`filled`): a page is short only at the end of the rows or at the scan's bound, and a
run of rows left out at the end gives no page of its own. The cursor of the next page is
sealed (`seal`), since at the bound it stands at the last row read, which may be one left
out.

A page reads whole writes (the rows of one millisecond and request id) and its cursor names
the last one, so the next page starts after every row of it (`whole_writes`): two rows of
one write need not differ in hash (a row stored before the hash has none).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext
from datetime import datetime
from typing import Any

from server.core import audit_label
from server.core.cursors import open_bound, seal_bound
from server.core.datetimes import elapsed_s
from server.core.diagnostics import private_work
from server.core.errors import CursorInvalidError, ValidationError
from server.core.hashing import sha256_text
from server.insights.store.audit import AuditRow

# Where a page starts: strictly after the write of this (ts, request_id).
Position = tuple[datetime, str]
# Reads up to `limit` rows older than `before` (or only the rows of `write`), newest first:
# `audit_repo.list_page` with the read's scope and filters bound.
Read = Callable[..., Awaitable[list[AuditRow]]]
# The rows of a read the caller is served, in order.
Keep = Callable[[list[AuditRow]], Awaitable[list[AuditRow]]]
# The served rows so far -> (the page, whether a served row follows the page).
Cut = Callable[[list[AuditRow]], tuple[list[AuditRow], bool]]

# One write's audit rows, read whole: a request writes far fewer.
WRITE_ROWS = 10_000  # not a setting: a read cap far above one request's rows
# A page first reads its own size and one more row, then four times as many each read up to
# READ_ROWS_MAX. Past its own size it reads at most SCAN_ROWS_MAX rows, the row each read
# looks ahead to included, and more only to finish the write it would end inside: each read
# takes at most what is left of that bound. It stops after SCAN_S seconds once it has read
# more than SCAN_ROWS_MIN, answering the rows it serves with a cursor at the last row it
# read. So a page cut short at its bound tells only that at least SCAN_ROWS_MIN rows were
# left out, however large the page.
READ_ROWS_MAX = 10_000  # not a setting: a scale bound on one read, as WRITE_ROWS
SCAN_ROWS_MAX = 50_000  # not a setting: a page's scan, as `memory.app.filled_pages` bounds one
SCAN_ROWS_MIN = 10_000  # not a setting: what a page cut short by time tells, one full read
SCAN_S = 2.0  # not a setting: a page's reads, the budget of the slowest audit read
# The purpose a page cursor is sealed for (`cursors.seal_bound`); its scope names the op.
_PURPOSE = "audit-page-cursor"
_RESTART = (
    "cursor: not a next_cursor this listing answered this caller with these filters;"
    " start again without a cursor"
)


def position(row: AuditRow) -> Position:
    return row.ts, row.request_id


def same_write(a: AuditRow, b: AuditRow) -> bool:
    return position(a) == position(b)


async def served(org: str, rows: list[AuditRow]) -> list[AuditRow]:
    """The rows of `rows` the current request is served: those whose labels its label scope
    admits (`audit_label.served`)."""
    shown = await audit_label.served(org, [r.subject for r in rows])
    return [r for r, kept in zip(rows, shown, strict=True) if kept]


async def whole_writes(
    read: Read, before: Position | None, size: int
) -> tuple[list[AuditRow], bool]:
    """Up to `size` rows older than `before`, newest first, never ending inside one write:
    when `size` falls inside one, the batch ends with every row of it, read again whole, so
    it can hold more than `size`. Returns (rows, whether older rows follow)."""
    rows = await read(before=before, limit=size + 1)
    batch, rest = rows[:size], rows[size:]
    if not (batch and rest and same_write(rest[0], batch[-1])):
        return batch, bool(rest)
    last = batch[-1]
    write = await read(before=before, write=position(last), limit=WRITE_ROWS)
    batch = [r for r in batch if not same_write(r, last)] + write
    older = await read(before=position(last), limit=1)
    return batch, bool(older)


def first_writes(limit: int) -> Cut:
    """The cut of a listing's page: its first `limit` served rows, then the rest of the last
    one's write, so the page ends where its cursor starts the next."""

    def cut(rows: list[AuditRow]) -> tuple[list[AuditRow], bool]:
        if len(rows) <= limit:
            return rows, False
        end = limit
        while end < len(rows) and same_write(rows[end], rows[limit - 1]):
            end += 1
        return rows[:end], end < len(rows)

    return cut


async def filled(
    read: Read, keep: Keep, cut: Cut, before: Position | None, *, size: int
) -> tuple[list[AuditRow], Position | None]:
    """The page `cut` makes of the rows `keep` serves, read after `before` in batches of
    whole writes, and where the next page starts, None when the rows end. The first batch
    is of `size` rows and one more, so a page that leaves no row out finds the served row
    after it in its first read unless its last write fills that read. A served row past
    the page puts the next page after the page's last write. At the scan's bound the page
    is the rows served so far and the next page starts after the last write read, which
    can be one left out: the cursor that carries it is sealed.

    Every statement after the page's first read, the rest of a write it ends inside and
    what `keep` reads to decide included, runs as private work
    (`diagnostics.private_work`), counted nowhere, so the work a page's `Server-Timing`
    shows is the same whether it left rows out or not."""
    found: list[AuditRow] = []
    # `past`: the rows read past the page's own size, the row the last read looked ahead to
    # (`whole_writes`) included.
    batch, past, started = size + 1, 1 - size, elapsed_s()
    first = True

    async def counted_once(**kwargs: Any) -> list[AuditRow]:
        nonlocal first
        with nullcontext() if first else private_work():
            first = False
            return await read(**kwargs)

    while True:
        rows, more = await whole_writes(counted_once, before, batch)
        with private_work():
            found += await keep(rows)
        past += len(rows)
        page, follows = cut(found)
        if follows:
            return page, position(page[-1])
        if not more:
            return page, None
        before = position(rows[-1])
        timed_out = past > SCAN_ROWS_MIN and elapsed_s() - started >= SCAN_S
        if past >= SCAN_ROWS_MAX or timed_out:
            return page, before
        batch = min(4 * batch, READ_ROWS_MAX, SCAN_ROWS_MAX - past)


def caller(org: str) -> str:
    """Who the current request is in `org`, as a cursor's scope names it; '' with no
    caller."""
    from server.auth.context import current_auth
    from server.core.principals import subject_in

    auth = current_auth()
    return subject_in(auth, org) if auth is not None else ""


def scope(op: str, org: str, filters: Any) -> list[str]:
    """What a page cursor of `op` is bound to: the op, the caller, the org and the digest of
    `filters` (every argument that decides the rows), so it pages no other listing."""
    digest = sha256_text(json.dumps(filters, sort_keys=True, separators=(",", ":"), default=str))
    return [op, caller(org), org, digest]


def seal(bound: Sequence[str], at: Position) -> str:
    """The cursor of the page that starts after the write `at`, sealed under `bound`."""
    return seal_bound(_PURPOSE, bound, [at[0].isoformat(), at[1]])


def opened(bound: Sequence[str], cursor: str) -> Position:
    """The position `seal` sealed under `bound`. A cursor issued for another listing or
    caller, edited, or not sealed by this build (the previous build's is readable, and
    its position any client can write) is refused, 422 `CURSOR_INVALID`: the client
    starts the listing again."""
    try:
        (ts, request_id), _ = open_bound(_PURPOSE, bound, cursor)
        return datetime.fromisoformat(str(ts)), str(request_id)
    except (ValidationError, TypeError, ValueError):
        raise CursorInvalidError(_RESTART, field="cursor") from None
