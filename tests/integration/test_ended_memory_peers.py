"""A memory past its `valid_to` or its expiry is served by no search, so it stands for no new
save: the same words, and nearly the same, are stored and found, by memory.set and by
memory.bulk_set, and a pinned one refuses nothing. A save that is itself past its end disputes
no live memory: it is stored beside it, and the live one stays as it was."""

from __future__ import annotations

import sys
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from loom.errors import LoomError  # noqa: E402

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

pytestmark = pytest.mark.asyncio

ORG = unique_org("ended-peers")
ENDED = datetime(2020, 1, 1, tzinfo=UTC)
STORED, SAVED = "ticket_rule", "ticket_rules"  # the key of the stored memory, of the save
FACT = (
    "A ticket is needed before a change to the billing service is merged, and the engineer on "
    "call for the payments team approves it before the release branch is cut"
)
REWORDED = FACT.replace("before a change", "before the change")
OTHER = FACT.replace("billing", "search")
# Each text's verdict beside FACT while that memory holds.
VERDICTS = {FACT: "merge", REWORDED: "duplicate", OTHER: "conflict"}
SEMANTIC = {"memory_type": "semantic"}
texts = pytest.mark.parametrize("value", VERDICTS, ids=list(VERDICTS.values()))


@pytest.fixture
async def agent(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[Any]:
    from loom import Agent

    ns = f"ended-peers-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.namespaces.register(owner_email="itest@loom", conflict_threshold=0.70)
        yield a


async def _served(agent: Any, key: str, value: str) -> bool:
    hits = await agent.memory.search(value, top_k=10, **SEMANTIC)
    return any(h.memory_key == key for h in hits)


async def _store(agent: Any, how: str, *, pinned: bool = False) -> None:
    """FACT under STORED, `live`, or past its end: `expired` by its ttl, or `ended` by a second
    save of the same words, which keeps a pin."""
    write = agent.memory.pin if pinned else agent.memory.set
    await write(STORED, FACT, ttl_seconds=2 if how == "expired" else None, **SEMANTIC)

    async def served() -> bool:
        return await _served(agent, STORED, FACT)

    await eventually(served, description="the stored memory is searchable")
    if how == "live":
        return
    if how == "ended":
        await agent.memory.set(STORED, FACT, valid_to=ENDED, **SEMANTIC)

    async def gone() -> bool:
        return not await _served(agent, STORED, FACT)

    await eventually(gone, description="the stored memory is past its end")


@texts
@pytest.mark.parametrize("how", ["live", "ended", "expired"])
async def test_a_save_is_judged_against_a_memory_only_until_its_end(
    agent: Any, how: str, value: str
) -> None:
    """Fails when a memory past its end is a peer: `merge` stores nothing, `duplicate` hides
    the new row and `conflict` flags it."""
    await _store(agent, how)
    out = await agent.memory.set(SAVED, value, **SEMANTIC)
    if how == "live":
        assert out["conflict_verdict"] == VERDICTS[value]
        return
    assert (out["conflict_verdict"], out["noop"], out["status"]) == ("clear", False, "active")

    async def served() -> bool:
        return await _served(agent, SAVED, value)

    await eventually(served, description="the save is found")


@pytest.mark.parametrize("how", ["ended", "expired"])
async def test_a_batch_folds_no_entry_into_a_memory_past_its_end(agent: Any, how: str) -> None:
    """The fold of byte-identical entries reads the stored rows before the check does."""
    await _store(agent, how)
    out = await agent.memory.bulk_set([{"memory_key": SAVED, "value": FACT, **SEMANTIC}])
    assert out["identity_duplicates"] == {}
    assert [r["conflict_verdict"] for r in out["written"]] == ["clear"]
    assert (await agent.memory.get(SAVED))["value"] == FACT


@pytest.mark.parametrize("how", ["live", "ended"])
async def test_a_pinned_memory_refuses_a_close_save_only_until_its_end(
    agent: Any, how: str
) -> None:
    """A live pin still refuses a text that contradicts it, but not one that says what held
    before."""
    await _store(agent, how, pinned=True)
    assert (await agent.memory.get(STORED))["pinned"]
    if how == "live":
        with pytest.raises(LoomError) as refused:
            await agent.memory.set(SAVED, OTHER, **SEMANTIC)
        assert refused.value.code == "PINNED_CONFLICT"
    out = await agent.memory.set(
        SAVED, OTHER, valid_to=ENDED if how == "live" else None, **SEMANTIC
    )
    assert (out["conflict_verdict"], out["status"]) == ("clear", "active")


@texts
@pytest.mark.parametrize("batch", [False, True], ids=["set", "bulk_set"])
async def test_a_save_past_its_end_disputes_no_live_memory(
    agent: Any, value: str, batch: bool
) -> None:
    """The save says what held until 2020, the live memory what holds now."""
    await _store(agent, "live")
    if batch:
        entry = {"memory_key": SAVED, "value": value, "valid_to": ENDED.isoformat(), **SEMANTIC}
        out = await agent.memory.bulk_set([entry])
        assert out["identity_duplicates"] == {}
        assert [r["conflict_verdict"] for r in out["written"]] == ["clear"]
    else:
        out = await agent.memory.set(SAVED, value, valid_to=ENDED, **SEMANTIC)
        assert (out["conflict_verdict"], out["noop"]) == ("clear", False)
    for key, text in ((STORED, FACT), (SAVED, value)):
        row = await agent.memory.get(key)
        assert (row["value"], row["status"]) == (text, "active")
