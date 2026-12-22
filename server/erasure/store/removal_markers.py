"""The audit chain's erased markers (`loom.audit_removal_markers`): before any statement
deletes read receipts (a namespace's, a reader's, a person's, an org's), it writes one
marker per receipt it will remove, with the receipt's time and record hash
(`audit_chain.RECEIPT_HASH_SQL`). A recount of a sealed window then reads the removal as
an erasure, never as a deletion. Only receipts from the receipt stream's start
(`RECEIPTS_FROM_SQL`) are marked: no seal holds an earlier one. A step run again writes
the markers again, which the recount's distinct set absorbs. The verifier drops a marker
once expiry covers its window; its TTL, past the longest receipt retention the setting
accepts, is the outer bound, so expiry covers its window first whatever the retention is
later raised to. Each insert goes without a deduplication token, which names each block
by its index and would drop a retry's first blocks as a cut attempt's, whatever they hold:
the retry selects every receipt again, and a duplicate marker is absorbed as a step run
again is. The delete runs only once each month's insert wrote as many rows as the month
holds receipts to delete."""

from __future__ import annotations

from typing import Any

from server.core.ch import QUORUM_SETTINGS, class_timeout_s, decision_reads, statement_timeout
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


class ReceiptStreamUnknown(RuntimeError):
    """The migration ledger names no start for the receipt stream: no receipt is deleted
    while the markers it needs cannot be placed."""


class MarkersShort(RuntimeError):
    """A month's marker insert wrote fewer rows than the month holds receipts to delete:
    no receipt is deleted while one of them may have no marker."""


def _months_sql(table: str, where: str) -> str:
    """The months (`toYYYYMM(ts)`, the tables' partition) holding a receipt of `table`
    that `where` takes from the stream's start, each with its count of them."""
    return (
        f"SELECT toYYYYMM(ts) AS m, count() AS n FROM {table} "
        f"WHERE ({where}) AND ts >= {{marker_from:DateTime}} GROUP BY m ORDER BY m"
    )


def _insert_sql(table: str, where: str) -> str:
    """The markers of the receipts of one month of `table` that `where` takes, each
    dropped by TTL at its `drop_after`, `marker_keep_days` past the receipt."""
    return (
        f"INSERT INTO {MARKERS} (stream, reason, record_ts, record_hash, erasure_id, drop_after) "
        f"SELECT 'receipts', 'erased', toDateTime64(ts, 3, 'UTC'), {RECEIPT_HASH_SQL}, "
        "{marker_erasure:String}, ts + toIntervalDay({marker_keep_days:UInt32}) "
        f"FROM {table} WHERE ({where}) AND ts >= {{marker_from:DateTime}} "
        "AND toYYYYMM(ts) = {marker_month:UInt32}"
    )


async def mark_erased(
    table: str, where: str, params: dict[str, Any], *, ch: _CHClient | None = None
) -> None:
    """One erased marker per receipt of `table` that the delete of `where` (its whole
    predicate, `org` included, as the delete runs it) under `params` removes, written
    before it: one quorum insert per month that holds such a receipt, each under the
    delete's deadline class, so the marking of a large scope is bounded by its largest
    month. Each statement decides which receipts are marked, so none reads the query
    condition cache. Raises when the stream's start cannot be read, an insert fails or
    writes fewer rows than its month's count (`MarkersShort`), so the delete never runs
    unmarked."""
    ch = ch or _default_client()
    with statement_timeout(class_timeout_s("ddl")), decision_reads():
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
            month, n = int(row["m"]), int(row["n"])
            written = await ch.execute(
                _insert_sql(table, where),
                params={**bound, "marker_month": month},
                settings=QUORUM_SETTINGS,
                dedup=False,
            )
            if written < n:
                raise MarkersShort(f"{written} of {n} markers written for {table} in {month}")
