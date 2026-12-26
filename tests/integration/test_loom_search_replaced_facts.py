"""`search.query` with `include_superseded` against a running server: the stored row a later
write replaced comes back marked as replaced, and only to a call that asks for it.

A defect these fail on: the field is dropped on the way to the memory search, a replaced row
is served as one that holds or to a call that did not ask, or the row that holds loses its
place on the first page to a replaced row of its key."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity

pytestmark = pytest.mark.asyncio

QUERY = "which engine stores the ledger"


@pytest.fixture
async def agent(control_plane_url: str, mint_test_token: Callable[..., str]) -> AsyncIterator[Any]:
    from loom import Agent

    who = minted_identity(mint_test_token, "replaced-facts")
    async with Agent(
        org=who["org"],
        namespace=who["namespace"],
        agent="a",
        base_url=control_plane_url,
        api_key=who["token"],
    ) as a:
        yield a


async def _memory(a: Any, **fields: Any) -> dict[str, Any]:
    """The memory section of a `search.query` for `QUERY`."""
    answer = await a.call("search.query", {"query": QUERY, "sections": ["memory"], **fields})
    return dict(answer["memory"])


async def _with_replaced(a: Any, count: int) -> dict[str, Any]:
    """The memory section of a call that asks for replaced facts, once it holds `count` and
    the row that holds now."""

    async def served() -> dict[str, Any] | None:
        section = await _memory(a, include_superseded=True)
        statuses = [h["status"] for h in section["results"]]
        return section if statuses.count("superseded") == count and "active" in statuses else None

    return await eventually(served, description=f"{count} replaced facts")


async def test_a_fact_replaced_under_another_key_is_served_only_when_asked(agent: Any) -> None:
    async def record(scenario: str, outcome: str, **fields: Any) -> str:
        # the key is drawn from the scenario
        body = {"category": "storage", "scenario": scenario, "outcome": outcome, **fields}
        written = await agent.call("decision.record", {**body, "reasoning": "It fits."})
        return str(written["memory_key"])

    old = await record(QUERY, "SQLite stores the ledger")
    new = await record(f"{QUERY} now", "ClickHouse stores the ledger", supersedes=[old])

    section = await _with_replaced(agent, 1)
    hits = {h["memory_key"]: h for h in section["results"]}
    assert set(hits) == {old, new}
    assert hits[old]["superseded_by"] == new
    assert hits[new]["status"] == "active" and "superseded_by" not in hits[new]
    label = f"[superseded {hits[old]['superseded_at'][:10]}; replaced by {new}]"
    (line,) = [ln for ln in section["reader_block"].splitlines() if "superseded" in ln]
    assert f"[{old}]" in line and label in line and "SQLite" in line

    section = await _memory(agent)
    assert [h["memory_key"] for h in section["results"]] == [new]
    assert "superseded" not in section["reader_block"]


async def test_the_row_that_holds_is_served_beside_the_replaced_rows_of_its_key(
    agent: Any,
) -> None:
    """Three sessions write one key: the first value, another, and the first again. The page
    holds the value of now once, from the row that holds it, and the one it replaced."""
    await agent.namespaces.register(owner_email="test-suite", default_conflict_policy="newest_wins")
    for session, engine in (("s1", "chDB"), ("s2", "SQLite"), ("s3", "chDB")):
        await agent.call(
            "memory.set",
            {
                "memory_key": "ledger_engine",
                "session_id": session,
                "value": f"The engine that stores the ledger is {engine}",
                "wait_for_verdict": True,  # the next session's write is judged against it
            },
        )
    section = await _with_replaced(agent, 1)
    assert {(h["session_id"], h["status"]) for h in section["results"]} == {
        ("s3", "active"),
        ("s2", "superseded"),
    }


async def test_a_question_that_names_only_the_new_value_finds_what_it_replaced(agent: Any) -> None:
    """Enough other facts are nearer to the question that no leg reads the earlier one: the
    stored link alone brings it, and never past a filter that leaves it out."""
    question = "What did we use before Marrowgate?"
    near = [
        {"memory_key": f"usage/{n}", "value": f"What did we use before in project {n}? Ask it."}
        for n in range(120)
    ]
    await agent.call("memory.bulk_set", {"entries": near})

    async def record(scenario: str, outcome: str, **fields: Any) -> str:
        body = {"category": "stack", "scenario": scenario, "outcome": outcome, **fields}
        written = await agent.call("decision.record", {**body, "reasoning": "It fits."})
        return str(written["memory_key"])

    old = await record("Vault", "Brambledock")
    new = await record(question, "Marrowgate", supersedes=[old], tags=["area:keys"])

    async def search(op: str = "memory.search", **fields: Any) -> dict[str, Any]:
        answer = await agent.call(op, {"query": question, "top_k": 5, **fields})
        return dict(answer.get("memory", answer))

    async def followed() -> dict[str, Any] | None:
        answer = await search(include_superseded=True)
        return answer if answer["retrieval_work"].get("replaced_followed") else None

    answer = await eventually(followed, description="the replaced fact brought by its link")
    hits = {h["memory_key"]: h for h in answer["results"]}
    assert hits[old]["superseded_by"] == new and hits[old]["status"] == "superseded"
    assert hits[new]["status"] == "active"

    section = await search("search.query", sections=["memory"], include_superseded=True)
    assert {new, old} <= {h["memory_key"] for h in section["results"]}
    assert old not in {h["memory_key"] for h in (await search())["results"]}
    tagged = await search(include_superseded=True, tags=["area:keys"])
    assert [h["memory_key"] for h in tagged["results"]] == [new]
