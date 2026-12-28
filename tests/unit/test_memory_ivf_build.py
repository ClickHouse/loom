"""The `ivf` build of memory's coded copies (`server/memory/app/vector_ivf_build.py`):
which namespaces a pass takes, the hourly audit's walk and the band its back-fill files
rows under, and the deletes of dead rows.

A defect these fail on: a namespace set to `ivf` whose build never begins, because the
`queued` row `knowledge.vector_search_set` writes names what serves now and reads as a
move; a clear of a scope that queues the namespace-wide row over the other scope's
ready build; an audit that walks the base table from its start each pass, so on a
namespace larger than a pass it never ends, never deletes a dead row and is never
stamped done; a back-fill that files a head outside the band its namespace's copy holds;
a pass whose turns do not see the bands of the copy; a dead-row delete issued again for
keys an earlier unapplied delete named; and a fill whose dead-row delete is not applied
before the training that follows it.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import instances, org_registry
from server.core.vectors.index import budget, build, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.memory.app import vector_ivf_build as ivf_build
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store import vector_copy as store
from server.settings import settings

ORG, NS, MODEL = "acme", "team", "m"
HOUR_MS = vi.AUDIT_SECONDS * 1000


async def test_a_namespace_set_to_ivf_takes_its_build_from_the_queued_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A memory scope set to `ivf` queues the namespace's one copy build on the
    namespace-wide `build` row, and the build reads it through the namespace's copy
    state, whose method is `ivf` while a scope's is."""
    written: dict[str, tuple[str, str]] = {}

    async def fresh_slot_values(spec: Any, org: str) -> index_state.SlotValues:
        return index_state.SlotValues({})

    async def write_build(spec: Any, org: str, ns: str, value: str, **kw: Any) -> None:
        written[vi.BUILD] = (value, kw["detail"])

    async def write_slot(spec: Any, org: str, ns: str, slot: str, value: str, **kw: Any) -> None:
        written[slot] = (value, kw["detail"])

    monkeypatch.setattr(index_state, "fresh_slot_values", fresh_slot_values)
    monkeypatch.setattr(index_state, "write_build", write_build)
    monkeypatch.setattr(index_state, "write_slot", write_slot)
    change = await methods.plan(ORG, NS, "memory", "private", "ivf", clear=False, spec=MEMORY_INDEX)
    assert await methods.switch(ORG, NS, change, spec=MEMORY_INDEX, actor="admin")
    assert set(written) == {vi.BUILD, methods.slot("method", "memory", "private")}
    value, detail = written[vi.BUILD]
    state = vi.index_state(
        {
            "org": ORG,
            "namespace": NS,
            "method": written[methods.slot("method", "memory", "private")][0],
            "method_age_ms": 60_000,
            "build": value,
            "build_detail": detail,
        }
    )
    unit = vi.index_state({"org": ORG, "namespace": NS, "scope": "private", "method": vi.IVF})

    async def copy_states(spec: Any, **_: Any) -> list[vi.IndexState]:
        return [state]

    monkeypatch.setattr(index_state, "copy_states", copy_states)
    # The row names what serves now, as a move's does: no memory move is checked.
    assert (state.build, state.method) == (vi.QUEUED, vi.IVF) and state.move() is not None

    turned: list[tuple[str, ivf_build.Kind, dict[tuple[str, str], int]]] = []

    async def turn(state: vi.IndexState, env: ivf_build.Pass) -> str:
        turned.append((state.namespace, env.kind, env.bands))
        return vi.CLUSTERING

    async def read_slots(spec: Any, slots: Any, **kw: Any) -> list[dict[str, Any]]:
        assert (spec, list(slots)) == (MEMORY_INDEX, ["band"])
        return [{"org": ORG, "namespace": "other", "value": "64", "detail": {}}]

    async def read_below(client: Any, migration: int) -> tuple[int, bool]:
        return 0, False

    async def flights() -> budget.Flights:
        return budget.Flights()

    monkeypatch.setattr(ivf_build, "turn", turn)
    monkeypatch.setattr(ivf_build, "get_client", lambda: None)
    monkeypatch.setattr(ivf_build, "get_embedder", lambda: SimpleNamespace(model_name=MODEL, dim=3))
    monkeypatch.setattr(budget, "switched_off", lambda: False)
    monkeypatch.setattr(instances, "read_below", read_below)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(index_state, "read_slots", read_slots)
    monkeypatch.setitem(ivf_build._swept, store.FACTS.table, time.monotonic())
    after = build.AfterPass([unit], time.monotonic(), [], flights)

    assert await ivf_build.run_once(ivf_build.FACTS, after) == {"ivf.clustering": 1}
    assert turned == [(NS, ivf_build.FACTS, {(ORG, "other"): 64})]


async def test_a_cleared_scope_leaves_the_other_scopes_ready_ivf_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clear of a memory scope while the class default is `ivf` queues the scope's own
    `build` row, which the pass turns off: no build reads the word `default` as `ivf`.
    The namespace-wide row of the other scope's `ivf` build stays `ready`, so its
    clusters keep serving and its copy build does not begin again."""
    monkeypatch.setattr(settings, "vector_method_default_memory", vi.IVF)
    wide = (NS, vi.BUILD)
    values = index_state.SlotValues(
        {
            (NS, methods.slot("method", "memory", "private")): vi.IVF,
            (NS, methods.slot("method", "memory", "shared")): vi.HNSW,
            wide: vi.READY,
            (NS, methods.slot("build", "memory", "shared")): vi.READY,
        },
        clustered=[wide],
    )
    written: dict[str, str] = {}

    async def fresh_slot_values(spec: Any, org: str) -> index_state.SlotValues:
        return values

    async def write_build(spec: Any, org: str, ns: str, value: str, **_: Any) -> None:
        written[vi.BUILD] = value

    async def write_slot(spec: Any, org: str, ns: str, slot: str, value: str, **_: Any) -> None:
        written[slot] = value

    monkeypatch.setattr(index_state, "fresh_slot_values", fresh_slot_values)
    monkeypatch.setattr(index_state, "write_build", write_build)
    monkeypatch.setattr(index_state, "write_slot", write_slot)
    assert methods.method_from(values, NS, "memory", "private").serving == vi.IVF
    change = await methods.plan(ORG, NS, "memory", "shared", "ivf", clear=True, spec=MEMORY_INDEX)
    assert await methods.switch(ORG, NS, change, spec=MEMORY_INDEX, actor="admin")
    assert written == {
        methods.slot("build", "memory", "shared"): vi.QUEUED,
        methods.slot("method", "memory", "shared"): vi.DEFAULT,
    }


class _World:
    """A ready copy read as one cluster whose base table holds three ranges, the build
    rows it writes, and a pass budget spent once `limit` ranges were walked."""

    def __init__(self) -> None:
        self.walked: list[str] = []
        self.writes: list[tuple[str, dict[str, Any], tuple[str, ...]]] = []
        self.limit = 0
        # The heads each range lacks, and the band of each fill of one.
        self.lacking: dict[str, int] = {}
        self.filled: list[tuple[str, int]] = []

    def state(self, detail: dict[str, Any]) -> vi.IndexState:
        """The build row of a copy last audited over an hour ago."""
        return vi.index_state(
            {
                "org": ORG,
                "namespace": NS,
                "method": vi.IVF,
                "build": vi.READY,
                "build_age_ms": 2 * HOUR_MS,
                f"{vi.AUDITED_AT}_age_ms": 2 * HOUR_MS,
                "build_detail": json.dumps(detail),
            }
        )

    def env(self, limit: int, band: int = 0) -> ivf_build.Pass:
        """A pass that holds the namespace's `band`, and whose budget lasts `limit`
        ranges."""
        self.limit = len(self.walked) + limit
        env = ivf_build.Pass(
            ivf_build.FACTS,
            model=MODEL,
            dim=3,
            flights=budget.Flights(),
            bands={(ORG, NS): band} if band else {},
        )
        env.spent = lambda: len(self.walked) >= self.limit  # type: ignore[method-assign]
        return env


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()
    ends = {"": ("c1", False), "c1": ("c2", False), "c2": ("c3", True)}

    async def batch_end(copy: Any, org: str, ns: str, *, after: str, **kw: Any) -> Any:
        w.walked.append(after)
        return ends[after]

    async def missing(*args: Any, after: str, **kw: Any) -> int:
        return w.lacking.get(after, 0)

    async def fill(*args: Any, after: str, band: int, **kw: Any) -> None:
        w.filled.append((after, band))

    async def cluster_sizes(*args: Any, **kw: Any) -> dict[int, int]:
        return {0: 10}

    async def counts(*args: Any, **kw: Any) -> dict[str, int]:
        return {"n": 10, "dead": 0}

    async def read_slots(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    async def write_build(spec: Any, org: str, ns: str, value: str, **kw: Any) -> None:
        w.writes.append((value, json.loads(kw["detail"]), tuple(kw["stamp"])))

    monkeypatch.setattr(store, "batch_end", batch_end)
    monkeypatch.setattr(store, "missing", missing)
    monkeypatch.setattr(store, "fill", fill)
    monkeypatch.setattr(store, "cluster_sizes", cluster_sizes)
    monkeypatch.setattr(store, "counts", counts)
    monkeypatch.setattr(index_state, "read_slots", read_slots)
    monkeypatch.setattr(index_state, "write_build", write_build)
    return w


async def test_the_audit_walks_on_from_its_cursor_and_is_stamped_once_it_ends(
    world: _World,
) -> None:
    built = {"method": vi.IVF, "reset": 0, "model": MODEL, "width": 3, "reason": "one_cluster"}

    assert await ivf_build.turn(world.state(built), world.env(limit=2)) == vi.READY
    value, detail, stamp = world.writes[-1]
    assert (value, detail["cursor"], stamp) == (vi.READY, "c2", ())

    assert await ivf_build.turn(world.state(detail), world.env(limit=10)) == vi.READY
    value, detail, stamp = world.writes[-1]
    assert value == vi.READY and "cursor" not in detail and stamp == (vi.AUDITED_AT,)
    assert world.walked == ["", "c1", "c2"]  # the second pass did not start over


async def test_the_audit_files_the_heads_a_write_left_out_under_the_copys_band(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = {"method": vi.IVF, "reset": 0, "model": MODEL, "width": 3, "reason": "one_cluster"}
    world.lacking = {"c1": 2}

    async def copy_state(spec: Any, org: str, ns: str) -> vi.IndexState:
        return vi.index_state({"org": org, "namespace": ns, "method": vi.IVF, "build": vi.READY})

    monkeypatch.setattr(index_state, "copy_state", copy_state)

    assert await ivf_build.turn(world.state(built), world.env(limit=10, band=72)) == vi.READY
    assert world.filled == [("c1", 72)]


@pytest.mark.parametrize("fill", [True, False])
async def test_dead_rows_are_deleted_once_each_in_key_order(
    monkeypatch: pytest.MonkeyPatch, fill: bool
) -> None:
    """Five dead keys a scope, two a batch: no delete is applied before the next read,
    so a read that is not paged by key would name the first two again. A fill's
    deletes are applied before they return; the audit's after they answer."""
    dead = [("bot", "-", "-", f"k{i}", 1) for i in range(5)]
    reads: list[tuple[str, Any]] = []
    deletes: list[tuple[str, list[Any], bool]] = []

    async def dead_keys(
        copy: Any, org: str, ns: str, *, scope: str, after: Any, **kw: Any
    ) -> list[tuple[Any, ...]]:
        reads.append((scope, after))
        return [k for k in dead if after is None or k > after][: store.DEAD_BATCH_KEYS]

    async def delete_dead(
        copy: Any, org: str, ns: str, *, scope: str, keys: Any, wait: bool, **kw: Any
    ) -> None:
        deletes.append((scope, list(keys), wait))

    async def counts(*args: Any, **kw: Any) -> dict[str, int]:
        return {"n": 10, "dead": 10}

    monkeypatch.setattr(store, "DEAD_BATCH_KEYS", 2)
    monkeypatch.setattr(store, "dead_keys", dead_keys)
    monkeypatch.setattr(store, "delete_dead", delete_dead)
    monkeypatch.setattr(store, "counts", counts)
    env = ivf_build.Pass(ivf_build.FACTS, model=MODEL, dim=3, flights=budget.Flights())
    turn = ivf_build._Turn(vi.index_state({"org": ORG, "namespace": NS}), env)

    assert await ivf_build.delete_dead(turn, fill=fill) == 10
    for scope in ("private", "shared"):
        named = [k for s, keys, _ in deletes if s == scope for k in keys]
        assert named == dead
        assert [a for s, a in reads if s == scope] == [None, dead[1], dead[3]]
    assert {wait for _, _, wait in deletes} == {fill}
