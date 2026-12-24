"""The copies a person erasure leaves outside its reach, over worlds in memory
(`speaker_world`, `derived_world`): a namespace admin's confirmation records each decision
and derived row it finds quoting the person outside its reach with the runs of the
person's words in the row's own sources, a later confirmation whose reach holds the row
judges it against those runs with no preview of its sources and marks it, and a
decision of the preview record whose source was removed before the confirmation is still
judged on the runs the preview recorded.

A defect these fail on: an outside row left unrecorded (no later preview finds it), a
record without its runs (a later confirmation keeps a row whose source was rewritten), a
held row erased by a confirmation that does not reach it, a judged row left unmarked (a
later preview lists it again), a record written again under replay, a decision whose
source was removed kept, or a receipt that names a namespace the reader may not see."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from server.erasure.app import speaker_derived, speaker_outside, speaker_saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.receipts import outside_left, reached_namespaces
from server.erasure.domain.scope_sentences import OUTSIDE_LINE
from server.erasure.store import speaker_items
from server.erasure.store.outside_rows import OutsideRow
from server.erasure.store.speaker_items import key_text
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.unit import derived_world as dw
from tests.unit import speaker_world as sw
from tests.unit.derived_world import WIKI, DerivedWorld
from tests.unit.speaker_world import NS, ORG, SHIP, World

PLANNING = "zoom://acme/meetings/planning"
EARLIER = "9b0e4c1d-2a3f-4b5c-8d6e-7f8091a2b3c4"  # the erasure that left a row
REPO = "repo"
MIRROR = "acl-0123456789abcdef01234567"


def _planning() -> Any:
    return sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", sw.DEMO)])


def _run(
    *, namespaces: tuple[str, ...] = (NS,), reach: str = "scope", **req: Any
) -> speaker_saga.SpeakerRun:
    return sw.run_of(sw.stored(sw.request(namespaces=namespaces, **req), reach=reach))


def _quoting(key: str, ns: str) -> Any:
    """A decision of `ns` that quotes the person, its served edge citing PLANNING."""
    return dataclasses.replace(sw.decision(key, PLANNING, ns=ns), sources=(PLANNING,))


def _left_by_earlier(
    w: World, run: speaker_saga.SpeakerRun, ns: str, row_key: str, kind: str
) -> None:
    """The row an earlier erasure of the same person left in `ns`, with the runs of
    SHIP, the person's words in the row's own source."""
    w.outside[(ns, row_key, EARLIER)] = OutsideRow(
        ns,
        row_key,
        EARLIER,
        kind,
        "quotes",
        tuple(speaker_outside.person_hashes(run.person)),
        tuple(sorted(sm.text_run_hashes(ORG, [SHIP]))),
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
    world.item_store[(sw.ERASURE_ID, speaker_items.PREVIEW_RUNS, NS, PLANNING)] = (
        speaker_items.dumps({"runs": sorted(sm.text_run_hashes(ORG, [SHIP]))})
    )
    run = _run(selection={NS: {PLANNING: ["Ana Ruiz"]}})
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == [[here]]
    assert [(r.namespace, r.row_key) for r in world.outside.values()] == [(REPO, key_text(there))]
    assert run.counts["decisions_outside_scope"] == 1


async def test_a_replay_records_no_outside_row(world: World) -> None:
    world.add(_planning())
    world.quoting[PLANNING] = [_quoting("k2", REPO)]
    run = sw.run_of(sw.stored(sw.request(selection={NS: {PLANNING: ["Ana Ruiz"]}})), replay=True)
    await speaker_saga.step_decisions(run)
    assert world.outside == {}


async def test_an_org_admins_purge_elsewhere_is_a_namespace_reached(world: World) -> None:
    world.add(_planning())
    there = _quoting("k2", REPO)
    world.quoting[PLANNING] = [there]
    run = _run(selection={NS: {PLANNING: ["Ana Ruiz"]}}, reach="org")
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == [[there.key]]
    assert run.detail["reached"] == [REPO]
    assert world.outside == {}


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
    d.preview_runs(PLANNING, [SHIP])
    await speaker_derived.step(run)
    assert d.items()[dw.memo_key(m)]["action"] == "outside"
    [row] = d.world.outside.values()
    assert (row.namespace, row.row_key, row.kind, row.basis) == (
        WIKI,
        dw.memo_key(m),
        "memory",
        "quotes",
    )
    assert set(row.runs_sha256) >= sm.text_run_hashes(ORG, [SHIP])
    assert run.counts["derived_outside_scope"] == 1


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
    assert outside_left({"decisions_outside_scope": 2, "derived_outside_scope": 3}) == 5
    assert outside_left({}) == 0


async def test_a_receipt_reads_the_namespaces_past_its_scope_through_the_readers_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace the reader's view hides stays unnamed, and a view that cannot be read
    names none past the scope, noted in `degraded`, rather than failing the receipt."""
    from server.auth.jwt import AuthInfo
    from server.auth.org_view import OrgWideView
    from server.erasure.api.erasure import ErasureStatusOutput
    from server.erasure.app import handlers
    from server.observability import degradations
    from server.operations.base import Role

    reader = AuthInfo(
        subject="dana@acme.com",
        org=ORG,
        namespaces=("*",),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )
    row = {"org": ORG, "scope_value": sw.stored(sw.request(namespaces=[NS]))}
    counts = {"decisions_outside_scope": 1, "derived_outside_scope": 2}

    async def view(auth: Any, org: str) -> OrgWideView:
        return OrgWideView(frozenset({"vault"}), None)

    monkeypatch.setattr(handlers, "org_wide_view", view)
    out = ErasureStatusOutput(found=True, erasure_id=sw.ERASURE_ID)
    shown = await handlers._reader_shows(reader, ORG, True)
    handlers._set_outside_fields(out, row, [REPO, "vault"], shown, counts)
    assert out.reached_namespaces == [NS, REPO]
    assert (out.outside_left, out.outside_line) == (3, OUTSIDE_LINE)

    async def unread(auth: Any, org: str) -> OrgWideView:
        raise RuntimeError("grant map unread")

    monkeypatch.setattr(handlers, "org_wide_view", unread)
    with degradations.scoped():
        shown = await handlers._reader_shows(reader, ORG, True)
        handlers._set_outside_fields(out, row, [REPO], shown, counts)
        assert any("reached_namespaces_unread" in d for d in degradations.current())
    assert out.reached_namespaces == [NS]
