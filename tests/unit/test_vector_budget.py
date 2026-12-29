"""The vector index memory budget: the block model of a graph's loaded bytes, the room
a build is admitted against, the builds in flight, and the part counts.

A defect these fail on: a model that drifts from the allocator's blocks (an item that
spans two blocks, a block that does not double, a node rounded up), a constant factor
in place of the blocks, a build admitted past the budget or its org's share, its own
graph counted twice, a move to a scan or to clusters that holds a build slot or leaves
the graph it keeps serving uncounted, a budget that reads 0 from an unread cache size, a
part's graph
counted at another width than its table declares, a part count that passes its bound, a
part budget that reaches a table's own part limit, and an `IndexSpec` whose graphs the
budget does not count.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError
from server.core.schema import vector_index_ddl
from server.core.schema.vector_index_ddl import INDEX_TABLES
from server.core.vectors.index import arena, budget
from server.core.vectors.index import domain as vi
from server.core.vectors.index.classes import CLASS_INDEXES
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import INDEX_SPECS, MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.clock_fake import ManualClock

ROOT = Path(__file__).resolve().parents[2]
MiB = 1 << 20


def _reference(rows: int, dim: int, quantization: str, connections: int) -> int:
    """The allocator item by item: an item goes in the current block while it fits,
    else in a new block of twice the reserve, up to the largest."""
    vector = -(-arena.QUANTIZED_BYTES[quantization](dim) // 8) * 8
    node = arena.NODE_BYTES[connections]

    def reserve(item: int) -> tuple[int, int]:
        reserved = blocks = 0
        cap, free = 4 * MiB, 0
        for _ in range(rows):
            if free < item:
                cap = min(max(cap, 1 << (item - 1).bit_length()) * 2, 512 * MiB)
                reserved, blocks, free = reserved + cap, blocks + 1, cap - 16 - 1
            free -= item
        return reserved, blocks

    vectors, _ = reserve(vector)
    nodes, node_blocks = reserve(node)
    return vectors + nodes - 16 * node_blocks + 8 * rows + {"b1": 1_736, "i8": 12_488}[quantization]


@pytest.mark.parametrize("rows", [1, 2, 1_000, 31_000, 200_000, 1_000_000])
@pytest.mark.parametrize(("dim", "quantization"), [(64, "i8"), (1024, "i8"), (3072, "b1")])
def test_the_model_is_the_allocator_item_by_item(rows: int, dim: int, quantization: str) -> None:
    assert arena.model_bytes(rows, dim, quantization, 32) == _reference(rows, dim, quantization, 32)


@pytest.mark.parametrize(
    ("rows", "dim", "quantization", "grown"),
    [
        (10_000, 1024, "i8", 33_646_904),
        (30_000, 1024, "i8", 67_361_336),
        (60_000, 1024, "i8", 151_487_400),
        (100_000, 256, "i8", 118_252_952),
        (50_000, 64, "i8", 33_966_888),
        (120_000, 64, "i8", 68_081_304),
        (200_000, 64, "i8", 85_498_520),
        (300_000, 64, "i8", 153_407_368),
        (30_000, 3072, "b1", 33_796_152),
        (200_000, 3072, "b1", 186_151_064),
    ],
)
def test_the_model_matches_the_cache_growth_a_load_measured(
    rows: int, dim: int, quantization: str, grown: int
) -> None:
    """The growth of VectorSimilarityIndexCacheBytes when one graph of `rows` vectors
    at `quantization` and 32 connections loaded on ClickHouse 26.11, after the cache
    was dropped (`bench/vector_loaded_bytes.py`). `b1` is the deployment default: the
    tables declare it from 3,072 dimensions."""
    assert vector_index_ddl.width_quantization(dim) == quantization
    assert abs(arena.model_bytes(rows, dim, quantization, 32) - grown) <= 32


def test_no_rows_take_nothing_and_an_unknown_index_raises() -> None:
    assert arena.model_bytes(0, 64, "i8", 32) == 0
    with pytest.raises(KeyError):
        arena.model_bytes(10, 64, "f16", 32)
    with pytest.raises(KeyError):
        arena.model_bytes(10, 64, "i8", 16)


def test_a_partition_counts_one_graph_a_part() -> None:
    dim = 1024
    one = arena.model_bytes(20_000, dim, "i8", vector_index_ddl.MAX_CONNECTIONS)
    assert budget.graph_model_bytes([20_000, 20_000], dim, "i8") == 2 * one
    assert budget.graph_model_bytes([40_000], dim, "i8") != 2 * one  # no constant factor
    assert budget.graph_model_bytes([], dim, "i8") == 0


KEY_A = ("loom.chunk_vectors", "a", "docs")
KEY_B = ("loom.chunk_vectors", "b", "docs")
KEY_MEM = ("loom.memory_vectors", "a", "mem")


def test_the_room_names_the_budget_then_the_org_share(monkeypatch: pytest.MonkeyPatch) -> None:
    """Org `a` at half of the budget with a share of 0.5 is refused by its share; org
    `b` is not. Past the budget either is refused by the budget."""
    monkeypatch.setattr(settings, "vector_index_memory_org_share_max", 0.5)
    room = budget.Room(1000, {KEY_A: 300, KEY_MEM: 200})
    assert room.refusal("a", ("loom.chunk_vectors", "a", "new"), 1) == (
        "vector_index_memory_org_share_max"
    )
    assert room.refusal("b", KEY_B, 500) is None
    assert room.refusal("b", KEY_B, 501) == "vector_index_memory_budget_bytes"
    assert room.refusal("a", ("loom.chunk_vectors", "a", "new"), 600) == (
        "vector_index_memory_budget_bytes"
    )


def test_the_room_replaces_the_builds_own_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "vector_index_memory_org_share_max", 1.0)
    room = budget.Room(1000, {KEY_A: 600, KEY_B: 300})
    assert room.refusal("a", KEY_A, 700) is None  # 700 + 300, its 600 replaced
    assert room.refusal("a", KEY_A, 701) == "vector_index_memory_budget_bytes"


def test_a_budget_of_zero_refuses_every_graph() -> None:
    assert budget.Room(0, {}).refusal("a", KEY_A, 0) == "vector_index_memory_budget_bytes"


def test_the_flights_name_the_orgs_bound_then_the_deployments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 2)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    flights = budget.Flights()
    assert flights.wait("a") is None
    flights.take("a")
    assert flights.wait("a") == "vector_index_builds_in_flight_per_org"
    assert flights.wait("b") is None
    flights.take("b")
    assert flights.wait("c") == "vector_index_builds_in_flight"
    assert flights.wait("a") == "vector_index_builds_in_flight_per_org"
    assert flights == budget.Flights(2, Counter({"a": 1, "b": 1}))


def _state(method: str, build: str, detail: dict[str, Any]) -> vi.IndexState:
    return vi.IndexState("o", "a", method, 0, 0, False, build, 0, detail, {})


def test_a_move_holds_no_slot_and_a_graph_it_keeps_serving_takes_its_room() -> None:
    """A move to a scan or to clusters is checked in one pass and holds no build slot,
    `ivf` included, and the graph it keeps serving until then is loaded in the cache
    whatever the `method` row says; once its check passed the graph is not counted."""
    graph = {vi.GRAPH: {vi.GRAPH_BYTES: 40}}
    keeping = _state("exact", vi.QUEUED, {"method": "exact", vi.SERVING: vi.HNSW, **graph})
    checking = _state(vi.IVF, vi.VERIFYING, {"method": vi.IVF, vi.SERVING: "exact"})
    passed = _state(vi.IVF, vi.READY, {"method": vi.IVF, vi.SERVING: vi.IVF, **graph})
    clustering = _state(vi.IVF, vi.VERIFYING, {"method": vi.IVF, "generation": 2})
    assert not budget.in_flight(keeping) and not budget.in_flight(checking)
    assert budget.in_flight(clustering)
    assert budget.loads_graph(keeping) and not budget.loads_graph(passed)
    assert keeping.room_bytes() == 40


class _Client:
    """Answers each statement from `answers`, by its text; raises for one it holds an
    exception for."""

    def __init__(self, **answers: Any) -> None:
        self.answers = answers
        self.sent: list[str] = []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        self.sent.append(sql)
        answer = self.answers[sql]
        if isinstance(answer, Exception):
            raise answer
        return answer


async def test_the_budget_is_the_setting_or_80_percent_of_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 1234)
    assert await budget.limit_bytes(ch=_Client()) == 1234  # type: ignore[arg-type]
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    cache = _Client(**{budget.INDEX_CACHE: {"bytes": 1000}})
    assert await budget.limit_bytes(ch=cache) == 800  # type: ignore[arg-type]


async def test_an_unread_cache_size_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail closed: a cache that reports 0, or no row, is no budget of 0 bytes."""
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    for answer in ({"bytes": 0}, None):
        with pytest.raises(BackendUnavailableError):
            await budget.limit_bytes(ch=_Client(**{budget.INDEX_CACHE: answer}))  # type: ignore[arg-type]


def test_a_budget_of_zero_switches_every_index_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    assert budget.switched_off()
    for value in (None, 1):
        monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", value)
        assert not budget.switched_off()


async def test_a_parts_loaded_bytes_are_the_model_at_the_width_its_table_declares() -> None:
    """One active part's graph is the block model of its rows at the width, the
    quantization and the connectivity its table's index declares: a 30,000-row part of
    1,024-wide vectors loads what was measured. A part that is gone, or a table that
    declares no index, takes nothing."""
    declared = {"type_full": vector_index_ddl.index_type(1024)}
    ch = _Client(**{budget.PART_ROWS: {"rows": 30_000}, vector_index_ddl.DECLARED: declared})
    loaded = await budget.loaded_bytes("chunk_vectors", "all_1_9_2", ch=ch)  # type: ignore[arg-type]
    assert abs(loaded - 67_361_336) <= 32
    gone = _Client(**{budget.PART_ROWS: None})
    assert await budget.loaded_bytes("chunk_vectors", "all_1_1_0", ch=gone) == 0  # type: ignore[arg-type]
    assert gone.sent == [budget.PART_ROWS]
    bare = _Client(**{budget.PART_ROWS: {"rows": 30_000}, vector_index_ddl.DECLARED: None})
    assert await budget.loaded_bytes("chunk_vectors", "all_1_9_2", ch=bare) == 0  # type: ignore[arg-type]
    b1 = {"type_full": vector_index_ddl.index_type(1024, "b1")}
    ch = _Client(**{budget.PART_ROWS: {"rows": 30_000}, vector_index_ddl.DECLARED: b1})
    loaded = await budget.loaded_bytes("chunk_vectors", "all_1_9_2", ch=ch)  # type: ignore[arg-type]
    assert loaded == arena.model_bytes(30_000, 1024, "b1", vector_index_ddl.MAX_CONNECTIONS)


async def test_a_graph_is_priced_at_what_its_table_declares_not_at_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A class's setting changes the quantization its tables declare at the next rebuild;
    until then a graph is priced at the one its table declares, for a build and for a
    part alike."""
    from server.core.vectors.index import state as index_state

    monkeypatch.setattr(settings, "vector_hnsw_quantization_documents", "b1")
    declared = {"type_full": vector_index_ddl.index_type(1024, "i8")}
    ch: Any = _Client(**{vector_index_ddl.DECLARED: declared, budget.PART_ROWS: {"rows": 50_000}})
    width, quantization = await index_state.declared_index(DOCUMENT_INDEX, ch=ch)
    assert (width, quantization) == (1024, "i8")
    at_i8 = arena.model_bytes(50_000, 1024, "i8", vector_index_ddl.MAX_CONNECTIONS)
    assert budget.graph_model_bytes([50_000], width, quantization) == at_i8
    assert await budget.loaded_bytes("chunk_vectors", "all_1_1_0", ch=ch) == at_i8
    none: Any = _Client(**{vector_index_ddl.DECLARED: None})
    assert await index_state.declared_index(DOCUMENT_INDEX, ch=none) == (0, "")


def _held_bytes(graphs: dict[str, dict[tuple[str, str], int]], read: list[Any]) -> Any:
    """`state.graph_bytes_held` over `graphs`, the ready graphs' bytes by index table and
    (org, namespace), recording each read."""

    async def graph_bytes_held(
        spec: Any, org: str, namespace: str, *, scope: str = "", ch: Any = None
    ) -> Any:
        read.append((spec.index_table, org, namespace))
        rows = graphs.get(spec.index_table, {})
        return vi.HeldBytes(
            sum(rows.values()),
            sum(n for (o, _), n in rows.items() if o == org),
            rows.get((org, namespace), 0),
        )

    return graph_bytes_held


async def test_a_refusal_weighs_the_sums_of_the_ready_graphs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The set's refusal reads the budget and, of each index, the sums of the ready
    graphs of the deployment, the build's org and its namespace, its own graph of its
    class's table replaced and its graph in another table counted; past the org's share
    it names the share, and another org under it fits. A build of no rows reads no
    graph and fits any budget but 0, which refuses every graph."""
    from server.core.vectors.index import state as index_state

    graphs = {
        "loom.chunk_vectors": {("a", "docs"): 600, ("b", "docs"): 300},
        "loom.memory_vectors": {("a", "docs"): 50},
    }
    read: list[Any] = []
    monkeypatch.setattr(index_state, "graph_bytes_held", _held_bytes(graphs, read))
    monkeypatch.setattr(
        budget, "graph_model_bytes", lambda part_rows, dim, quantization: sum(part_rows)
    )
    monkeypatch.setattr(settings, "vector_index_memory_org_share_max", 1.0)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 1000)
    build = budget.BuildRequest("a", "docs", "documents", rows=650, dim=4, quantization="i8")
    assert await budget.refusal(build, specs=INDEX_SPECS) == ""
    assert read == [(spec.index_table, "a", "docs") for spec in INDEX_SPECS]
    bigger = budget.BuildRequest("a", "docs", "documents", rows=651, dim=4, quantization="i8")
    assert await budget.refusal(bigger, specs=INDEX_SPECS) == "vector_index_memory_budget_bytes"
    monkeypatch.setattr(settings, "vector_index_memory_org_share_max", 0.5)
    assert await budget.refusal(build, specs=INDEX_SPECS) == "vector_index_memory_org_share_max"
    other = budget.BuildRequest("b", "docs", "documents", rows=350, dim=4, quantization="i8")
    assert await budget.refusal(other, specs=INDEX_SPECS) == ""
    read.clear()
    empty = budget.BuildRequest("a", "docs", "documents", rows=0, dim=4, quantization="i8")
    assert await budget.refusal(empty, specs=INDEX_SPECS) == "" and read == []
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    assert await budget.refusal(empty, specs=INDEX_SPECS) == "vector_index_memory_budget_bytes"


async def test_a_set_that_builds_the_chunk_graph_again_weighs_it_as_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A memory set that builds the namespace's chunk graph again beside its scope's
    (`rebuilt`) replaces both: the chunk graph counts as its own with the scope's, while
    the deployment's and the org's sums hold every graph. A set that leaves the chunk
    graph serving replaces the scope's graph alone."""
    from server.core.vectors.index import state as index_state

    graphs = {
        MEMORY_INDEX.index_table: {("a", "docs"): 50, ("b", "docs"): 7},
        MEMORY_CHUNK_INDEX.index_table: {("a", "docs"): 20, ("a", "other"): 5},
    }
    monkeypatch.setattr(index_state, "graph_bytes_held", _held_bytes(graphs, []))
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 1000)
    memory, chunks = MEMORY_INDEX.index_table, MEMORY_CHUNK_INDEX.index_table
    kept = await budget.weigh("a", "docs", memory, specs=INDEX_SPECS, scope="private")
    assert (kept.limit, kept.deployment, kept.org, kept.own) == (1000, 82, 75, 50)
    rebuilt = await budget.weigh(
        "a", "docs", memory, specs=INDEX_SPECS, scope="private", rebuilt=[chunks]
    )
    assert (rebuilt.deployment, rebuilt.org, rebuilt.own) == (82, 75, 70)


def _building(org: str, namespace: str) -> Any:
    """A `building` row of an index that has never been ready: it holds a slot."""
    row = {"org": org, "namespace": namespace, "method": vi.HNSW, "build": vi.BUILDING}
    return vi.index_state(row)


async def test_an_admission_weighs_the_room_then_the_builds_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the budget a build is refused by the setting and reads no build row. Under
    it, a build of an org whose slot is taken is queued behind the org's bound, and the
    builds of an org that takes no work hold no slot. Admitted, it is truthy. With the
    orgs that take work unread no build is admitted: the admission raises."""
    from server.core import org_registry
    from server.core.vectors.index import state as index_state

    rows = {"loom.chunk_vectors": [_building("a", "x"), _building("gone", "y")]}
    read: list[str] = []

    async def build_states(spec: Any, *, ch: Any = None) -> list[Any]:
        read.append(spec.index_table)
        return rows.get(spec.index_table, [])

    async def work_refused() -> list[str]:
        return ["gone"]

    monkeypatch.setattr(index_state, "graph_bytes_held", _held_bytes({}, []))
    monkeypatch.setattr(index_state, "build_states", build_states)
    monkeypatch.setattr(org_registry, "work_refused", work_refused)
    monkeypatch.setattr(
        budget, "graph_model_bytes", lambda part_rows, dim, quantization: sum(part_rows)
    )
    monkeypatch.setattr(settings, "vector_index_memory_org_share_max", 1.0)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 100)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 2)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)

    refused = await budget.admit(
        budget.BuildRequest("a", "docs", "documents", rows=101, dim=4, quantization="i8"),
        specs=INDEX_SPECS,
    )
    assert refused == budget.Admission(False, False, "vector_index_memory_budget_bytes")
    assert not refused and read == []
    queued = await budget.admit(
        budget.BuildRequest("a", "docs", "documents", rows=100, dim=4, quantization="i8"),
        specs=INDEX_SPECS,
    )
    assert queued == budget.Admission(False, True, "vector_index_builds_in_flight_per_org")
    assert read == [spec.index_table for spec in INDEX_SPECS]
    admitted = await budget.admit(
        budget.BuildRequest("b", "docs", "documents", rows=100, dim=4, quantization="i8"),
        specs=INDEX_SPECS,
    )
    assert admitted == budget.Admission(True, False, None) and admitted

    async def unread() -> None:
        return None

    monkeypatch.setattr(org_registry, "work_refused", unread)
    read.clear()
    with pytest.raises(BackendUnavailableError, match="orgs that take work"):
        await budget.admit(
            budget.BuildRequest("b", "docs", "documents", rows=100, dim=4, quantization="i8"),
            specs=INDEX_SPECS,
        )
    assert read == []


class _Metric:
    """The cache metric's reads: each answers the next of `reads`, by host, or raises
    the exception in its place."""

    def __init__(self, *reads: dict[str, int] | Exception) -> None:
        self.reads = list(reads)

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert sql == budget.CACHE_BYTES
        read = self.reads.pop(0)
        if isinstance(read, Exception):
            raise read
        return [{"replica": host, "bytes": n} for host, n in read.items()]


@pytest.mark.parametrize(
    ("reads", "seen", "disagreed"),
    [
        (({"r1": 500, "r2": 9}, {"r1": 1500, "r2": 9}), 1000, 0),
        (({"r1": 500}, {"r1": 2000}), None, 1),
        (({"r1": 500}, {"r1": 500}), None, 0),
        (({"r2": 500}, {"r1": 1500}), None, 0),
        ((RuntimeError("unread"), {"r1": 1500}), None, 0),
        (({"r1": 500}, RuntimeError("unread")), None, 0),
    ],
)
async def test_an_observation_is_the_growth_on_the_replica_the_probe_reached(
    monkeypatch: pytest.MonkeyPatch,
    reads: tuple[dict[str, int] | Exception, ...],
    seen: int | None,
    disagreed: int,
) -> None:
    """The growth on the probe's replica, by host, while it lies in the band of the
    model. Outside the band it is counted and the model kept; no growth, a replica a
    read missed and a metric unread before or after the load keep the model uncounted.
    Unread before the load, the probe does not run."""
    monkeypatch.setattr(settings, "ch_cluster", "")
    budget.reset_levels()
    probed: list[str] = []

    async def probe() -> str:
        probed.append("r1")
        return "r1"

    got = await budget.observe(probe, 1000, index="idx", ch=_Metric(*reads))  # type: ignore[arg-type]

    assert got == seen
    assert budget.disagreed().get("idx", 0) == disagreed
    assert probed == ([] if isinstance(reads[0], Exception) else ["r1"])
    budget.reset_levels()


def test_the_settings_an_answer_names_are_live_settings() -> None:
    """Each name the budget answers with is a setting an operator can change while
    Loom runs."""
    from server import settings as named
    from server.settings._live import is_live

    names = (
        named.VECTOR_BUDGET_SETTING,
        named.VECTOR_ORG_SHARE_SETTING,
        named.VECTOR_BUILDS_SETTING,
        named.VECTOR_ORG_BUILDS_SETTING,
        named.VECTOR_PART_BUDGET_SETTING,
    )
    assert all(is_live(named.Settings.model_fields[name]) for name in names)


def _parts(
    table: int,
    own: str = "",
    server: int = 100_000,
    *,
    engine: str = "MergeTree",
    replicated: int = 100_000,
) -> _Client:
    """A table of `table` active parts and `engine`, whose `SETTINGS` clause names `own`
    as its max_parts_in_total ('' for none), on a server whose MergeTree default is
    `server` and whose Replicated MergeTree default is `replicated`."""
    limits = {"engine": engine, "own": own, "plain": server, "replicated": replicated}
    return _Client(**{budget.PARTS: {"parts": table}, budget.MAX_PARTS: limits})


@pytest.fixture
def parts_budget(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "vector_index_part_budget", 100)
    budget.reset_levels()
    yield
    budget.reset_levels()


@pytest.mark.usefixtures("parts_budget")
async def test_a_table_at_its_part_budget_takes_no_more_parts() -> None:
    """A table's room is its own active parts against its own budget: no other table's
    parts are read."""
    ch = _parts(92)
    assert await budget.part_room("chunk_vectors", 8, ch=ch) is None  # type: ignore[arg-type]
    assert await budget.part_room("chunk_vectors", 9, ch=ch) == "vector_index_part_budget"  # type: ignore[arg-type]
    assert set(ch.sent) == {budget.PARTS, budget.MAX_PARTS}


@pytest.mark.parametrize(
    ("own", "server", "expected"),
    [
        ("", 100_000, 100),  # the setting, far under half the server's limit
        ("", 150, 75),  # half the server's limit, under the setting
        ("", 200, 100),  # half the limit equals the setting
        ("120", 100_000, 60),  # the table's own limit, over the server's
        ("1000", 150, 100),  # the table's own limit, under which the setting fits
        ("0", 150, 100),  # a table with no limit of its own
        ("", 0, 100),  # a server with none
    ],
)
@pytest.mark.usefixtures("parts_budget")
async def test_a_part_budget_is_at_most_half_the_tables_max_parts_in_total(
    own: str, server: int, expected: int
) -> None:
    """The budget leaves at least half of the table's own limit, else the server's, to
    the parts the placed namespaces' inserts make before merges join them: at the
    setting's bound no insert meets TOO_MANY_PARTS."""
    ch = _parts(expected - 1, own, server)
    assert await budget.part_budget("chunk_vectors", ch=ch) == expected  # type: ignore[arg-type]
    assert await budget.part_room("chunk_vectors", 1, ch=ch) is None  # type: ignore[arg-type]
    assert await budget.part_room("chunk_vectors", 2, ch=ch) == "vector_index_part_budget"  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("engine", "own", "expected"),
    [
        ("ReplicatedReplacingMergeTree", "", 75),  # the Replicated default, 150
        ("ReplicatedMergeTree", "", 75),
        ("ReplicatedReplacingMergeTree", "1000", 100),  # its own limit still comes first
        ("ReplacingMergeTree", "", 100),  # the plain default, 100,000
    ],
)
@pytest.mark.usefixtures("parts_budget")
async def test_a_replicated_tables_limit_is_the_servers_replicated_default(
    engine: str, own: str, expected: int
) -> None:
    """A table of a Replicated engine with no limit of its own is held to the server's
    Replicated MergeTree default, which ClickHouse builds from `<replicated_merge_tree>`
    over `<merge_tree>`, and a plain one to the MergeTree default: on a Replicated layout
    whose Replicated default is lowered, the budget stays at half of it."""
    ch = _parts(0, own, 100_000, engine=engine, replicated=150)
    assert await budget.part_budget("chunk_vectors", ch=ch) == expected  # type: ignore[arg-type]


async def test_the_setting_at_its_bound_stays_under_a_limit_it_equals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """vector_index_part_budget at its largest value, 10,000, on a table ClickHouse holds
    to 10,000 parts takes half of them."""
    monkeypatch.setattr(settings, "vector_index_part_budget", 10_000)
    budget.reset_levels()
    assert await budget.part_budget("chunk_vectors", ch=_parts(0, "10000")) == 5_000  # type: ignore[arg-type]
    budget.reset_levels()


@pytest.mark.usefixtures("parts_budget")
async def test_a_tables_limit_is_kept_for_a_while_and_then_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock(t=1_000.0)
    monkeypatch.setattr(budget.time, "monotonic", clock.monotonic)
    ch = _parts(0, "", 150)
    assert await budget.part_budget("chunk_vectors", ch=ch) == 75  # type: ignore[arg-type]
    ch.answers[budget.MAX_PARTS] = {"engine": "MergeTree", "own": "", "plain": 100_000}
    clock.advance(budget.MAX_PARTS_SECONDS - 1)
    assert await budget.part_budget("chunk_vectors", ch=ch) == 75  # type: ignore[arg-type]
    assert await budget.part_budget("chunk_vectors_2", ch=ch) == 100  # type: ignore[arg-type]
    clock.advance(1)
    assert await budget.part_budget("chunk_vectors", ch=ch) == 100  # type: ignore[arg-type]
    assert ch.sent == [budget.MAX_PARTS] * 3


@pytest.mark.usefixtures("parts_budget")
async def test_an_unread_part_count_or_limit_raises() -> None:
    """Fail closed: a count or a limit that cannot be read, or a table ClickHouse does
    not name, allocates nothing."""
    ch = _Client(**{budget.PARTS: RuntimeError("unread")})
    with pytest.raises(RuntimeError):
        await budget.part_room("chunk_vectors", 1, ch=ch)  # type: ignore[arg-type]
    ch = _Client(**{budget.PARTS: {"parts": 0}, budget.MAX_PARTS: RuntimeError("unread")})
    with pytest.raises(RuntimeError):
        await budget.part_room("chunk_vectors", 1, ch=ch)  # type: ignore[arg-type]
    ch = _Client(**{budget.PARTS: {"parts": 0}, budget.MAX_PARTS: None})
    with pytest.raises(BackendUnavailableError):
        await budget.part_room("chunk_vectors", 1, ch=ch)  # type: ignore[arg-type]


# A server whose Replicated MergeTree tables are held to fewer parts than its others.
_LIMITS_CONFIG = """<clickhouse>
  <merge_tree><max_parts_in_total>700</max_parts_in_total></merge_tree>
  <replicated_merge_tree><max_parts_in_total>300</max_parts_in_total></replicated_merge_tree>
</clickhouse>"""


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_tables_limit_is_its_own_setting_else_the_servers(tmp_path: Path) -> None:
    """`MAX_PARTS` reads a table's engine, max_parts_in_total from its `SETTINGS` clause,
    wherever the clause names it, 0 too, and the server's MergeTree and Replicated
    MergeTree defaults, each as the server's configuration sets it, for a table that
    names none; `MAX_PARTS_OF` reads the same of several tables at once."""
    config = tmp_path / "limits.xml"
    config.write_text(_LIMITS_CONFIG)
    data = tmp_path / "data"
    tables = {
        "own": "SETTINGS index_granularity = 8192, max_parts_in_total = 500",
        "first": "SETTINGS max_parts_in_total = 70, index_granularity = 8192",
        "none": "SETTINGS max_parts_in_total = 0",
        "plain": "",
    }
    clickhouse_local.run(
        ["USE loom"]
        + [
            f"CREATE TABLE {t} (a UInt8) ENGINE = MergeTree ORDER BY a {c}"
            for t, c in tables.items()
        ],
        "SELECT 1",
        path=data,
    )

    def read(sql: str, params: dict[str, Any]) -> dict[str, tuple[str, str, int, int]]:
        rows = clickhouse_local.run(["USE loom"], sql, params, path=data, config=config)
        return {
            r["table"]: (r["engine"], r["own"], int(r["plain"]), int(r["replicated"])) for r in rows
        }

    expected = {
        "own": ("MergeTree", "500", 700, 300),
        "first": ("MergeTree", "70", 700, 300),
        "none": ("MergeTree", "0", 700, 300),
        "plain": ("MergeTree", "", 700, 300),
    }
    for table, row in expected.items():
        assert read(budget.MAX_PARTS, {"table": table}) == {table: row}
    assert read(budget.MAX_PARTS, {"table": "gone"}) == {}
    of = {"loom_db": "loom", "tables": [*tables, "gone"]}
    assert read(budget.MAX_PARTS_OF, of) == expected


def _graph_rows(scopes: str) -> str:
    """An insert of one row into each (org, namespace) of `scopes`, SQL tuples."""
    return (
        "INSERT INTO loom.chunk_vectors_2 (org, namespace, embedding_model, source_uri, "
        "embedding) SELECT s.1, s.2, 'm', 'doc://a', arrayWithConstant(3072, toBFloat16(1)) "
        f"FROM (SELECT arrayJoin([{scopes}]) AS s)"
    )


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_an_orgs_parts_are_those_of_its_own_partitions_whatever_its_name(
    tmp_path: Path,
) -> None:
    """`ORG_PARTS` counts the active parts of a graph table, as schema.sql defines it,
    whose partition leads with the org: never another org's whose name begins with it,
    and an org named with a quote, a comma or a backslash has its own."""
    clickhouse_local.run(
        [
            "USE loom",
            clickhouse_local.ddl("chunk_vectors_2"),
            _graph_rows("('acme', 'a'), ('acme', 'b'), ('acme2', 'a'), ('o\\'x', 'a')"),
            _graph_rows("('o,x', 'a'), ('o\\\\x', 'a'), ('acme', 'a')"),
        ],
        "SELECT 1",
        path=tmp_path,
    )
    expected = {"acme": 3, "acme2": 1, "o'x": 1, "o,x": 1, "o\\x": 1, "ac": 0, "o": 0}
    for org, parts in expected.items():
        params = {"table": "chunk_vectors_2", "org": org}
        found = clickhouse_local.run(["USE loom"], budget.ORG_PARTS, params, path=tmp_path)
        assert [int(r["parts"]) for r in found] == [parts], org


def test_every_index_spec_is_counted_by_the_budget() -> None:
    """Every `IndexSpec(...)` constructed under server/ is in `INDEX_SPECS`, whose
    graphs the budget sums: the document index, the memory index and the memory chunk
    index, and the one constructor of the class indexes (`classes.CLASS_INDEXES`). Its
    graph tables and its staging table are ones the schema declares an index on."""
    built = Counter()
    for path in sorted((ROOT / "server").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "IndexSpec":
                built[str(path.relative_to(ROOT))] += 1
    assert built == {
        "server/knowledge/domain/vector_index.py": 1,
        "server/memory/domain/vector_index.py": 2,
        "server/core/vectors/index/classes.py": 1,
    }
    assert INDEX_SPECS == (
        DOCUMENT_INDEX,
        MEMORY_INDEX,
        MEMORY_CHUNK_INDEX,
        *CLASS_INDEXES.values(),
    )
    names = (
        *(s.index_name for s in INDEX_SPECS),
        *(s.staging_name for s in INDEX_SPECS),
        *(t.removeprefix("loom.") for s in INDEX_SPECS for t in s.tables[1:]),
    )
    assert sorted(names) == sorted(INDEX_TABLES)


def test_a_build_request_counts_against_its_classs_graph_table() -> None:
    build = budget.BuildRequest("acme", "docs", "documents", rows=10, dim=4, quantization="i8")
    assert build.graph == ("loom.chunk_vectors", "acme", "docs", "")
    code = budget.BuildRequest("acme", "webapp", "code", rows=10, dim=4, quantization="i8")
    assert code.graph == ("loom.code_hnsw", "acme", "webapp", "")
