"""The statements on `loom.decision_rederivations`: the decision versions a privacy removal
stripped while another source still supports them, each waiting for the remaining sources'
words to state it again (docs/architecture/decision-lineage.md, "Re-derivation";
`server.memory.app.decision_rederive` writes and reads it).

One row per (decision key, record id), a ReplacingMergeTree on `version`, every read
`FINAL`: a write sends the whole row at a version above the one read, so the last write
wins. A pending row is written over only under the decision's review lease, by a writer
that read it again under the lease and found it pending as it was
(`decision_rederive._unmoved`), so a copy of the worker holding an older read never turns
an ended row back. A row holds references only: no word of any source. A decision purge
deletes the decision's pending rows (`decision_purge._AFTER_GRAPH`); a row that ended stays
until a namespace erasure, since its removal's counts read it (`receipt`). A later removal
that strips a version again writes over the version's row, so an earlier removal's counts
no longer include that version.
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core.ch import own_write_reads
from server.core.ch_writes import committed_insert_settings
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.memory.domain.decision_rederive import (
    DONE,
    MOVED,
    NEVER_QUEUED,
    ON_FAIL_MOVE,
    ON_FAIL_PURGE,
    PENDING,
    PURGED,
    address_of,
    ref_of,
)
from server.memory.domain.decision_removal import DocRef
from server.memory.domain.lineage import MemoryKey

TABLE: Final = "loom.decision_rederivations"
# Every column of a row, the table's whole set
# (tests/unit/test_repository_column_sets_match_schema.py).
COLUMNS: Final = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "memory_key",
    "record_id",
    "removal_id",
    "cause",
    "due_at",
    "sources",
    "scrub",
    "state",
    "on_fail",
    "reason",
    "spent_usd",
    "tries",
    "released",
    "next_at",
    "version",
)
_SELECTED: Final = ", ".join(COLUMNS)
# not a setting: a read of a slice's rows that answers more is a defect, not a page.
_ROWS_MAX: Final = 100_000
# The decisions of one namespace holding a pending row, as (agent, user_id, session_id,
# memory_key), for a statement that leaves them out (`review_queue`); it binds `org` and
# `ns`.
PENDING_KEYS_SQL: Final = (
    f"SELECT agent, user_id, session_id, memory_key FROM {TABLE} FINAL"
    f" WHERE org = {{org:String}} AND namespace = {{ns:String}} AND state = '{PENDING}'"
)
# The rows of versions a removal queued, which its cap counts (`was_queued`).
_NEVER_QUEUED: Final = ", ".join(f"'{r}'" for r in NEVER_QUEUED)
_ENDED: Final = f"('{PURGED}', '{MOVED}')"
_QUEUED: Final = f"NOT (state IN {_ENDED} AND reason IN ({_NEVER_QUEUED}))"
# The decisions of one namespace whose active record a narrowing's row stated again from
# the collection's sources (a version a person stood behind among them), as (agent,
# user_id, session_id, memory_key, record_id); it binds `org` and `ns`.
RETURNED_SQL: Final = (
    f"SELECT agent, user_id, session_id, memory_key, record_id FROM {TABLE} FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String}"
    f" AND on_fail = '{ON_FAIL_MOVE}' AND state = '{DONE}'"
)


@dataclass(frozen=True, slots=True)
class Rederivation:
    """One stripped version's row, as stored. `scrub`: the decision's memory versions the
    removal's purge redacts, as the pass that queued the version read them before its
    strip: the strip changes the version's statement, so a later read no longer maps these
    memory versions to it. `released`: the worker may try the version, which it may not
    until the removal's pass purged those memory versions."""

    key: MemoryKey
    record_id: str
    removal_id: str
    cause: str
    due_at: datetime
    sources: tuple[DocRef, ...]
    state: str
    scrub: tuple[int, ...] = ()
    on_fail: str = ON_FAIL_PURGE
    reason: str = ""
    spent_usd: float = 0.0
    tries: int = 0
    released: bool = False
    next_at: datetime | None = None
    version: int = 0

    def moved(self, **changes: Any) -> Rederivation:
        """The row with `changes`, at a version above the one read."""
        return dataclasses.replace(self, version=max(self.version + 1, time.time_ns()), **changes)


def _decode(r: Mapping[str, Any]) -> Rederivation:
    return Rederivation(
        key=(
            str(r["namespace"]),
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            str(r["memory_key"]),
        ),
        record_id=str(r["record_id"]),
        removal_id=str(r["removal_id"]),
        cause=str(r["cause"]),
        due_at=as_aware_utc(r["due_at"]),
        sources=tuple(ref_of(a) for a in r["sources"]),
        state=str(r["state"]),
        scrub=tuple(int(n) for n in r["scrub"]),
        on_fail=str(r["on_fail"]),
        reason=str(r["reason"]),
        spent_usd=float(r["spent_usd"]),
        tries=int(r["tries"]),
        released=bool(r["released"]),
        next_at=as_aware_utc(r["next_at"]),
        version=int(r["version"]),
    )


def _row(org: str, d: Rederivation) -> dict[str, Any]:
    namespace, agent, user_id, session_id, memory_key = d.key
    return {
        "org": org,
        "namespace": namespace,
        "agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "memory_key": memory_key,
        "record_id": d.record_id,
        "removal_id": d.removal_id,
        "cause": d.cause,
        "due_at": to_naive_utc(d.due_at),
        "sources": [address_of(s) for s in d.sources],
        "scrub": list(d.scrub),
        "state": d.state,
        "on_fail": d.on_fail,
        "reason": d.reason,
        "spent_usd": float(d.spent_usd),
        "tries": int(d.tries),
        "released": bool(d.released),
        "next_at": to_naive_utc(d.next_at or d.due_at),
        "version": d.version or time.time_ns(),
    }


async def write(org: str, rows: Sequence[Rederivation], *, ch: _CHClient | None = None) -> None:
    """Store `rows` whole, each at the version it carries (`time_ns()` for 0). The caller
    holds each decision's review lease."""
    if rows:
        await (ch or _default_client()).insert(
            TABLE, [_row(org, d) for d in rows], settings=committed_insert_settings()
        )


_KEY_WHERE: Final = (
    "org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}"
    " AND user_id = {user_id:String} AND session_id = {session_id:String}"
    " AND memory_key = {key:String}"
)


async def of_key(org: str, key: MemoryKey, *, ch: _CHClient | None = None) -> list[Rederivation]:
    """Every row of the decision `key`, any state, read where its last write went."""
    namespace, agent, user_id, session_id, memory_key = key
    with own_write_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT {_SELECTED} FROM {TABLE} FINAL WHERE {_KEY_WHERE} ORDER BY record_id",
            {
                "org": org,
                "ns": namespace,
                "agent": agent,
                "user_id": user_id,
                "session_id": session_id,
                "key": memory_key,
            },
        )
    return [_decode(r) for r in rows]


async def pending_of(
    org: str, keys: Collection[MemoryKey], *, ch: _CHClient | None = None
) -> dict[MemoryKey, set[str]]:
    """The record ids of each of `keys` that a pending row names; a key with none is
    absent. Keyed reads of a form field's worth of keys each."""
    if not keys:
        return {}
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""SELECT namespace, agent, user_id, session_id, memory_key, record_id
        FROM {TABLE} FINAL
        WHERE org = {{org:String}}
          AND (namespace, agent, user_id, session_id, memory_key)
              IN {{keys:Array(Tuple(String, String, String, String, String))}}
          AND state = '{PENDING}'
        LIMIT {{lim:UInt32}}""",
        {"org": org, "keys": sorted(set(keys))},
        "keys",
        ceiling=_ROWS_MAX,
    )
    return _record_ids(rows)


async def returned_of(
    org: str, keys: Collection[MemoryKey], *, ch: _CHClient | None = None
) -> dict[MemoryKey, dict[str, tuple[int, ...]]]:
    """The record ids of each of `keys` that a narrowing's row stated again from the
    collection's sources (`RETURNED_SQL`'s rows), each with the memory versions that held
    its words before (`Rederivation.scrub`); a key with none is absent. Keyed reads of a
    form field's worth of keys each."""
    if not keys:
        return {}
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""SELECT namespace, agent, user_id, session_id, memory_key, record_id, scrub
        FROM {TABLE} FINAL
        WHERE org = {{org:String}}
          AND (namespace, agent, user_id, session_id, memory_key)
              IN {{keys:Array(Tuple(String, String, String, String, String))}}
          AND on_fail = '{ON_FAIL_MOVE}' AND state = '{DONE}'
        LIMIT {{lim:UInt32}}""",
        {"org": org, "keys": sorted(set(keys))},
        "keys",
        ceiling=_ROWS_MAX,
    )
    out: dict[MemoryKey, dict[str, tuple[int, ...]]] = {}
    for r in rows:
        out.setdefault(_key_of(r), {})[str(r["record_id"])] = tuple(int(n) for n in r["scrub"])
    return out


def _record_ids(rows: Sequence[Mapping[str, Any]]) -> dict[MemoryKey, set[str]]:
    """The record ids of `rows` by the decision key each names."""
    out: dict[MemoryKey, set[str]] = {}
    for r in rows:
        out.setdefault(_key_of(r), set()).add(str(r["record_id"]))
    return out


def _key_of(row: Mapping[str, Any]) -> MemoryKey:
    """The decision key a row names."""
    return (
        str(row["namespace"]),
        str(row["agent"]),
        str(row["user_id"]),
        str(row["session_id"]),
        str(row["memory_key"]),
    )


async def late(
    now: datetime, limit: int, *, refused: Collection[str] = (), ch: _CHClient | None = None
) -> list[tuple[str, Rederivation]]:
    """Up to `limit` pending rows of every org but `refused` past their deadline by `now`,
    whatever their next try, the earliest deadline first, each with its org."""
    return await _pending("due_at <= {now:DateTime64(3, 'UTC')}", "due_at", now, limit, refused, ch)


async def due(
    now: datetime, limit: int, *, refused: Collection[str] = (), ch: _CHClient | None = None
) -> list[tuple[str, Rederivation]]:
    """Up to `limit` released pending rows of every org but `refused` whose next try came
    by `now` and whose deadline did not, each with its org: the earliest next try first,
    then the earliest deadline. A row that waited (a cost cap, an org hold) or failed has
    its next try moved past now, so it goes behind every row whose try came before, and
    one namespace's waiting rows never fill the read ahead of another org's. A read of its
    own beside `late`, so rows whose purge keeps waiting never crowd out a try."""
    return await _pending(
        "released AND next_at <= {now:DateTime64(3, 'UTC')}"
        " AND due_at > {now:DateTime64(3, 'UTC')}",
        "next_at, due_at",
        now,
        limit,
        refused,
        ch,
    )


# A scan of every org's pending rows reads only the granules whose state index holds one
# (`state_set`), so the rows that ended, which stay until a namespace erasure, add index
# reads only. Exact mode reads the other parts' rows of each kept key too, so FINAL keeps
# its newest version: a row that ended in a part the index skips is never read as the
# pending one an older part holds.
_PENDING_SETTINGS: Final = (
    "SETTINGS use_skip_indexes_if_final = 1, use_skip_indexes_if_final_exact_mode = 1"
)


async def _pending(
    when: str,
    order: str,
    now: datetime,
    limit: int,
    refused: Collection[str],
    ch: _CHClient | None,
) -> list[tuple[str, Rederivation]]:
    rows = await (ch or _default_client()).query_all(
        f"""SELECT {_SELECTED} FROM {TABLE} FINAL
        WHERE state = '{PENDING}' AND org NOT IN {{refused:Array(String)}} AND {when}
        ORDER BY {order}, org, namespace, memory_key, record_id
        LIMIT {{limit:UInt32}}
        {_PENDING_SETTINGS}""",
        {"refused": sorted(set(refused)), "now": to_naive_utc(now), "limit": limit},
    )
    return [(str(r["org"]), _decode(r)) for r in rows]


async def removal_count(org: str, removal_id: str, *, ch: _CHClient | None = None) -> int:
    """How many versions the removal queued in its passes: its rows but those of versions
    purged in a pass without being queued (`was_queued`)."""
    with own_write_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT count() AS n FROM {TABLE} FINAL"
            f" WHERE org = {{org:String}} AND removal_id = {{rid:String}} AND {_QUEUED}",
            {"org": org, "rid": removal_id},
        )
    return int(row["n"]) if row else 0


@dataclass(frozen=True, slots=True)
class Receipt:
    """What one removal's re-derivation came to: the versions written again from their
    remaining sources, those purged (a narrowing's moved among them), those still waiting,
    and what the model calls cost."""

    rederived: int
    purged: int
    pending: int
    spent_usd: float


async def receipt(org: str, removal_id: str, *, ch: _CHClient | None = None) -> Receipt:
    """The removal's counts, read from its rows: a version a later removal stripped again
    is that removal's, one row a version."""
    row = await (ch or _default_client()).query_one(
        f"""SELECT countIf(state = '{DONE}') AS rederived, countIf(state IN {_ENDED}) AS purged,
               countIf(state = '{PENDING}') AS pending, sum(spent_usd) AS spent
        FROM {TABLE} FINAL WHERE org = {{org:String}} AND removal_id = {{rid:String}}""",
        {"org": org, "rid": removal_id},
    )
    if row is None:
        return Receipt(0, 0, 0, 0.0)
    return Receipt(
        int(row["rederived"]), int(row["purged"]), int(row["pending"]), float(row["spent"] or 0.0)
    )


__all__ = [
    "COLUMNS",
    "PENDING_KEYS_SQL",
    "RETURNED_SQL",
    "TABLE",
    "Receipt",
    "Rederivation",
    "due",
    "late",
    "of_key",
    "pending_of",
    "receipt",
    "removal_count",
    "returned_of",
    "write",
]
