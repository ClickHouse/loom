"""`loom.decision_mining`: the mining state of each document a mining source stores
(`server.knowledge.app.decision_mining` writes it; docs/features/knowledge.md#mining-decisions).

One row per (source, document address), a ReplacingMergeTree on `version`: a write sends
the whole row, and every read is `FINAL`. A row holds the document's address, the
revision to mine and where its mining stands, never its text. It has no TTL: a row leaves
with its document (`forget`) or with its namespace (the erasure step).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core import governance_journal
from server.core.datetimes import as_aware_utc
from server.core.repo_base import _CHClient, _default_client, query_all_sliced

TABLE: Final = "loom.decision_mining"
# The states of a row not settled at its revision: chosen once ripe.
OPEN_STATES: Final = ("pending", "queued", "waiting")
# `source_id` as stored: an alias of that name would stand for the column in the WHERE
# clause, and a text compared with a UUID list matches nothing.
_COLUMNS = (
    "namespace, source_id, doc_namespace, source_uri, revision, "
    "origin, said_at, ripe_at, state, reason, tries, waits, mined_revision, mined_at, "
    "spent_usd, version"
)
_OPEN = "state IN ('pending', 'queued', 'waiting')"
# A chat document waiting for its channel's notice, or for the channel's entry: not counted
# as pending, since it may not be mined yet.
_HELD = "(state = 'waiting' AND reason IN ('pending_notice', 'no_entry'))"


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
    ch: _CHClient | None = None,
) -> list[MiningRow]:
    """Up to `limit` open rows of each of `source_ids` that are ripe at `now`, each
    source's rows with a failed try first (a wait keeps the count), so one that ran out of
    read time after a late start gets the most of the pass, then newest said first: one
    statement for every source."""
    if not source_ids:
        return []
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE org = {{org:String}} "
        f"AND source_id IN {{ids:Array(UUID)}} AND {_OPEN} "
        "AND ripe_at <= {now:DateTime64(3, 'UTC')} "
        "ORDER BY source_id, tries > 0 DESC, said_at DESC, doc_namespace, source_uri "
        "LIMIT {per:UInt32} BY source_id LIMIT {all:UInt32}",
        {
            "org": org,
            "ids": sorted(set(source_ids)),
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


async def counts(
    org: str, source_ids: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, Counts]:
    """source id -> its `Counts`, for each of `source_ids` with a row: one statement for
    every source."""
    if not source_ids:
        return {}
    rows = await (ch or _default_client()).query_all(
        "SELECT source_id, "
        f"countIf({_OPEN} AND NOT {_HELD}) AS pending, countIf(state = 'mined') AS mined, "
        "countIf(state = 'failed') AS failed, max(mined_at) AS last_mined_at, "
        "argMaxIf(reason, version, reason != '' AND "
        f"({_OPEN} OR state = 'failed')) AS newest_reason "
        f"FROM {TABLE} FINAL WHERE org = {{org:String}} AND source_id IN {{ids:Array(UUID)}} "
        "GROUP BY source_id",
        {"org": org, "ids": sorted(set(source_ids))},
    )
    return {
        str(r["source_id"]): Counts(
            pending=int(r["pending"]),
            mined=int(r["mined"]),
            failed=int(r["failed"]),
            last_mined_at=as_aware_utc(r["last_mined_at"]) if r["last_mined_at"] else None,
            reason=str(r["newest_reason"]),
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
    "counts",
    "forget",
    "held_counts",
    "rows_of",
    "ripe_batch",
    "write",
]
