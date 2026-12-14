"""The identity store's reads on a live ClickHouse: the members of a canonical through the
map's `by_canonical` projection, each confirmed by its own newest row, in one statement
or in pages, and the decisions naming a set of names. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.ch import get_client
from server.memory.store import entity_identity as identity
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


async def _map(ch: Any, org: str, *pairs: tuple[str, str], gone: bool = False) -> None:
    at = datetime.now(UTC) if gone else None
    rows = [
        {"org": org, "namespace": "ns", "mention_text": m, "canonical_text": c, "tombstoned_at": at}
        for m, c in pairs
    ]
    await identity.insert_map_rows(ch, rows)


async def test_members_of_and_their_pages(ch: Any) -> None:
    org = unique_org("eident")
    await _map(ch, org, ("h", "h"), ("m1", "h"), ("m2", "h"), ("m3", "h"), ("m4", "h"))
    await _map(ch, org, ("g", "g"), ("n1", "g"))
    # m2 moved to g since, and m4's newest row is tombstoned: neither is h's now
    await _map(ch, org, ("m2", "g"))
    await _map(ch, org, ("m4", "h"), gone=True)
    p = {"org": org, "namespace": "ns"}
    members, capped = await identity.members_of(ch, **p, heads=["h", "g", "none"])
    assert members == {"h": ["m1", "m3"], "g": ["m2", "n1"]} and capped == set()
    # by_canonical still lists m2 and m4 under h: a page can hold fewer members than its
    # limit and still not be the last
    pages, after = [], ""
    while True:
        page, after = await identity.members_page(ch, **p, head="h", after=after, limit=2)
        pages.append(page)
        if not after:
            break
    assert pages == [["m1"], ["m3"], []]


async def test_members_of_marks_capped_heads(ch: Any) -> None:
    """`big` has `MEMBERS_CAP` members; `INNER_CAP` mentions once pointed at `wide`, and
    all but three point elsewhere since, so only its inner count caps it; `small` beside
    them is not capped."""
    org = unique_org("eident")
    big = [(f"b{i:04d}", "big") for i in range(identity.MEMBERS_CAP)]
    await _map(ch, org, *big, ("s1", "small"))
    wide = [f"w{i:04d}" for i in range(identity.INNER_CAP)]
    await _map(ch, org, *((m, "wide") for m in wide))
    await _map(ch, org, *((m, "elsewhere") for m in wide[3:]))
    p = {"org": org, "namespace": "ns"}
    members, capped = await identity.members_of(ch, **p, heads=["big", "small", "wide"])
    assert capped == {"big", "wide"}
    assert members["big"] == [m for m, _ in big] and members["small"] == ["s1"]
    assert members["wide"] == wide[:3]


async def test_decisions_naming(ch: Any) -> None:
    org = unique_org("eident")
    now = datetime.now(UTC)
    same, revoked = str(uuid.uuid4()), str(uuid.uuid4())
    common: dict[str, Any] = {"org": org, "namespace": "ns", "source_class": "direct"}
    rows = [
        *identity.decision_rows(
            **common,
            decision_id=same,
            kind="same",
            entity="a",
            other="b",
            actor="Human:Ana",
            decided_at=now,
            version=1,
        ),
        *identity.decision_rows(
            **common,
            decision_id=revoked,
            kind="different",
            entity="a",
            other="c",
            actor="human:bo",
            decided_at=now,
            version=1,
        ),
        *identity.decision_rows(
            **common,
            decision_id=revoked,
            kind="different",
            entity="a",
            other="c",
            actor="human:bo",
            decided_at=now,
            version=2,
            revoked_at=now,
            revoked_by="human:ana",
        ),
        *identity.decision_rows(
            **common,
            decision_id=str(uuid.uuid4()),
            kind="pass_summary",
            entity="",
            actor="",
            decided_at=now,
            version=1,
            reason='{"keyed": 3}',
        ),
    ]
    await identity.insert_decision_rows(ch, rows)
    p = {"org": org, "namespace": "ns"}
    in_force = await identity.decisions_naming(ch, **p, names=["b", "c"])
    assert [(d.decision_id, d.actor) for d in in_force] == [(same, "human:ana")]
    every = await identity.decisions_naming(ch, **p, names=["a"], include_revoked=True, detail=True)
    assert {(d.decision_id, d.version, d.revoked_by) for d in every} == {
        (same, 1, ""),
        (revoked, 2, "human:ana"),
    }
    assert [d.decision_id for d in await identity.namespace_decisions(ch, **p)] == [same]
    summary = await identity.pass_summary(ch, **p)
    assert summary is not None and summary.reason == '{"keyed": 3}'
