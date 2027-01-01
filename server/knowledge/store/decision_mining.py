"""`loom.decision_mining`: the mining state of each document a mining source stores
(`server.knowledge.app.decision_mining` writes it; docs/features/knowledge.md#mining-decisions).

One row per (source, document address), a ReplacingMergeTree on `version`: a write sends
the whole row, and every read is `FINAL`. A row holds the document's address, the
revision to mine and where its mining stands, never its text. It has no TTL: a row leaves
with its document (`forget`) or with its namespace (the erasure step).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core import governance_journal
from server.core.datetimes import as_aware_utc
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.mining import QUEUED_SPENT

TABLE: Final = "loom.decision_mining"
# The states of a row not settled at its revision: chosen once ripe.
OPEN_STATES: Final = ("pending", "queued", "waiting")
# `source_id` as stored: an alias of that name would stand for the column in the WHERE
# clause, and a text compared with a UUID list matches nothing.
_COLUMNS = (
    "namespace, source_id, doc_namespace, source_uri, revision, "
    "origin, said_at, ripe_at, state, reason, tries, waits, mined_revision, mined_at, "
    "spent_usd, version, compare_keys"
)
_OPEN = "state IN ('pending', 'queued', 'waiting')"
# A chat document waiting for its channel's notice, or for the channel's entry: not counted
# as pending, since it may not be mined yet.
_HELD = "(state = 'waiting' AND reason IN ('pending_notice', 'no_entry'))"
# The version of a row a statement writes again from the stored one: past it, and past
# the version the caller read the clock for. The stored rows are filtered in an inner
# query, so a replaced column never stands for the stored one in the filter.
_NEXT_VERSION = "greatest(version + 1, {v:UInt64}) AS version"


@dataclass(frozen=True, slots=True)
class MiningRow:
    """One document's mining state, as stored."""

    namespace: str  # the source's namespace, where its decisions are written
    source_id: str
    doc_namespace: str  # where the document is stored
    source_uri: str
    revision: str  # the revision to mine (`mining.mined_revision`)
    origin: str
    said_at: datetime
    ripe_at: datetime
    state: str  # `OPEN_STATES`, `mined`, `skipped` or `failed`
    reason: str = ""
    tries: int = 0
    waits: int = 0
    mined_revision: str = ""
    mined_at: datetime | None = None
    spent_usd: float = 0.0
    version: int = 0
    # Keys of decisions mined from the document that a mining of another link scope asked
    # to compare with the link scopes again (`ask_compare`): an open row that holds keys is
    # mined again at its revision, and a mined row keeps only the keys its last mining did
    # not compare, for the document's next mining.
    compare_keys: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[str, str, str]:
        return self.source_id, self.doc_namespace, self.source_uri


def _row(r: dict[str, Any]) -> MiningRow:
    return MiningRow(
        namespace=str(r["namespace"]),
        source_id=str(r["source_id"]),
        doc_namespace=str(r["doc_namespace"]),
        source_uri=str(r["source_uri"]),
        revision=str(r["revision"]),
        origin=str(r["origin"]),
        said_at=as_aware_utc(r["said_at"]),
        ripe_at=as_aware_utc(r["ripe_at"]),
        state=str(r["state"]),
        reason=str(r["reason"]),
        tries=int(r["tries"]),
        waits=int(r["waits"]),
        mined_revision=str(r["mined_revision"]),
        mined_at=as_aware_utc(r["mined_at"]) if r.get("mined_at") is not None else None,
        spent_usd=float(r["spent_usd"]),
        version=int(r["version"]),
        compare_keys=tuple(str(k) for k in r.get("compare_keys") or ()),
    )


async def rows_of(
    org: str, keys: Sequence[tuple[str, str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str, str], MiningRow]:
    """The rows of `keys` (source id, document namespace, address) that exist: keyed reads
    of a form field's worth of keys each. No key, no read."""
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE org = {{org:String}} AND "
        "(source_id, doc_namespace, source_uri) IN {keys:Array(Tuple(UUID, String, String))}",
        {"org": org, "keys": sorted(set(keys))},
        "keys",
    )
    found = [_row(r) for r in rows]
    return {r.key: r for r in found}


async def write(org: str, rows: Sequence[MiningRow], *, ch: _CHClient | None = None) -> None:
    """Store `rows` whole, each with the version the caller gave it."""
    if rows:
        await (ch or _default_client()).insert(
            TABLE, [{"org": org, **dataclasses.asdict(r)} for r in rows]
        )


async def ripe_batch(
    org: str,
    source_ids: Sequence[str],
    now: datetime,
    limit: int,
    *,
    spent: Collection[str] = (),
    ch: _CHClient | None = None,
) -> list[MiningRow]:
    """Up to `limit` open rows of each of `source_ids` that are ripe at `now`, each
    source's rows with a failed try first (a wait keeps the count), so one that ran out of
    read time after a late start gets the most of the pass, then newest said first, but
    the queued rows of the sources of `spent`, whose budget has nothing left to mine them
    with: one statement for every source."""
    if not source_ids:
        return []
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE org = {{org:String}} "
        f"AND source_id IN {{ids:Array(UUID)}} AND {_OPEN} "
        "AND NOT (state = 'queued' AND source_id IN {spent:Array(UUID)}) "
        "AND ripe_at <= {now:DateTime64(3, 'UTC')} "
        "ORDER BY source_id, tries > 0 DESC, said_at DESC, doc_namespace, source_uri "
        "LIMIT {per:UInt32} BY source_id LIMIT {all:UInt32}",
        {
            "org": org,
            "ids": sorted(set(source_ids)),
            "spent": sorted(spent),
            "now": now,
            "per": limit,
            "all": limit * len(set(source_ids)),
        },
    )
    return [_row(r) for r in rows]


@dataclass(frozen=True, slots=True)
class Counts:
    """One source's documents by where their mining stands."""

    pending: int = 0  # not mined at their revision yet and not held: open rows
    mined: int = 0
    failed: int = 0  # given up on until written again
    last_mined_at: datetime | None = None
    reason: str = ""  # the newest reason of a row that waits or failed
    # Documents waiting for the source's daily mining budget: counted in `pending`.
    queued: int = 0
    # When its oldest document queued for a spent budget was queued, in nanoseconds; 0 when
    # none is. A row's version is its write's wall clock, and a queued row is written again
    # only once it is queued for another reason (`queue_ripe`), so its version tells when it
    # began to wait for the reason it holds; `ripe_at` is no such time, since a backlog's
    # documents were ripe long before a budget queued them. A paused budget's rows wait on
    # purpose.
    queued_since: int = 0


async def counts(
    org: str, source_ids: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, Counts]:
    """source id -> its `Counts`, for each of `source_ids` with a row: one statement for a
    form field's worth of sources. No source, no read."""
    rows = await query_all_sliced(
        ch or _default_client(),
        "SELECT source_id, "
        f"countIf({_OPEN} AND NOT {_HELD}) AS pending, countIf(state = 'mined') AS mined, "
        "countIf(state = 'failed') AS failed, max(mined_at) AS last_mined_at, "
        "argMaxIf(reason, version, reason != '' AND "
        f"({_OPEN} OR state = 'failed')) AS newest_reason, "
        "countIf(state = 'queued') AS queued, "
        "minIf(version, state = 'queued' AND reason = {spent:String}) AS queued_since "
        f"FROM {TABLE} FINAL WHERE org = {{org:String}} AND source_id IN {{ids:Array(UUID)}} "
        "GROUP BY source_id",
        {"org": org, "ids": sorted(set(source_ids)), "spent": QUEUED_SPENT},
        "ids",
    )
    return {
        str(r["source_id"]): Counts(
            pending=int(r["pending"]),
            mined=int(r["mined"]),
            failed=int(r["failed"]),
            last_mined_at=as_aware_utc(r["last_mined_at"]) if r["last_mined_at"] else None,
            reason=str(r["newest_reason"]),
            queued=int(r["queued"]),
            queued_since=int(r["queued_since"]),
        )
        for r in rows
    }


async def held_counts(
    keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> tuple[int, int]:
    """The chat documents of the sources `keys` (org, source id) waiting for their
    channel's notice (`pending_notice`) and for its entry (`no_entry`): one statement for
    every org, or one for each slice of keys a form field carries, the counts added up. No
    key, no read."""
    rows = await query_all_sliced(
        ch or _default_client(),
        "SELECT countIf(state = 'waiting' AND reason = 'pending_notice') AS notice, "
        "countIf(state = 'waiting' AND reason = 'no_entry') AS no_entry "
        f"FROM {TABLE} FINAL WHERE (org, source_id) IN {{keys:Array(Tuple(String, UUID))}}",
        {"keys": sorted(set(keys))},
        "keys",
    )
    return sum(int(r["notice"]) for r in rows), sum(int(r["no_entry"]) for r in rows)


async def queued_counts(
    org: str, source_ids: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """source id -> its documents waiting for its daily mining budget, for each of
    `source_ids` with any: one statement for a form field's worth of sources. No source,
    no read."""
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT toString(source_id) AS sid, count() AS n FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND source_id IN {ids:Array(UUID)} AND state = 'queued' "
        "GROUP BY source_id",
        {"org": org, "ids": sorted(set(source_ids))},
        "ids",
    )
    return {str(r["sid"]): int(r["n"]) for r in rows}


async def namespaces_of(
    org: str, source_ids: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, str]:
    """source id -> the namespace its decisions are written to, for each of `source_ids`
    (UUIDs) with a row: one statement over their ranges of the sort key."""
    if not source_ids:
        return {}
    rows = await (ch or _default_client()).query_all(
        f"SELECT toString(source_id) AS sid, any(namespace) AS ns FROM {TABLE} "
        "WHERE org = {org:String} AND source_id IN {ids:Array(UUID)} GROUP BY source_id",
        {"org": org, "ids": sorted(set(source_ids))},
    )
    return {str(r["sid"]): str(r["ns"]) for r in rows}


async def queue_ripe(
    org: str,
    source_id: str,
    now: datetime,
    reason: str,
    version: int,
    *,
    ch: _CHClient | None = None,
) -> None:
    """Queue for `reason` every pending row of the source that is ripe at `now`, and queue
    for it again every row queued for another reason, so a queued row's version tells when
    it began to wait for the reason it holds (`Counts.queued_since`): one statement that
    writes each such row again whole, every column a later build added included, its
    version past the stored one. Sent with no deduplication token: a retry selects again
    only the rows a cut attempt left."""
    await (ch or _default_client()).execute(
        f"INSERT INTO {TABLE} SELECT * REPLACE ('queued' AS state, {{reason:String}} AS reason, "
        f"{_NEXT_VERSION}) FROM (SELECT * FROM {TABLE} FINAL WHERE org = {{org:String}} "
        "AND source_id = {sid:UUID} "
        "AND (state = 'pending' OR (state = 'queued' AND reason != {reason:String})) "
        "AND ripe_at <= {now:DateTime64(3, 'UTC')})",
        params={"org": org, "sid": source_id, "now": now, "reason": reason, "v": version},
        dedup=False,
    )


async def reopen(
    org: str, source_id: str, reasons: Sequence[str], version: int, *, ch: _CHClient | None = None
) -> None:
    """Make pending again every row of the source skipped for one of `reasons`, so its
    next choice judges it by the options it then holds: one statement that writes each such
    row again whole, its version past the stored one. Sent with no deduplication token: a
    retry selects again only the rows a cut attempt left."""
    await (ch or _default_client()).execute(
        f"INSERT INTO {TABLE} SELECT * REPLACE ('pending' AS state, '' AS reason, "
        f"{_NEXT_VERSION}) FROM (SELECT * FROM {TABLE} FINAL WHERE org = {{org:String}} "
        "AND source_id = {sid:UUID} AND state = 'skipped' "
        "AND reason IN {reasons:Array(String)})",
        params={"org": org, "sid": source_id, "reasons": sorted(set(reasons)), "v": version},
        dedup=False,
    )


async def ask_compare(
    org: str,
    namespace: str,
    asks: Sequence[tuple[str, str, str]],
    version: int,
    *,
    ch: _CHClient | None = None,
) -> None:
    """Add to the row of each document of `asks` (document namespace, address, decision
    key) that a source of `namespace` holds, mined or open, the key its next mining
    compares with the link scopes again (`compare_keys`), and make a mined row pending, one
    that already holds the key too: one statement that writes each such row again whole,
    its version past the stored one. A row skipped or given up is left as it is. No ask, no
    statement. Sent with no deduplication token: a retry adds no key twice."""
    if not asks:
        return
    await (ch or _default_client()).execute(
        f"INSERT INTO {TABLE} SELECT * REPLACE (if(state = 'mined', 'pending', state) AS state, "
        "arraySort(arrayDistinct(arrayConcat(compare_keys, arrayMap(a -> a.3, arrayFilter("
        "a -> a.1 = doc_namespace AND a.2 = source_uri, "
        "{asks:Array(Tuple(String, String, String))}))))) AS compare_keys, "
        f"{_NEXT_VERSION}) FROM (SELECT * FROM {TABLE} FINAL WHERE org = {{org:String}} "
        "AND namespace = {ns:String} "
        "AND (doc_namespace, source_uri) IN {docs:Array(Tuple(String, String))} "
        "AND state IN ('mined', 'pending', 'queued', 'waiting'))",
        params={
            "org": org,
            "ns": namespace,
            "asks": sorted(set(asks)),
            "docs": sorted({(d, u) for d, u, _key in asks}),
            "v": version,
        },
        dedup=False,
    )


async def forget(
    org: str, doc_namespace: str, uris: Sequence[str], *, ch: _CHClient | None = None
) -> None:
    """Delete the rows of the documents `uris` of `doc_namespace`, whichever source holds
    them: a lightweight delete the address's bloom index serves. A housekeeping delete of
    the worker's own state, which records nothing (`knowledge.decision_mining`)."""
    if not uris:
        return
    with governance_journal.not_journalled("knowledge.decision_mining"):
        await (ch or _default_client()).execute(
            f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND doc_namespace = {{ns:String}} "
            "AND source_uri IN {uris:Array(String)}",
            params={"org": org, "ns": doc_namespace, "uris": sorted(set(uris))},
        )


__all__ = [
    "OPEN_STATES",
    "TABLE",
    "Counts",
    "MiningRow",
    "ask_compare",
    "counts",
    "forget",
    "held_counts",
    "namespaces_of",
    "queue_ripe",
    "queued_counts",
    "reopen",
    "rows_of",
    "ripe_batch",
    "write",
]
