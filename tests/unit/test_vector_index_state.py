"""The state of a namespace's document vector index (`loom.chunk_vector_state`): who
writes each slot, which row of a slot is the one read, and the statements that write
and read it, run on clickhouse-local against the table as schemas/schema.sql has it.

A defect these fail on: a second writer of a slot, a state write outside the store
module, a state write that leaves a column of the table to its default, a method that
an older row turns back on, a second reset that ClickHouse drops as a duplicate of the
first, a reset or a method that loses to an older one written by a clock that is ahead,
a cache check that counts the asking namespace's own graph or one turned off, an erasure
that drops a partition while a fill statement can still commit, and a fleet gate that
names another migration.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain import vector_index
from server.knowledge.store import vector_index as repo
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.schema_ddl import column_names

ROOT = Path(__file__).resolve().parents[2]

# Each slot's writer, and the only modules under server/ that may call it.
SLOT_WRITERS: dict[str, dict[str, set[str]]] = {
    # the op that sets a namespace's method
    vector_index.METHOD: {"write_method": {"server/knowledge/app/vector_search_option.py"}},
    vector_index.RESET: {
        # the two statements, called by the app module that owns the slot
        "write_reset": {"server/knowledge/app/vector_index_state.py"},
        "write_reset_every_index": {"server/knowledge/app/vector_index_state.py"},
        # an erasure's step, a write, a move or a restore that raced an erasure, and
        # the op that sets the method, before its `hnsw` row
        "request_reset": {
            "server/erasure/app/saga_steps.py",
            "server/knowledge/app/chunk_writes.py",
            "server/knowledge/app/vector_search_option.py",
        },
        # the embedding rebuild's publication
        "request_reset_every_index": {"server/insights/app/provider_rebuild_backend.py"},
    },
    # the index build, which alone says what an index is
    vector_index.BUILD: {"write_build": {"server/knowledge/app/vector_index_build.py"}},
}
STORE = "server/knowledge/store/vector_index.py"


def _sources() -> dict[str, str]:
    return {
        str(p.relative_to(ROOT)): p.read_text() for p in sorted((ROOT / "server").rglob("*.py"))
    }


def test_each_slot_has_its_writers() -> None:
    """Only the listed modules call each slot's writer, every statement that writes the
    table is in the store module, and none of them writes another slot."""
    sources = _sources()
    assert set(SLOT_WRITERS) == set(vector_index.SLOTS)
    for writers in SLOT_WRITERS.values():
        for name, allowed in writers.items():
            call = re.compile(rf"(?<![\w.])(?:\w+\.)*{name}\(")
            callers = {
                path
                for path, text in sources.items()
                if any(
                    call.search(line) and not line.lstrip().startswith(("async def ", "def "))
                    for line in text.splitlines()
                )
            }
            assert callers == allowed, name
    writing = {
        path
        for path, text in sources.items()
        if re.search(r"INSERT\s+INTO\s+loom\.chunk_vector_state\b", text)
        or re.search(r"""insert\(\s*["']loom\.chunk_vector_state["']""", text)
    }
    assert writing == {STORE}
    inserts = {
        repo.WRITE_METHOD: vector_index.METHOD,
        repo.WRITE_RESET: vector_index.RESET,
        repo.WRITE_RESET_EVERY_INDEX: vector_index.RESET,
        repo.WRITE_BUILD: vector_index.BUILD,
    }
    assert all(s.startswith("INSERT INTO loom.chunk_vector_state ") for s in inserts)
    assert len(inserts) == (ROOT / STORE).read_text().count("INSERT INTO loom.chunk_vector_state")
    for statement, slot in inserts.items():
        # the slot is a literal of the statement, and the version is ClickHouse's clock
        written = statement.split(" FROM ")[0]
        assert f", '{slot}', " in written and "now64(3)" in statement
        assert not any(f"'{other}'" in written for other in vector_index.SLOTS if other != slot)


def test_the_fleet_gate_names_its_migration_file() -> None:
    creates = re.compile(r"CREATE TABLE IF NOT EXISTS loom\.chunk_vector_state\b")
    files = [
        f.name
        for f in sorted((ROOT / "schemas" / "migrations").glob("*.sql"))
        if creates.search(f.read_text())
    ]
    assert files == [f"{vector_index.VECTOR_INDEX_MIGRATION:03d}_chunk_vector_state.sql"]


def test_the_indexed_namespaces_are_those_whose_method_row_says_hnsw() -> None:
    rows = [
        {"namespace": "a", "slot": "method", "value": "hnsw"},
        {"namespace": "b", "slot": "method", "value": "brute_force"},
        {"namespace": "c", "slot": "reset", "value": "hnsw"},  # another slot's value
        {"namespace": "d", "slot": "build", "value": "ready"},
    ]
    assert vector_index.indexed_namespaces(rows) == frozenset({"a"})
    assert vector_index.indexed_namespaces([]) == frozenset()


needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

_METHOD_ROW = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, written_at) "
    "SELECT {org:String}, {ns:String}, 'method', {value:String}, "
    "now64(3) + toIntervalSecond({at:Int32})"
)
_BUILD_ROW = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, detail, written_at) "
    "SELECT {org:String}, {ns:String}, 'build', 'building', {detail:String}, now64(3)"
)
_FILL_STARTED = "SELECT toString(now64(3, 'UTC') - toIntervalSecond({ago:Int32})) AS t"


class _Local:
    """The table kept under `path`, each statement a clickhouse-local run."""

    def __init__(self, path: Path) -> None:
        self.path = path
        run([ddl("chunk_vector_state")], "SELECT 1", path=path)

    def run(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        return run([], sql, params, path=self.path)

    def state(self, org: str = "o") -> dict[tuple[str, str], dict[str, Any]]:
        return {(r["namespace"], r["slot"]): r for r in self.run(repo.STATE, org=org)}


@needs_clickhouse
def test_the_newest_row_of_a_slot_wins(tmp_path: Path) -> None:
    """A method set to `hnsw` and then to `brute_force` reads `brute_force`, whatever
    order the rows were inserted in; another org's rows are not read."""
    ch = _Local(tmp_path)
    ch.run(_METHOD_ROW, org="o", ns="a", value="brute_force", at=0)
    ch.run(_METHOD_ROW, org="o", ns="a", value="hnsw", at=-60)  # older, inserted later
    ch.run(_METHOD_ROW, org="o", ns="b", value="brute_force", at=-60)
    ch.run(_METHOD_ROW, org="o", ns="b", value="hnsw", at=0)
    ch.run(_METHOD_ROW, org="other", ns="a", value="hnsw", at=0)

    rows = ch.run(repo.STATE, org="o")
    assert sorted((r["namespace"], r["value"]) for r in rows) == [
        ("a", "brute_force"),
        ("b", "hnsw"),
    ]
    assert vector_index.indexed_namespaces(rows) == frozenset({"b"})


@needs_clickhouse
def test_a_repeated_reset_lands_with_a_newer_time(tmp_path: Path) -> None:
    """Two resets with the same reason are two requests: the second is not dropped as
    a duplicate of the first, and its time is ClickHouse's, later than the first's."""
    ch = _Local(tmp_path)
    reset = {"org": "o", "ns": ["a", "b"], "detail": '{"reason": "erasure"}', "actor": "x"}
    ch.run(repo.WRITE_RESET, **reset)
    first = ch.state()
    assert set(first) == {("a", "reset"), ("b", "reset")}
    assert first[("a", "reset")]["value"] == ""
    assert first[("a", "reset")]["detail"] == '{"reason": "erasure"}'

    ch.run(repo.WRITE_RESET, **reset)
    second = ch.state()
    for key in first:
        assert second[key]["written_at"] > first[key]["written_at"], key
    (count,) = ch.run("SELECT count() AS n FROM loom.chunk_vector_state WHERE org = 'o'")
    assert int(count["n"]) == 4


@needs_clickhouse
def test_an_erasures_pending_drop_is_found_until_its_second_reset(tmp_path: Path) -> None:
    ch = _Local(tmp_path)
    reset = {"org": "o", "ns": ["a", "b"], "actor": "process:erasure"}
    ch.run(repo.WRITE_RESET, **reset, detail='{"drop": "pending", "reason": "erasure"}')
    ch.run(repo.WRITE_RESET, org="o", ns=["c"], actor="w", detail='{"reason": "erasure"}')
    assert [r["namespace"] for r in ch.run(repo.PENDING_DROPS, org="o")] == ["a", "b"]
    assert ch.run(repo.PENDING_DROPS, org="other") == []

    # No other request is written over a drop that is still to come: the erasure's
    # resume finds its namespaces by the row, and its second reset is the later one.
    ch.run(_METHOD_ROW, org="o", ns="a", value="hnsw", at=0)
    ch.run(repo.WRITE_RESET, org="o", ns=["a", "c"], actor="w", detail='{"reason": "erasure"}')
    ch.run(repo.WRITE_RESET_EVERY_INDEX, detail='{"reason": "reembed"}', actor="r")
    assert [r["namespace"] for r in ch.run(repo.PENDING_DROPS, org="o")] == ["a", "b"]
    (count,) = ch.run(
        "SELECT count() AS n FROM loom.chunk_vector_state "
        "WHERE org = 'o' AND namespace = 'c' AND slot = 'reset'"
    )
    assert int(count["n"]) == 2  # the namespace with no drop to come took its row

    ch.run(repo.WRITE_RESET, **reset, detail='{"drop": "done", "reason": "erasure"}')
    assert ch.run(repo.PENDING_DROPS, org="o") == []
    ch.run(repo.WRITE_RESET_EVERY_INDEX, detail='{"reason": "reembed"}', actor="r")
    assert ch.state()[("a", "reset")]["detail"] == '{"reason": "reembed"}'


_RESET_AHEAD = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, detail, actor, written_at) "
    "SELECT {org:String}, arrayJoin({ns:Array(String)}), 'reset', {detail:String}, 'ahead', "
    "now64(3) + toIntervalHour(1)"
)


@needs_clickhouse
def test_a_reset_replaces_one_written_by_a_clock_that_is_ahead(tmp_path: Path) -> None:
    """The replica that runs a reset can be behind the one that wrote the slot's newest
    row. The later request still wins: an erasure's second reset ends its pending drop,
    and a rebuild's reset is the one read after it."""
    ch = _Local(tmp_path)
    pending, done = (
        '{"drop": "pending", "reason": "erasure"}',
        '{"drop": "done", "reason": "erasure"}',
    )
    ch.run(_METHOD_ROW, org="o", ns="a", value="hnsw", at=0)
    ch.run(_RESET_AHEAD, org="o", ns=["a", "b"], detail=pending)
    ch.run(_RESET_AHEAD, org="other", ns=["c"], detail=pending)  # another org's slot
    ahead = ch.state()[("a", "reset")]["written_at"]

    ch.run(repo.WRITE_RESET, org="o", ns=["a", "b", "c"], actor="x", detail=done)

    assert ch.run(repo.PENDING_DROPS, org="o") == []
    state = ch.state()
    assert {state[(ns, "reset")]["detail"] for ns in ("a", "b", "c")} == {done}
    assert state[("a", "reset")]["written_at"] > ahead
    assert state[("c", "reset")]["written_at"] < ahead  # no reset before it: the clock's time
    assert [r["namespace"] for r in ch.run(repo.PENDING_DROPS, org="other")] == ["c"]

    ch.run(repo.WRITE_RESET_EVERY_INDEX, detail='{"reason": "reembed"}', actor="r")
    after = ch.state()[("a", "reset")]
    assert after["detail"] == '{"reason": "reembed"}'
    assert after["written_at"] > state[("a", "reset")]["written_at"]


def test_a_state_write_names_every_column_of_the_table() -> None:
    """Under `FINAL` the newest row of a slot is served whole, so a write that left a
    column out would land that column's default over the value the slot held."""
    named = re.findall(r"\w+", repo._STATE_COLUMNS)
    assert named == column_names("chunk_vector_state")
    for statement in (repo.WRITE_METHOD, repo.WRITE_RESET, repo.WRITE_RESET_EVERY_INDEX):
        assert statement.startswith(f"INSERT INTO loom.chunk_vector_state {repo._STATE_COLUMNS} ")


def test_the_index_columns_are_listed_once() -> None:
    """The batch insert and the two statements that copy inside ClickHouse name the
    same columns, in the table's order."""
    assert repo._INDEX_COLUMNS == f"({', '.join(vector_index.INDEX_COLUMNS)})"
    assert list(vector_index.INDEX_COLUMNS) == column_names("chunk_vectors")
    for statement in (repo.COPY_REVISION, repo.FILL_VERSIONS):
        assert statement.startswith(f"INSERT INTO loom.chunk_vectors {repo._INDEX_COLUMNS} ")


@needs_clickhouse
def test_an_embedding_rebuild_resets_every_namespace_whose_method_is_hnsw(tmp_path: Path) -> None:
    ch = _Local(tmp_path)
    ch.run(_METHOD_ROW, org="o", ns="a", value="hnsw", at=0)
    ch.run(_METHOD_ROW, org="o", ns="b", value="hnsw", at=-60)
    ch.run(_METHOD_ROW, org="o", ns="b", value="brute_force", at=0)  # turned off since
    ch.run(_METHOD_ROW, org="p", ns="a", value="hnsw", at=0)

    ch.run(repo.WRITE_RESET_EVERY_INDEX, detail='{"reason": "reembed"}', actor="r")

    resets = ch.run(
        "SELECT org, namespace, detail, actor FROM loom.chunk_vector_state FINAL "
        "WHERE slot = 'reset' ORDER BY org, namespace"
    )
    assert resets == [
        {"org": "o", "namespace": "a", "detail": '{"reason": "reembed"}', "actor": "r"},
        {"org": "p", "namespace": "a", "detail": '{"reason": "reembed"}', "actor": "r"},
    ]


@needs_clickhouse
def test_the_wait_is_what_is_left_of_the_fill_limit(tmp_path: Path) -> None:
    """On ClickHouse's clock: nothing with no build row, nothing when the last fill
    started longer ago than a fill statement may run, the rest of the limit otherwise,
    and the whole limit when the fill start cannot be read."""
    ch = _Local(tmp_path)

    def wait(*namespaces: str) -> float:
        (row,) = ch.run(repo.FILL_WAIT, org="o", ns=list(namespaces))
        return int(row["wait_ms"] or 0) / 1000

    def build(namespace: str, ago: int | None, raw: str = "") -> None:
        started = raw or ch.run(_FILL_STARTED, ago=ago)[0]["t"]
        detail = json.dumps({vector_index.FILL_STARTED_AT: started} if ago != -1 else {})
        ch.run(_BUILD_ROW, org="o", ns=namespace, detail=detail)

    assert wait("a", "b") == 0.0  # no build row at all
    build("idle", -1)  # a build that never filled
    assert wait("idle") == 0.0
    build("old", vector_index.FILL_TIME_LIMIT_SECONDS + 60)
    assert wait("old") == 0.0
    build("recent", 80)
    assert 30.0 <= wait("recent") <= 40.0
    assert 30.0 <= wait("old", "recent", "idle") <= 40.0  # the longest of the scope
    assert wait("old") == 0.0  # another namespace's fill is not waited for
    build("garbled", None, raw="not a time")
    assert wait("garbled") == float(vector_index.FILL_TIME_LIMIT_SECONDS)
    ch.run(_BUILD_ROW, org="other", ns="old", detail=ch.state()[("recent", "build")]["detail"])
    assert wait("old") == 0.0  # another org's build of the same namespace name


_METHOD_AHEAD = _METHOD_ROW.replace("toIntervalSecond({at:Int32})", "toIntervalHour({at:Int32})")


@needs_clickhouse
def test_a_method_set_replaces_the_one_held_whatever_clock_wrote_it(tmp_path: Path) -> None:
    """The op's `method` row is newer than the row the namespace holds, also one a
    replica whose clock is ahead wrote, and a method set twice is two rows: the second
    is not dropped as a duplicate of the first. Another namespace's and another org's
    rows are neither read nor replaced."""
    ch = _Local(tmp_path)
    ch.run(_METHOD_AHEAD, org="o", ns="a", value="hnsw", at=1)
    ch.run(_METHOD_AHEAD, org="other", ns="a", value="hnsw", at=1)
    ahead = ch.state()[("a", "method")]["written_at"]

    ch.run(repo.WRITE_METHOD, org="o", ns="a", value="brute_force", actor="user:ada")
    ch.run(repo.WRITE_METHOD, org="o", ns="b", value="hnsw", actor="user:ada")

    state = ch.state()
    assert state[("a", "method")]["value"] == "brute_force"
    assert state[("b", "method")]["value"] == "hnsw"
    assert state[("a", "method")]["written_at"] > ahead > state[("b", "method")]["written_at"]
    assert ch.state("other")[("a", "method")]["value"] == "hnsw"
    ch.run(repo.WRITE_METHOD, org="o", ns="a", value="brute_force", actor="user:ada")
    written = ch.run(
        "SELECT value, actor, detail FROM loom.chunk_vector_state "
        "WHERE org = 'o' AND namespace = 'a' AND slot = 'method' ORDER BY written_at"
    )
    assert written == [
        {"value": "hnsw", "actor": "", "detail": "{}"},
        {"value": "brute_force", "actor": "user:ada", "detail": "{}"},
        {"value": "brute_force", "actor": "user:ada", "detail": "{}"},
    ]


_GRAPH_ROW = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, detail, written_at) "
    "SELECT {org:String}, {ns:String}, 'build', {value:String}, {detail:String}, now64(3)"
)


@needs_clickhouse
def test_the_other_graphs_are_the_ready_indexes_of_every_other_namespace(tmp_path: Path) -> None:
    """The room in the index cache that is taken: the graphs of the namespaces whose
    method is `hnsw` and whose index is ready, or has been and is catching up, in every
    org. The asking namespace's own graph, an index that was never ready and one whose
    method was turned off take none."""
    ch = _Local(tmp_path)
    ready_at = ch.run(_FILL_STARTED, ago=60)[0]["t"]

    def index(org: str, ns: str, value: str, graph: int, *, was_ready: bool = False) -> None:
        detail: dict[str, Any] = {"graph_bytes": graph}
        if was_ready:
            detail[vector_index.READY_AT] = ready_at
        ch.run(_METHOD_ROW, org=org, ns=ns, value="hnsw", at=0)
        ch.run(_GRAPH_ROW, org=org, ns=ns, value=value, detail=json.dumps(detail))

    def others(org: str, ns: str) -> int:
        (row,) = ch.run(repo.OTHER_GRAPH_BYTES, org=org, ns=ns)
        return int(row["bytes"] or 0)

    assert others("o", "mine") == 0  # an empty table sums to nothing
    index("o", "mine", "ready", 1)
    index("o", "ready", "ready", 10, was_ready=True)
    index("p", "ready", "ready", 100)  # another org's index shares the cache
    index("o", "catching-up", "building", 1000, was_ready=True)
    index("o", "building", "building", 10_000)
    index("o", "failed", "failed", 100_000)
    index("o", "off", "ready", 1_000_000)
    ch.run(_METHOD_ROW, org="o", ns="off", value="brute_force", at=1)

    assert others("o", "mine") == 1110
    assert others("o", "ready") == 1101
    assert others("p", "mine") == 1111  # the same name in another org is another namespace


@needs_clickhouse
def test_the_build_state_holds_when_the_build_row_was_written(tmp_path: Path) -> None:
    ch = _Local(tmp_path)
    ch.run(_METHOD_ROW, org="o", ns="a", value="hnsw", at=0)
    (row,) = ch.run(repo.BUILD_STATE, org="o", ns="a")
    assert vector_index.index_state(row).build_written_at is None

    ch.run(_BUILD_ROW, org="o", ns="a", detail="{}")
    (row,) = ch.run(repo.BUILD_STATE, org="o", ns="a")
    written = ch.state()[("a", "build")]["written_at"]
    assert str(vector_index.index_state(row).build_written_at)[:19] == str(written)[:19]
