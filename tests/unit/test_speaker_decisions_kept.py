"""The person erasure's decision step over decisions it keeps, in a world in memory
(`speaker_world`): a decision whose current version does not quote the person stays, its
earlier versions that do scrubbed, its pending proposals that quote or link them deleted
and their keys out of its people fields, each change recorded before it is written.

A defect these fail on: a kept decision purged, a change written before its item, an item
a later judgement drops, a decision another writer holds purged through the extractor's
purge, a decision found only through a stored people field missed, a census that passes
while a kept decision still holds the person's words or keys, and a run whose stored
scope predates the person keys judged without them.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.core.errors import PreconditionFailedError
from server.erasure.app import speaker_saga
from server.erasure.store import speaker_items
from server.memory.app.speaker_decisions import Judged
from server.memory.domain.lineage import MemoryKey
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import DEMO, NS, SHIP, World

PLANNING = "zoom://acme/meetings/planning"
KEYS = ("pk-ana",)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World().install(monkeypatch)


def _run(
    *, include_naming: bool = False, person_keys: Any = KEYS, reach: Any = "scope"
) -> speaker_saga.SpeakerRun:
    req = sw.request(selection={NS: {PLANNING: ["Ana Ruiz"]}}, include_naming=include_naming)
    return sw.run_of(sw.stored(req, reach=reach, person_keys=person_keys))


def _planning(world: World) -> None:
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]))


def _key(name: str, *, agent: str = sw.EXTRACTOR_AGENT) -> MemoryKey:
    return (NS, agent, "-", "-", name)


async def test_a_decision_only_earlier_versions_quote_stays_with_those_versions_scrubbed(
    world: World,
) -> None:
    _planning(world)
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    world.judged[d.key] = Judged("scrub_only", scrub={"r1": (2, 3)}, proposals=("p1",))
    run = _run()
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == []
    assert world.recorded(speaker_items.DECISION_KEPT) == {
        speaker_items.key_text(d.key): {
            "scrub": {"r1": [2, 3]},
            "proposals": ["p1"],
            "clear": False,
        }
    }
    assert world.kept_changes == [
        ("restamp", d.key, (["r1"], [])),
        ("scrub", d.key, {"r1": [2, 3]}),
        ("proposals", d.key, ["p1"]),
    ]
    assert run.counts["decisions_person_removed"] == 1
    assert run.counts["decisions_purged"] == 0


async def test_each_kept_change_is_recorded_before_it_is_written(world: World) -> None:
    _planning(world)
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    world.judged[d.key] = Judged("scrub_only", scrub={"r1": (2,)})
    world.restamp_left = 1
    run = _run()
    # A record moved since its read: the step stays open, its item kept for the next run.
    with pytest.raises(speaker_saga.SpeakerPurgeIncomplete, match="changed"):
        await speaker_saga.step_decisions(run)
    assert speaker_items.key_text(d.key) in world.recorded(speaker_items.DECISION_KEPT)
    assert [c[0] for c in world.kept_changes] == ["restamp"]
    # A later judgement that finds nothing to scrub keeps what was recorded.
    world.restamp_left = 0
    world.judged[d.key] = Judged("naming")
    await speaker_saga.step_decisions(run)
    assert world.recorded(speaker_items.DECISION_KEPT)[speaker_items.key_text(d.key)]["scrub"] == {
        "r1": [2]
    }
    assert ("scrub", d.key, {"r1": [2]}) in world.kept_changes


async def test_a_decision_found_only_through_its_people_fields_is_unlinked_from_the_person(
    world: World,
) -> None:
    _planning(world)
    owned = _key("k-owner")
    world.holding[NS] = [owned]
    world.judged[owned] = Judged("naming", by_field=True, clear=True)
    run = _run()
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == []
    assert ("clear", owned, list(KEYS)) in world.kept_changes
    assert ("restamp", owned, ([], list(KEYS))) in world.kept_changes
    assert run.counts["decisions_person_removed"] == 1


async def test_a_naming_decision_goes_whole_when_asked_and_another_writers_stays_changed(
    world: World,
) -> None:
    _planning(world)
    mined, written = _key("k-mined"), _key("k-written", agent="planner")
    world.holding[NS] = [mined, written]
    world.judged[mined] = Judged("naming", by_field=True, clear=True)
    world.judged[written] = Judged("naming", by_field=True, clear=True)
    run = _run(include_naming=True)
    await speaker_saga.step_decisions(run)
    # The extractor's purge deletes only its own decisions; another writer's is kept and
    # loses the person's keys instead.
    assert world.purged_keys == [[mined]]
    assert [(c[0], c[1]) for c in world.kept_changes if c[0] == "clear"] == [("clear", written)]
    assert run.counts["decisions_purged"] == 1


async def test_the_census_counts_what_a_kept_decision_still_holds(world: World) -> None:
    _planning(world)
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    world.judged[d.key] = Judged("scrub_only", scrub={"r1": (2,)})
    run = _run()
    await speaker_saga.step_decisions(run)
    world.kept_left[d.key] = {"decision_scrub:loom.memory_record_fields": 1}
    residue = await speaker_saga.speaker_residue(run)
    assert residue.get("decision_scrub:loom.memory_record_fields") == 1
    world.kept_left.clear()
    assert "decision_scrub:loom.memory_record_fields" not in await speaker_saga.speaker_residue(run)


async def test_a_scope_stored_before_the_person_keys_fails_before_any_read(world: World) -> None:
    _planning(world)
    world.quoting[PLANNING] = [sw.decision("k1", PLANNING)]
    run = _run(person_keys=None)
    with pytest.raises(PreconditionFailedError) as refused:
        await speaker_saga.step_decisions(run)
    assert refused.value.extra["reason"] == "preview_stale"
    assert "confirmed during an upgrade" in str(refused.value)
    assert "find_decisions" not in world.calls and world.items == []


async def test_a_restored_run_of_such_a_scope_judges_without_the_keys(world: World) -> None:
    _planning(world)
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    world.holding[NS] = [_key("k-owner")]
    run = _run(person_keys=None)
    run.restored = True
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == [[d.key]]
    assert world.kept_changes == []


async def test_the_scope_stores_the_person_keys_it_was_confirmed_with() -> None:
    stored = json.loads(sw.stored(sw.request(), person_keys=["b", "a", "a"]))
    assert stored["person_keys"] == ["a", "b"]
    assert "person_keys" not in json.loads(sw.stored(sw.request(), person_keys=None))
