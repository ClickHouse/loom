"""The clear pass empties the vectors `loom.chunks` still holds for the namespaces whose
vector is in `loom.chunk_ivf`, one partition a pass, and only once nothing can read them.

A defect these fail on: a pass that clears while a replica of an older build runs (it
reads the chunks' vectors), on a coded column (which refuses an empty array), beside an
unfinished mutation (an erasure's delete waits behind it), more than one partition a
pass, an access mirror's or a derived shadow's vectors, a partition id spliced into the
mutation unchecked, or a read of the vectors themselves to find the partitions.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import pytest

from server.auth import machines
from server.knowledge.domain.vector_copy import VECTORS_IN_COPY_MIGRATION, keeps_vector_sql
from server.knowledge.store import chunk_vector_clear as store
from server.knowledge.workers import chunk_vector_clear as worker


class _CH:
    """Answers the clear pass's reads from its fields and records every statement."""

    def __init__(self, codec: str | None = "CODEC(NONE)") -> None:
        self.codec = codec
        self.mutations = 0
        self.pending: list[tuple[str, int]] = [("202501", 7), ("202502", 3)]
        self.calls: list[str] = []
        # whether every live replica runs the migration, and each migration asked about
        self.fleet_at = True
        self.asked: list[int] = []

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        self.calls.append(sql)
        if sql == store.PLAIN:
            return None if self.codec is None else {"compression_codec": self.codec}
        assert sql == store.UNFINISHED, sql
        return {"n": self.mutations}

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.calls.append(sql)
        assert sql == store.PENDING, sql
        return [{"p": p, "n": n} for p, n in self.pending]

    async def execute(self, sql: str, params: Any = None) -> None:
        self.calls.append(sql)


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CH]:
    client = _CH()

    async def fleet_at(_ch: Any, migration: int) -> bool:
        client.asked.append(migration)
        return client.fleet_at

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(worker, "get_client", lambda: client)
    monkeypatch.setattr(store, "_default_client", lambda: client)
    worker.reset()
    yield client
    worker.reset()


def test_the_vectors_cleared_are_those_of_every_namespace_but_a_mirror_or_a_shadow() -> None:
    dropped = f"notEmpty(embedding) AND NOT {keeps_vector_sql()}"
    assert "acl-" in keeps_vector_sql() and "~derived" in keeps_vector_sql()
    assert f"WHERE {dropped} GROUP BY p ORDER BY p" in store.PENDING
    assert store.CLEAR.startswith(
        "ALTER TABLE loom.chunks UPDATE embedding = CAST([] AS Array(BFloat16)) "
        "IN PARTITION ID '{partition}' WHERE "
    )
    assert f"WHERE {dropped} SETTINGS mutations_sync = 0" in store.CLEAR


def test_the_partitions_are_found_from_the_sizes_of_the_vectors_alone() -> None:
    """The count reads the arrays' sizes subcolumn, never the vectors."""
    assert "optimize_functions_to_subcolumns = 1" in store.PENDING
    assert "length(embedding)" not in store.PENDING and "embedding_dim" not in store.PENDING


@pytest.mark.parametrize(
    ("codec", "plain"),
    [
        ("CODEC(NONE)", True),
        ("", True),
        ("CODEC(Quantized('rabitq', 1024, 0), LZ4)", False),
        (None, False),
    ],
)
async def test_only_a_column_with_no_quantized_codec_is_plain(
    ch: _CH, codec: str | None, plain: bool
) -> None:
    ch.codec = codec
    assert await store.plain_column(ch) is plain  # type: ignore[arg-type]


@pytest.mark.parametrize("partition", ["2025-01", "202501' OR 1", "", "20250101", "abcdef"])
async def test_a_partition_id_of_another_form_is_refused(ch: _CH, partition: str) -> None:
    with pytest.raises(ValueError):
        await store.clear(partition, ch)  # type: ignore[arg-type]
    assert ch.calls == []


async def test_a_pass_clears_the_oldest_partition_left_and_nothing_else(ch: _CH) -> None:
    assert await worker._pass() == {"partition": "202501", "rows": 7, "partitions_left": 2}
    assert ch.asked == [VECTORS_IN_COPY_MIGRATION]
    assert ch.calls == [
        store.PLAIN,
        store.UNFINISHED,
        store.PENDING,
        store.CLEAR.replace("{partition}", "202501"),
    ]


async def test_nothing_is_read_while_a_replica_runs_an_older_build(ch: _CH) -> None:
    ch.fleet_at = False
    assert await worker._pass() == {"idle": "fleet"}
    assert ch.calls == []


async def test_a_coded_column_is_left_to_the_plain_rebuild_and_said_once(
    ch: _CH, caplog: pytest.LogCaptureFixture
) -> None:
    ch.codec = "CODEC(Quantized('rabitq', 1024, 0))"
    with caplog.at_level(logging.INFO, logger=worker.__name__):
        assert await worker._pass() == {"idle": "coded"}
        assert await worker._pass() == {"idle": "coded"}
    assert ch.calls == [store.PLAIN, store.PLAIN]
    assert sum("--plain" in r.getMessage() for r in caplog.records) == 1


async def test_an_unfinished_mutation_holds_the_clear(ch: _CH) -> None:
    ch.mutations = 1
    assert await worker._pass() == {"idle": "mutations"}
    assert ch.calls == [store.PLAIN, store.UNFINISHED]


async def test_a_table_with_nothing_left_is_read_again_an_hour_later(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000.0]
    monkeypatch.setattr(worker.time, "monotonic", lambda: now[0])
    ch.pending = []
    assert await worker._pass() == {"idle": "done"}
    held = len(ch.calls)
    now[0] += worker.QUIET_SECONDS - 1
    assert await worker._pass() == {"idle": "quiet"}
    assert len(ch.calls) == held
    now[0] += 1
    ch.pending = [("202503", 2)]
    assert await worker._pass() == {"partition": "202503", "rows": 2, "partitions_left": 1}
