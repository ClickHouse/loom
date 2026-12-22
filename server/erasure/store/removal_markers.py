"""The audit chain's erased markers (`loom.audit_removal_markers`): before any statement
deletes read receipts (a namespace's, a reader's, a person's, an org's), it writes one
marker per receipt it will remove, with the receipt's time and record hash
(`audit_chain.RECEIPT_HASH_SQL`). A recount of a sealed window then reads the removal as
an erasure, never as a deletion. Only receipts from the receipt stream's start
(`RECEIPTS_FROM_SQL`) are marked: no seal holds an earlier one. A step run again writes
the markers again, which the recount's distinct set absorbs. The verifier drops a marker
once expiry covers its window; its TTL, past the longest receipt retention the setting
accepts, is the outer bound, so expiry covers its window first whatever the retention is
later raised to. Each insert goes without a deduplication token
(`CHClient.execute(dedup=False)`), and the delete runs only once a read finds each month's
receipts, those stamped before its first insert, all marked."""

from __future__ import annotations

import asyncio
from typing import Any

from server.core.ch import (
    QUORUM_SETTINGS,
    class_timeout_s,
    decision_reads,
    sequential_reads,
    statement_timeout,
)
from server.core.datetimes import naive_utc_now_seconds as _now
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import current_saga
from server.insights.domain.audit_chain import (
    ERASED_KEEP_MARGIN,
    MARKERS,
    RECEIPT_HASH_SQL,
    RECEIPTS_FROM_SQL,
    stream_start,
)
from server.settings.catalog import receipt_retention_cap_days

# A month's markers are written and checked up to this many times, the later runs a second
# and then two seconds apart: a run marks a receipt that an async insert landed after the
# insert before it, and a self-hosted replica that had not fetched the markers' part when
# the check read it has fetched it by then.
MARK_ATTEMPTS = 3  # not a setting: covers inserts in flight and replica lag, not a load
MARK_RETRY_S = 1.0  # not a setting: the first pause between attempts, a part fetch's time


class ReceiptStreamUnknown(RuntimeError):
    """The migration ledger names no start for the receipt stream: no receipt is deleted
    while the markers it needs cannot be placed."""


class MarkersShort(RuntimeError):
    """A month's receipts that the delete removes include one no erased marker names after
    the month's last attempt: no receipt is deleted while one of them has no marker."""


def _months_sql(table: str, where: str) -> str:
    """The months (`toYYYYMM(ts)`, the tables' partition) holding a receipt of `table`
    that `where` takes from the stream's start."""
    return (
        f"SELECT DISTINCT toYYYYMM(ts) AS m FROM {table} "
        f"WHERE ({where}) AND ts >= {{marker_from:DateTime}} ORDER BY m"
    )


def _month_sql(table: str, where: str) -> str:
    """The receipts of one month of `table` that `where` takes from the stream's start."""
    return (
        f"FROM {table} WHERE ({where}) AND ts >= {{marker_from:DateTime}} "
        "AND toYYYYMM(ts) = {marker_month:UInt32}"
    )


def _key(record_hash: str) -> str:
    """A record hash's first 128 bits, the key `_unmarked`'s sets hold: 16 bytes where the hex
    text takes 64, and two receipts' keys match only by a collision of SHA-256 cut to 128
    bits."""
    return f"reinterpretAsUInt128(unhex(substring({record_hash}, 1, 32)))"


def _unmarked(scope: str) -> str:
    """The condition that a receipt of `scope`, one month's `FROM ... WHERE` clause, is one
    no erased marker of that month (the markers' partition) names, whatever duplicates a
    retried step wrote. The markers read are those of the scope's receipts, so the set it
    holds is bounded by the scope's month, not by every erasure's markers of that month."""
    return (
        f"{_key(RECEIPT_HASH_SQL)} NOT IN (SELECT {_key('record_hash')} FROM {MARKERS} "
        "WHERE stream = 'receipts' AND reason = 'erased' "
        "AND toYYYYMM(record_ts) = {marker_month:UInt32} "
        f"AND {_key('record_hash')} IN (SELECT {_key(RECEIPT_HASH_SQL)} {scope}))"
    )


def _insert_sql(table: str, where: str, *, retry: bool) -> str:
    """The markers of the receipts of one month of `table` that `where` takes, on a retry
    only those of the receipts still unmarked, each dropped by TTL at its `drop_after`,
    `marker_keep_days` past the receipt."""
    scope = _month_sql(table, where)
    if retry:
        scope += f" AND {_unmarked(scope)}"
    return (
        f"INSERT INTO {MARKERS} (stream, reason, record_ts, record_hash, erasure_id, drop_after) "
        f"SELECT 'receipts', 'erased', toDateTime64(ts, 3, 'UTC'), {RECEIPT_HASH_SQL}, "
        "{marker_erasure:String}, ts + toIntervalDay({marker_keep_days:UInt32}) "
        f"{scope}"
    )


def _unmarked_sql(table: str, where: str) -> str:
    """How many receipts of one month of `table` that `where` takes, stamped before the
    month's first insert (`marker_to`), no erased marker names. One stamped later lies in a
    window no seal holds yet, as a window is sealed `audit_checkpoint_grace_seconds` after
    it closes, so the delete may take it unmarked, and a reader still active cannot keep
    the step from finishing."""
    scope = f"{_month_sql(table, where)} AND ts < {{marker_to:DateTime}}"
    return f"SELECT count() AS unmarked {scope} AND {_unmarked(scope)}"


async def _mark_month(ch: _CHClient, table: str, where: str, month: dict[str, Any]) -> int:
    """Writes one month's markers, then those its check still finds missing, up to
    `MARK_ATTEMPTS` inserts in all: how many receipts the last check finds unmarked."""
    for attempt in range(MARK_ATTEMPTS):
        if attempt:
            await asyncio.sleep(MARK_RETRY_S * attempt)
        await ch.execute(
            _insert_sql(table, where, retry=attempt > 0),
            params=month,
            settings=QUORUM_SETTINGS,
            dedup=False,
        )
        # A read, not the insert's rows written: chDB's summary of a command has none.
        checked = await ch.query_one(_unmarked_sql(table, where), params=month)
        assert checked is not None  # an aggregate with no GROUP BY answers one row
        unmarked = int(checked["unmarked"])
        if not unmarked:
            return 0
    return unmarked


async def mark_erased(
    table: str, where: str, params: dict[str, Any], *, ch: _CHClient | None = None
) -> None:
    """One erased marker per receipt of `table` that the delete of `where` (its whole
    predicate, `org` included, as the delete runs it) under `params` removes, written
    before it: one quorum insert per month that holds such a receipt, each under the
    delete's deadline class, so the marking of a large scope is bounded by its largest
    month. Each statement decides which receipts are marked, so none reads the query
    condition cache. After each insert, a sequentially consistent read checks the month's
    receipts: on SharedMergeTree and a single server it sees the insert it follows, while
    on a self-hosted ReplicatedMergeTree it waits only for inserts sent with
    `insert_quorum_parallel = 0`, so it can reach a replica that lacks the markers; the
    month's later attempts (`_mark_month`) wait that out. Raises when the stream's start
    cannot be read, an insert fails or the month's last check still finds a receipt
    unmarked (`MarkersShort`), so the delete never runs unmarked."""
    ch = ch or _default_client()
    with statement_timeout(class_timeout_s("ddl")), decision_reads(), sequential_reads():
        start = stream_start(await ch.query_one(RECEIPTS_FROM_SQL))
        if start is None:
            raise ReceiptStreamUnknown(f"no start of the receipt stream before deleting {table}")
        bound = {
            **params,
            "marker_from": start,
            "marker_erasure": current_saga()[0],
            "marker_keep_days": receipt_retention_cap_days() + ERASED_KEEP_MARGIN.days,
        }
        months = await ch.query_all(_months_sql(table, where), params=bound)
        for row in months:
            month = {**bound, "marker_month": int(row["m"]), "marker_to": _now()}
            unmarked = await _mark_month(ch, table, where, month)
            if unmarked:
                raise MarkersShort(f"unmarked receipts of {table} in {row['m']}: {unmarked}")
