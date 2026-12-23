"""The caller's private notes beside a memory search, through the real handler: the vector
leg and the head read are faked. The namespace's results are those of the same search
without the notes, whatever the read of the notes does."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.memory.api.models_search import MemorySearchInput
from server.memory.app import private_notes
from server.memory.app.search import handle_memory_search, taken_up
from server.memory.domain.search_types import SearchHit
from server.observability import degradations
from tests.unit.memory_search_fakes import install_search_fakes

TEAM, HOME, TAG = "ns", "personal-ada", "private-to:ns"


def _hit(key: str, sim: float, *, agent: str | None = None) -> SearchHit:
    return SearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=f"fact about {key}",
        distance=1.0 - sim,
        rank_score=sim,
        version=1,
        identity=(agent, "-", "-") if agent else None,
        content_sha256=key,
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A team with one row, and a home whose leg answers four notes about it."""
    env = install_search_fakes(monkeypatch)
    env.hits_by_ns[TEAM] = [_hit("rule", 0.9)]
    env.hits_by_ns[HOME] = [_hit(f"note-{i}", 0.8 - i / 100, agent="helper") for i in range(4)]

    async def held(org: str, team: str) -> private_notes.PrivateReach:
        env.asked = team
        return private_notes.PrivateReach(HOME, team, "ada@example.com", org)

    async def heads(keys: Any) -> dict[Any, dict[str, Any]]:
        row = {"version": 1, "status": "active", "actor": "human:ada", "tags": [TAG]}
        return {k: {**row, "content_sha256": k[-1]} for k in keys}

    env.asked = ""
    monkeypatch.setattr(private_notes, "held", held)
    monkeypatch.setattr(taken_up, "guidance_heads", heads)
    return env


async def _search(*, private: bool = True, **more: Any) -> Any:
    asked = MemorySearchInput(
        org="o", namespace=TEAM, agent="a", query="what is the rule", auto_touch=False, **more
    )
    asked._private_notes = private
    degradations.begin()
    return await handle_memory_search(asked)


def _team(out: Any) -> list[tuple[str, float]]:
    return [(h.memory_key, h.rank_score) for h in out.results]


async def test_a_slow_home_is_cut_and_noted(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import server.memory.app.retrieval as retrieval

    faked = retrieval.vector_search

    async def leg(q: Any, **_: Any) -> list[SearchHit]:
        if q.namespace == HOME:
            await asyncio.Event().wait()
        return list(await faked(q))

    alone = await _search(private=False)
    monkeypatch.setattr(retrieval, "vector_search", leg)
    monkeypatch.setattr(taken_up, "BUDGET_S", 0.05)
    out = await asyncio.wait_for(_search(), 10)
    assert _team(out) == _team(alone) == [("rule", 0.9)]
    assert out.private_results == [] and out._private_verdict == (True, 0.0)
    assert degradations.current() == ["memory.search: private_notes_unread (TimeoutError)"]


async def test_three_notes_of_any_agent_by_their_tag_alone(world: Any) -> None:
    out = await _search()
    assert _team(out) == [("rule", 0.9)] and "private_results" in out.model_dump()
    assert [(h.namespace, h.memory_key, h.author) for h in out.private_results] == [
        (HOME, f"note-{i}", "human:ada") for i in range(3)
    ]
    abstained, confidence = out._private_verdict
    assert not abstained and confidence > 0
    (read,) = [q for q in world.search_queries if q.namespace == HOME]
    assert (read.private_tag, read.agent) == (TAG, "*")
    assert degradations.current() == []


@pytest.mark.parametrize(
    "asked", [{"private": False}, {"scope": "shared"}, {"read_scope": "own_user", "user_id": "ada"}]
)
async def test_a_search_that_serves_none_asks_for_none(world: Any, asked: dict[str, Any]) -> None:
    """A search another op runs in process, and one below the whole namespace."""
    out = await _search(**asked)
    assert world.asked == "" and "private_results" not in out.model_dump()
