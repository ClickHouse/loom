"""The audit chain's erased markers (`loom.audit_removal_markers`): before any statement
deletes read receipts (a namespace's, a reader's, a person's, an org's), it writes one
marker per receipt it will remove, with the receipt's time and record hash
(`audit_chain.RECEIPT_HASH_SQL`). A recount of a sealed window then reads the removal as
an erasure, never as a deletion. Only receipts from the receipt stream's start
(`RECEIPTS_FROM_SQL`) are marked: no seal holds an earlier one. A step run again writes
the markers again, which the recount's distinct set absorbs. A marker is kept past the
longest receipt retention the setting accepts, so expiry covers its window first whatever
the retention is later raised to."""

from __future__ import annotations

from typing import Any, Final

from server.core.ch import QUORUM_SETTINGS, class_timeout_s, statement_timeout
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import current_saga, scoped_where
from server.insights.domain.audit_chain import (
    ERASED_KEEP_MARGIN,
    RECEIPT_HASH_SQL,
    RECEIPTS_FROM_SQL,
)
from server.settings.catalog import receipt_retention_cap_days

MARKERS: Final = "loom.audit_removal_markers"


def _insert_sql(table: str, where: str) -> str:
    """The markers of the receipts of `table` that `where` takes, each dropped at its
    `drop_after`, `marker_keep_days` past the receipt."""
    return (
        f"INSERT INTO {MARKERS} (stream, reason, record_ts, record_hash, erasure_id, drop_after) "
        f"SELECT 'receipts', 'erased', toDateTime64(ts, 3, 'UTC'), {RECEIPT_HASH_SQL}, "
        "{marker_erasure:String}, ts + toIntervalDay({marker_keep_days:UInt32}) "
        f"FROM {table} WHERE ({where}) AND ts >= ({RECEIPTS_FROM_SQL})"
    )


async def mark_erased(
    table: str, *, where: str, params: dict[str, Any], ch: _CHClient | None = None
) -> None:
    """One erased marker per receipt of `table` that the delete of `where` (its whole
    predicate, `org` included) under `params` removes, written before it as a quorum
    insert under the delete's deadline class. The predicate is scoped as a saga step's
    statement runs (`scoped_where`), which leaves an org deletion's, run outside any
    step, as it is. Raises when the insert fails, so the delete never runs unmarked."""
    where, params = scoped_where(table, where, params)
    keep_days = receipt_retention_cap_days() + ERASED_KEEP_MARGIN.days
    bound = {**params, "marker_erasure": current_saga()[0], "marker_keep_days": keep_days}
    with statement_timeout(class_timeout_s("ddl")):
        await (ch or _default_client()).execute(
            _insert_sql(table, where), params=bound, settings=QUORUM_SETTINGS
        )
