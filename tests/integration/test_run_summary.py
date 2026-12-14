"""A run's change summary, requirements and decisions, end to end against a running server.

`run.complete(summary)` and a session brief saved under the run store a summary,
`run.begin(requirements)` stores requirements, and `run.get` answers both with the
decisions recorded under the run's id. Each value is written, read back and compared
whole.
"""

from __future__ import annotations

from typing import Any

import pytest
from loom.errors import LoomError

REQUIREMENTS = [{"id": "R1", "text": "CI is green"}, {"id": "auth.login", "text": ""}]


async def _get(agent: Any, run_id: str) -> dict[str, Any]:
    got = await agent.run.get(run_id)
    assert got["found"], got
    return got


@pytest.mark.asyncio
async def test_a_close_stores_the_summary_run_get_answers(agent: Any) -> None:
    run_id = (await agent.run.begin(goal="Pin the CI runner image"))["run_id"]
    assert (await _get(agent, run_id))["summary"] is None

    summary = {"done": "Pinned the runner image to 26.5.1.", "dropped": ["a retry loop"]}
    await agent.run.complete(run_id, summary=summary)
    assert (await _get(agent, run_id))["summary"] == summary


@pytest.mark.asyncio
async def test_requirements_are_kept_until_a_begin_sends_others(agent: Any) -> None:
    run_id = (await agent.run.begin(goal="Ship login", requirements=REQUIREMENTS))["run_id"]
    expected = [{**r, "covered": False} for r in REQUIREMENTS]
    assert (await _get(agent, run_id))["requirements"] == expected

    # A begin sent again without requirements keeps them; one with others replaces them.
    await agent.run.begin(goal="Ship login", run_id=run_id)
    assert (await _get(agent, run_id))["requirements"] == expected
    await agent.run.begin(goal="Ship login", run_id=run_id, requirements=[{"id": "R9"}])
    assert (await _get(agent, run_id))["requirements"] == [
        {"id": "R9", "text": "", "covered": False}
    ]
    # Neither the close nor its summary touches them.
    await agent.run.complete(run_id, summary={"done": "done"})
    got = await _get(agent, run_id)
    assert got["requirements"] == [{"id": "R9", "text": "", "covered": False}]
    assert got["summary"] == {"done": "done", "dropped": []}


@pytest.mark.asyncio
async def test_a_requirement_id_given_twice_is_refused(agent: Any) -> None:
    with pytest.raises(LoomError) as refused:
        await agent.run.begin(goal="g", requirements=[{"id": "R1"}, {"id": "R1"}])
    assert refused.value.status == 422
    assert "requirement ids must be unique: R1" in str(refused.value)


@pytest.mark.asyncio
async def test_a_brief_saved_under_the_run_fills_a_summary_it_lacks(agent: Any) -> None:
    run_id = (await agent.run.begin(goal="Move invoices to the new ledger"))["run_id"]
    sections = {
        "goal": "move invoices to the new ledger",
        "done": [{"what": "migrated the schema"}, {"what": "backfilled 2026-08"}],
        "dead_ends": [{"tried": "a trigger per table", "why_not": "too slow"}],
    }
    out = await agent.call(
        "session.brief_save",
        {"brief_key": f"ledger-{run_id}", "run_id": run_id, "sections": sections},
    )
    assert out["changed"]
    filled = {
        "done": "migrated the schema; backfilled 2026-08",
        "dropped": ["a trigger per table"],
    }
    assert (await _get(agent, run_id))["summary"] == filled

    # A later save leaves the filled summary, and a close that sends none keeps it.
    more = {"done": [{"what": "switched reads"}]}
    await agent.call(
        "session.brief_save",
        {"brief_key": f"ledger-{run_id}", "run_id": run_id, "sections": more},
    )
    await agent.run.complete(run_id)
    assert (await _get(agent, run_id))["summary"] == filled

    # A close that sends a summary replaces it.
    await agent.run.complete(run_id, summary={"done": "moved invoices", "dropped": []})
    assert (await _get(agent, run_id))["summary"] == {"done": "moved invoices", "dropped": []}


@pytest.mark.asyncio
async def test_run_get_lists_the_decisions_recorded_under_the_run(agent: Any) -> None:
    run_id = (await agent.run.begin(goal="Choose a spill format"))["run_id"]
    other = (await agent.run.begin(goal="Something else"))["run_id"]
    first = await agent.decision.record(
        category="design:spilling",
        scenario="how the final DISTINCT spills to disk",
        reasoning="sorted runs reuse the ORDER BY merge",
        outcome="spill into sorted runs",
        run_id=run_id,
    )
    second = await agent.decision.record(
        category="design:spilling",
        scenario="which codec the spilled runs use",
        reasoning="the runs are read once",
        outcome="LZ4",
        run_id=run_id,
    )
    await agent.decision.record(
        category="design:spilling",
        scenario="a decision of another run",
        reasoning="r",
        outcome="o",
        run_id=other,
    )
    decisions = (await _get(agent, run_id))["decisions"]
    assert {d["memory_key"] for d in decisions} == {first["memory_key"], second["memory_key"]}
    assert all(d["run_id"] == run_id for d in decisions)
    by_key = {d["memory_key"]: d for d in decisions}
    assert by_key[second["memory_key"]]["outcome"] == "LZ4"
    assert by_key[first["memory_key"]]["reasoning"] == "sorted runs reuse the ORDER BY merge"
    made = [d["made_at"] for d in decisions]
    assert made == sorted(made, reverse=True)
