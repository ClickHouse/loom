"""A namespace's regression suites read from and written to the stores that hold them.

Under the ClickHouse authority every read and write is ClickHouse's alone, as the
stores in `server/knowledge/store/suites.py`, `suite_results.py` and `suite_drafts.py`
have them. Under the Postgres authority, while a build that writes ClickHouse alone may
still serve (docs/architecture/rolling-upgrades.md, "The regression suites in
Postgres"):

- A read takes from Postgres every row but the copies stamped at or after the
  backfill's boundary, and from ClickHouse the rows such a build sent (`id` '') stamped
  at or after it. Every one of those rows stamped before the boundary was copied when
  the boundary was set, so the two sides share no row and are added up: two heads by
  revision, two groups of result sets by count and deciding set. A ClickHouse row this
  build sent is never read: one whose Postgres commit was lost is served by the
  ClickHouse-only build alone.
- A write runs one Postgres transaction holding the namespace's lock (`writing`):
  exclusive for a publish, shared for a result set, a draft or a dismissal, which do
  not wait for each other. Its reads, then for each insert a committed send row, the
  Postgres insert in the transaction, the ClickHouse insert, and the send row's delete;
  then the commit. The ClickHouse insert is sent only after a statement of the
  transaction answered after the send row committed, and only within
  `pg_suites.SEND_START_S` of it, so an erasure that takes the lock later either finds
  the send row or finds the transaction ended before it could send.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from functools import partial
from typing import Any

from server.core import pg, rmt_carry
from server.core.datetimes import to_naive_utc
from server.core.errors import OverloadedError
from server.core.repo_base import _CHClient
from server.knowledge.domain.suites import MAX_SUITES, PG_TABLES
from server.knowledge.store import pg_suites, suite_drafts, suite_results
from server.knowledge.store import suites as suites_repo

# The tail's start before the backfill's first pass: every row.
_ALL_ROWS = datetime(1970, 1, 1)
_HEAD = ("memory_keys", "memory_key_prefixes", "case_kinds", "written_by", "written_at")
# A ClickHouse read of the tail's heads, given the tail's start.
_TailHeads = Callable[..., Awaitable[list[dict[str, Any]]]]


async def _edges(conn: Any | None) -> tuple[datetime | None, datetime]:
    """The boundary for Postgres's side and the tail's start for ClickHouse's."""
    edge = await pg_suites.boundary(conn)
    return edge, (_ALL_ROWS if edge is None else to_naive_utc(edge))


def _plain(row: dict[str, Any]) -> dict[str, Any]:
    """A row with every time naive UTC and every array a list, from either store."""
    out = dict(row)
    for k, v in out.items():
        if isinstance(v, datetime):
            out[k] = to_naive_utc(v)
        elif isinstance(v, tuple):
            out[k] = list(v)
    return out


# Each value of a head that a revision states, and the revision it comes from.
_STATED = (
    ("required_revision", ("required",)),
    ("documents_revision", ("source_uris", "source_uri_prefixes")),
)


def merge_heads(*sides: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One head per suite of the sides' heads: the higher revision's columns, and the
    requirement and the document selection each of the higher revision that states
    it."""
    heads: dict[str, dict[str, Any]] = {}
    for row in (_plain(r) for side in sides for r in side):
        name = str(row["suite"])
        held = heads.get(name)
        if held is None:
            heads[name] = row
            continue
        merged = dict(row if int(row["revision"]) > int(held["revision"]) else held)
        for revision, values in _STATED:
            stated = row if int(row[revision]) > int(held[revision]) else held
            merged |= {k: stated[k] for k in (revision, *values)}
        heads[name] = merged
    return [heads[name] for name in sorted(heads)][:MAX_SUITES]


async def _heads(
    org: str,
    namespace: str,
    columns: tuple[str, ...],
    theirs: _TailHeads,
    *,
    suite: str = "",
    conn: Any | None,
) -> list[dict[str, Any]]:
    """Postgres's heads with `columns` merged with the tail's, which `theirs` reads."""
    edge, tail = await _edges(conn)
    mine = await pg_suites.heads(org, namespace, edge, columns, suite=suite, conn=conn)
    return merge_heads(mine, await theirs(tail=tail))


async def heads(org: str, namespace: str, *, conn: Any | None = None) -> list[dict[str, Any]]:
    """`suites.heads` over the stores that hold the suites."""
    if not pg.enabled():
        return await suites_repo.heads(org, namespace)
    return await _heads(
        org, namespace, _HEAD, partial(suites_repo.heads, org, namespace), conn=conn
    )


async def selections(
    org: str, namespace: str, *, conn: Any | None = None, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """`suites.selections` over the stores that hold the suites."""
    if not pg.enabled():
        return await suites_repo.selections(org, namespace, ch=ch)
    theirs = partial(suites_repo.selections, org, namespace, ch=ch)
    return await _heads(org, namespace, ("memory_keys", "memory_key_prefixes"), theirs, conn=conn)


async def heads_with_ids(
    org: str, namespace: str, suite: str = "", *, conn: Any | None = None
) -> list[dict[str, Any]]:
    """`suites.heads_with_ids` over the stores that hold the suites."""
    if not pg.enabled():
        return await suites_repo.heads_with_ids(org, namespace, suite)
    theirs = partial(suites_repo.heads_with_ids, org, namespace, suite)
    return await _heads(org, namespace, (*_HEAD, "case_ids"), theirs, suite=suite, conn=conn)


async def head(
    org: str, namespace: str, suite: str, revision: int = 0, *, conn: Any | None = None
) -> dict[str, Any] | None:
    """`suites.head` over the stores that hold the suites."""
    if not pg.enabled():
        return await suites_repo.head(org, namespace, suite, revision)
    edge, tail = await _edges(conn)
    mine = await pg_suites.heads(
        org, namespace, edge, (*_HEAD, "cases"), suite=suite, revision=revision, conn=conn
    )
    theirs = await suites_repo.head(org, namespace, suite, revision, tail=tail)
    merged = merge_heads(mine, [theirs] if theirs else [])
    if not merged or (revision and int(merged[0]["revision"]) != revision):
        return None
    return merged[0]


async def next_revision(org: str, namespace: str, suite: str, current: int) -> int:
    """The number of the suite's next revision above `current`, the served head: under
    the Postgres authority above every revision ClickHouse holds too, so none repeats
    where a ClickHouse-only build reads, a row whose Postgres commit was lost included."""
    if not pg.enabled():
        return current + 1
    return max(current, await suites_repo.max_revision(org, namespace, suite)) + 1


# --- result sets ----------------------------------------------------------------------


def _decides(row: dict[str, Any], at: str) -> tuple[Any, bool, bool]:
    """The order among one group's deciding sets, as `suite_results._DECIDES`."""
    return (to_naive_utc(row[at]), int(row["failed"]) > 0, int(row["unavailable"]) > 0)


def merge_counts(*sides: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per group of the sides' `newest_counts` rows: the sets added up and the
    deciding set the greater by `_decides`."""
    groups: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    for row in (_plain(r) for side in sides for r in side):
        key = (
            str(row["memory_key"]),
            str(row["suite"]),
            str(row["content_sha256"]),
            int(row["suite_revision"]),
        )
        held = groups.get(key)
        if held is None:
            groups[key] = row
            continue
        top = row if _decides(row, "newest_at") > _decides(held, "newest_at") else held
        groups[key] = {**top, "sets": int(row["sets"]) + int(held["sets"])}
    return list(groups.values())


async def newest_counts(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    target_kind: str,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """`suite_results.newest_counts` over the stores that hold the sets."""
    if not pg.enabled():
        return await suite_results.newest_counts(
            org, namespace, keys, target_kind=target_kind, ch=ch
        )
    edge, tail = await _edges(None)

    async def mine(part: list[str], lim: int) -> list[dict[str, Any]]:
        return await pg_suites.newest_counts(org, namespace, edge, part, target_kind, lim)

    return merge_counts(
        await suite_results.in_slices(keys, mine),
        await suite_results.newest_counts(
            org, namespace, keys, target_kind=target_kind, tail=tail, ch=ch
        ),
    )


def merge_group(
    mine: dict[str, Any] | None, theirs: dict[str, Any] | None
) -> dict[str, Any] | None:
    """One group of sets from each side's: the counts added up, the deciding set the
    greater by `_decides`."""
    if mine is None or theirs is None:
        return _plain(mine) if mine is not None else (_plain(theirs) if theirs else None)
    a, b = _plain(mine), _plain(theirs)
    top = a if _decides(a, "recorded_at") >= _decides(b, "recorded_at") else b
    return {
        **top,
        "sets": int(a["sets"]) + int(b["sets"]),
        "failed_sets": int(a["failed_sets"]) + int(b["failed_sets"]),
    }


async def sets_for(
    org: str,
    namespace: str,
    memory_key: str,
    suite: str,
    content_sha256: str,
    revision: int,
    *,
    target_kind: str,
) -> tuple[dict[str, Any] | None, bool]:
    """`suite_results.sets_for` over the stores that hold the sets."""
    args = (org, namespace, memory_key, suite, content_sha256, revision)
    if not pg.enabled():
        return await suite_results.sets_for(*args, target_kind=target_kind)
    edge, tail = await _edges(None)
    rows = await pg_suites.sets_for(
        org, namespace, edge, memory_key, suite, content_sha256, revision, target_kind
    )
    mine, other_mine = suite_results.split_sets(rows, content_sha256, revision)
    theirs, other_theirs = await suite_results.sets_for(*args, target_kind=target_kind, tail=tail)
    return merge_group(mine, theirs), other_mine or other_theirs


# --- drafts ---------------------------------------------------------------------------


async def _their_pending(
    org: str,
    namespace: str,
    suite: str,
    case_ids: Sequence[str] | None,
    *,
    text: bool,
    conn: Any | None,
) -> tuple[datetime | None, list[tuple[str, str]], list[dict[str, Any]]]:
    """The boundary, the tail's marks, and the tail's pending drafts that no Postgres
    row dismisses and no Postgres revision holds. The two tail reads run at once: a
    write's transaction sits idle across one ClickHouse read at a time
    (`pg.idle_across_ch_write_ms`)."""
    edge, tail = await _edges(conn)
    marks, found = await asyncio.gather(
        suite_drafts.tail_marks(org, namespace, suite, tail, case_ids),
        suite_drafts.tail_pending(org, namespace, suite, tail, case_ids, text=text),
    )
    pairs = [(str(r["suite"]), str(r["case_id"])) for r in found]
    gone = await pg_suites.taken_or_dismissed(org, namespace, edge, pairs, conn=conn)
    kept = [_plain(r) for r, pair in zip(found, pairs, strict=True) if pair not in gone]
    return edge, marks, kept


async def pending(
    org: str,
    namespace: str,
    suite: str,
    case_ids: Sequence[str] | None = None,
    *,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    """`suite_drafts.pending` over the stores that hold the drafts."""
    if not pg.enabled():
        return await suite_drafts.pending(org, namespace, suite, case_ids)
    edge, marks, theirs = await _their_pending(
        org, namespace, suite, case_ids, text=True, conn=conn
    )
    lim = suite_drafts.MAX_SERVED
    mine = await pg_suites.pending(org, namespace, edge, suite, marks, lim, case_ids, conn=conn)
    both = [_plain(r) for r in mine] + theirs
    return sorted(both, key=lambda r: (r["drafted_at"], r["case_id"]))[:lim]


async def pending_counts(
    org: str, namespace: str, suite: str = "", *, conn: Any | None = None
) -> dict[str, int]:
    """`suite_drafts.pending_counts` over the stores that hold the drafts."""
    if not pg.enabled():
        return await suite_drafts.pending_counts(org, namespace, suite)
    edge, marks, theirs = await _their_pending(org, namespace, suite, None, text=False, conn=conn)
    counts = Counter(await pg_suites.pending_counts(org, namespace, edge, suite, marks, conn=conn))
    counts.update(str(r["suite"]) for r in theirs)
    return dict(counts)


async def pending_ids(
    org: str, namespace: str, suite: str, case_ids: Sequence[str], *, conn: Any | None = None
) -> list[str]:
    """`suite_drafts.pending_ids` over the stores that hold the drafts."""
    if not pg.enabled():
        return await suite_drafts.pending_ids(org, namespace, suite, case_ids)
    edge, marks, theirs = await _their_pending(
        org, namespace, suite, case_ids, text=False, conn=conn
    )
    lim = max(1, len(case_ids))
    mine = await pg_suites.pending(org, namespace, edge, suite, marks, lim, case_ids, conn=conn)
    return sorted({str(r["case_id"]) for r in [*mine, *theirs]})


# --- writes ---------------------------------------------------------------------------


class Writing:
    """A write to one namespace's suites: under the Postgres authority, its transaction
    (`conn`), which every read of the write passes on."""

    def __init__(self, org: str, namespace: str, conn: Any | None) -> None:
        self.org = org
        self.namespace = namespace
        self.conn = conn

    async def insert(
        self,
        table: str,
        rows: list[dict[str, Any]],
        ch_insert: Callable[[list[dict[str, Any]]], Awaitable[None]],
    ) -> None:
        """Insert `rows` into the ClickHouse `table` with `ch_insert`, and under the
        Postgres authority into its Postgres table in the write's transaction, each with
        one new id."""
        if self.conn is None:
            await ch_insert(rows)
            return
        rows = [{**row, "id": str(uuid.uuid4())} for row in rows]
        send = await pg_suites.open_send(self.org, self.namespace, rmt_carry.send_bound_s())
        # A statement of the transaction answered after the send row committed: the
        # transaction, and its lock, were alive at that commit.
        await pg_suites.insert(self.conn, PG_TABLES[table], rows)
        if not send.may_send():
            raise OverloadedError("the regression suite write took too long to start; retry")
        with rmt_carry.under_lease(send.started + pg_suites.SEND_START_S):
            await ch_insert(rows)
        await pg_suites.close_send(self.conn, self.org, self.namespace, send)


@asynccontextmanager
async def writing(org: str, namespace: str, *, exclusive: bool = False) -> AsyncIterator[Writing]:
    """The block's suite write to the namespace (`Writing`): under the Postgres
    authority one transaction holding the namespace's lock, `exclusive` for a publish,
    committed when the block ends (`pg_suites.writing`)."""
    if not pg.enabled():
        yield Writing(org, namespace, None)
        return
    async with pg_suites.writing(org, namespace, exclusive=exclusive) as conn:
        yield Writing(org, namespace, conn)
