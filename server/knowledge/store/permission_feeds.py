"""The statements of `loom.permission_feeds` (docs/architecture/document-sources.md
#permission-feeds): one row per mirrored source in a content namespace whose kind keeps its
permission evidence in a feed. Postgres mode only: a mirror leg of a ClickHouse-only or Lite
deployment reads no feed row, and no turn there writes one.

Every write goes in a transaction of its own (`pg.execute_in_transaction`): a lost commit
answer of a gap's write must not read as a write that did not happen.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any, NamedTuple

from server.core import pg
from server.knowledge.domain.permission_feeds import FeedRow


class FeedKey(NamedTuple):
    """One feed row's key: the mirror namespace and the source's id."""

    org: str
    namespace: str
    source_id: str


def _row(r: Any) -> FeedRow:
    return FeedRow(str(r["cursor"]), r["t0"], r["drained_to"], r["gap_at"], int(r["page_size"]))


async def evidence(
    org: str, pairs: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], FeedRow | None]:
    """For each (namespace, source id) of `pairs` whose namespace is a content namespace,
    its feed row, read now and from Postgres in one statement; None for a pair of such a
    namespace with no row. A pair of any other namespace is left out."""
    wanted = sorted(set(pairs))
    if not wanted:
        return {}
    rows = await pg.fetch(
        "/* knowledge:permission_feeds_evidence */ "
        "SELECT w.namespace, w.source_id, f.org IS NOT NULL AS found, "
        "f.cursor, f.t0, f.drained_to, f.gap_at, f.page_size "
        "FROM unnest($2::text[], $3::text[]) AS w(namespace, source_id) "
        "JOIN loom.content_namespaces AS n ON n.org = $1 AND n.namespace = w.namespace "
        "LEFT JOIN loom.permission_feeds AS f "
        "ON f.org = $1 AND f.namespace = w.namespace AND f.source_id = w.source_id",
        org,
        [namespace for namespace, _ in wanted],
        [source for _, source in wanted],
    )
    return {
        (str(r["namespace"]), str(r["source_id"])): _row(r) if r["found"] else None for r in rows
    }


async def read(key: FeedKey) -> FeedRow | None:
    """The row of `key`, read now; None for none."""
    row = await pg.fetchrow(
        "SELECT cursor, t0, drained_to, gap_at, page_size FROM loom.permission_feeds "
        "WHERE org = $1 AND namespace = $2 AND source_id = $3",
        *key,
    )
    return None if row is None else _row(row)


async def listed(key: FeedKey, *, started_at: datetime, cursor: str) -> None:
    """A permissions listing of `key` that started at `started_at` completed, `cursor` being
    the feed's cursor taken in the turn that started it, before its list reads ('' for none
    taken then): one statement sets `t0` to the start (never back). A feed with no cursor
    yet, or whose gap was recorded up to the start, resumes from `cursor`, drained to the
    listing's start, and the gap is cleared, so a change made while the listing ran is
    drained after it; with no cursor given it stays as it was. A feed with no gap keeps its
    own cursor and drained time, which run on from before the listing. A gap recorded after
    the listing started stays: only a later listing closes it."""
    await pg.execute_in_transaction(
        "INSERT INTO loom.permission_feeds AS f (org, namespace, source_id, cursor, t0, "
        "drained_to) VALUES ($1, $2, $3, $4, $5, $5) "
        "ON CONFLICT (org, namespace, source_id) DO UPDATE SET "
        "cursor = CASE WHEN $4 <> '' AND (f.cursor = '' OR f.gap_at <= $5) THEN $4 "
        "ELSE f.cursor END, "
        "drained_to = CASE WHEN $4 <> '' AND (f.cursor = '' OR f.gap_at <= $5) THEN $5 "
        "ELSE f.drained_to END, "
        "t0 = GREATEST(f.t0, $5), "
        "gap_at = CASE WHEN $4 <> '' AND f.gap_at <= $5 THEN NULL ELSE f.gap_at END, "
        "updated_at = now()",
        *key,
        cursor,
        started_at,
    )


async def advance(
    key: FeedKey, *, read_from: str, cursor: str, drained_to: datetime | None
) -> bool:
    """Move `key`'s feed on to `cursor`, drained to `drained_to` (never back; None keeps
    it), in one statement, once the writer acknowledged every change read from `read_from`:
    only while the row still resumes from `read_from` with no gap, so a listing that reset
    the cursor meanwhile, or a gap another process recorded, keeps the row as it is. Whether
    it moved."""
    status = await pg.execute_in_transaction(
        "UPDATE loom.permission_feeds SET cursor = $5, "
        "drained_to = GREATEST(drained_to, $6), updated_at = now() "
        "WHERE org = $1 AND namespace = $2 AND source_id = $3 AND cursor = $4 "
        "AND gap_at IS NULL",
        *key,
        read_from,
        cursor,
        drained_to,
    )
    return status.endswith(" 1")


async def set_page_size(key: FeedKey, page_size: int) -> None:
    """The changes the next drain of `key`'s feed asks for in a page (0 for the setting's)."""
    await pg.execute_in_transaction(
        "UPDATE loom.permission_feeds SET page_size = $4, updated_at = now() "
        "WHERE org = $1 AND namespace = $2 AND source_id = $3",
        *key,
        page_size,
    )


async def record_gap(key: FeedKey, at: datetime) -> None:
    """A gap in `key`'s feed found at `at`: the upstream refused its cursor or reset it. The
    latest gap is kept, so a listing that started before it does not clear it."""
    await pg.execute_in_transaction(
        "UPDATE loom.permission_feeds SET gap_at = GREATEST(gap_at, $4), updated_at = now() "
        "WHERE org = $1 AND namespace = $2 AND source_id = $3",
        *key,
        at,
    )


async def mark_restored(org: str, namespaces: Sequence[str], at: datetime) -> int:
    """A gap at `at` on every feed row of `namespaces`, whose copies a restore brought back
    from a backup: their mirrored reads admit nobody until a permissions listing that
    started after it completes. The rows marked."""
    if not namespaces:
        return 0
    status = await pg.execute_in_transaction(
        "UPDATE loom.permission_feeds SET gap_at = GREATEST(gap_at, $3), updated_at = now() "
        "WHERE org = $1 AND namespace = ANY($2::text[])",
        org,
        sorted(set(namespaces)),
        at,
    )
    return int(status.rsplit(" ", 1)[-1])


async def delete_namespaces(conn: Any, org: str, namespaces: Sequence[str]) -> None:
    """Delete the feed rows of `namespaces`, in `conn`'s transaction: the namespace step of
    an erasure, which drops their content (`content_erasure`)."""
    await conn.execute(
        "DELETE FROM loom.permission_feeds WHERE org = $1 AND namespace = ANY($2::text[])",
        org,
        sorted(set(namespaces)),
    )


__all__ = [
    "FeedKey",
    "advance",
    "delete_namespaces",
    "evidence",
    "listed",
    "mark_restored",
    "read",
    "record_gap",
    "set_page_size",
]
