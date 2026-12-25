"""The statements the absent-share guard reads per partition, on clickhouse-local over the
production tables: how many live copies an assigned source owns in each partition its
copies were put with, and the partition of each copy a turn observed absent."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.knowledge.domain.assigned_source import assigned_prefix
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import sources
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

SOURCE = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"


def _copy(
    n: int,
    partition: str | None,
    *,
    source: str = SOURCE,
    actor: str = SYNC_WORKER_ACTOR,
    superseded: bool = False,
) -> str:
    """One `loom.documents` row: a copy of `source` put with `partition` (None for a copy
    whose metadata names none)."""
    metadata = {"source_document_id": f"doc-{n}"}
    if partition is not None:
        metadata["source_partition"] = partition
    uri = f"{assigned_prefix(source)}{n:04d}"
    gone = "now()" if superseded else "NULL"
    return f"('acme', 'team', '{uri}', 'text', '{json.dumps(metadata)}', 1, {gone}, '{actor}')"


def _documents(*rows: str) -> LocalCH:
    return LocalCH(
        ddl("documents"),
        "INSERT INTO loom.documents (org, namespace, source_uri, content, metadata, version, "
        "superseded_at, actor) VALUES " + ", ".join(rows),
    )


def _held() -> list[str]:
    rows = [_copy(n, "eu-west") for n in range(5)]
    rows += [_copy(n, "us-east") for n in range(5, 8)]
    rows += [_copy(8, None), _copy(9, "")]
    # Not the source's live copies: retired, another source's and another writer's.
    rows += [_copy(10, "eu-west", superseded=True), _copy(11, "eu-west", source=OTHER)]
    rows += [_copy(12, "eu-west", actor="someone")]
    return rows


async def test_the_copies_by_partition_count_every_live_copy_before_the_limit() -> None:
    """Fails when the total leaves out the copies of the partitions past the limit, when a
    copy of no partition is not counted under '', or when a retired copy, another
    source's or another writer's is counted."""
    ch: Any = _documents(*_held())

    whole = await sources.count_assigned_copies_by_partition(
        "acme", "team", SOURCE, limit=10, ch=ch
    )
    cut = await sources.count_assigned_copies_by_partition("acme", "team", SOURCE, limit=1, ch=ch)

    assert whole == (10, {"eu-west": 5, "us-east": 3, "": 2})
    assert cut == (10, {"eu-west": 5})
    empty = await sources.count_assigned_copies_by_partition(
        "acme", "team", OTHER + "0", limit=10, ch=ch
    )
    assert empty == (0, {})


async def test_an_observed_copy_reads_the_partition_it_was_put_with() -> None:
    """Fails when an observed copy's partition is not read from the copy, or when an
    address the source holds no live copy at is answered."""
    ch: Any = _documents(*_held())
    prefix = assigned_prefix(SOURCE)

    found = await sources.assigned_partitions(
        "acme",
        "team",
        SOURCE,
        [f"{prefix}0001", f"{prefix}0006", f"{prefix}0008", f"{prefix}0010", f"{prefix}9999"],
        ch=ch,
    )

    assert found == {f"{prefix}0001": "eu-west", f"{prefix}0006": "us-east", f"{prefix}0008": ""}
