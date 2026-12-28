"""The vector copy of a search document goes into `loom.memory_vectors` before the
document goes into `loom.memory_embeddings`, through a recording client.

A defect these fail on: a document written with no index row to a namespace whose build
names its model and width, a document written after its index insert failed, an index
insert that builds its graph inside the write, an index row for a tombstone, an unserved
status, an excluded type, a stub, another model or width, or a row the publication
refused, an index insert that spans more than 100 partitions, an index turned on by a
state nobody could read or by a method row with no build row, an index row or a second
state statement while the index is turned off, a copy row it leaves out or files outside
its namespace's band, an index row that does not carry its source row's `created_at`,
an index insert that follows a state older than the wait for the publication's
locks, a key row written while a process below the key leg's migration is live, or of
a key vector of another width, a write that leaves out the graph a process that
builds namespaces whole serves while one is live, and a read of that process's fleet
gate for a batch of no org with a memory graph, or more than once for a batch.
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import instances
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.memory.domain.vector_index import (
    COPIED_COLUMNS,
    KEY_LEG_MIGRATION,
    MEMORY_INDEX,
    SCOPE_BUILD_MIGRATION,
)
from server.memory.store import copy_writes, inserts, refusals
from server.memory.store import vector_index as repo
from server.memory.store.shared import insert_shared_embedding
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
MODEL, WIDTH = "fake-ngram-4", 4
S = index_state.sql(MEMORY_INDEX)
CREATED = datetime(2026, 1, 2, 3, 4, 5)


class _CH:
    """Records every statement in order, with its settings; answers the state read
    with `state` and fails the inserts into `failing`."""

    _client = object()  # connected, as the state cache checks

    def __init__(self, state: list[dict[str, Any]] | Exception, failing: str = "") -> None:
        self.state, self.failing = state, failing
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.blocks: dict[str, list[list[dict[str, Any]]]] = {}

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append(("read", sql, {}))
        if "FROM loom.memory_vector_state" in sql:
            if isinstance(self.state, Exception):
                raise self.state
            return self.state
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self.calls.append(("read", sql, {}))
        return {"type_full": f"vector_similarity('hnsw', 'cosineDistance', {WIDTH}, 'i8')"}

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> None:
        self.calls.append(("execute", sql, dict(settings or {})))

    async def insert(self, table: str, rows: Any, settings: Any = None, **_: Any) -> None:
        self.calls.append(("insert", table, dict(settings or {})))
        if table == self.failing:
            raise RuntimeError("the insert failed")
        self.blocks.setdefault(table, []).append([dict(r) for r in rows])

    def inserts(self) -> list[str]:
        return [table for kind, table, _ in self.calls if kind == "insert"]

    def rows(self, table: str) -> list[dict[str, Any]]:
        return [r for block in self.blocks.get(table, []) for r in block]


# A `build` row's detail that names the model and the width.
_BUILT = f'{{"model": "{MODEL}", "width": {WIDTH}, "reset": 1}}'


def _state(
    namespace: str = "n", *, org_build: bool = True, scopes: tuple[str, ...] = ("private", "shared")
) -> list[dict[str, Any]]:
    """A namespace whose method row says `hnsw`, with the `build` row of each of `scopes`,
    a build unit of its own (`MEMORY_INDEX.scopes`), naming the model and the width."""
    rows = [{"namespace": namespace, "slot": vi.METHOD, "value": vi.HNSW, "detail": "{}"}]
    if org_build:
        rows += [
            {
                "namespace": namespace,
                "slot": vi.unit_slot(MEMORY_INDEX, vi.BUILD, scope),
                "value": vi.READY,
                "detail": _BUILT,
            }
            for scope in scopes
        ]
    return rows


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
        "created_at": CREATED,
        "status": "active",
        "tombstoned_at": None,
        "content_excerpt": "text",
    }
    return {**row, **over}


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch):
    def _install(ch: _CH, *, off: bool = False, key_leg: bool = False, whole: bool = False) -> _CH:
        index_state.reset_cache()
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

        async def fleet() -> bool:
            return key_leg

        async def whole_builds_live(spec: Any) -> bool:
            assert spec is MEMORY_INDEX
            return whole

        monkeypatch.setattr(repo, "key_leg", fleet)
        monkeypatch.setattr(index_state, "whole_builds_live", whole_builds_live)
        monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0 if off else None)

        @asynccontextmanager
        async def publication(_ch: Any, rows: Any, **_: Any):
            # The publication admits every row but those keyed `refused`.
            yield [r for r in rows if r["memory_key"] != "refused"]

        monkeypatch.setattr(refusals, "publication", publication)
        return ch

    yield _install
    index_state.reset_cache()


async def test_the_index_rows_go_in_before_the_documents(install: Any) -> None:
    """A namespace whose build names the model and width gets the index rows of the
    admitted rows first, in an insert that leaves the graph to a merge; each row is the
    document's identity, scope, model, key, version, created_at and vector."""
    ch = install(_CH(_state()))
    rows = [_row("k1"), _row("k2"), _row("refused")]
    await inserts.insert_embedding_rows(rows, ch=ch)  # type: ignore[arg-type]

    assert ch.inserts() == ["loom.memory_vectors", "loom.memory_embeddings"]
    settings_of = next(s for kind, t, s in ch.calls if t == "loom.memory_vectors")
    assert settings_of["materialize_skip_indexes_on_insert"] == 0
    assert settings_of["async_insert"] == 0
    assert ch.rows("loom.memory_vectors") == [
        {**{column: r[column] for column in COPIED_COLUMNS}, "leg": "value"} for r in rows[:2]
    ]
    assert {r["created_at"] for r in ch.rows("loom.memory_vectors")} == {CREATED}


@pytest.mark.parametrize("whole", [False, True], ids=["fleet-at-scopes", "whole-build-live"])
async def test_a_scope_gets_index_rows_by_its_own_build_alone(
    install: Any, monkeypatch: pytest.MonkeyPatch, whole: bool
) -> None:
    """Each scope is a build unit of its own: a row of a scope whose own `build` row
    names no model and width takes no index row, whatever the namespace-wide `build`
    row a build of the release before wrote says, and the other scope's rows still
    take theirs. While a process of that release is live, the scope takes the
    namespace-wide row's target instead, the graph that process serves for it."""
    monkeypatch.setattr(refusals, "assert_shared_publication", lambda *a, **k: None)
    state = _state(scopes=("shared",))
    state.append({**state[1], "slot": vi.BUILD})
    ch = install(_CH(state), whole=whole)
    await inserts.insert_embedding_rows([_row("k1")], ch=ch)
    await insert_shared_embedding(_row("k2", agent="_shared", scope="shared", user_id="-"), ch=ch)

    keys = [r["memory_key"] for r in ch.rows("loom.memory_vectors")]
    assert keys == (["k1", "k2"] if whole else ["k2"])


async def test_a_whole_namespace_build_takes_rows_of_both_scopes_while_live(
    install: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace with the namespace-wide `method` and `build` rows alone, as a build
    that fills namespaces whole writes them: while such a process is live, both
    scopes' rows go into its graph, each with its key row once the fleet runs the key
    leg; once none is, neither does, and its walk copies them."""
    monkeypatch.setattr(refusals, "assert_shared_publication", lambda *a, **k: None)
    state = _state(scopes=())
    state.append({**state[0], "slot": vi.BUILD, "value": vi.READY, "detail": _BUILT})
    shared = {**_keyed("k2"), "scope": "shared", "agent": "_shared", "user_id": "-"}

    async def write(whole: bool) -> list[tuple[str, str, str]]:
        ch = install(_CH(state), key_leg=True, whole=whole)
        await inserts.insert_embedding_rows([_keyed("k1")], ch=ch)
        await insert_shared_embedding(shared, ch=ch)
        return [(r["scope"], r["memory_key"], r["leg"]) for r in ch.rows("loom.memory_vectors")]

    assert await write(True) == [
        ("private", "k1", "value"),
        ("private", "k1", "key"),
        ("shared", "k2", "value"),
        ("shared", "k2", "key"),
    ]
    assert await write(False) == []


async def test_a_batch_with_no_memory_graph_reads_no_whole_build_gate(
    install: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate of a build that fills namespaces whole is read only for an org with a
    scope whose method is `hnsw`, and once for a batch however many orgs it spans: a
    write of an org with no memory graph, or whose state cannot be read, reads no
    heartbeat."""
    asked: list[Any] = []

    async def whole_builds_live(spec: Any) -> bool:
        asked.append(spec)
        return False

    async def write(state: list[dict[str, Any]] | Exception) -> list[str]:
        ch = install(_CH(state))
        monkeypatch.setattr(index_state, "whole_builds_live", whole_builds_live)
        await inserts.insert_embedding_rows([_row()], ch=ch)
        return ch.inserts()

    exact = [{"namespace": "n", "slot": vi.METHOD, "value": "exact", "detail": "{}"}]
    assert await write(exact) == ["loom.memory_embeddings"]
    assert await write(RuntimeError("down")) == ["loom.memory_embeddings"]
    assert asked == []
    assert await write(_state()) == ["loom.memory_vectors", "loom.memory_embeddings"]
    assert asked and set(asked) == {MEMORY_INDEX}
    # A batch of several orgs with a memory graph reads the gate once.
    asked.clear()
    targets = await repo.read_targets([_row(org=org) for org in ("o", "p", "q")])
    assert sorted(targets.orgs) == ["o", "p", "q"]
    assert asked == [MEMORY_INDEX]


def _keyed(key: str = "k", width: int = WIDTH) -> dict[str, Any]:
    return _row(key, memory_key_embedding_dim=width, memory_key_embedding=[0.25] * width)


async def test_a_version_gets_its_key_row_once_the_fleet_runs_the_key_leg(install: Any) -> None:
    """Every live process runs the key leg's migration: a version whose key vector has
    the build's width gets a key row beside its value row, the key vector in the
    `embedding` column; one of another width gets its value row alone."""
    ch = install(_CH(_state()), key_leg=True)
    await inserts.insert_embedding_rows([_keyed("k1"), _keyed("k2", width=3)], ch=ch)
    got = [(r["memory_key"], r["leg"], r["embedding"]) for r in ch.rows("loom.memory_vectors")]
    assert got == [
        ("k1", "value", [0.5] * WIDTH),
        ("k1", "key", [0.25] * WIDTH),
        ("k2", "value", [0.5] * WIDTH),
    ]


async def test_no_key_row_while_a_process_below_the_key_leg_is_live(install: Any) -> None:
    ch = install(_CH(_state()), key_leg=False)
    await inserts.insert_embedding_rows([_keyed()], ch=ch)
    assert [r["leg"] for r in ch.rows("loom.memory_vectors")] == ["value"]


async def test_the_key_leg_waits_for_the_fleet_and_an_unread_one_writes_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate is the fleet gate of the key leg's migration: a heartbeat read that
    fails answers no key row and is not kept, so the next write asks again."""
    instances._fleet.clear()
    calls: list[int] = []

    async def fleet_state(_ch: Any, migration: int) -> bool | None:
        calls.append(migration)
        return None if len(calls) == 1 else True

    monkeypatch.setattr(instances, "fleet_state", fleet_state)
    monkeypatch.setattr(instances, "get_client", lambda: object())
    assert await repo.key_leg() is False
    assert await repo.key_leg() is True
    assert await repo.key_leg() is True
    assert calls == [repo.KEY_LEG_MIGRATION] * 2
    instances._fleet.clear()


@pytest.mark.parametrize(
    "over",
    [
        {"tombstoned_at": CREATED},
        {"status": "superseded"},
        {"status": "proposed"},
        {"status": "duplicate"},
        {"memory_type": "reflection"},
        {"embedding_model": "other"},
        {"embedding_dim": 3, "embedding": [0.5] * 3},
        {"embedding_dim": 0},  # a stub
        {"namespace": "plain"},  # a namespace with no index
    ],
)
async def test_a_row_outside_the_row_predicate_gets_no_index_row(
    install: Any, over: dict[str, Any]
) -> None:
    ch = install(_CH(_state()))
    await inserts.insert_embedding_rows([_row(**over)], ch=ch)
    assert ch.inserts() == ["loom.memory_embeddings"]


async def test_index_rows_of_many_partitions_are_sent_in_blocks_of_100_first(
    install: Any,
) -> None:
    """51 orgs, both scopes: 102 index partitions, sent as two inserts before the
    documents."""
    ch = install(_CH(_state()))
    rows = [
        _row(f"k{i}", org=f"o{i}", scope=scope, agent="_shared" if scope == "shared" else "a")
        for i in range(51)
        for scope in ("private", "shared")
    ]
    await repo.write_index_rows(rows, await repo.read_targets(rows), ch=ch)
    blocks = ch.blocks["loom.memory_vectors"]
    assert [len({(r["org"], r["scope"]) for r in block}) for block in blocks] == [100, 2]
    assert sum(len(b) for b in blocks) == 102


async def test_each_orgs_state_is_read_before_the_publication_takes_its_locks(
    install: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = install(_CH(_state()))
    entered: list[int] = []

    @asynccontextmanager
    async def publication(_ch: Any, rows: Any, **_: Any):
        entered.append(len(ch.calls))
        yield list(rows)

    monkeypatch.setattr(refusals, "publication", publication)
    await inserts.insert_embedding_rows([_row(f"k{i}", org=f"o{i}") for i in range(3)], ch=ch)
    state_reads = [i for i, (_, sql, _) in enumerate(ch.calls) if sql == S.state]
    assert len(state_reads) == 3 and max(state_reads) < entered[0]
    assert len(ch.rows("loom.memory_vectors")) == 3


@pytest.mark.parametrize(
    ("before", "after", "copies"),
    [
        (_state(), [{"namespace": "n", "slot": vi.METHOD, "value": vi.BRUTE_FORCE}], 0),
        ([], _state(), 1),
    ],
    ids=["turned-off", "turned-on"],
)
async def test_a_state_change_while_the_locks_are_awaited_reaches_the_index_insert(
    install: Any,
    monkeypatch: pytest.MonkeyPatch,
    before: list[dict[str, Any]],
    after: list[dict[str, Any]],
    copies: int,
) -> None:
    """The publication's wait outlives the cache entry the pre-read made and the
    namespace's method changes meanwhile: the index insert follows the new state."""
    ch = install(_CH(before))

    @asynccontextmanager
    async def publication(_ch: Any, rows: Any, **_: Any):
        index_state.reset_cache()  # the wait outlived the cache entry
        ch.state = after
        yield list(rows)

    monkeypatch.setattr(refusals, "publication", publication)
    await inserts.insert_embedding_rows([_row()], ch=ch)
    assert len(ch.rows("loom.memory_vectors")) == copies
    assert len(ch.rows("loom.memory_embeddings")) == 1


async def test_a_failed_index_insert_fails_the_write_before_any_document(install: Any) -> None:
    ch = install(_CH(_state(), failing="loom.memory_vectors"))
    with pytest.raises(RuntimeError, match="the insert failed"):
        await inserts.insert_embedding_rows([_row()], ch=ch)
    assert "loom.memory_embeddings" not in ch.inserts()


async def test_an_unreadable_state_or_no_build_row_writes_no_index_row(install: Any) -> None:
    ch = install(_CH(RuntimeError("down")))
    await inserts.insert_embedding_rows([_row()], ch=ch)
    assert ch.inserts() == ["loom.memory_embeddings"]

    ch = install(_CH(_state(org_build=False)))
    await inserts.insert_embedding_rows([_row()], ch=ch)
    assert ch.inserts() == ["loom.memory_embeddings"]


async def test_the_index_turned_off_writes_no_index_row_and_keeps_the_copies(
    install: Any,
) -> None:
    """With every index turned off for the deployment a write sends no index row, and
    reads the org's state once, for the copies alone: a namespace whose memory method is
    `ivf` still takes its copy rows first, in the fresh tier under the band its `band`
    row names. No read serves the copy meanwhile, and once the indexes are on again its
    clusters hold the memories written while they were off."""
    ch = install(_CH(_state()), off=True)
    await inserts.insert_embedding_rows([_row()], ch=ch)
    assert ch.inserts() == ["loom.memory_embeddings"]
    assert [sql for _, sql, _ in ch.calls if "memory_vector_state" in sql] == [S.state]

    clustered = [
        {"namespace": "n", "slot": vi.METHOD, "value": vi.IVF, "detail": "{}"},
        {"namespace": "n", "slot": copy_writes.BAND_SLOT, "value": "72", "detail": "{}"},
        {"namespace": "n", "slot": copy_writes.CHUNK_BAND_SLOT, "value": "64", "detail": "{}"},
    ]
    ch = install(_CH(clustered), off=True)
    await inserts.insert_embedding_rows([_row()], ch=ch)
    assert ch.inserts() == ["loom.memory_ivf", "loom.memory_embeddings"]
    assert [(r["cid"], r["band"]) for r in ch.rows("loom.memory_ivf")] == [(0, 72)]


async def test_a_promoted_copy_gets_its_index_row_first(
    install: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(refusals, "assert_shared_publication", lambda *a, **k: None)
    ch = install(_CH(_state()))
    await insert_shared_embedding(_row(agent="_shared", scope="shared", user_id="-"), ch=ch)
    assert ch.inserts() == ["loom.memory_vectors", "loom.memory_embeddings"]
    (copy,) = ch.rows("loom.memory_vectors")
    assert (copy["agent"], copy["scope"], copy["created_at"]) == ("_shared", "shared", CREATED)


def test_the_memory_index_migration_is_the_scope_builds_after_the_key_legs() -> None:
    """No build begins while a process below the index's migration is live: the one from
    which each scope is a build unit, no earlier than the key leg's, so every build copies
    both legs, and a later one than the tables' creation."""
    assert MEMORY_INDEX.migration == SCOPE_BUILD_MIGRATION >= KEY_LEG_MIGRATION
    (path,) = (ROOT / "schemas/migrations").glob("*_memory_vectors.sql")
    assert int(path.name.split("_", 1)[0]) < MEMORY_INDEX.migration
    text = path.read_text()
    assert re.search(r"CREATE TABLE IF NOT EXISTS loom\.memory_vectors\b", text)
    assert re.search(r"CREATE TABLE IF NOT EXISTS loom\.memory_vector_state\b", text)
