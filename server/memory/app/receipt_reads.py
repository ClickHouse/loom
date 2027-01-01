"""The reads of the served receipts that other modules call, each run by its statement
of `server/memory/store/receipt_reads.py`: five of one item, which take the client, the
readers of every memory key of a namespace, and those of each row under some of its keys
that the request reads."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, time, timedelta
from typing import Any

from server.core import label_scope
from server.core.datetimes import naive_utc_now
from server.memory.app.served_reads import RECALL_OPS
from server.memory.domain.read_receipts import (
    ComparedRuns,
    RevisionCounts,
    RunsCost,
    RunTally,
    ServedPair,
)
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


async def run_comparison(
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
    task_set: Mapping[str, Sequence[str]],
    listed: int,
) -> list[ComparedRuns]:
    """The run labels of the item's served reads in [`since`, `until`) for the two
    `groups` of pairs, by the set of the groups each label was served, counted by the
    run rows `run_namespaces` hold for them and `task_set` takes, with the `listed`
    most frequent values of each run field."""
    return await receipt_reads.run_comparison(
        ch,
        org,
        ns,
        kind,
        key,
        since=since,
        until=until,
        groups=groups,
        run_namespaces=run_namespaces,
        task_set=task_set,
        listed=listed,
    )


async def runs_cost(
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
    task_set: Mapping[str, Sequence[str]],
    now: datetime,
) -> list[RunsCost]:
    """The agent execution cost of the runs `run_comparison` counts on each side, read
    with the same arguments: for each side, the runs whose cost is known, their turns
    and what those cost. `now` ends a run row that has not ended."""
    return await receipt_reads.runs_cost(
        ch,
        org,
        ns,
        kind,
        key,
        since=since,
        until=until,
        groups=groups,
        run_namespaces=run_namespaces,
        task_set=task_set,
        now=now,
    )


async def broad_readers(
    org: str,
    namespace: str,
    *,
    window_days: int,
    min_readers: int,
    min_days: int,
    limit: int,
    statuses: Sequence[str],
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's memory keys that at least `min_readers` readers
    were served in the last `window_days` UTC dates, today among them, or that were
    served on at least `min_days` of those dates: each with its `item_key`, `readers`,
    `sessions` and `days`. The reads counted are the recall operations', the ones a
    served day is written for. Once they reach `limit` keys, a key counts only where a
    live row the request's label scope admits holds it with a status of `statuses`. A
    key's counts take the receipts of every row under it, so they choose keys and count
    for no row (`row_readers`)."""
    return await receipt_reads.broad_readers(
        org,
        namespace,
        since=_window_start(window_days),
        recall_ops=RECALL_OPS,
        min_readers=min_readers,
        min_days=min_days,
        limit=limit,
        statuses=statuses,
        label=label_scope.without_requested(await label_scope.scope(org, [namespace])),
    )


async def row_readers(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    window_days: int,
    min_readers: int,
    min_days: int,
    limit: int,
    statuses: Sequence[str],
) -> list[dict[str, Any]]:
    """The live rows under `keys`, stored under the namespace's own name with a status of
    `statuses`, that the request's label scope admits and that at least `min_readers`
    readers were served in the last `window_days` UTC dates, today among them, or that
    were served on at least `min_days` of those dates, at most `limit` a slice of the keys:
    each with its memory id as `id`, its identity and key, `readers`, `sessions` and
    `days`. A recall read counts for the row whose version or search document its receipt
    names, or one of whose versions holds its hash, so a row the scope leaves out adds no
    reader to one it admits under the same key unless the two hold the same text."""
    return await receipt_reads.row_readers(
        org,
        namespace,
        keys,
        since=_window_start(window_days),
        recall_ops=RECALL_OPS,
        min_readers=min_readers,
        min_days=min_days,
        limit=limit,
        statuses=statuses,
        label=label_scope.without_requested(await label_scope.scope(org, [namespace])),
    )


def _window_start(window_days: int) -> datetime:
    """The first moment of the last `window_days` UTC dates, today among them."""
    first_day = naive_utc_now().date() - timedelta(days=window_days - 1)
    return datetime.combine(first_day, time.min)
