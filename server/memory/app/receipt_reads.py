"""The reads of the served receipts that other modules call, each run by its statement
of `server/memory/store/receipt_reads.py`: three of one item, which take the client, and
the readers of every memory key of a namespace."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, time, timedelta
from typing import Any

from server.core.datetimes import naive_utc_now
from server.memory.app.served_reads import RECALL_OPS
from server.memory.domain.read_receipts import RevisionCounts, RunTally, ServedPair
from server.memory.store import receipt_reads


async def revision_pairs(
    ch: Any,
    org: str,
    ns: str,
    kind: str,
    key: str,
    *,
    since: datetime,
    until: datetime,
    limit: int,
) -> list[ServedPair]:
    """The item's served (version, content hash) pairs in [`since`, `until`), most
    recently served first, at most `limit`."""
    return await receipt_reads.revision_pairs(
        ch, org, ns, kind, key, since=since, until=until, limit=limit
    )


async def revision_counts(
    ch: Any,
    org: str,
    ns: str,
    kind: str,
    key: str,
    *,
    since: datetime,
    until: datetime,
    groups: Sequence[Sequence[tuple[int, str]]],
) -> list[RevisionCounts]:
    """The item's served reads in [`since`, `until`) counted for each group of pairs,
    numbered from 1 in the order given."""
    return await receipt_reads.revision_counts(
        ch, org, ns, kind, key, since=since, until=until, groups=groups
    )


async def run_tally(
    ch: Any,
    org: str,
    ns: str,
    kind: str,
    key: str,
    *,
    since: datetime,
    until: datetime,
    groups: Sequence[Sequence[tuple[int, str]]],
    run_namespaces: Sequence[str],
    listed: int,
) -> list[RunTally]:
    """The run labels of the item's served reads in [`since`, `until`), counted for
    each group of pairs by the run rows `run_namespaces` hold for them, with the
    `listed` readable labels served most recently."""
    return await receipt_reads.run_tally(
        ch,
        org,
        ns,
        kind,
        key,
        since=since,
        until=until,
        groups=groups,
        run_namespaces=run_namespaces,
        listed=listed,
    )


async def broad_readers(
    org: str,
    namespace: str,
    *,
    window_days: int,
    min_readers: int,
    min_days: int,
    limit: int,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's memory keys that at least `min_readers` readers
    were served in the last `window_days` UTC dates, today among them, or that were
    served on at least `min_days` of those dates: each with its `item_key`, `readers`,
    `sessions` and `days`. The reads counted are the recall operations', the ones a
    served day is written for."""
    first_day = naive_utc_now().date() - timedelta(days=window_days - 1)
    return await receipt_reads.broad_readers(
        org,
        namespace,
        since=datetime.combine(first_day, time.min),
        recall_ops=RECALL_OPS,
        min_readers=min_readers,
        min_days=min_days,
        limit=limit,
    )
