"""The reads of one item's served receipts that other planes call: each takes the client
and runs the statement of `server/memory/store/receipt_reads.py`."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.memory.domain.read_receipts import RevisionCounts, ServedPair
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
