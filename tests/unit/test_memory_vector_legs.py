"""The memory vector index's two legs, a memory's value vector and its key vector, and
the method of a memory scope.

A defect these fail on: a key row written before every live process runs the key leg's
migration, or for a key vector of another width, or carrying the value vector; a walk's
fill that copies other legs than its count of the range took; a row of a recall sample
the release before kept read as a key of this one; a value row and a key row of one
version counted as a row held twice; a recall check that lets the larger leg hide a
graph that misses the other one, or forgets what a cut pass found of each leg; a memory
scope that waits for a `build` row no build writes; memory's `hnsw` not served; and an
earlier release's selection rows left on `hnsw`, or an admin's row turned back with
them.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import methods
from server.core.vectors.index import state as index_state
from server.memory.app import vector_index_build
from server.memory.domain import vector_index as memory_index
from server.memory.domain.vector_index import COPIED_COLUMNS, KEY_LEG_MIGRATION, MEMORY_INDEX
from server.memory.store import vector_index as repo
from tests.unit.clickhouse_local import ddl

ROOT = Path(__file__).resolve().parents[2]
MODEL, WIDTH = "m", 4
TARGETS = {"n": (MODEL, WIDTH)}


def test_the_key_leg_migration_is_the_file_that_adds_the_leg_to_both_tables() -> None:
    (path,) = (ROOT / "schemas/migrations").glob(f"{KEY_LEG_MIGRATION:03d}_*.sql")
    text = path.read_text()
    for table in (MEMORY_INDEX.index_table, MEMORY_INDEX.staging_table):
        assert re.search(rf"ALTER TABLE {re.escape(table)} ADD COLUMN IF NOT EXISTS leg\b", text)
    # Not in the sort key: a key's value row and key row lie side by side in one granule.
    for table in ("memory_vectors", "memory_vectors_staging"):
        create = ddl(table)
        assert "`leg` Enum8('value' = 1, 'key' = 2) DEFAULT 'value'" in create
        assert "leg" not in create.split("ORDER BY", 1)[1]


def _row(key: str = "k", **over: Any) -> dict[str, Any]:
    row = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "scope": "private",
        "memory_key": key,
        "memory_type": "semantic",
        "embedding_model": MODEL,
        "embedding_dim": WIDTH,
        "embedding": [0.5] * WIDTH,
        "version": 7,
        "created_at": None,
        "status": "active",
        "tombstoned_at": None,
        "memory_key_embedding_dim": WIDTH,
        "memory_key_embedding": [0.25] * WIDTH,
    }
    return {**row, **over}


def test_a_version_takes_a_key_row_of_its_key_vector_beside_its_value_row() -> None:
    value, key = memory_index.index_rows([_row()], targets=TARGETS, key_leg=True)
    assert set(value) == set(key) == {*COPIED_COLUMNS, "leg"}
    assert (value["leg"], value["embedding"]) == ("value", [0.5] * WIDTH)
    assert (key["leg"], key["embedding"]) == ("key", [0.25] * WIDTH)
    assert {c: value[c] for c in COPIED_COLUMNS if c != "embedding"} == {
        c: key[c] for c in COPIED_COLUMNS if c != "embedding"
    }


@pytest.mark.parametrize(
    "over",
    [
        {"memory_key_embedding_dim": 0, "memory_key_embedding": []},
        {"memory_key_embedding_dim": 3, "memory_key_embedding": [0.25] * 3},
        {"memory_key_embedding_dim": WIDTH, "memory_key_embedding": [0.25] * 3},
        {"memory_key_embedding_dim": None, "memory_key_embedding": None},
    ],
    ids=["none", "other-width", "short", "absent"],
)
def test_a_key_vector_not_of_the_builds_width_takes_no_key_row(over: dict[str, Any]) -> None:
    rows = memory_index.index_rows([_row(**over)], targets=TARGETS, key_leg=True)
    assert [r["leg"] for r in rows] == ["value"]


def test_no_key_row_before_the_fleet_runs_the_key_leg() -> None:
    rows = memory_index.index_rows([_row()], targets=TARGETS, key_leg=False)
    assert [r["leg"] for r in rows] == ["value"]


class _WalkCH:
    """Answers a walk's count with `lacking` rows and records the fill it sends."""

    def __init__(self, lacking: int) -> None:
        self.lacking = lacking
        self.filled: list[str] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        return [{"n": self.lacking}]

    async def execute(self, sql: str, **_: Any) -> None:
        self.filled.append(sql)


@pytest.mark.parametrize("table", [repo._INDEX, repo._STAGING])
async def test_a_fill_takes_the_legs_its_count_took_when_the_gate_opens_between(
    monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    """The key leg's gate opens between a batch's count and its fill: the fill copies the
    value leg the count saw, not a batch of both legs that could leave value rows out as
    the cursor moves on. A fill of a range no count kept reads the gate itself."""
    gate = iter([False, True])

    async def key_leg() -> bool:
        return next(gate)

    monkeypatch.setattr(repo, "key_leg", key_leg)
    ch = _WalkCH(lacking=3)
    span = {"model": MODEL, "dim": WIDTH, "after": "", "upto": '["private","a","u","s","k"]'}
    assert await repo.missing("o", "n", **span, table=table, ch=ch) == 3  # type: ignore[arg-type]
    await repo.fill("o", "n", **span, rows=9, table=table, ch=ch)  # type: ignore[arg-type]
    await repo.fill("o", "n", **span, rows=9, table=table, ch=ch)  # type: ignore[arg-type]
    value_fill = repo._VALUE_READS[table].fill
    assert ch.filled == [value_fill, repo._BUILD_READS[table].fill]


def test_a_key_names_its_leg_and_a_sample_of_six_values_starts_again() -> None:
    raw = ["private", "a", "u", "s", "k", 7, "key"]
    key = memory_index.parse_key(raw)
    assert key == ("private", "a", "u", "s", "k", 7, "key")
    assert memory_index.leg_of(key) == "key"
    for other in (raw[:6], [*raw[:6], "chunk"]):
        with pytest.raises(ValueError):
            memory_index.parse_key(other)
    # The build reads such a sample as none, and draws a new one.
    kept = {"left": [raw[:6]], "hits": 1, "wanted": 1}
    assert vi.kept_sample(kept, memory_index.parse_key) == ([], 0, 0)


def test_a_value_row_and_a_key_row_of_one_version_are_not_a_row_held_twice() -> None:
    state = SimpleNamespace()
    assert not memory_index.worn({"n": 2, "keys": 2, "dead": 0}, state)  # type: ignore[arg-type]
    assert memory_index.worn({"n": 3, "keys": 2, "dead": 0}, state)  # type: ignore[arg-type]


class _Store:
    """The recall check's reads: each key's graph neighbours and exact neighbours, the
    key leg's graph finding one of two."""

    def __init__(self, sample: list[memory_index.Key]) -> None:
        self.sample = sample
        self.searched: list[memory_index.Key] = []

    async def staging_held_keys(self, *_: Any, keys: list[Any], **__: Any) -> int:
        return len(set(keys))

    async def staging_sample(self, *_: Any, **__: Any) -> list[memory_index.Key]:
        return list(self.sample)

    async def staging_nearest_keys(self, *_: Any, of: memory_index.Key, **__: Any) -> dict:
        self.searched.append(of)
        return {"a": 0.1, "b": 0.2} if of[6] == "value" else {"a": 0.1}

    async def staging_exact_neighbours(self, *_: Any, of: memory_index.Key, **__: Any) -> dict:
        return {"a": 0.1, "b": 0.2}


def _key(name: str, leg: str) -> memory_index.Key:
    return ("private", "a", "u", "s", name, 1, leg)


def _turn(store: _Store, spent: Any = lambda: False, detail: dict | None = None) -> Any:
    plane = SimpleNamespace(
        store=store, parse_key=memory_index.parse_key, leg_of=memory_index.leg_of, spare_keys=10
    )
    env = SimpleNamespace(model=MODEL, width=WIDTH, spent=spent)
    return SimpleNamespace(
        env=env, detail={} if detail is None else detail, plane=plane, scope=("o", "n")
    )


async def test_the_recall_check_scores_each_leg_and_gives_the_lowest() -> None:
    """Three value keys found whole and one key key found half: 7 of 8 neighbours in
    all, over the floor, yet the key leg's graph misses half of its own."""
    sample = [_key("v1", "value"), _key("v2", "value"), _key("v3", "value"), _key("k1", "key")]
    turn = _turn(_Store(sample))
    assert await engine._recall(turn) == 0.5
    assert turn.detail[vi.RECALL_LEGS] == {"key": 0.5, "value": 1.0}


async def test_a_recall_check_cut_by_the_budget_keeps_each_legs_counts() -> None:
    sample = [_key("k1", "key"), _key("v1", "value"), _key("v2", "value")]
    store = _Store(sample)
    calls = iter([False, True])
    turn = _turn(store, spent=lambda: next(calls))
    assert await engine._recall(turn) is None
    kept = turn.detail["recall"]
    assert kept["legs"] == {"key": (1, 2), "value": (2, 2)}
    # The next pass goes on with the keys left, and what each leg found so far.
    resumed = _turn(store, detail=turn.detail)
    assert await engine._recall(resumed) == 0.5
    assert resumed.detail[vi.RECALL_LEGS] == {"key": 0.5, "value": 1.0}
    assert store.searched == sample


def test_a_kept_count_that_is_not_one_reads_as_none() -> None:
    assert vi.kept_legs({"legs": {"key": [1, 2]}}) == {"key": (1, 2)}
    for other in (None, [], {"legs": []}, {"legs": {"key": [1]}}, {"legs": {"key": ["x", 1]}}):
        assert vi.kept_legs(other) == {}


def test_memory_serves_hnsw_and_its_scopes_read_the_namespace_wide_build_row() -> None:
    """One build of the namespace fills both scopes' partitions and writes the bare
    `build` row: a scope that waited for a row of its own would never serve its graph."""
    assert "hnsw" in methods.SERVED["memory"]
    values = index_state.SlotValues(
        {("n", methods.slot("method", "memory")): "hnsw", ("n", "build"): vi.READY}
    )
    for scope in ("private", "shared"):
        state = methods.method_from(values, "n", "memory", scope)
        assert (state.configured, state.serving, state.source) == ("hnsw", "hnsw", "override")
    # Without the build row both scopes serve the scan.
    queued = index_state.SlotValues({("n", methods.slot("method", "memory")): "hnsw"})
    assert methods.method_from(queued, "n", "memory", "private").serving == "codes_first"


def test_a_cleared_selection_reads_as_the_scan() -> None:
    values = index_state.SlotValues(
        {("n", methods.slot("method", "memory")): vi.BRUTE_FORCE, ("n", "build"): vi.READY}
    )
    state = methods.method_from(values, "n", "memory", "private")
    assert (state.configured, state.serving) == ("codes_first", "codes_first")


async def test_the_selection_rows_turn_back_to_the_scan_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every `hnsw` row the worker wrote in its own name is written `brute_force`, which
    the build turns off and drops; the read looks for the worker's actor alone, and a
    process that found none sends no read again."""
    monkeypatch.setattr(vector_index_build, "_selection_cleared", False)
    asked: list[str] = []
    found = [[("o1", "n1"), ("o1", "n2"), ("o2", "n1")], []]

    async def selected(*, actor: str, ch: Any = None) -> list[tuple[str, str]]:
        asked.append(actor)
        return found.pop(0)

    written: list[tuple[str, str, str, str]] = []

    async def write_method(spec: Any, org: str, ns: str, value: str, *, actor: str) -> None:
        assert spec is MEMORY_INDEX
        written.append((org, ns, value, actor))

    forgotten: list[str] = []
    monkeypatch.setattr(repo, "selected", selected)
    monkeypatch.setattr(index_state, "write_method", write_method)
    monkeypatch.setattr(index_state, "forget", lambda spec, org: forgotten.append(org))

    assert await vector_index_build.clear_selection() == 3
    actor = MEMORY_INDEX.actor
    assert written == [
        ("o1", "n1", vi.BRUTE_FORCE, actor),
        ("o1", "n2", vi.BRUTE_FORCE, actor),
        ("o2", "n1", vi.BRUTE_FORCE, actor),
    ]
    assert sorted(forgotten) == ["o1", "o2"]
    assert await vector_index_build.clear_selection() == 0
    assert await vector_index_build.clear_selection() == 0
    assert asked == [actor, actor]


def test_the_selection_read_names_the_worker_and_hnsw_alone() -> None:
    assert "actor = {actor:String}" in repo.SELECTED
    assert f"slot = '{vi.METHOD}' AND value = '{vi.HNSW}'" in repo.SELECTED
    assert "FROM loom.memory_vector_state FINAL" in repo.SELECTED
