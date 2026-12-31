"""Pages of the audit reads that serve their caller only some of the rows they read.

`audit.list`, `memory.auto_retirements`, a namespace snapshot's audit tail and an
`erasure.export` audit section leave out the rows the caller's label scope does not admit
(`served`), and the rows of one document of a namespace that scope leaves a row of out
(`documents_served`), `memory.auto_retirements` also the records whose every entry its read
scope leaves out, and a person's export the rows that name the person only where the caller
is not answered. A read of one namespace leaves those rows of one document out in its
statement, decided from the scope before any row is read. A page reads on past the rows it
leaves out until it holds its rows and one more served row, or the rows end (`fill`): a page
is short only at the end of the rows or at a bound of the scan, and a run of rows left out
at the end gives no page of its own. The cursor of the next page is sealed (`seal`), since
at a bound it stands at the last row read, which may be one left out. The page's reads, and
the label filter, run as private work, so the statements and bytes its `Server-Timing`
counts do not depend on the rows left out; its time does, as it reads past them. What the
filter leaves on the request is what the rows it serves need (`decided`): the label scopes
they name or their rows of one document are filed under, with the platform-access rows of
the grants that admitted those scopes' checks, a mark of a read of a mirror (`answered`),
and a check that could not be verified.

A page of `loom.audit_log` read newest first (`filled`) reads whole writes (the rows of one
millisecond and request id) and its cursor names the last one, so the next page starts after
every row of it (`whole_writes`): two rows of one write need not differ in hash (a row
stored before the hash has none).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Sequence
from datetime import datetime
from functools import partial
from typing import Any

from server.auth import namespace_labels
from server.auth.fail_closed import noting_unverified_private
from server.core import audit_label, label_scope, naming, per_item_scope, request_work
from server.core.ch import op_named
from server.core.cursors import open_bound, seal_bound
from server.core.datetimes import elapsed_s
from server.core.diagnostics import private_work
from server.core.errors import CursorInvalidError, ValidationError
from server.core.hashing import sha256_text
from server.insights.store.audit import PER_DOCUMENT_EVENTS, AuditRow
from server.observability import degradations

# Where a page starts: strictly after the write of this (ts, request_id).
Position = tuple[datetime, str]
# Reads up to `limit` rows older than `before` (or only the rows of `write`), newest first:
# `audit_repo.list_page` with the read's scope and filters bound.
Read = Callable[..., Awaitable[list[AuditRow]]]
# The rows of a read the caller is served, in order: a coroutine function, as `decided`
# runs it.
Keep = Callable[[list[AuditRow]], Coroutine[Any, Any, list[AuditRow]]]
# The served rows so far -> (the page, whether a served row follows the page).
Cut = Callable[[list[AuditRow]], tuple[list[AuditRow], bool]]

# One write's audit rows, read whole: a request writes far fewer.
WRITE_ROWS = 10_000  # not a setting: a read cap far above one request's rows
# A page's first batch is its own size and one more row, which its first read asks for with
# the row it looks ahead to (`whole_writes`): `size + 2` rows. Each later batch is four
# times the last, up to READ_ROWS_MAX. Past its own size a page reads at most SCAN_ROWS_MAX
# rows, the row each read looks ahead to included, and more only to finish the write it
# would end inside: each read takes at most what is left of that bound. Once it has read
# SCAN_ROWS_MIN rows past its size it starts no further read after SCAN_S seconds, and
# before that it reads on whatever the time. At either bound it answers the rows it serves
# with a cursor at the last row it read; at the bound of its filter's item loads, at the
# last row of the last batch it answers (`fill`). The batch sizes follow from the page's
# size alone, so a page cut short tells how many rows it left out: the rows between the two
# cursors are its size and SCAN_ROWS_MAX rows less one at the row bound, or at the time
# bound, and at the item bound, one of the few totals its batches reach (from
# SCAN_ROWS_MIN rows past its size on at the time bound), more only where a batch finished
# a write, and those it left out are that less the rows it answers. It tells nothing of
# which rows they were.
READ_ROWS_MAX = 10_000  # not a setting: a scale bound on one read, as WRITE_ROWS
SCAN_ROWS_MAX = 50_000  # not a setting: a page's scan, as `memory.app.filled_pages` bounds one
SCAN_ROWS_MIN = 10_000  # not a setting: rows past its size a page reads whatever the time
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


# An audit row as the filter judges it: its event type, the namespace it is filed under and
# its subject as stored.
Judged = tuple[str, str, str]


def judged(row: AuditRow) -> Judged:
    return row.event_type, row.namespace, row.subject


async def documents_served(org: str, namespaces: Iterable[str]) -> frozenset[str]:
    """Those of `namespaces` whose rows of one document (`PER_DOCUMENT_EVENTS`) the current
    request is served: those its label scope of the namespace's target leaves no row of
    the namespace out of (`LabelScope.leaves_out`). Such a row names its document by a keyed
    hash and carries no label, so nothing tells whether the document is one the scope
    leaves out: the scope decides for every row of the namespace, never a row read. A
    derived shadow's rows are always left out of a scope of its target, so none of its rows
    of one document is served. One scope a namespace, as the label filter takes one a
    target (`audit_label.served`), which the request's memo answers again."""
    kept: set[str] = set()
    for namespace in sorted(set(namespaces)):
        scope = await label_scope.scope(org, [naming.target_of(namespace)])
        if not scope.leaves_out(namespace):
            kept.add(namespace)
    return frozenset(kept)


async def shown(org: str, rows: Sequence[Judged]) -> list[bool]:
    """For each row of `rows`, whether the current request is served it: its labels
    admitted by the request's label scope (`audit_label.served`), and a row of one document
    only in a namespace whose rows of one document it is served (`documents_served`). Run
    inside `decided`, whose caller notes the rows it answers (`answered`)."""
    labelled = await audit_label.served(org, [subject for _, _, subject in rows])
    named = {namespace for event, namespace, _ in rows if event in PER_DOCUMENT_EVENTS}
    documents = await documents_served(org, named) if named else frozenset()
    return [
        kept and (event not in PER_DOCUMENT_EVENTS or namespace in documents)
        for (event, namespace, _), kept in zip(rows, labelled, strict=True)
    ]


async def served(org: str, rows: list[AuditRow]) -> list[AuditRow]:
    """The rows of `rows` the current request is served (`shown`). Run inside `decided`,
    whose caller notes the rows it answers (`answered`)."""
    kept = await shown(org, [judged(r) for r in rows])
    return [r for r, keep in zip(rows, kept, strict=True) if keep]


async def answered(org: str, rows: Iterable[Judged]) -> None:
    """Note on the current request what the audit rows of `org` its answer serves need,
    once those rows are known: what their labels need (`audit_label.answered`), and the
    label scope of each namespace a row of one document of them is filed under, taken
    again (the request's memo answers it), so what that scope let in is noted for the
    answer (`namespace_labels._note_taken`), and not what the scopes of rows the answer
    read past would note."""
    rows = list(rows)
    await audit_label.answered(org, (subject for _, _, subject in rows))
    await documents_served(org, {n for event, n, _ in rows if event in PER_DOCUMENT_EVENTS})


async def unseen[T](work: Coroutine[Any, Any, T]) -> T:
    """`work`'s answer, run as private work with the op alone in its `log_comment`
    (`ch.op_named`): its statements count in no `Server-Timing` and its spans are not
    recorded, and the records it logged are logged once it ends (`private_work`'s
    `logs_after`). A check it could not verify still marks the answer the server's, whether
    `work` answers or raises (`fail_closed.noting_unverified_private`). For a step whose
    count of statements depends on the rows a page reads past, as the answer of a page of
    rows read whole does (`audit._caller_rows`). `work` is an unstarted coroutine, awaited
    inside the block: an awaitable already running, such as a task, would run outside it."""
    return await noting_unverified_private(work, private_work(logs_after=True), op_named())


async def decided[T](work: Coroutine[Any, Any, T]) -> T:
    """`work`'s answer: a step that decides which of the rows a page reads it serves (the
    label filter, a person's export's naming), run so that what it leaves on the request
    does not depend on the rows the page reads past. It runs unseen (`unseen`). The label
    scopes it takes note nothing on the request's per-item entry or served sets
    (`per_item_scope.deciding`, `request_work.uncollected`), and each loads its items
    within a bound of its own while the request's such loads allow it
    (`namespace_labels.item_loads_apart`, where `fill` ends a page); a mark of a read of a
    mirror its checks make marks nothing (`request_work.mirror_marks_unnoted`), and a
    `degraded` entry they note is dropped (`degradations.scoped`); the platform grants that
    admit its checks are kept in a set that is dropped (`request_work.platform_access_held`),
    and its checks leave no check a repeat of the call must pass
    (`request_work.handler_checks_unnoted`). The caller notes those for the rows it answers
    (`audit_label.answered`), whose label scopes replay their own
    (`namespace_labels._note_taken`). What still reaches the request once it ends: a check
    it could not verify marks the answer the server's (`note_answered_unverified`), since
    the row left out for it may be one the caller is served, a count that failed marks the
    per-item entry, and the records it logged are logged. A links read holds some of the
    same notes apart while it resolves the owners of rows its owner check may drop and the
    version of a decision owner its row names, and the ends of the rows it keeps
    (`item_links_read._unnoted`); a note a read comes to leave on the request is held apart
    in both. `work` is an unstarted coroutine, as for `unseen`."""
    with (
        per_item_scope.deciding(),
        request_work.uncollected(),
        namespace_labels.item_loads_apart(),
        request_work.mirror_marks_unnoted(),
        request_work.platform_access_held(),
        request_work.handler_checks_unnoted(),
        degradations.scoped(),
    ):
        return await unseen(work)


async def whole_writes(
    read: Read, before: Position | None, size: int, *, probe: bool = True
) -> tuple[list[AuditRow], bool]:
    """Up to `size` rows older than `before`, newest first, never ending inside one write:
    when `size` falls inside one, the batch ends with every row of it, read again whole, so
    it can hold more than `size`. Returns (rows, whether older rows follow). A batch that
    ends with a write read whole reads one row more to tell; with `probe` false it says
    older rows may follow without reading, for a reader that reads the next batch anyway
    (`filled`)."""
    rows = await read(before=before, limit=size + 1)
    batch, rest = rows[:size], rows[size:]
    if not (batch and rest and same_write(rest[0], batch[-1])):
        return batch, bool(rest)
    last = batch[-1]
    write = await read(before=before, write=position(last), limit=WRITE_ROWS)
    batch = [r for r in batch if not same_write(r, last)] + write
    if not probe:
        return batch, True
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


async def fill[R, P](
    batch: Callable[[P | None, int], Awaitable[tuple[list[R], bool]]],
    keep: Callable[[list[R]], Awaitable[list[R]]],
    cut: Callable[[list[R]], tuple[list[R], bool]],
    at: Callable[[R], P],
    before: P | None,
    *,
    size: int,
) -> tuple[list[R], P | None]:
    """The page `cut` makes of the rows `keep` serves, read after `before` in batches, and
    where the next page starts, None when the rows end. `batch(before, n)` reads about `n`
    rows after `before`, never ending inside a group the page must not split, and says
    whether more follow; `at` is the position after a row. The first batch is of `size`
    rows and one more, so a page that leaves no row out finds the served row after it in
    its first read. A served row past the page puts the next page after the page's last
    row. At a bound of the scan, `SCAN_ROWS_MAX` rows read past its size, or `SCAN_S`
    seconds once it has read `SCAN_ROWS_MIN` past it, the page is the rows served so far
    and the next page starts after the last row read, which can be one left out: the
    cursor that carries it is sealed. Below `SCAN_ROWS_MIN` the page reads on whatever the
    time. The batch sizes follow from `size` alone, so a page cut short tells how many
    rows it left out, to within the few totals its batches reach (the comment at
    `SCAN_ROWS_MAX`), and nothing of which rows they were. A page ends too at the bound of
    the item rows the label filter's scopes load for the request
    (`label_scope.LABEL_ITEM_ROWS_APART_MAX`, `namespace_labels.item_loads_apart`): a batch
    whose filter built a scope past it, in the request's own item memo, where the scopes of
    rows it leaves out could refuse a set a served row carries, is not answered, and the
    page ends where that batch starts. A first batch that did is answered as any read
    within the request's bounds is, so a page always moves on, and the page ends after it.
    Either way it ends between two batches, so its cursor stands where the scan bound's
    could.

    Every batch runs as private work (`diagnostics.private_work`), counted in no
    `Server-Timing`, with the op alone in its `log_comment` (`ch.op_named`). `keep` and
    `cut` run as given, over rows the page may read past: a `keep` runs inside `decided`
    itself (`filled`), and leaves nothing on the request, which its caller notes with the
    page's rows once it has them."""
    found: list[R] = []
    page: list[R] = []
    loads = namespace_labels.apart_loads()
    # `past`: the rows read past the page's own size, the row the last read looked ahead to
    # included.
    n, past, started = size + 1, 1 - size, elapsed_s()
    first = True
    while True:
        with private_work(), op_named():
            rows, more = await batch(before, n)
        shared = loads.shared
        kept = await keep(rows)
        # A scope built past the bound of the request's item loads: no later batch is read.
        spent = loads.shared > shared
        if spent and not first:
            return page, before
        first = False
        found += kept
        past += len(rows)
        page, follows = cut(found)
        if follows:
            return page, at(page[-1])
        if not more:
            return page, None
        before = at(rows[-1])
        timed_out = past >= SCAN_ROWS_MIN and elapsed_s() - started >= SCAN_S
        if past >= SCAN_ROWS_MAX or timed_out or spent:
            return page, before
        n = min(4 * n, READ_ROWS_MAX, SCAN_ROWS_MAX - past)


async def filled(
    org: str, read: Read, keep: Keep, cut: Cut, before: Position | None, *, size: int
) -> tuple[list[AuditRow], Position | None]:
    """A page of `org`'s `loom.audit_log` rows newest first (`fill`), read in batches of
    whole writes (`whole_writes`), with `keep`, the label filter included, run inside
    `decided`: which rows it leaves out decides which label scopes it loads. The page's
    rows alone are noted on the request (`answered`)."""

    async def kept(rows: list[AuditRow]) -> list[AuditRow]:
        return await decided(keep(rows))

    batch = partial(whole_writes, read, probe=False)
    page, after = await fill(batch, kept, cut, position, before, size=size)
    await answered(org, map(judged, page))
    return page, after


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
