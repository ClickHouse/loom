"""The keys a write's conflict read takes from its namespace's graph or clusters
(`memory_vector_leg.peer_keys`), through fakes of the state, the fleet and both reads.

A defect these fail on: a read of the shared scope's rows, or of another model's; more
keys than the read's candidates, or keys out of the index's order; a graph or a copy read
for a scan method, under the indexes switched off, for candidates past half the ceiling,
or for a graph that is not built, vouched for, of the write's model and width or within
the rescoring bound, or a copy while a process below its migration is live; a failed
read that raises, or that is read again before its skip ends.
"""

from __future__ import annotations

from typing import Any, cast

import pytest

from server.core import instances
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import Method
from server.memory.app.retrieval import memory_vector_leg as leg
from server.memory.domain.vector_copy import MEMORY_COPY_MIGRATION
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store import vector_copy as copy_store
from server.settings import settings

ORG, NS, MODEL = "acme", "team", "m"
VECTOR = [0.1] * 8
# The index's candidates, nearest first, one per memory key.
ROWS = [
    {"agent": "bot", "user_id": "-", "session_id": "-", "memory_key": f"k{i:02d}", "n": 2}
    for i in range(30)
]


class _Verified:
    """The org's vouched graphs: the namespace's, refused for `why`, its rows to rescore
    `rescored`; the model and width each refusal was asked about."""

    def __init__(self, why: str = "", rescored: int = 100) -> None:
        self.why, self.rescored = why, rescored
        self.states: dict[str, _Verified] = {NS: self}
        self.asked: list[tuple[str, str, int]] = []

    def refusal(self, namespace: str, *, model: str, width: int) -> str:
        self.asked.append((namespace, model, width))
        return self.why

    def rescored_rows(self) -> int:
        return self.rescored


@pytest.fixture
def index(monkeypatch: pytest.MonkeyPatch):
    """A namespace whose graph is ready and vouched for, whose copy is served as one
    cluster, every process at the copies' migration; each read proposes `ROWS`."""
    leg.reset_caches()
    held: dict[str, Any] = {"verified": _Verified(), "fleet": True, "fail": None, "reads": []}

    async def verified_states(spec: Any, org: str) -> Any:
        assert spec is MEMORY_INDEX and org == ORG
        return held["verified"]

    async def candidates(org: str, namespace: str, **kw: Any) -> list[dict[str, Any]]:
        held["reads"].append({"index": "graph", "org": org, "namespace": namespace, **kw})
        if held["fail"] is not None:
            raise held["fail"]
        return ROWS

    async def copy_candidates(copy: Any, org: str, namespace: str, **kw: Any) -> list[dict]:
        held["reads"].append({"index": "copy", "copy": copy, "org": org, **kw})
        if held["fail"] is not None:
            raise held["fail"]
        return ROWS

    async def centroids(*_args: Any) -> None:
        return None  # a copy served as one cluster

    async def fleet_at_cached(migration: int) -> bool:
        assert migration == MEMORY_COPY_MIGRATION
        return held["fleet"]

    monkeypatch.setattr(index_state, "verified_states", verified_states)
    monkeypatch.setattr(leg.repo, "candidates", candidates)
    monkeypatch.setattr(leg.copy_repo, "candidates", copy_candidates)
    monkeypatch.setattr(leg.copy_routers, "centroids", centroids)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    yield held
    leg.reset_caches()


async def _keys(method: str, limit: int = 12) -> tuple[leg.FactKey, ...] | None:
    served = cast("Method", method)
    return await leg.peer_keys(ORG, NS, served, model=MODEL, vector=VECTOR, limit=limit)


def _first(limit: int) -> tuple[leg.FactKey, ...]:
    return tuple(("bot", "-", "-", r["memory_key"]) for r in ROWS[:limit])


async def test_a_ready_graph_proposes_the_nearest_keys_of_the_namespaces_own_rows(
    index: dict[str, Any],
) -> None:
    """The keys of the first `limit` candidates, nearest first, from the scope `private`
    partition of the write's model, read as a search of `limit` rows reads the graph."""
    assert await _keys("hnsw") == _first(12)
    count = leg._candidate_count(12)
    (read,) = index["reads"]
    assert (read["index"], read["org"], read["namespace"]) == ("graph", ORG, NS)
    assert (read["scope"], read["model"], read["vector"], read["count"]) == (
        "private",
        MODEL,
        VECTOR,
        count,
    )
    assert read["candidate_list"] == max(settings.vector_hnsw_ef_search, count)
    assert read["seconds"] == vi.SEARCH_READ_SECONDS
    assert index["verified"].asked == [(NS, MODEL, len(VECTOR))]


async def test_served_clusters_propose_the_nearest_keys_of_the_namespaces_own_rows(
    index: dict[str, Any],
) -> None:
    """The copy's rows of the scope `private`, of every cluster for a copy served as one,
    codes first with the setting's multiplier."""
    assert await _keys("ivf") == _first(12)
    (read,) = index["reads"]
    assert (read["index"], read["copy"], read["scope"], read["model"]) == (
        "copy",
        copy_store.FACTS,
        "private",
        MODEL,
    )
    assert read["cids"] is None and read["count"] == leg._candidate_count(12)
    assert read["multiplier"] == settings.vector_ivf_codes_multiplier
    assert read["seconds"] == vi.SEARCH_READ_SECONDS


@pytest.mark.parametrize("method", ["exact", "codes_first"])
async def test_a_scan_method_reads_no_index(index: dict[str, Any], method: str) -> None:
    assert await _keys(method) is None and index["reads"] == []


@pytest.mark.parametrize(
    ("method", "refused"),
    [
        ("hnsw", {"verified": None}),  # the state or the fleet cannot be read
        ("hnsw", {"verified": _Verified(why=vi.SKIP_UNVERIFIED)}),  # not vouched for
        ("hnsw", {"verified": _Verified(rescored=vi.RESCORING_BOUND_ROWS)}),  # merging
        ("ivf", {"fleet": False}),  # a process below the copies' migration is live
    ],
    ids=["unread", "refused", "merging", "older-process"],
)
async def test_an_index_that_cannot_serve_reads_nothing(
    index: dict[str, Any], method: str, refused: dict[str, Any]
) -> None:
    index.update(refused)
    assert await _keys(method) is None and index["reads"] == []


async def test_an_unbuilt_graph_reads_nothing(index: dict[str, Any]) -> None:
    index["verified"].states = {}
    assert await _keys("hnsw") is None and index["reads"] == []


@pytest.mark.parametrize("method", ["hnsw", "ivf"])
async def test_switched_off_indexes_or_too_many_candidates_read_nothing(
    index: dict[str, Any], monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A read of more than half the ceiling's rows, which a read whose candidates are
    half key rows cannot fill, scans, as a search's does; so does every read while the
    budget turns the indexes off."""
    assert await _keys(method, limit=settings.vector_index_candidate_ceiling // 2 + 1) is None
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    assert await _keys(method) is None and index["reads"] == []


@pytest.mark.parametrize(("method", "skipped"), [("hnsw", "private"), ("ivf", "ivf:private")])
async def test_a_failed_read_scans_and_is_not_read_again_for_a_while(
    index: dict[str, Any], method: str, skipped: str
) -> None:
    """The scope is skipped as a search's failed read skips it, by the same key, so the
    searches of the scope scan too."""
    index["fail"] = RuntimeError("Code: 159. TIMEOUT_EXCEEDED")
    assert await _keys(method) is None and len(index["reads"]) == 1
    assert (ORG, NS, skipped) in leg._skips
    index["fail"] = None
    assert await _keys(method) is None and len(index["reads"]) == 1
    leg.reset_caches()
    assert await _keys(method) == _first(12)
