"""memory.set stores a position and memory.search and memory.ask can require it."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually  # noqa: E402


def _step(n: int) -> str:
    return f"Step {n}:\nAction: open drawer {n}\nObservation: drawer {n} is open."


async def _keys(search) -> list[str]:
    found = await search
    return [hit.memory_key for hit in found]


@pytest.mark.asyncio
async def test_search_and_ask_find_a_row_by_its_position(agent) -> None:
    entries = [
        {"memory_key": f"c{n:05d}", "memory_type": "semantic", "value": _step(n), "seq": n}
        for n in (10, 11, 17, 18, 19, 40, 41, 42, 43, 44, 180)
    ]
    await agent.memory.bulk_set(
        entries,
        session_id="s",
    )
    # A second sequence, different text so it is not a duplicate of the first.
    # Its step 19 neighbours its own step 18, not the first sequence.
    await agent.memory.set(
        "other-19",
        "Step 19:\nAction: close hatch 19\nObservation: hatch 19 is shut.",
        memory_type="semantic",
        seq=19,
        session_id="other",
        run_id="other-run",
    )
    await agent.memory.set(
        "other-18",
        "Step 18:\nAction: close hatch 18\nObservation: hatch 18 is shut.",
        memory_type="semantic",
        seq=18,
        session_id="other",
        run_id="other-run",
    )

    async def stored() -> int:
        got = await agent.memory.get("c00018")
        return 0 if got is None or got.get("seq") != 18 else 18

    assert await eventually(stored, description="position to be readable") == 18

    async def both_eighteens() -> bool:
        return set(await _keys(agent.memory.search("step", seq=18, top_k=10))) == {
            "c00018",
            "other-18",
        }

    assert await eventually(both_eighteens, description="both rows at position 18")

    async def ranged() -> bool:
        found = await _keys(agent.memory.search("what happened", seq_from=41, seq_to=43, top_k=10))
        return set(found) == {"c00041", "c00042", "c00043"}

    assert await eventually(ranged, description="the rows from 41 to 43")

    async def near() -> bool:
        found = await _keys(agent.memory.search("step", near_seq=18, window=1, top_k=10))
        return set(found) == {"c00017", "c00018", "c00019", "other-18", "other-19"}

    assert await eventually(near, description="both sequences' neighbours of 18")

    at = await agent.memory.ask(
        "At step 18, what action did the agent execute?",
        allow_synthesis=False,
        top_k=10,
    )
    assert {hit["memory_key"] for hit in at["results"]} <= {"c00018", "other-18"}
    assert at["results"]

    between = await agent.memory.ask(
        "What happened between step 40 and step 44?",
        allow_synthesis=False,
        top_k=10,
    )
    assert {hit["memory_key"] for hit in between["results"]} == {
        "c00040",
        "c00041",
        "c00042",
        "c00043",
        "c00044",
    }

    followed = await agent.memory.ask(
        "What action followed step 10?",
        allow_synthesis=False,
        top_k=5,
    )
    assert followed["results"][0]["memory_key"] == "c00011"


@pytest.mark.asyncio
async def test_ask_without_positions_searches_the_question(agent) -> None:
    await agent.memory.set(
        "plain",
        "At step 18, what action did the agent execute?",
        memory_type="semantic",
    )

    async def found() -> bool:
        answer = await agent.memory.ask(
            "At step 18, what action did the agent execute?",
            allow_synthesis=False,
            top_k=5,
        )
        return any(hit["memory_key"] == "plain" for hit in answer["results"])

    assert await eventually(found, description="unnumbered row to be searchable")


@pytest.mark.asyncio
async def test_a_revision_keeps_its_position(agent) -> None:
    await agent.memory.set("held", "first", memory_type="semantic", seq=4)

    async def readable() -> bool:
        got = await agent.memory.get("held")
        return got is not None and got.get("seq") == 4

    assert await eventually(readable, description="first position to be readable")
    await agent.memory.set("held", "second", memory_type="semantic")
    got = await agent.memory.get("held")
    assert got is not None
    assert got.get("seq") == 4
