"""The copies a person erasure leaves outside its reach, over worlds in memory
(`speaker_world`, `derived_world`): a namespace admin's confirmation records each decision
and derived row it finds quoting the person outside its reach, and each decision there it
would keep with the person removed, with the runs of the person's words in the row's own
sources, a later confirmation whose reach holds the row
judges it against those runs with no preview of its sources and marks it, and a
decision of the preview record whose source was removed before the confirmation is still
judged on the runs the preview recorded.

A defect these fail on: an outside row left unrecorded (no later preview finds it), a
decision only an earlier version quotes left unrecorded outside the reach (no later
confirmation scrubs that version once the rewrite removed its source's words), a decision
with no record version that names the person left unrecorded outside the reach while the
preview counts it, a
record without its runs (a later confirmation keeps a row whose source was rewritten), a
decision found through an included mirror or a document past the preview's list recorded
without the runs it was found by, a decision recorded as quoting the person with no hash
a later judgement could meet, a decision whose quote of the person's turn is shorter than
a run recorded or judged without it, a row recorded on its names alone kept by a confirmation that includes them,
a held row erased by a confirmation that does not reach it, a judged row left unmarked (a
later preview lists it again), a resume that writes a row above a later erasure's mark,
a record a replay after a restore does not write again, a
decision whose source was removed kept, a record that keeps every run of a long source
rather than those the row holds, a shadow row recorded without its label, a preview that
looks the person up by other hashes than a record keeps, a record that keeps no hash of the
person's upstream ids (a row left by an erasure that named them by those alone is found by
no later confirmation), or none of their names beside those ids (a preview none of whose
blocks matches the ids finds the row by nothing), a row left on a name alone found by a
request for someone else of that name, a previewed decision the current words found
read, its sources' runs loaded or recorded again, a receipt that names a namespace the reader may not see or
counts copies as recorded by a step that recorded none, a confirmation that reads the
runs of the left decisions' sources once a decision, or a namespace's preview list again
when nothing needs it, or a decision a labelled write stored in the derived shadow recorded
under the namespace's name without its label set, or judged later by the shadow's name."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from server.core import keyed_hash
from server.erasure.app import speaker_derived, speaker_outside, speaker_saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import label_hashes, person_hash
from server.erasure.domain.receipts import (
    OUTSIDE_RECORDED,
    note_outside_recorded,
    outside_left,
    reached_namespaces,
)
from server.erasure.domain.scope_sentences import OUTSIDE_LINE
from server.erasure.domain.scopes import DecisionReach, parse_speaker_scope
from server.erasure.store import outside_rows, speaker_items
from server.erasure.store.outside_rows import Left, OutsideRow
from server.erasure.store.speaker_items import key_text
from server.memory.app import speaker_decisions
from server.memory.domain.decision_verdicts import Judged
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.unit import derived_world as dw
from tests.unit import speaker_world as sw
from tests.unit.derived_world import WIKI, DerivedWorld
from tests.unit.speaker_world import NS, ORG, SHIP, World

PLANNING = "zoom://acme/meetings/planning"
EARLIER = "9b0e4c1d-2a3f-4b5c-8d6e-7f8091a2b3c4"  # the erasure that left a row
LATER = "5d6e7f80-91a2-4b3c-8d4e-5f60718293a4"  # a later erasure of the same person
OTHER = "c3d4e5f6-0718-4293-a4b5-c6d7e8f90a1b"  # a later erasure of someone else
LOGIN = "github:octo-ana"  # the person's code-host login
REVIEW = "zoom://acme/meetings/review"
MIRROR = "acl-0123456789abcdef0123abcd"
REPO = "repo"
SHORT = "Ship it Friday."  # a quote of the person's turn, shorter than a run


def _planning() -> Any:
    return sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", sw.DEMO)])


def _run(
    *, namespaces: tuple[str, ...] = (NS,), reach: DecisionReach = "scope", **req: Any
) -> speaker_saga.SpeakerRun:
    return sw.run_of(sw.stored(sw.request(namespaces=namespaces, **req), reach=reach))


def _quoting(key: str, ns: str) -> Any:
    """A decision of `ns` that quotes the person, its served edge citing PLANNING."""
    return dataclasses.replace(sw.decision(key, PLANNING, ns=ns), sources=(PLANNING,))


def _left_by_earlier(
    w: World,
    run: speaker_saga.SpeakerRun,
    ns: str,
    row_key: str,
    kind: str,
    *,
    basis: str = "quotes",
    hashes: frozenset[str] | None = None,
) -> None:
    """The row an earlier erasure of the same person left in `ns`, with `hashes` (by
    default the runs of SHIP, the person's words in the row's own source)."""
    w.outside[(ns, row_key, EARLIER)] = OutsideRow(
        ns,
        row_key,
        EARLIER,
        kind,
        basis,
        tuple(speaker_outside.person_hashes(run.person)),
        tuple(sorted(sm.text_run_hashes(ORG, [SHIP]) if hashes is None else hashes)),
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World().install(monkeypatch)


@pytest.fixture
def d(monkeypatch: pytest.MonkeyPatch) -> DerivedWorld:
    return dw.install(monkeypatch)


# ---- decisions ----


async def test_a_decision_outside_the_reach_is_recorded_with_its_sources_runs(
    world: World,
) -> None:
    world.add(_planning())
    there = _quoting("k2", REPO)
    world.quoting[PLANNING] = [there]
    world.stored_keys.add(there.key)
    world.decision_texts[there.key] = [f"Decided: {SHIP}"]
    run = _run(selection={NS: {PLANNING: ["Ana Ruiz"]}})
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == []
    assert run.counts["decisions_outside_scope"] == 1
    [row] = world.outside.values()
    assert (row.namespace, row.row_key, row.erasure_id) == (
        REPO,
        key_text(there.key),
        sw.ERASURE_ID,
    )
    assert (row.kind, row.basis) == ("decision", "quotes")
    assert row.person_sha256 == tuple(speaker_outside.person_hashes(run.person))
    # The runs of the person's words in the decision's own erased source.
    assert set(row.runs_sha256) == sm.text_run_hashes(ORG, [SHIP])
    assert not row.removed_by
    assert sw.EMAIL not in repr(row)
    assert run.detail[OUTSIDE_RECORDED] == {"speaker.decisions": 1}


async def test_a_left_decision_keeps_only_the_runs_its_texts_hold(world: World) -> None:
    """The decision quotes the end of the person's turn: its record keeps the runs of
    that end, not every run of the source, so a long meeting records a few hashes."""
    world.add(_planning())
    there = _quoting("k2", REPO)
    world.quoting[PLANNING] = [there]
    end = SHIP.split(" ", 2)[2]
    world.decision_texts[there.key] = [f"Decided: {end}"]
    await speaker_saga.step_decisions(_run(selection={NS: {PLANNING: ["Ana Ruiz"]}}))
    [row] = world.outside.values()
    assert set(row.runs_sha256) == sm.text_run_hashes(ORG, [end])
    assert set(row.runs_sha256) < sm.text_run_hashes(ORG, [SHIP])


async def test_a_decision_left_by_a_short_quote_is_recorded_and_purged_later_on_it(
    world: World,
) -> None:
    """The decision quotes the person only by a turn of theirs too short for a run: the
    record keeps the quote's hash, and the admin of its namespace, confirming later after
    the turn was erased, purges it on that hash."""
    world.add(_planning())
    there = dataclasses.replace(_quoting("k2", REPO), turn_quotes=((PLANNING, SHORT),))
    world.quoting[PLANNING] = [there]
    world.stored_keys.add(there.key)
    world.decision_texts[there.key] = ["We ship on Friday", SHORT]
    await speaker_saga.step_decisions(_run(selection={NS: {PLANNING: ["Ana Ruiz"]}}))
    [row] = world.outside.values()
    assert set(row.runs_sha256) == sm.quote_hashes(ORG, [SHORT])
    later = dataclasses.replace(_run(namespaces=(REPO,)), erasure_id=LATER)
    assert await speaker_saga.step_decisions(later) == 1
    assert world.purged_keys == [[there.key]]
    assert [r.removed_by for r in world.outside.values()] == [LATER]


@pytest.mark.parametrize("where", ["mirror", "unlisted"])
async def test_a_decision_found_past_the_preview_is_recorded_with_the_runs_it_was_found_by(
    world: World, where: str
) -> None:
    """The decision cites a document whose runs no preview recorded: one in an included
    mirror, or one of the scope's namespace the preview did not list, found by a stored
    version naming the person. Its record keeps the runs of the person's words it was
    found by, and the admin of its namespace, confirming later, purges it on them."""
    ns = MIRROR if where == "mirror" else NS
    world.add(_planning(), sw.meeting(REVIEW, [("Ana Ruiz", SHIP)], ns=ns))
    there = dataclasses.replace(
        sw.decision("k2", REVIEW, ns=REPO), sources=(REVIEW,), runs=frozenset(sm.quote_runs([SHIP]))
    )
    world.quoting[REVIEW] = [there]
    world.stored_keys.add(there.key)
    world.decision_texts[there.key] = [f"Decided: {SHIP}"]
    mirrors = {MIRROR: "include"} if where == "mirror" else None
    run = _run(selection={NS: {PLANNING: ["Ana Ruiz"]}}, mirrors=mirrors)
    await speaker_saga.step_decisions(run)
    [row] = world.outside.values()
    assert (row.namespace, row.row_key, row.basis) == (REPO, key_text(there.key), "quotes")
    assert set(row.runs_sha256) == sm.text_run_hashes(ORG, [SHIP])
    later = dataclasses.replace(_run(namespaces=(REPO,)), erasure_id=LATER)
    assert await speaker_saga.step_decisions(later) == 1
    assert world.purged_keys == [[there.key]]
    assert [r.removed_by for r in world.outside.values()] == [LATER]


async def test_a_left_decision_whose_texts_no_longer_hold_what_found_it_is_counted_only(
    world: World,
) -> None:
    """The decision's texts changed between the judgement that found it quoting the
    person and the read of its texts to record it: no hash it was found by is left in
    them, so nothing could judge it later. It is counted outside the reach, never listed
    as quoting the person."""
    world.add(_planning())
    there = dataclasses.replace(_quoting("k2", REPO), runs=frozenset(sm.quote_runs([SHIP])))
    world.quoting[PLANNING] = [there]
    world.decision_texts[there.key] = ["The export ships after review"]
    run = _run(selection={NS: {PLANNING: ["Ana Ruiz"]}})
    await speaker_saga.step_decisions(run)
    assert world.outside == {}
    assert run.counts["decisions_outside_scope"] == 1
    assert run.detail[OUTSIDE_RECORDED] == {"speaker.decisions": 0}


@pytest.mark.parametrize("stored", ["here", "shadow"])
async def test_a_decision_outside_the_reach_only_an_earlier_version_quotes_is_recorded(
    world: World, stored: str
) -> None:
    """Kept had the reach held it, and recorded all the same: its earlier version still
    holds the person's words once the rewrite removes them from its source. The shadow
    case fails when the judgement reads the versions under the namespace's name alone: a
    decision a labelled write stored in the derived shadow is judged as its page found
    it, holding no quote, and left unrecorded."""
    world.add(_planning())
    there = dataclasses.replace(_quoting("k2", REPO), quoting=False, quoted=frozenset({"r1"}))
    world.quoting[PLANNING] = [there]
    world.judged[there.key] = Judged("scrub_only", scrub={"r1": (4,)}, quoted=frozenset({"r1"}))
    world.decision_versions[there.key] = [
        sw.version("r1", f"Ana said: {SHIP}", memory_versions=(4,)),
        sw.version("r2", "The export ships after review", current=True),
    ]
    world.stored_keys.add(there.key)
    name, label = (REPO, 0) if stored == "here" else (f"{REPO}~derived", 7)
    if stored == "shadow":
        world.decision_stored[there.key] = (name, label)
    run = _run(selection={NS: {PLANNING: ["Ana Ruiz"]}})
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == [] and world.kept_changes == []
    assert run.counts["decisions_outside_scope"] == 1
    [row] = world.outside.values()
    stored_key = key_text((name, *there.key[1:]))
    assert (row.namespace, row.row_key, row.label_set_id, row.basis) == (
        REPO,
        stored_key,
        label,
        "quotes",
    )
    assert set(row.runs_sha256) == sm.text_run_hashes(ORG, [SHIP])


async def test_a_later_confirmation_that_reaches_it_purges_it_after_its_source_was_rewritten(
    world: World,
) -> None:
    run = _run(namespaces=(REPO,))
    key = (REPO, EXTRACTOR_AGENT, "-", "-", "k2")
    kept = (REPO, EXTRACTOR_AGENT, "-", "-", "k3")
    _left_by_earlier(world, run, REPO, key_text(key), "decision")
    _left_by_earlier(world, run, REPO, key_text(kept), "decision")
    # No document of the person is left to find either by: only the recorded runs.
    world.decision_texts[key] = [f"Ana said: {SHIP}"]
    world.decision_texts[kept] = ["The export ships after review"]
    world.stored_keys |= {key, kept}
    assert await speaker_saga.step_decisions(run) == 1
    assert world.purged_keys == [[key]]
    assert kept in world.stored_keys
    # Both judged, so neither is listed again; neither is a copy this saga left.
    assert {r.removed_by for r in world.outside.values()} == {sw.ERASURE_ID}
    assert run.counts["decisions_outside_scope"] == 0


@pytest.mark.parametrize("stored", ["here", "shadow"])
async def test_a_held_decision_only_an_earlier_version_quotes_stays_with_it_scrubbed(
    world: World, stored: str
) -> None:
    """Judged version by version on the recorded runs: its earlier version holds the
    person's words and its current one does not, so it is kept, not purged. The shadow
    case fails when the judgement reads the versions under the namespace's name alone: a
    decision a labelled write stored in the derived shadow is judged whole on its texts,
    which hold the words, and purged."""
    run = _run(namespaces=(REPO,))
    key = (REPO, EXTRACTOR_AGENT, "-", "-", "k2")
    name = REPO if stored == "here" else f"{REPO}~derived"
    if stored == "shadow":
        world.decision_stored[key] = (name, 7)
    _left_by_earlier(world, run, REPO, key_text((name, *key[1:])), "decision")
    world.decision_texts[key] = [f"Ana said: {SHIP}", "The export ships after review"]
    world.decision_versions[key] = [
        sw.version("r1", f"Ana said: {SHIP}", memory_versions=(4,)),
        sw.version("r2", "The export ships after review", current=True),
    ]
    world.stored_keys.add(key)
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == []
    assert world.recorded(speaker_items.DECISION_KEPT)[key_text(key)]["scrub"] == {"r1": [4]}
    assert {r.removed_by for r in world.outside.values()} == {sw.ERASURE_ID}


async def test_every_decision_judgement_takes_the_runs_person_keys(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a decision an earlier erasure left is judged without the emails' keys:
    one whose owner names the person by such a key alone would be judged as naming no one
    and keep it."""
    run = _run(namespaces=(REPO,))
    key = (REPO, EXTRACTOR_AGENT, "-", "-", "k2")
    _left_by_earlier(world, run, REPO, key_text(key), "decision")
    world.decision_texts[key] = [f"Ana said: {SHIP}"]
    world.stored_keys.add(key)
    seen: list[frozenset[str]] = []
    judge = speaker_decisions.judge_keys

    async def spy(org: str, keys: Any, quoted_of: Any, **kw: Any) -> Any:
        seen.append(frozenset(kw["person_keys"]))
        return await judge(org, keys, quoted_of, **kw)

    monkeypatch.setattr(speaker_decisions, "judge_keys", spy)
    await speaker_saga.step_decisions(run)
    emails = set(keyed_hash.contact_keys(run.scope.emails))
    assert seen and set(seen) == {await run.person_keys()} and emails <= seen[0]


async def test_a_row_another_namespace_holds_is_neither_judged_nor_marked(world: World) -> None:
    run = _run(namespaces=(NS,))
    key = (REPO, EXTRACTOR_AGENT, "-", "-", "k2")
    _left_by_earlier(world, run, REPO, key_text(key), "decision")
    world.decision_texts[key] = [SHIP]
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == []
    assert [r.removed_by for r in world.outside.values()] == [""]


async def test_a_previewed_decision_whose_source_was_removed_is_judged_on_the_recorded_runs(
    world: World,
) -> None:
    """The source left the store between the preview and the confirmation: the runs
    the preview recorded for it still decide the decisions citing it."""
    here = (NS, EXTRACTOR_AGENT, "-", "-", "k1")
    there = (REPO, EXTRACTOR_AGENT, "-", "-", "k2")
    for k in (here, there):
        world.item_store[(sw.ERASURE_ID, speaker_items.PREVIEW_DERIVED, NS, key_text(k))] = (
            speaker_items.dumps({"kind": "decision", "source_keys": [PLANNING]})
        )
        world.decision_texts[k] = [f"Decided: {SHIP}"]
    world.copied_preview(_planning())  # and never stored again
    run = _run(selection={NS: {PLANNING: ["Ana Ruiz"]}})
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == [[here]]
    assert [(r.namespace, r.row_key) for r in world.outside.values()] == [(REPO, key_text(there))]
    assert run.counts["decisions_outside_scope"] == 1


async def test_a_previewed_decision_whose_source_was_removed_is_judged_on_its_short_quote(
    world: World,
) -> None:
    """The preview recorded the hash of the decisions' quote of the person's turn, too
    short for a run, with the source the confirmation erases: it still decides them."""
    here = (NS, EXTRACTOR_AGENT, "-", "-", "k1")
    there = (REPO, EXTRACTOR_AGENT, "-", "-", "k2")
    quotes = {PLANNING: sorted(sm.quote_hashes(ORG, [SHORT]))}
    for k in (here, there):
        world.item_store[(sw.ERASURE_ID, speaker_items.PREVIEW_DERIVED, NS, key_text(k))] = (
            speaker_items.dumps({"kind": "decision", "source_keys": [], "quotes": quotes})
        )
        world.decision_texts[k] = ["We ship on Friday", SHORT]
    await speaker_saga.step_decisions(_run(selection={NS: {PLANNING: ["Ana Ruiz"]}}))
    assert world.purged_keys == [[here]]
    [row] = world.outside.values()
    assert (row.row_key, row.basis) == (key_text(there), "quotes")
    assert set(row.runs_sha256) >= set(quotes[PLANNING])


async def test_a_previewed_decision_the_current_words_found_is_not_judged_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person's current words found the decision, which has no record version, in
    reach quoting them and recorded it for the purge: the preview record's entry for it is
    not judged again, neither its sources' runs nor its texts read."""
    world.add(_planning())
    here = dataclasses.replace(_quoting("k1", NS), versioned=False)
    world.quoting[PLANNING] = [here]
    world.decision_texts[here.key] = [f"Decided: {SHIP}"]
    world.item_store[(sw.ERASURE_ID, speaker_items.PREVIEW_DERIVED, NS, key_text(here.key))] = (
        speaker_items.dumps({"kind": "decision", "source_keys": [PLANNING]})
    )
    asked: list[Any] = []
    every_text_of = speaker_decisions.every_text_of

    async def spy(org: str, rows: Any) -> Any:
        asked.extend(rows)
        return await every_text_of(org, rows)

    loaded: list[Any] = []
    load = speaker_saga.Runs.load

    async def spy_load(self: speaker_saga.Runs, sources: Any) -> None:
        wanted = list(sources)
        loaded.extend(wanted)
        await load(self, wanted)

    monkeypatch.setattr(speaker_decisions, "every_text_of", spy)
    monkeypatch.setattr(speaker_saga.Runs, "load", spy_load)
    await speaker_saga.step_decisions(_run(selection={NS: {PLANNING: ["Ana Ruiz"]}}))
    assert world.purged_keys == [[here.key]]
    assert (asked, loaded) == ([], [])


async def test_a_previewed_decision_outside_the_reach_only_an_earlier_version_quotes_is_recorded(
    world: World,
) -> None:
    """Judged version by version on the preview's recorded runs: kept had the reach held
    it, so it is recorded with those runs for a later confirmation to scrub."""
    there = (REPO, EXTRACTOR_AGENT, "-", "-", "k2")
    world.item_store[(sw.ERASURE_ID, speaker_items.PREVIEW_DERIVED, NS, key_text(there))] = (
        speaker_items.dumps({"kind": "decision", "source_keys": [PLANNING]})
    )
    world.copied_preview(_planning())
    world.decision_versions[there] = [
        sw.version("r1", f"Ana said: {SHIP}", memory_versions=(4,)),
        sw.version("r2", "The export ships after review", current=True),
    ]
    run = _run(selection={NS: {PLANNING: ["Ana Ruiz"]}})
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == [] and world.kept_changes == []
    [row] = world.outside.values()
    assert (row.namespace, row.row_key, row.basis) == (REPO, key_text(there), "quotes")
    assert set(row.runs_sha256) == sm.text_run_hashes(ORG, [SHIP])
    assert run.counts["decisions_outside_scope"] == 1


async def test_a_decision_with_no_record_version_naming_the_person_outside_is_recorded(
    world: World,
) -> None:
    """Without `include_naming_decisions` too: the preview counts it outside the scope
    whatever the request asks, so the confirmation records it, whether the step found it
    or the preview record holds it. One in reach that only names the person stays."""
    world.add(_planning())
    found = dataclasses.replace(_quoting("k2", REPO), quoting=False, naming=True, versioned=False)
    world.quoting[PLANNING] = [found]
    previewed = (REPO, EXTRACTOR_AGENT, "-", "-", "k3")
    here = (NS, EXTRACTOR_AGENT, "-", "-", "k1")
    for k in (previewed, here):
        world.item_store[(sw.ERASURE_ID, speaker_items.PREVIEW_DERIVED, NS, key_text(k))] = (
            speaker_items.dumps({"kind": "decision", "source_keys": [PLANNING]})
        )
        world.decision_texts[k] = ["Ana Ruiz owns the export"]
    world.copied_preview(_planning())
    run = _run(selection={NS: {PLANNING: ["Ana Ruiz"]}}, names=["Ana Ruiz"])
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == [] and world.kept_changes == []
    assert sorted((r.namespace, r.row_key, r.basis) for r in world.outside.values()) == [
        (REPO, key_text(found.key), "names"),
        (REPO, key_text(previewed), "names"),
    ]
    assert run.counts["decisions_outside_scope"] == 2


# Fails when a decision a labelled write stored in the derived shadow is recorded under the
# namespace's name with no label set: a later preview lists it to any admin of the
# namespace, the label unchecked (`speaker_outside._label_readable`).
@pytest.mark.parametrize("judged", ["quotes", "names"])
async def test_a_decision_stored_in_the_shadow_outside_the_reach_is_recorded_there_with_its_label(
    world: World, judged: str
) -> None:
    world.add(_planning())
    there = _quoting("k2", REPO)
    if judged == "names":
        there = dataclasses.replace(there, quoting=False, naming=True, versioned=False)
    world.quoting[PLANNING] = [there]
    world.stored_keys.add(there.key)
    world.decision_texts[there.key] = (
        [f"Decided: {SHIP}"] if judged == "quotes" else ["Ana Ruiz owns the export"]
    )
    world.decision_stored[there.key] = (f"{REPO}~derived", 7)
    run = _run(selection={NS: {PLANNING: ["Ana Ruiz"]}}, names=["Ana Ruiz"])
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == []
    assert run.counts["decisions_outside_scope"] == 1
    [row] = world.outside.values()
    stored = key_text((f"{REPO}~derived", *there.key[1:]))
    assert (row.namespace, row.row_key, row.label_set_id, row.basis) == (REPO, stored, 7, judged)
    if judged == "quotes":
        assert set(row.runs_sha256) == sm.text_run_hashes(ORG, [SHIP])


# Fails when a later confirmation judges such a row by the shadow's name, which no reach
# holds, or reads its texts where the namespace's reader is served, which holds none of
# them: the decision stays outside with the person's words.
async def test_a_later_confirmation_purges_a_decision_recorded_under_the_shadows_name(
    world: World,
) -> None:
    run = _run(namespaces=(REPO,))
    key = (REPO, EXTRACTOR_AGENT, "-", "-", "k2")
    stored = key_text((f"{REPO}~derived", *key[1:]))
    _left_by_earlier(world, run, REPO, stored, "decision")
    world.decision_stored[key] = (f"{REPO}~derived", 7)
    world.decision_texts[key] = [f"Ana said: {SHIP}"]
    world.stored_keys.add(key)
    assert await speaker_saga.step_decisions(run) == 1
    assert world.purged_keys == [[key]]
    assert [r.removed_by for r in world.outside.values()] == [sw.ERASURE_ID]
    assert run.counts["decisions_outside_scope"] == 0


async def test_a_replay_records_no_outside_row(world: World) -> None:
    world.add(_planning())
    world.quoting[PLANNING] = [_quoting("k2", REPO)]
    run = sw.run_of(sw.stored(sw.request(selection={NS: {PLANNING: ["Ana Ruiz"]}})), replay=True)
    await speaker_saga.step_decisions(run)
    assert world.outside == {}


async def test_a_replay_after_a_restore_records_the_rows_left_again_at_their_version(
    world: World,
) -> None:
    """The restore lost the table's rows; the saga's items, which both stores keep, write
    each again at the version it was first written at, so a later mark still wins."""
    world.add(_planning())
    there = _quoting("k2", REPO)
    world.quoting[PLANNING] = [there]
    world.decision_texts[there.key] = [f"Decided: {SHIP}"]
    scope = sw.stored(sw.request(selection={NS: {PLANNING: ["Ana Ruiz"]}}))
    await speaker_saga.step_decisions(sw.run_of(scope))
    first, version = dict(world.outside), dict(world.outside_versions)
    assert len(version) == 1 and all(version.values())
    world.outside.clear()
    world.outside_versions.clear()
    await speaker_saga.step_decisions(sw.run_of(scope, replay=True))
    assert world.outside == first
    assert world.outside_versions == version


async def test_a_resume_records_a_row_again_at_its_first_version_below_a_later_mark(
    world: World,
) -> None:
    """The saga recorded the decision left outside, then stopped before its step was done;
    a later erasure judged and marked the row meanwhile. The resume records it again at
    the version its item holds, so the mark stays and no later preview lists it."""
    world.add(_planning())
    there = _quoting("k2", REPO)
    world.quoting[PLANNING] = [there]
    world.decision_texts[there.key] = [f"Decided: {SHIP}"]
    scope = sw.stored(sw.request(selection={NS: {PLANNING: ["Ana Ruiz"]}}))
    await speaker_saga.step_decisions(sw.run_of(scope))
    [k] = world.outside
    first = world.outside_versions[k]
    await outside_rows.mark_removed(ORG, [k], LATER)
    await speaker_saga.step_decisions(sw.run_of(scope))
    assert [r.removed_by for r in world.outside.values()] == [LATER]
    item = world.item_store[(sw.ERASURE_ID, speaker_outside.LEFT, REPO, key_text(there.key))]
    assert json.loads(item)["version"] == first


async def test_an_org_admins_purge_elsewhere_is_a_namespace_reached(world: World) -> None:
    world.add(_planning())
    there = _quoting("k2", REPO)
    world.quoting[PLANNING] = [there]
    run = _run(selection={NS: {PLANNING: ["Ana Ruiz"]}}, reach="org")
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == [[there.key]]
    assert run.detail["reached"] == [REPO]
    assert world.outside == {}


async def test_the_left_decisions_read_their_sources_runs_once_a_namespace(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two decisions left outside the reach, each citing a meeting of its own: the runs
    of both meetings are read together, one read for their namespace."""
    world.add(_planning(), sw.meeting(REVIEW, [("Ana Ruiz", SHIP)]))
    for key, uri in (("k2", PLANNING), ("k3", REVIEW)):
        there = dataclasses.replace(sw.decision(key, uri, ns=REPO), sources=(uri,))
        world.quoting[uri] = [there]
        world.decision_texts[there.key] = [f"Decided: {SHIP}"]
    reads: list[tuple[str, list[str]]] = []
    read = speaker_saga.Runs._read

    async def spy(self: speaker_saga.Runs, ns: str, uris: list[str], *rest: Any) -> None:
        reads.append((ns, list(uris)))
        await read(self, ns, uris, *rest)

    monkeypatch.setattr(speaker_saga.Runs, "_read", spy)
    selection = {NS: {PLANNING: ["Ana Ruiz"], REVIEW: ["Ana Ruiz"]}}
    await speaker_saga.step_decisions(_run(selection=selection))
    assert len(world.outside) == 2
    assert reads == [(NS, [PLANNING, REVIEW])]


async def test_a_confirmation_with_nothing_outside_reads_each_preview_list_once(
    world: World,
) -> None:
    """The step reads each namespace's preview list to find its decisions; with none
    found outside the reach and no previewed decision to judge, it reads none again."""
    world.add(_planning())
    world.quoting[PLANNING] = [_quoting("k1", NS)]
    run = _run(namespaces=(NS, REPO), selection={NS: {PLANNING: ["Ana Ruiz"]}})
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == [[_quoting("k1", NS).key]]
    listed = [ns for kind, ns, _n in world.item_reads if kind == speaker_items.PREVIEW_DOC]
    assert sorted(listed) == [NS, REPO]


# ---- derived rows ----


def _derived_run(d: DerivedWorld, **kw: Any) -> speaker_saga.SpeakerRun:
    d.world.add(_planning())
    d.world.preview(_planning())
    d.copy_preview()
    return _run(preview_id=sw.PREVIEW_ID, **kw)


async def test_a_derived_row_outside_the_reach_is_recorded_with_its_sources_runs(
    d: DerivedWorld,
) -> None:
    run = _derived_run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING], state="outside")
    d.preview_runs(PLANNING)
    await speaker_derived.step(run)
    assert d.items()[dw.memo_key(m)]["action"] == "outside"
    [row] = d.world.outside.values()
    assert (row.namespace, row.row_key, row.kind, row.basis) == (
        WIKI,
        dw.memo_key(m),
        "memory",
        "quotes",
    )
    assert set(row.runs_sha256) == sm.text_run_hashes(ORG, [SHIP])
    assert row.label_set_id == 0
    assert run.counts["derived_outside_scope"] == 1
    assert run.detail[OUTSIDE_RECORDED] == {"speaker.derived": 1}


async def test_a_shadow_row_outside_the_reach_is_recorded_with_its_label(
    d: DerivedWorld,
) -> None:
    """A later preview lists a shadow row only to a caller that reads every namespace of
    its label, so its record keeps the label set it was left under, under its target."""
    run = _derived_run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}", ns=f"{WIKI}~derived", label_set_id=7)
    d.preview_row(dw.memo_key(m), "shadow", f"{WIKI}~derived", [PLANNING], state="outside")
    d.preview_runs(PLANNING)
    await speaker_derived.step(run)
    [row] = d.world.outside.values()
    assert (row.namespace, row.kind, row.label_set_id) == (WIKI, "shadow", 7)


async def test_a_later_confirmation_erases_a_held_derived_row_on_its_recorded_runs(
    d: DerivedWorld,
) -> None:
    """The admin of the row's namespace confirms with no preview of its sources: the
    recorded runs alone show the row quotes the person, so it goes and is marked."""
    run = _run(namespaces=(WIKI,))
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    kept = d.memo("notes/other", "Decided: the export ships after review")
    for memo in (m, kept):
        _left_by_earlier(d.world, run, WIKI, dw.memo_key(memo), "memory")
    assert await speaker_derived.step(run) == 1
    assert "tombstone:notes/ship" in d.calls
    assert "tombstone:notes/other" not in d.calls
    assert d.items()[dw.memo_key(kept)]["action"] == "keep"
    assert {r.removed_by for r in d.world.outside.values()} == {sw.ERASURE_ID}
    assert run.counts["derived_erased_memory"] == 1


async def test_a_held_derived_row_recorded_on_its_names_alone_goes_with_the_option(
    d: DerivedWorld,
) -> None:
    """The earlier erasure found the row only naming the person, from a source holding no
    turn of theirs, so it recorded no runs: a later confirmation that includes names
    judges it on them and erases it."""
    run = _run(namespaces=(WIKI,), names=["Ana Ruiz"], include_naming=True)
    m = d.memo("notes/owner", "Owner: Ana Ruiz")
    _left_by_earlier(
        d.world, run, WIKI, dw.memo_key(m), "memory", basis="names", hashes=frozenset()
    )
    assert await speaker_derived.step(run) == 1
    assert "tombstone:notes/owner" in d.calls
    assert [r.removed_by for r in d.world.outside.values()] == [sw.ERASURE_ID]


async def test_a_derived_replay_after_a_restore_records_the_rows_left_again(
    d: DerivedWorld,
) -> None:
    run = _derived_run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING], state="outside")
    d.preview_runs(PLANNING)
    await speaker_derived.step(run)
    first = dict(d.world.outside)
    d.world.outside.clear()
    await speaker_derived.step(dataclasses.replace(run, replay=True))
    assert d.world.outside == first


async def test_a_per_item_row_left_outside_is_no_copy_the_receipt_counts(
    d: DerivedWorld,
) -> None:
    """The receipt's `outside_left`, which any reader of it sees, leaves out a per-item row
    left outside, and a replay after a restore writes the row again with its flag and line,
    so no later preview lists it."""
    run = _derived_run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING], state="per_item", line=MIRROR)
    d.preview_runs(PLANNING)
    await speaker_derived.step(run)
    [left] = d.world.outside.values()
    assert (left.per_item, left.mirror_line) == (True, MIRROR)
    assert outside_left(run.detail) == 0
    d.world.outside.clear()
    await speaker_derived.step(dataclasses.replace(run, replay=True))
    assert list(d.world.outside.values()) == [left]


async def test_a_mirror_row_an_older_build_left_with_no_flag_is_judged_per_item(
    d: DerivedWorld,
) -> None:
    """A build before the per-item flag records a row stored in a mirror with `per_item`
    = 0 and no line: a later confirmation still judges it per-item, in no derived figure
    and no namespace reached."""
    run = _run(namespaces=(WIKI,), reach="org")
    m = d.memo("notes/ship", f"Decided: {SHIP}", ns=MIRROR)
    _left_by_earlier(d.world, run, MIRROR, dw.memo_key(m), "memory")
    assert await speaker_derived.step(run) == 0
    assert "tombstone:notes/ship" in d.calls
    item = d.items()[dw.memo_key(m)]
    assert (item["action"], item["per_item"], item["line"]) == ("erase", True, "")
    assert run.counts["derived_erased_memory"] == 0
    assert speaker_derived.line_counts(run.counts) == {}
    assert MIRROR not in run.detail.get("reached", [])


# ---- the receipt ----


def test_a_receipt_names_the_namespaces_past_its_scope_only_as_the_view_shows_them() -> None:
    shown = reached_namespaces(
        ["eng"],
        ["ops", "vault", "acl-0123456789abcdef01234567"],
        {"ops", "acl-0123456789abcdef01234567"}.__contains__,
    )
    assert shown == ["eng", "ops"]
    detail: dict[str, Any] = {}
    note_outside_recorded(detail, "speaker.decisions", 2)
    note_outside_recorded(detail, "speaker.derived", 3)
    assert outside_left(detail) == 5
    # A run that reads fewer items (they expired) keeps what an earlier run noted.
    note_outside_recorded(detail, "speaker.derived", 1)
    assert detail[OUTSIDE_RECORDED] == {"speaker.decisions": 2, "speaker.derived": 3}
    assert outside_left({OUTSIDE_RECORDED: {"speaker.decisions": 0}}) == 0
    # A saga that recorded none, as one a build without the table ran: no copy a later
    # preview finds.
    assert outside_left({}) is None


@pytest.mark.parametrize(
    ("emails", "slack_ids", "uids"),
    [([sw.EMAIL], ["U0ANA"], [LOGIN]), ([], [], [LOGIN]), ([], [], [])],
    ids=["ids", "upstream-id", "name-only"],
)
def test_a_preview_looks_the_person_up_by_the_hashes_a_record_keeps(
    emails: list[str], slack_ids: list[str], uids: list[str]
) -> None:
    """A record keeps the hashes of the person's emails, chat member ids and upstream ids
    a stored scope holds, and of their names when it holds no email or chat member id:
    the preview of the same person finds it by those, by no name past an email or chat
    member id, and, where none of its blocks matches the upstream id, by the others."""
    person = sm.ClearPerson.of(emails, slack_ids, ["Ana Ruiz"])
    req = sw.request(emails=emails, slack_ids=slack_ids, names=["Ana Ruiz"], upstream_ids=uids)
    stored = sm.HashedPerson.of_scope(ORG, parse_speaker_scope(sw.stored(req)))
    kept = speaker_outside.person_hashes(stored)
    assert kept and kept == speaker_outside.preview_hashes(ORG, person.with_uids(uids))
    assert (person_hash(ORG, "uid", LOGIN) in kept) == bool(uids)
    assert set(label_hashes(ORG, ["Ana Ruiz"])).isdisjoint(kept) == bool(emails)
    assert not set(speaker_outside.preview_hashes(ORG, person)).isdisjoint(kept)


async def test_a_row_left_by_an_erasure_that_names_the_person_by_a_login_alone_is_judged_later(
    world: World,
) -> None:
    """An erasure that names the person by a code-host login alone records the decision
    it leaves with the login's hash: a later confirmation by another login neither judges
    nor marks it, and one by the same login, whose reach holds it, purges and marks it."""
    first = _run(namespaces=(NS,), emails=(), upstream_ids=[LOGIN])
    key = (REPO, EXTRACTOR_AGENT, "-", "-", "k2")
    left = Left(REPO, key_text(key), "decision", "quotes", sm.text_run_hashes(ORG, [SHIP]))
    await speaker_outside.record(first, [left])
    [row] = world.outside.values()
    assert row.person_sha256 == (person_hash(ORG, "uid", LOGIN),)
    world.decision_texts[key] = [f"Ana said: {SHIP}"]
    world.stored_keys.add(key)
    by_other = _run(namespaces=(REPO,), emails=(), upstream_ids=["github:octo-ben"])
    assert await speaker_saga.step_decisions(dataclasses.replace(by_other, erasure_id=OTHER)) == 0
    assert world.purged_keys == []
    assert [r.removed_by for r in world.outside.values()] == [""]
    later = _run(namespaces=(REPO,), emails=(), upstream_ids=[LOGIN])
    assert await speaker_saga.step_decisions(dataclasses.replace(later, erasure_id=LATER)) == 1
    assert world.purged_keys == [[key]]
    assert [r.removed_by for r in world.outside.values()] == [LATER]


async def test_a_row_left_on_a_name_alone_is_found_by_no_request_for_another_person(
    world: World,
) -> None:
    """An erasure that named the person by name alone left the decision: a later
    confirmation for someone of that name with an email neither judges nor marks it; one
    that names the person by name alone purges it."""
    by_name = _run(namespaces=(REPO,), emails=(), names=["Ana Ruiz"])
    key = (REPO, EXTRACTOR_AGENT, "-", "-", "k2")
    _left_by_earlier(world, by_name, REPO, key_text(key), "decision")
    world.decision_texts[key] = [f"Ana said: {SHIP}"]
    world.stored_keys.add(key)
    other = dataclasses.replace(_run(namespaces=(REPO,), names=["Ana Ruiz"]), erasure_id=LATER)
    assert await speaker_saga.step_decisions(other) == 0
    assert world.purged_keys == []
    assert [r.removed_by for r in world.outside.values()] == [""]
    assert await speaker_saga.step_decisions(by_name) == 1
    assert world.purged_keys == [[key]]
    assert [r.removed_by for r in world.outside.values()] == [sw.ERASURE_ID]


async def test_a_row_recorded_between_a_previews_two_reads_counts_none_below_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row recorded after the preview counted the rows and before it listed them: the
    rows past the list are never fewer than none."""
    listed = [
        outside_rows.Listed(
            REPO, key_text((REPO, EXTRACTOR_AGENT, "-", "-", k)), "decision", "quotes"
        )
        for k in ("k1", "k2")
    ]

    async def counts(*_a: Any, **_kw: Any) -> dict[str, int]:
        return {REPO: 1}

    async def rows(*_a: Any, **_kw: Any) -> list[outside_rows.Listed]:
        return listed

    async def may_admin(ns: str) -> bool:
        return True

    monkeypatch.setattr(outside_rows, "counts", counts)
    monkeypatch.setattr(outside_rows, "listed", rows)
    person = sm.ClearPerson.of([sw.EMAIL], [], [])
    found = await speaker_outside.preview(ORG, person, [REPO], may_admin)
    assert (len(found.rows), found.more) == (2, 0)


def test_a_receipt_names_the_namespaces_past_its_scope_through_the_readers_view() -> None:
    """A namespace the reader's view hides stays unnamed, and with no view (a scope that
    does not parse, read with no view) none past the scope is named."""
    from server.auth.jwt import AuthInfo
    from server.auth.org_view import OrgWideView
    from server.erasure.api.erasure import ErasureStatusOutput
    from server.erasure.app import handlers
    from server.operations.base import Role

    reader = AuthInfo(
        subject="dana@acme.com",
        org=ORG,
        namespaces=("*",),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )
    scope = parse_speaker_scope(sw.stored(sw.request(namespaces=[NS])))
    detail = {
        "reached": [REPO, "vault"],
        OUTSIDE_RECORDED: {"speaker.decisions": 1, "speaker.derived": 2},
    }
    view = OrgWideView(frozenset({"vault"}), None)
    out = ErasureStatusOutput(found=True, erasure_id=sw.ERASURE_ID)
    handlers._set_outside_fields(out, reader, scope, detail, view)
    assert out.reached_namespaces == [NS, REPO]
    assert (out.outside_left, out.outside_line) == (3, OUTSIDE_LINE)
    handlers._set_outside_fields(out, reader, scope, {"reached": [REPO]}, None)
    assert out.reached_namespaces == [NS]
    # Its saga recorded no copies: neither the count nor the line is answered.
    assert (out.outside_left, out.outside_line) == (None, None)
