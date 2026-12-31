"""A memory past its `valid_to` or its expiry is served by no search, so it stands for no new
save: the same words, and nearly the same, are stored and found, by memory.set and by
memory.bulk_set, and a pinned one refuses only its own writer's new text for its key. A save
that is itself past its end, or a revision of a row that is, disputes no live memory, pinned
or not: it is stored beside it, and the live one stays as it was."""

from __future__ import annotations

import asyncio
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
JUDGED = SEMANTIC | {"wait_for_verdict": True}  # a memory.set that answers its verdict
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
    """FACT under STORED, `live`, or ended once a search has served it by a second save of the
    same words, which keeps a pin: `expired` by a ttl, `ended` by a past `valid_to`."""
    write = agent.memory.pin if pinned else agent.memory.set
    await write(STORED, FACT, **SEMANTIC)

    async def served() -> bool:
        return await _served(agent, STORED, FACT)

    await eventually(served, description="the stored memory is searchable")
    if how == "live":
        return
    end: dict[str, Any] = {"ttl_seconds": 1} if how == "expired" else {"valid_to": ENDED}
    await agent.memory.set(STORED, FACT, **end, **SEMANTIC)
    if how == "expired":
        # A search can miss the row for a moment while its second save is indexed, so a miss
        # alone does not say the ttl has passed: its second, and one more for the statements
        # that compare it with a `now()` of whole seconds.
        await asyncio.sleep(2)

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
    out = await agent.memory.set(SAVED, value, **JUDGED)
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


@pytest.mark.parametrize("how", ["ended", "expired"])
async def test_a_set_brings_the_ended_text_of_its_key_back_and_a_batch_does_not(
    agent: Any, how: str
) -> None:
    """A replayed extraction or import repeats the text without saying that it holds again."""
    await _store(agent, how)
    out = await agent.memory.bulk_set([{"memory_key": STORED, "value": FACT, **SEMANTIC}])
    assert [r["version"] for r in out["written"]] == [0]
    assert not await _served(agent, STORED, FACT)
    out = await agent.memory.set(STORED, FACT, **SEMANTIC)
    assert out["status"] == "active"

    async def served() -> bool:
        return await _served(agent, STORED, FACT)

    await eventually(served, description="the memory is found again")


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
            await agent.memory.set(SAVED, OTHER, **JUDGED)
        assert refused.value.code == "PINNED_CONFLICT"
    out = await agent.memory.set(SAVED, OTHER, valid_to=ENDED if how == "live" else None, **JUDGED)
    assert (out["conflict_verdict"], out["status"]) == ("clear", "active")


@pytest.mark.parametrize("how", ["live", "ended"])
async def test_a_pinned_memory_past_its_end_guards_its_key_from_its_own_writer_alone(
    agent: Any, how: str
) -> None:
    """Another session's save of the key stands beside the pinned row; the writer's own would
    replace its text."""
    await _store(agent, how, pinned=True)
    sessions: tuple[str | None, ...] = (None,)
    if how == "live":
        sessions = (None, "another")
    else:
        out = await agent.memory.set(STORED, OTHER, session_id="another", **JUDGED)
        assert (out["conflict_verdict"], out["status"]) == ("clear", "active")
    for session in sessions:
        with pytest.raises(LoomError) as refused:
            await agent.memory.set(STORED, OTHER, session_id=session, **JUDGED)
        assert refused.value.code == "PINNED_CONFLICT"
    assert (await agent.memory.get(STORED))["value"] == FACT


@pytest.mark.parametrize("batch", [False, True], ids=["set", "bulk_set"])
async def test_a_text_past_its_end_stands_beside_the_live_pin_of_its_key(
    agent: Any, batch: bool
) -> None:
    """Another session's row says what held until 2020, as under any other key, and so does its
    revision; the pinned row stays as it was."""
    await _store(agent, "live", pinned=True)
    other = {"session_id": "another"}
    if batch:
        entry = {"memory_key": STORED, "value": OTHER, "valid_to": ENDED.isoformat(), **SEMANTIC}
        out = await agent.memory.bulk_set([entry], **other)
        assert out["skipped_pinned"] == []
        assert [r["conflict_verdict"] for r in out["written"]] == ["clear"]
    else:
        out = await agent.memory.set(STORED, OTHER, valid_to=ENDED, **other, **JUDGED)
        assert (out["conflict_verdict"], out["status"]) == ("clear", "active")
    out = await agent.memory.update(STORED, REWORDED, **other)
    assert (out["updated"], out["conflict_verdict"]) == (True, "clear")
    # Its end taken away, a search would serve it beside the pin.
    with pytest.raises(LoomError) as refused:
        await agent.memory.set(STORED, REWORDED, **other, **SEMANTIC)
    assert refused.value.code == "PINNED_CONFLICT"
    pin = await agent.memory.get(STORED)
    assert (pin["value"], pin["pinned"], pin["status"]) == (FACT, True, "active")


@pytest.mark.parametrize("batch", [False, True], ids=["set", "bulk_set"])
async def test_under_newest_wins_a_key_retires_no_row_by_or_past_its_end(
    agent: Any, batch: bool
) -> None:
    """Each session's row of one key: the ended one retires no live one, and the next live one
    retires the live one before it alone."""
    await agent.namespaces.register(
        owner_email="itest@loom", conflict_threshold=0.70, default_conflict_policy="newest_wins"
    )

    async def save(session: str, value: str, end: datetime | None = None) -> None:
        if batch:
            entry = {"memory_key": STORED, "value": value, "valid_to": end and end.isoformat()}
            await agent.memory.bulk_set([entry | SEMANTIC], session_id=session)
        else:
            await agent.memory.set(STORED, value, valid_to=end, session_id=session, **SEMANTIC)

    async def status(session: str) -> str:
        return (await agent.memory.get(STORED, session_id=session))["status"]

    await save("first", "The deploy port is 8081")
    await save("over", "The deploy port was 8080", ENDED)
    assert [await status(s) for s in ("first", "over")] == ["active", "active"]
    await save("last", "The deploy port is 8082")
    states = [await status(s) for s in ("first", "over", "last")]
    assert states == ["superseded", "active", "active"]


@texts
async def test_a_revision_of_an_ended_memory_disputes_no_live_memory(
    agent: Any, value: str
) -> None:
    """The revision keeps the row's end, so it says what held until 2020."""
    await _store(agent, "live")
    await agent.memory.set(SAVED, "A ticket was needed once", valid_to=ENDED, **SEMANTIC)
    out = await agent.memory.update(SAVED, value)
    assert (out["updated"], out["conflict_verdict"]) == (True, "clear")
    for key, text in ((STORED, FACT), (SAVED, value)):
        row = await agent.memory.get(key)
        assert (row["value"], row["status"]) == (text, "active")
    assert (await agent.conflicts.list())["rows"] == []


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
        out = await agent.memory.set(SAVED, value, valid_to=ENDED, **JUDGED)
        assert (out["conflict_verdict"], out["noop"]) == ("clear", False)
    for key, text in ((STORED, FACT), (SAVED, value)):
        row = await agent.memory.get(key)
        assert (row["value"], row["status"]) == (text, "active")
