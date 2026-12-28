"""A person erasure that keeps a decision its person owns takes the person's keys out of the
decision's people tags (`speaker_decisions.clear_people`), so the decision filters no
longer find it by that person: `decision.precedents` and `memory.list` by their person
address or their verified email answer no row, while the decision stays, its owner's
name with it, and another person's filter keeps its own decision.

A defect these fail on: a person filter that matches anything the clear leaves, such as
the owner's name, or a clear that leaves one of the person's people tags.

The operations are served in this process, with a test entity key; skips without
LOOM_CH_HOST.
"""

from __future__ import annotations

import json

import pytest

from server.memory.app import speaker_decisions
from server.memory.domain.person_identity import email_keys
from tests.integration import _lineage as lineage
from tests.integration._eventually import eventually
from tests.integration.test_decision_filters_ch import (
    ANA,
    ANA_ADDRESS,
    BO,
    EXPORT,
    NS,
    WRITER,
    Call,
    _listed,
    _ok,
    _precedents,
    _recorded,
)
from tests.integration.test_decision_filters_ch import people as people  # the fixture

pytestmark = pytest.mark.asyncio


async def test_a_cleared_owner_finds_none_of_the_decisions_kept(people: tuple[str, Call]) -> None:
    org, call = people
    kept = await _recorded(call, "export flag owner", f"{EXPORT} behind a flag", owner=ANA)
    other = await _recorded(call, "export archive owner", f"{EXPORT} archive monthly", owner=BO)
    found = await eventually(
        lambda: _precedents(call, owner=ANA_ADDRESS), max_wait=60, description="her precedent"
    )
    assert set(found) == {kept}, found
    keys = tuple(email_keys(org, [ANA]))
    got = await _ok(call, "memory.get", {"agent": WRITER, "memory_key": kept})
    assert got["owner_address"] == ANA_ADDRESS, got

    written = await speaker_decisions.clear_people(org, (NS, WRITER, "-", "-", kept), keys)
    assert written == 1
    await lineage.projected(org, NS)

    for person in (ANA, ANA_ADDRESS):
        assert await _precedents(call, owner=person) == {}, person
        listed, out = await _listed(call, owner=person)
        assert listed == set() and out["total"] == 0, (person, out)
    assert kept in (await _listed(call))[0], "the decision stays"
    assert set(await _precedents(call, owner=BO)) == {other}
    got = await _ok(call, "memory.get", {"agent": WRITER, "memory_key": kept})
    assert got["owner"] == ANA, json.dumps(got)[:500]
