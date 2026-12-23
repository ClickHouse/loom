"""The parts and the latency required read receipts cost (`audit_reads_required`), against
three real replicas (`replicated_ch`). Two Loom processes on one replica serve covered
reads twice as fast as the commit window writes parts, for ten minutes under `all`, and
the same reads for two minutes under `off`. ClickHouse's async-insert buffer groups both
processes' receipts, so the replica writes at most `1000 / audit_receipt_commit_ms` parts
a second into the receipt table whatever the read rate, merges keep its active parts in
a partition below a tenth of `parts_to_delay_insert`, no read is refused, and the commit
adds at most ADDED_P95_MS to the reads' p95."""

from __future__ import annotations

import asyncio
import dataclasses
import statistics
import time
from collections.abc import Awaitable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

import httpx
import pytest

from tests.integration._replica_shapes import ReplicaStack
from tests.integration._required_receipts import (
    AGENT,
    KEY,
    SETTING,
    WINDOW_SETTING,
    Readers,
    clear_settings,
    readers,
    store_setting,
)

pytestmark = [
    pytest.mark.replicated_ch,
    pytest.mark.slow,
    pytest.mark.lite_differs("Replicated tables need a replicated cluster; Lite is one node"),
]

WINDOW_MS = 50  # audit_receipt_commit_ms: at most 20 parts a second
# Each process's covered reads a second: together twice the parts the window allows, so
# reads that did not share a part would pass the bound.
READS_PER_S = 1000 // WINDOW_MS
ALL_S, OFF_S = 600.0, 120.0
# The part rate is counted over windows of this many seconds: a part's time is that of
# its write, which a slow write moves a little past the next one's.
RATE_WINDOW_S = 10
SAMPLE_S = 5.0  # between two counts of the active parts
ADDED_P95_MS = 100.0  # the most the commit may add to a covered read's p95

DELAY_SQL = "SELECT value FROM system.merge_tree_settings WHERE name = 'parts_to_delay_insert'"
PARTS_SQL = (
    "SELECT max(n) FROM (SELECT count() AS n FROM system.parts WHERE database = 'loom'"
    " AND table = 'read_receipts' AND active GROUP BY partition_id)"
)
# A replica fetches the parts another wrote (DownloadPart); NewPart is its own inserts'.
RATE_SQL = (
    "SELECT max(n) FROM (SELECT count() AS n FROM system.part_log"
    " WHERE database = 'loom' AND table = 'read_receipts' AND event_type = 'NewPart'"
    " AND event_time >= toDateTime({since:UInt32}) AND event_time < toDateTime({until:UInt32})"
    " GROUP BY toStartOfInterval(event_time, toIntervalSecond({w:UInt32})))"
)


@contextmanager
def _replica(shape: ReplicaStack, i: int) -> Iterator[Any]:
    client = shape.client(i)
    try:
        yield client
    finally:
        client.close()


async def _read(client: httpx.AsyncClient, at: Readers, bearer: str) -> tuple[float, int]:
    """`memory.get` of `KEY` from `at`'s server: its wall time in ms, and its status."""
    body = {"org": at.org, "namespace": at.namespace, "agent": AGENT, "memory_key": KEY}
    started = time.perf_counter()
    r = await client.post(
        f"{at.base}/v1/memory.get", json=body, headers={"Authorization": f"Bearer {bearer}"}
    )
    return (time.perf_counter() - started) * 1000, r.status_code


async def _load(at: Sequence[Readers], seconds: float) -> list[tuple[float, int]]:
    """READS_PER_S reads a second of each of `at` on its own server for `seconds`, the
    bot's and the person's in turn, each sent on time whether or not the ones before it
    answered; what `_read` answers for each."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        sent: list[asyncio.Task[tuple[float, int]]] = []
        start = time.monotonic()
        for n in range(int(seconds * READS_PER_S)):
            await asyncio.sleep(max(0.0, start + n / READS_PER_S - time.monotonic()))
            for reader in at:
                bearer = reader.bot if n % 2 else reader.person
                sent.append(asyncio.create_task(_read(client, reader, bearer)))
        return await asyncio.gather(*sent)


def _active_parts(shape: ReplicaStack) -> int:
    """The most active parts of one partition of the receipt table on the first replica."""
    with _replica(shape, 0) as ch:
        [(parts,)] = ch.query(PARTS_SQL).result_rows
    return int(parts)


async def _with_peak_parts[T](load: Awaitable[T], shape: ReplicaStack) -> tuple[T, int]:
    """What `load` answers, and the most active parts of a partition seen while it ran,
    counted every SAMPLE_S."""
    task = asyncio.ensure_future(load)
    peak = 0
    while not task.done():
        peak = max(peak, await asyncio.to_thread(_active_parts, shape))
        await asyncio.wait({task}, timeout=SAMPLE_S)
    return task.result(), peak


def _busiest_window(shape: ReplicaStack, i: int, since: int, until: int) -> int:
    """The most parts inserts wrote into the receipt table on replica `i` in one
    RATE_WINDOW_S window between the epoch seconds `since` and `until`."""
    with _replica(shape, i) as ch:
        ch.command("SYSTEM FLUSH LOGS part_log")
        params = {"since": since, "until": until, "w": RATE_WINDOW_S}
        [(parts,)] = ch.query(RATE_SQL, parameters=params).result_rows
    return int(parts)


def _p95(answers: Sequence[tuple[float, int]]) -> float:
    return statistics.quantiles([ms for ms, _ in answers], n=20)[18]


def test_covered_reads_of_two_processes_keep_the_part_rate_and_the_latency_bounds(
    three_replica_shape: ReplicaStack,
) -> None:
    """Fails when two processes' covered reads do not share the buffer's parts (a setting
    that differs between callers, an adaptive wait), when merges fall behind the parts,
    when a read is refused, or when the commit adds more than ADDED_P95_MS at p95."""
    shape = three_replica_shape
    with shape.server("receipts-rate") as second:
        at = [
            dataclasses.replace(readers(shape.url, f"receipts-rate-{i}"), base=base)
            for i, base in enumerate((shape.url, second))
        ]
        try:
            store_setting(shape.url, WINDOW_SETTING, WINDOW_MS)
            off = asyncio.run(_load(at, OFF_S))
            store_setting(shape.url, SETTING, "all")
            since = int(time.time())
            covered, peak = asyncio.run(_with_peak_parts(_load(at, ALL_S), shape))
            until = int(time.time()) + 1
        finally:
            clear_settings(shape.url)
    refused = [status for _, status in off + covered if status != 200]
    assert refused == [], refused[:20]
    busiest = [_busiest_window(shape, i, since, until) for i in range(len(shape.ports))]
    assert max(busiest) <= RATE_WINDOW_S * 1000 // WINDOW_MS, busiest
    with _replica(shape, 0) as ch:
        [(delay,)] = ch.query(DELAY_SQL).result_rows
    assert peak < int(delay) // 10, (peak, delay)
    assert _p95(covered) - _p95(off) <= ADDED_P95_MS, (_p95(off), _p95(covered))
