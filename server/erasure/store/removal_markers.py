"""The audit chain's markers of removed receipts (`loom.audit_removal_markers`): before any
statement deletes read receipts, it writes one marker per receipt it will remove, with the
receipt's time and record hash (`audit_chain.RECEIPT_HASH_SQL`), its reason and the id of
what removed it: `erased` for an erasure's step (a namespace's, a reader's, a person's),
under the erasure's saga id, and for an org's deletion, with an empty removal id
(`mark_erased`); `revoked` under the source's id and learned time for a revocation purge
(`server/erasure/app/receipt_markers.py`). A recount of a sealed window then reads the
removal as lawful, never as a deletion. Only receipts from the receipt stream's start
(`RECEIPTS_FROM_SQL`) are marked: no seal holds an earlier one. A step run again writes
the markers again, which the recount's distinct set absorbs. The verifier drops a marker
once expiry covers its window; its TTL, past the longest receipt retention the setting
accepts, is the outer bound, so expiry covers its window first whatever the retention is
later raised to. The receipts are marked a slice of consecutive hours at a time, each
slice's insert and check bounded by `MARK_SLICE_MAX` receipts. Each insert goes without a
deduplication token (`CHClient.execute(dedup=False)`), and the delete runs only once a read
finds each slice's receipts, those stamped before its first insert, all marked."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from server.core.ch import (
    class_timeout_s,
    decision_reads,
    removal_quorum,
    sequential_reads,
    statement_timeout,
)
from server.core.datetimes import naive_utc_now_seconds as _now
from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import current_saga
from server.insights.domain.audit_chain import (
    MARKERS,
    RECEIPT_HASH_SQL,
    RECEIPTS_FROM_SQL,
    REMOVED_KEEP_MARGIN,
    REMOVED_SQL,
    RemovedReason,
    stream_start,
)
from server.settings.catalog import receipt_retention_cap_days

# A slice's markers are written and checked up to this many times, the later runs a second
# and then two seconds apart: a run marks a receipt that an async insert landed after the
# insert before it, and a self-hosted replica that had not fetched the markers' part when
# the check read it has fetched it by then.
MARK_ATTEMPTS = 3  # not a setting: covers inserts in flight and replica lag, not a load
MARK_RETRY_S = 1.0  # not a setting: the first pause between attempts, a part fetch's time
# not a setting: the receipts one slice's insert hashes and its check keys in memory, so
# neither grows with the scope; 2,000,000 took 7 s and 340 MiB to mark and 13 s and 186 MiB
# to check, well inside the DDL deadline. An hour holding more is a slice of its own.
MARK_SLICE_MAX = 2_000_000


class ReceiptStreamUnknown(RuntimeError):
    """The migration ledger names no start for the receipt stream: no receipt is deleted
    while the markers it needs cannot be placed."""


class MarkersShort(RuntimeError):
    """A slice's receipts that the delete removes include one no marker names after the
    slice's last attempt: no receipt is deleted while one of them has no marker."""


def _hours_sql(table: str, where: str) -> str:
    """How many receipts of `table` that `where` takes from the stream's start each hour
    holds, by hour."""
    return (
        f"SELECT toStartOfHour(ts) AS h, count() AS n FROM {table} "
        f"WHERE ({where}) AND ts >= {{marker_from:DateTime}} GROUP BY h ORDER BY h"
    )


def _slice_sql(table: str, where: str) -> str:
    """The receipts of `table` that `where` takes in one slice, `[marker_from, marker_to)`."""
    return (
        f"FROM {table} WHERE ({where}) AND ts >= {{marker_from:DateTime}} "
        "AND ts < {marker_to:DateTime}"
    )


def _slice_starts(hours: list[dict[str, Any]]) -> list[datetime]:
    """Where each slice after the first starts: at the hour (of `_hours_sql`'s rows) whose
    receipts would take the slice before it past `MARK_SLICE_MAX`."""
    starts: list[datetime] = []
    total = 0
    for row in hours:
        n = int(row["n"])
        if total and total + n > MARK_SLICE_MAX:
            starts.append(to_naive_utc(row["h"]))
            total = 0
        total += n
    return starts


def _key(record_hash: str) -> str:
    """A record hash's first 128 bits, the key `_unmarked`'s sets hold: 16 bytes where the hex
    text takes 64, and two receipts' keys match only by a collision of SHA-256 cut to 128
    bits."""
    return f"reinterpretAsUInt128(unhex(substring({record_hash}, 1, 32)))"


def _unmarked(scope: str) -> str:
    """The condition that a receipt of `scope`, one slice's `FROM ... WHERE` clause, is one
    no marker of a removed receipt (either reason) of the slice's hours (a range of the
    markers' key) names, whatever duplicates a retried step wrote. The markers read are
    those of the scope's receipts, so the set it holds is bounded by the slice, not by
    every removal's markers of its hours."""
    return (
        f"{_key(RECEIPT_HASH_SQL)} NOT IN (SELECT {_key('record_hash')} FROM {MARKERS} "
        f"WHERE {REMOVED_SQL} "
        "AND record_ts >= {marker_from:DateTime} AND record_ts < {marker_to:DateTime} "
        f"AND {_key('record_hash')} IN (SELECT {_key(RECEIPT_HASH_SQL)} {scope}))"
    )


def _insert_sql(table: str, where: str, *, retry: bool) -> str:
    """The markers of the receipts of one slice of `table` that `where` takes, under the
    removal's reason and id, on a retry only those of the receipts still unmarked, each
    dropped by TTL at its `drop_after`, `marker_keep_days` past the receipt."""
    scope = _slice_sql(table, where)
    if retry:
        scope += f" AND {_unmarked(scope)}"
    return (
        f"INSERT INTO {MARKERS} (stream, reason, record_ts, record_hash, removal_id, drop_after) "
        f"SELECT 'receipts', {{marker_reason:String}}, toDateTime64(ts, 3, 'UTC'), "
        f"{RECEIPT_HASH_SQL}, {{marker_removal:String}}, "
        f"ts + toIntervalDay({{marker_keep_days:UInt32}}) {scope}"
    )


def _unmarked_sql(table: str, where: str) -> str:
    """How many receipts of one slice of `table` that `where` takes no marker of a removed
    receipt names."""
    scope = _slice_sql(table, where)
    return f"SELECT count() AS unmarked {scope} AND {_unmarked(scope)}"


async def _mark_slice(
    ch: _CHClient, table: str, where: str, piece: dict[str, Any], quorum: dict[str, Any]
) -> int:
    """Writes one slice's markers, then those its check still finds missing, up to
    `MARK_ATTEMPTS` inserts in all: how many receipts the last check finds unmarked."""
    for attempt in range(MARK_ATTEMPTS):
        if attempt:
            await asyncio.sleep(MARK_RETRY_S * attempt)
        await ch.execute(
            _insert_sql(table, where, retry=attempt > 0),
            params=piece,
            settings=quorum,
            dedup=False,
        )
        # A read, not the insert's rows written, which cannot show a receipt it missed.
        checked = await ch.query_one(_unmarked_sql(table, where), params=piece)
        assert checked is not None  # an aggregate with no GROUP BY answers one row
        unmarked = int(checked["unmarked"])
        if not unmarked:
            return 0
    return unmarked


async def mark_erased(
    table: str, where: str, params: dict[str, Any], *, ch: _CHClient | None = None
) -> None:
    """The `erased` markers, under the running erasure's saga id ('' outside one, as for an
    org's deletion), of the receipts of `table` that the delete of `where` under `params`
    removes (`mark`)."""
    await mark(table, where, params, reason="erased", removal_id=current_saga()[0], ch=ch)


async def mark(
    table: str,
    where: str,
    params: dict[str, Any],
    *,
    reason: RemovedReason,
    removal_id: str,
    ch: _CHClient | None = None,
) -> None:
    """One marker, of `reason` under `removal_id`, per receipt of `table` that the delete
    of `where` (its whole predicate, `org` included, as the delete runs it) under `params`
    removes, written before it, a slice at a time: consecutive hours from the stream's
    start holding at most `MARK_SLICE_MAX` receipts, an hour past it alone, the last slice
    running to the time its first insert begins. Each slice is a replica count, one quorum
    insert and its check, each under the delete's deadline class, so the marking of a large
    scope is bounded by its largest hour. A receipt stamped after the last slice lies in a
    window no seal holds yet, as a window is sealed `audit_checkpoint_grace_seconds` after it
    closes, so the delete may take it unmarked, and a reader still active cannot keep the
    step from finishing.

    Each statement decides which receipts are marked, so none reads the query condition
    cache. After each insert, a sequentially consistent read checks the slice's receipts:
    on SharedMergeTree and a single server it sees the insert it follows, while on a
    self-hosted ReplicatedMergeTree it waits only for inserts sent with
    `insert_quorum_parallel = 0`, so it can reach a replica that lacks the markers; the
    slice's later attempts (`_mark_slice`) wait that out. Raises when the stream's start
    cannot be read, an insert fails or the slice's last check still finds a receipt
    unmarked (`MarkersShort`), so the delete never runs unmarked."""
    ch = ch or _default_client()
    with statement_timeout(class_timeout_s("ddl")), decision_reads(), sequential_reads():
        start = stream_start(await ch.query_one(RECEIPTS_FROM_SQL))
        if start is None:
            raise ReceiptStreamUnknown(f"no start of the receipt stream before deleting {table}")
        bound = {
            **params,
            "marker_from": start,
            "marker_reason": reason,
            "marker_removal": removal_id,
            "marker_keep_days": receipt_retention_cap_days() + REMOVED_KEEP_MARGIN.days,
        }
        hours = await ch.query_all(_hours_sql(table, where), params=bound)
        if not hours:
            return
        starts = [start, *_slice_starts(hours)]
        for lo, hi in zip(starts, [*starts[1:], None], strict=True):
            # The bound follows the replica read, so receipts stamped in a second before it
            # are in the slice. Retries keep it.
            quorum = await removal_quorum(ch, MARKERS)
            piece = {**bound, "marker_from": lo, "marker_to": hi or _now()}
            unmarked = await _mark_slice(ch, table, where, piece, quorum)
            if unmarked:
                raise MarkersShort(
                    f"unmarked receipts of {table} from {lo:%Y-%m-%d %H:%M}: {unmarked}"
                )
