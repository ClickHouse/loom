"""The clear pass empties the vectors `loom.chunks` still holds for the namespaces whose
vector is in `loom.chunk_ivf`, one partition a pass, and only once nothing can read them.

A defect these fail on: a pass that clears while a replica of an older build runs (it
reads the chunks' vectors), on a coded column (which refuses an empty array), beside an
unfinished mutation (an erasure's delete waits behind it), sooner after the last clear
than a purge's interval (a purge that met it waits that long), a purge that stops at a
mutation of the table left out of those intervals, more than one partition a pass, an
access mirror's or a derived shadow's vectors, a partition id spliced into the mutation
unchecked, a read of the vectors themselves to find the partitions, or a statement
ClickHouse could not answer that fails the pass at once, or one it refused that is sent
again.
"""

from __future__ import annotations

import ast
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import BackendUnavailableError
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
    monkeypatch.setattr(worker, "yield_seconds", lambda: 0.0)
    worker.reset()
    yield client
    worker.reset()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The worker's monotonic clock, and the waits between its retries, which move it."""
    now = [1_000.0]

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(worker.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(worker.asyncio, "sleep", sleep)
    return now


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


@pytest.mark.parametrize(
    "partition", ["2025-01", "202501' OR 1", "", "20250101", "abcdef", "202501\n", "\u0662" * 6]
)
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
    ch: _CH, clock: list[float]
) -> None:
    now = clock
    ch.pending = []
    assert await worker._pass() == {"idle": "done"}
    held = len(ch.calls)
    now[0] += worker.QUIET_SECONDS - 1
    assert await worker._pass() == {"idle": "quiet"}
    assert len(ch.calls) == held
    now[0] += 1
    ch.pending = [("202503", 2)]
    assert await worker._pass() == {"partition": "202503", "rows": 2, "partitions_left": 1}


def test_the_gap_between_two_clears_outlasts_each_purge_that_yields_to_one() -> None:
    """A purge that meets an unfinished mutation of loom.chunks waits its whole interval,
    so a gap no shorter than the longest lets each run a pass between two clears, whatever
    its interval."""
    from server.workers.registry import worker_spec

    gap = worker.yield_seconds()
    intervals = [float(worker_spec(name).interval_seconds) for name in worker.YIELDS_TO]
    assert gap == max(intervals) and gap >= 3600


# The modules whose `unfinished_mutations` is a purge's check of an unfinished mutation
# of loom.chunks.
_CHUNK_MUTATION_CHECKS = frozenset(
    {"server.knowledge.store.document_purge", "server.knowledge.store.retired_purge"}
)


def _module_tree(module: str) -> ast.Module | None:
    """The syntax tree of `module`'s source file; None for a package or a missing file."""
    path = Path(__file__).resolve().parents[2].joinpath(*module.split(".")).with_suffix(".py")
    return ast.parse(path.read_text()) if path.is_file() else None


def _imported(tree: ast.Module) -> dict[str, str]:
    """Each name a `from x import y` of `tree` binds, to the module path `x.y`."""
    return {
        alias.asname or alias.name: f"{node.module}.{alias.name}"
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
        for alias in node.names
    }


def _checks_chunk_mutations(tree: ast.Module) -> bool:
    """Whether `tree` calls a purge's check of an unfinished mutation of loom.chunks."""
    names = _imported(tree)
    return any(
        isinstance(node, ast.Attribute)
        and node.attr == "unfinished_mutations"
        and isinstance(node.value, ast.Name)
        and names.get(node.value.id) in _CHUNK_MUTATION_CHECKS
        for node in ast.walk(tree)
    )


def _stops_at_a_chunk_mutation(module: str) -> bool:
    """Whether `module`, or a module of the knowledge plane's `app` it imports, calls such a
    check."""
    tree = _module_tree(module)
    if tree is None:
        return False
    names = _imported(tree).values()
    apps = (_module_tree(m) for m in names if m.startswith("server.knowledge.app."))
    return any(t is not None and _checks_chunk_mutations(t) for t in (tree, *apps))


def test_every_worker_whose_purge_stops_at_a_mutation_of_the_chunks_is_yielded_to() -> None:
    """The gap between two clears waits for each worker whose pass checks for an
    unfinished mutation of loom.chunks, and for no other."""
    from server.workers.registry import _WORKERS

    assert {w.name for w in _WORKERS if _stops_at_a_chunk_mutation(w.module)} == set(
        worker.YIELDS_TO
    )


async def test_the_next_clear_waits_a_purge_interval_after_the_last_finished(
    ch: _CH, clock: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gap runs from the first pass that found the last clear finished, and a purge's
    delete in it does not start it again: the clear is not held by a busy purge."""
    monkeypatch.setattr(worker, "yield_seconds", lambda: 600.0)
    assert await worker._pass() == {"idle": "yielding"}
    clock[0] += 600
    assert (await worker._pass())["partition"] == "202501"
    ch.mutations = 1  # the clear just sent
    assert await worker._pass() == {"idle": "mutations"}
    ch.mutations = 0
    assert await worker._pass() == {"idle": "yielding"}
    clock[0] += 300
    ch.mutations = 1  # a purge's delete, sent in the gap
    assert await worker._pass() == {"idle": "mutations"}
    ch.mutations = 0
    clock[0] += 299
    assert await worker._pass() == {"idle": "yielding"}
    clock[0] += 1
    ch.pending = ch.pending[1:]
    assert (await worker._pass())["partition"] == "202502"
    assert sum(c.startswith("ALTER TABLE") for c in ch.calls) == 2


async def test_a_statement_clickhouse_could_not_answer_is_sent_again_in_the_pass(
    ch: _CH, clock: list[float]
) -> None:
    unanswered = [BackendUnavailableError("down"), BackendUnavailableError("down")]
    read = ch.query_all

    async def query_all(sql: str, params: Any = None) -> list[dict[str, Any]]:
        if unanswered:
            raise unanswered.pop()
        return await read(sql, params)

    ch.query_all = query_all  # type: ignore[method-assign]
    assert (await worker._pass())["partition"] == "202501"
    assert clock[0] == 1_000 + 2 * worker.RETRY_SECONDS


async def test_a_retry_stops_within_half_the_pass_deadline(ch: _CH, clock: list[float]) -> None:
    async def query_one(sql: str, params: Any = None) -> dict[str, Any] | None:
        raise BackendUnavailableError("down")

    ch.query_one = query_one  # type: ignore[method-assign]
    with pytest.raises(BackendUnavailableError):
        await worker._pass()
    assert clock[0] - 1_000 <= worker.MAX_PASS_SECONDS / 2


async def test_a_statement_clickhouse_refused_is_not_sent_again(
    ch: _CH, clock: list[float]
) -> None:
    sent = []

    async def execute(sql: str, params: Any = None) -> None:
        sent.append(sql)
        raise ValueError("refused")

    ch.execute = execute  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="refused"):
        await worker._pass()
    assert len(sent) == 1 and clock[0] == 1_000
