"""The person erasure's decision step over decisions it keeps, in a world in memory
(`speaker_world`): a decision whose current version does not quote the person stays, its
earlier versions that do scrubbed, its pending proposals that quote or link them deleted
and their keys out of its people fields, each change recorded before it is written.

A defect these fail on: a kept decision purged, also one the preview record lists whose
texts as a whole hold the person's words, a change written before its item or outside the
decision's review lease, an item a later judgement drops, a decision another writer holds
purged through the extractor's purge, another writer's records at a purged decision's key
left holding the person's keys, a decision found only through a stored people field
missed, a census that passes while a kept decision still holds the person's words or
keys, a rerun the census reopens that leaves a kept decision it adds out of the count, a
run whose stored scope predates the person keys judged without them, a restored one
refused, an org-wide confirmation that deletes a decision its preview did not list, a
decision behind an included mirror line deleted through its people fields or counted in
the receipt's decision counts, and one behind a left line read.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.core import keyed_hash
from server.core.errors import OverloadedError, PreconditionFailedError
from server.erasure.app import speaker_derived, speaker_saga
from server.erasure.store import census, speaker_items
from server.memory.app import entity_key
from server.memory.domain.decision_verdicts import Judged
from server.memory.domain.lineage import MemoryKey
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import DEMO, NS, SHIP, World

PLANNING = "zoom://acme/meetings/planning"
KEYS = ("pk-ana",)
MIRROR = "acl-0123456789abcdef0123abcd"
LEFT_MIRROR = "acl-fedcba9876543210fedcabcd"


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


def _key(name: str, *, agent: str = sw.EXTRACTOR_AGENT, ns: str = NS) -> MemoryKey:
    return (ns, agent, "-", "-", name)


async def _decisions_left(run: speaker_saga.SpeakerRun) -> dict[str, int]:
    """The census of the decisions: the documents wait on later steps."""
    residue = await speaker_saga.speaker_residue(run)
    return {k: n for k, n in residue.items() if k.startswith("decision")}


async def _person_removed(run: speaker_saga.SpeakerRun) -> int:
    """`decisions_person_removed`, which the purge of versions counts."""
    await speaker_saga.step_purge_versions(run)
    return run.counts["decisions_person_removed"]


# The shadow case fails when the judgement of a recorded decision reads its versions under
# the namespace's name alone: a decision a labelled write stored in the derived shadow is
# judged as its page found it, quoting, and purged where its current version does not.
@pytest.mark.parametrize("stored", ["here", "shadow"])
async def test_a_decision_only_earlier_versions_quote_stays_with_those_versions_scrubbed(
    world: World, stored: str
) -> None:
    _planning(world)
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    world.judged[d.key] = Judged("scrub_only", scrub={"r1": (2, 3)}, proposals=("p1",))
    if stored == "shadow":
        world.decision_stored[d.key] = (f"{NS}~derived", 7)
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
    assert await _person_removed(run) == 1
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


async def test_a_kept_decision_is_written_under_its_review_lease(world: World) -> None:
    """The decision cascade rewrites a decision's records under its review lease, and two
    erasure-form rewrites of one record that overlap delete each other's copy at its first
    version: every write to a kept decision, the clear of the person's keys included, runs
    while the step holds the key's lease. A lease another holder keeps leaves the key, its
    item recorded and nothing written, for the next run. Fails when a kept decision is
    written outside its lease."""
    _planning(world)
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    world.judged[d.key] = Judged("scrub_only", scrub={"r1": (2,)}, proposals=("p1",), clear=True)
    world.lease_busy = {d.key}
    run = _run()
    with pytest.raises(OverloadedError):
        await speaker_saga.step_decisions(run)
    assert speaker_items.key_text(d.key) in world.recorded(speaker_items.DECISION_KEPT)
    assert world.kept_changes == []
    world.lease_busy = set()
    await speaker_saga.step_decisions(run)
    assert [c[0] for c in world.kept_changes] == ["restamp", "scrub", "proposals", "clear"]
    assert (world.unleased, world.leased) == ([], [])


async def test_a_purged_decisions_people_clear_holds_the_lease_of_another_writer_at_its_key(
    world: World,
) -> None:
    """The extractor's decision at a key is purged, and another writer's record and row at
    the same key name the person: the clear of their keys rewrites that writer's record in
    the erasure form and untags its row under the review lease of that writer's row, which
    another erasure keeping that writer's decision takes for its rewrites of the key. A
    lease another holder keeps leaves the clear, recorded, for the next run. Fails when the
    clear runs outside the lease of a writer whose rows it changes."""
    _planning(world)
    mined, other = _key("k-owner"), _key("k-owner", agent="planner")
    world.holding[NS] = [mined]
    world.judged[mined] = Judged("naming", by_field=True, clear=True)
    held = {"loom.memory_records": 1, "loom.memory_record_fields": 1, "loom.memory": 1}
    world.people_rows = {mined: dict(held), other: dict(held)}
    world.stored_keys.add(mined)
    world.lease_busy = {other}
    run = _run(include_naming=True)
    with pytest.raises(OverloadedError):
        await speaker_saga.step_decisions(run)
    assert world.purged_keys == [[mined]]
    assert speaker_items.key_text(mined) in world.recorded(speaker_items.DECISION_KEPT)
    assert world.kept_changes == []
    world.lease_busy = set()
    await speaker_saga.step_decisions(run)
    keys = sorted(await run.person_keys())
    assert world.kept_changes == [("restamp", mined, ([], keys)), ("clear", mined, keys)]
    assert world.people_rows == {other: {}}
    assert (world.unleased, world.leased) == ([], [])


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
    keys = sorted(await run.person_keys())
    assert ("clear", owned, keys) in world.kept_changes
    assert ("restamp", owned, ([], keys)) in world.kept_changes
    assert await _person_removed(run) == 1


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
    # loses the person's keys instead, as do another writer's rows at the purged key.
    assert world.purged_keys == [[mined]]
    assert [(c[0], c[1]) for c in world.kept_changes if c[0] == "clear"] == [
        ("clear", written),
        ("clear", mined),
    ]
    assert run.counts["decisions_purged"] == 1
    assert run.counts["decisions_person_removed"] == 1


async def test_a_purged_decision_leaves_no_key_of_the_person_on_another_writers_records(
    world: World,
) -> None:
    """The extractor's record at a key is active and names the person as owner, so the
    people read answers the key as the extractor's, and another writer's tombstoned record
    at the same key names them too. Fails when the purge, which deletes the extractor's
    rows alone, leaves the other writer's record, field rows and live row tags holding the
    person's keys, or when the census does not count them."""
    _planning(world)
    mined, other = _key("k-owner"), _key("k-owner", agent="planner")
    world.holding[NS] = [mined]
    world.judged[mined] = Judged("naming", by_field=True, clear=True)
    held = {"loom.memory_records": 1, "loom.memory_record_fields": 1, "loom.memory": 1}
    world.people_rows = {mined: dict(held), other: dict(held)}
    world.stored_keys.add(mined)
    run = _run(include_naming=True)
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == [[mined]]
    assert world.recorded(speaker_items.DECISION_KEPT) == {
        speaker_items.key_text(mined): {"scrub": {}, "proposals": [], "clear": True}
    }
    # The clear after the purge: no scrub or proposal delete of a purged decision.
    keys = sorted(await run.person_keys())
    assert world.kept_changes == [("restamp", mined, ([], keys)), ("clear", mined, keys)]
    assert world.people_rows == {other: {}}
    assert await _decisions_left(run) == {}
    assert run.counts["decisions_purged"] == 1
    assert await _person_removed(run) == 0
    # A row holding the keys again (a write since the clear) is counted, and the census
    # reopens the step.
    world.people_rows[other] = {"loom.memory_record_fields": 1}
    residue = await _decisions_left(run)
    assert residue == {"decision_people:loom.memory_record_fields": 1}
    assert census.steps_to_reopen(residue, "speaker") == {"speaker.decisions"}


async def test_a_rerun_the_census_reopens_counts_the_kept_decisions_it_adds(
    world: World,
) -> None:
    """Fails when only `speaker.purge_versions` counts the kept decisions: a census that
    reopens `speaker.decisions` runs it alone, and a kept decision that rerun records
    first is left out of the receipt."""
    _planning(world)
    first, second = _key("k-first", agent="planner"), _key("k-second", agent="planner")
    world.holding[NS] = [first]
    world.judged[first] = Judged("naming", by_field=True, clear=True)
    run = _run()
    await speaker_saga.step_decisions(run)
    assert await _person_removed(run) == 1
    # A tag written back on the first since its clear reopens the step, and a record
    # naming the person as owner of a second has been written in the meantime.
    world.kept_left[first] = {"decision_people:loom.memory": 1}
    assert census.steps_to_reopen(await _decisions_left(run), "speaker") == {"speaker.decisions"}
    world.kept_left.clear()
    world.holding[NS] = [first, second]
    world.judged[second] = Judged("naming", by_field=True, clear=True)
    await speaker_saga.step_decisions(run)
    assert ("clear", second, sorted(await run.person_keys())) in world.kept_changes
    assert run.counts["decisions_person_removed"] == 2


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


async def test_a_previewed_decision_only_an_earlier_version_quotes_stays_scrubbed(
    world: World,
) -> None:
    """The preview record lists it as kept (`scrub_only`), and its texts taken as a whole
    hold a run of the person's words from its erased source, as its earlier version does:
    judged version by version, it is kept with that version scrubbed."""
    key = _key("k1")
    listed = {"kind": "decision", "basis": "quotes", "state": "listed", "source_keys": [PLANNING]}
    world.item_store[
        (sw.ERASURE_ID, speaker_items.PREVIEW_DERIVED, NS, speaker_items.key_text(key))
    ] = speaker_items.dumps(listed)
    # The source left the store since the preview: its recorded runs decide.
    world.copied_preview(sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]))
    world.decision_texts[key] = [f"Ana said: {SHIP}", "We ship after the review"]
    world.decision_versions[key] = [
        sw.version("r1", f"Ana said: {SHIP}", memory_versions=(2,)),
        sw.version("r2", "We ship after the review", current=True),
    ]
    run = _run()
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == []
    assert world.recorded(speaker_items.DECISION_KEPT) == {
        speaker_items.key_text(key): {"scrub": {"r1": [2]}, "proposals": [], "clear": False}
    }
    assert ("scrub", key, {"r1": [2]}) in world.kept_changes
    assert await _person_removed(run) == 1


@pytest.mark.parametrize("fleet_ready", [True, False])
async def test_a_scope_stored_without_person_keys_fails_stale_before_any_read(
    world: World, fleet_ready: bool
) -> None:
    """An earlier build stored the scope during the rollout and its preview computed no
    upstream id's key: the step refuses it before it reads or writes anything, and reads
    no fleet state to decide."""
    _planning(world)
    world.quoting[PLANNING] = [sw.decision("k1", PLANNING)]
    world.fleet_runs = 10**6 if fleet_ready else 0
    run = _run(person_keys=None)
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.step_decisions(run)
    assert e.value.extra.get("reason") == "preview_stale"
    assert e.value.message == speaker_saga._CONFIRMED_ON_EARLIER_BUILD
    assert world.calls == [] and world.item_store == {} and world.purged_keys == []
    assert "decisions_started_at" not in run.detail


@pytest.mark.parametrize("replay", [True, False])
async def test_a_restored_run_of_a_scope_without_person_keys_takes_the_emails_keys(
    world: World, replay: bool
) -> None:
    """A replay after a restore, `discover` (no replay) included, of an erasure whose
    decisions an earlier build judged: the run judges with the emails' keys alone."""
    _planning(world)
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    owner = _key("k-owner")
    world.holding[NS] = [owner]
    world.judged[owner] = Judged("naming", by_field=True, clear=True)
    req = sw.request(selection={NS: {PLANNING: ["Ana Ruiz"]}})
    run = sw.run_of(sw.stored(req, person_keys=None), replay=replay, restored=True)
    await speaker_saga.step_decisions(run)
    assert await run.person_keys() == frozenset(keyed_hash.contact_keys(run.scope.emails))
    if not replay:
        assert world.purged_keys == [[d.key]]
        assert ("clear", owner, sorted(await run.person_keys())) in world.kept_changes


async def test_the_run_matches_people_fields_by_the_emails_and_the_recorded_keys(
    world: World,
) -> None:
    """The saga awaits the entity key before it hashes the stored emails, once a run."""
    run = _run()
    keys = await run.person_keys()
    assert keys == {*KEYS, *keyed_hash.contact_keys(run.scope.emails)}
    assert await run.person_keys() is keys


async def test_an_unloaded_entity_key_fails_the_step_until_it_loads(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded = entity_key.ensure

    async def unloaded() -> None:
        raise keyed_hash.EntityKeyUnavailable("the entity hash key is being drawn; retry")

    _planning(world)
    world.quoting[PLANNING] = [sw.decision("k1", PLANNING)]
    monkeypatch.setattr(entity_key, "ensure", unloaded)
    with pytest.raises(keyed_hash.EntityKeyUnavailable):
        await speaker_saga.step_decisions(_run())
    monkeypatch.setattr(entity_key, "ensure", loaded)
    await speaker_saga.step_decisions(_run())
    assert world.purged_keys


async def test_the_scope_stores_the_person_keys_it_was_confirmed_with() -> None:
    stored = json.loads(sw.stored(sw.request(), person_keys=["b", "a", "a"]))
    assert stored["person_keys"] == ["a", "b"]
    assert json.loads(sw.stored(sw.request(), person_keys=[]))["person_keys"] == []
    assert "person_keys" not in json.loads(sw.stored(sw.request(), person_keys=None))


async def test_an_edge_a_version_stamp_left_keeps_the_step_open(world: World) -> None:
    """An edge rewritten since the stamp's read still holds the scrubbed version's quote:
    the step raises after the memory versions, and the next run stamps it again."""
    _planning(world)
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    world.judged[d.key] = Judged("scrub_only", scrub={"r1": (2,)})
    world.stamp_left = 1
    run = _run()
    with pytest.raises(speaker_saga.SpeakerPurgeIncomplete, match="quote or memory version"):
        await speaker_saga.step_decisions(run)
    assert [c[0] for c in world.kept_changes] == ["restamp", "scrub"]
    world.stamp_left = 0
    await speaker_saga.step_decisions(run)
    assert [c[0] for c in world.kept_changes].count("scrub") == 2
    assert await _person_removed(run) == 1


async def test_a_kept_decision_in_another_namespace_is_reached_and_its_caches_dropped(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org-wide confirmation reaches a decision its people fields alone name in a
    namespace outside the scope's: its namespace's cached answers go after the writes, and
    the receipt names the namespace."""
    _planning(world)
    other = ("ops", "planner", "-", "-", "k-owner")
    world.holding["ops"] = [other]
    world.judged[other] = Judged("naming", by_field=True, clear=True)
    dropped: list[set[str]] = []

    async def drop_caches(org: str, namespaces: Any) -> None:
        dropped.append(set(namespaces))

    monkeypatch.setattr(speaker_saga, "drop_answer_caches", drop_caches)
    run = _run(reach="org")
    await speaker_saga.step_decisions(run)
    assert ("clear", other, sorted(await run.person_keys())) in world.kept_changes
    assert dropped[-1] == {"ops"}
    assert run.detail["reached"] == ["ops"]


async def test_an_org_wide_confirmation_deletes_no_decision_its_preview_did_not_list(
    world: World,
) -> None:
    """Asked to delete the decisions that name the person, an org-wide confirmation deletes
    the one its people fields alone name in the scope's namespace, which its preview read
    and listed, and keeps the one in another namespace of the org, which its preview
    neither read nor counted, with the person removed. Fails when the confirmation deletes
    a decision its preview's naming count left out."""
    _planning(world)
    listed, elsewhere = _key("k-listed"), _key("k-elsewhere", ns="ops")
    world.holding[NS] = [listed]
    world.holding["ops"] = [elsewhere]
    for k in (listed, elsewhere):
        world.judged[k] = Judged("naming", by_field=True, clear=True)
    run = _run(include_naming=True, reach="org")
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == [[listed]]
    assert ("clear", elsewhere, sorted(await run.person_keys())) in world.kept_changes
    assert world.recorded(speaker_items.DECISION_FOUND, "ops") == {}
    assert (run.counts["decisions_purged"], run.counts["decisions_person_removed"]) == (1, 1)


async def test_a_naming_decision_whose_row_no_read_serves_stays_with_the_person_removed(
    world: World,
) -> None:
    """Asked to delete the decisions that name the person, the confirmation deletes the one
    its people fields alone name whose row a read serves, which its preview listed, and
    keeps the one whose row is deleted, which its preview could not list (`served_outcomes`
    drops it), with the person's keys cleared. Fails when the saga deletes a decision its
    preview's naming count left out."""
    _planning(world)
    listed, deleted = _key("k-listed"), _key("k-deleted")
    world.holding[NS] = [listed, deleted]
    world.unserved.add(deleted)
    for k in (listed, deleted):
        world.judged[k] = Judged("naming", by_field=True, clear=True)
    run = _run(include_naming=True)
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == [[listed]]
    assert list(world.recorded(speaker_items.DECISION_FOUND, NS)) == [
        speaker_items.key_text(listed)
    ]
    keys = sorted(await run.person_keys())
    assert ("restamp", deleted, ([], keys)) in world.kept_changes
    assert ("clear", deleted, keys) in world.kept_changes
    assert (run.counts["decisions_purged"], run.counts["decisions_person_removed"]) == (1, 1)


@pytest.mark.parametrize("reach", ["scope", "org"])
@pytest.mark.parametrize("include_naming", [False, True])
async def test_a_decision_behind_an_included_mirror_line_counts_on_that_line_alone(
    world: World, reach: Any, include_naming: bool
) -> None:
    """A decision stored in a mirror the request includes, which only its people fields
    name, is kept with the person removed whatever `include_naming_decisions` asks: its
    preview read no mirror's people fields, so it counted the decision nowhere. It counts
    on the line's `derived` alone, never in the receipt's decision counts, after the
    version purge too. A decision behind a line the request leaves is never read."""
    _planning(world)
    behind, left = _key("k-behind", ns=MIRROR), _key("k-left", ns=LEFT_MIRROR)
    world.holding[MIRROR] = [behind]
    world.holding[LEFT_MIRROR] = [left]
    for k in (behind, left):
        world.judged[k] = Judged("naming", by_field=True, clear=True)
    req = sw.request(
        selection={NS: {PLANNING: ["Ana Ruiz"]}},
        include_naming=include_naming,
        mirrors={MIRROR: "include", LEFT_MIRROR: "leave"},
    )
    run = sw.run_of(sw.stored(req, reach=reach, person_keys=KEYS))
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == []
    assert ("clear", behind, sorted(await run.person_keys())) in world.kept_changes
    assert all(c[1] != left for c in world.kept_changes)
    for mirror in (MIRROR, LEFT_MIRROR):
        assert world.recorded(speaker_items.DECISION_FOUND, mirror) == {}
    for counted in (dict(run.counts), await _counted_again(run)):
        assert speaker_derived.line_counts(counted) == {MIRROR: 1}
        assert (counted["decisions_purged"], counted["decisions_person_removed"]) == (0, 0)


async def _counted_again(run: speaker_saga.SpeakerRun) -> dict[str, int]:
    """The receipt's counts once `speaker.purge_versions` read them again from the items."""
    await speaker_saga.step_purge_versions(run)
    return dict(run.counts)


async def test_the_census_reads_kept_decisions_a_page_of_each_namespace_at_a_time(
    world: World,
) -> None:
    _planning(world)
    keys = [_key(f"k{i}", agent="planner") for i in range(3)] + [
        ("ops", "planner", "-", "-", "k-ops")
    ]
    world.holding[NS] = keys[:3]
    world.holding["ops"] = keys[3:]
    for k in keys:
        world.judged[k] = Judged("naming", by_field=True, clear=True)
    run = _run(reach="org")
    await speaker_saga.step_decisions(run)
    world.kept_left[keys[0]] = {"decision_people:loom.memory": 1}
    world.kept_left[keys[3]] = {"decision_people:loom.memory": 2}
    residue = await speaker_saga.speaker_residue(run)
    assert residue["decision_people:loom.memory"] == 3
    assert world.kept_pages == [(NS, sorted(keys[:3])), ("ops", keys[3:])]
