"""`speaker.derived` over a world in memory (`derived_world`): each judged row is recorded
before any write, a held document is left to its hold with a wait row (erased whole at
the release, or losing its quoting revisions when kept), a row whose sources were all
left out is kept, one outside the reach is counted and left, a decision is counted once,
the census skips held documents, and a confirmation of a preview holding a derived row
in any state waits for the rollout.

A defect these fail on: a purge before its record (a resume loses the count), a held
document erased or counted, a wait row with no revisions for a kept one, a decision
counted as a derived memory too, a row outside the reach erased, a census that counts a
held document's rows, or a confirmation accepted while an earlier build runs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import OverloadedError
from server.erasure.app import handlers, speaker_derived, speaker_saga
from server.erasure.domain.scopes import PERSON_DERIVED_MIGRATION
from server.erasure.store import census, speaker_items
from tests.unit import derived_world as dw
from tests.unit import speaker_world as sw
from tests.unit.derived_world import WIKI, DerivedWorld
from tests.unit.speaker_world import NS, SHIP

PLANNING = "zoom://acme/meetings/planning"
NOTES = "wiki://acme/notes"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def d(monkeypatch: pytest.MonkeyPatch) -> DerivedWorld:
    return dw.install(monkeypatch)


def _planning() -> Any:
    return sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", sw.DEMO)])


def _run(d: DerivedWorld, *, reach: str = "org", **req: Any) -> speaker_saga.SpeakerRun:
    d.world.add(_planning())
    d.world.preview(_planning())
    d.copy_preview()
    return sw.run_of(sw.stored(sw.request(preview_id=sw.PREVIEW_ID, **req), reach=reach))


async def test_a_quoting_document_is_recorded_then_erased(d: DerivedWorld) -> None:
    run = _run(d)
    d.page(NOTES, f"Summary: {SHIP}")
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING])
    assert await speaker_derived.step(run) == 1
    item = d.items()[dw.doc_key(NOTES)]
    assert item["action"] == "erase" and item["doc_id"] == f"doc-{NOTES}"
    calls = d.calls
    assert calls.index("record") < calls.index(f"erase_document:{NOTES}")
    assert run.counts["derived_erased_document"] == 1
    assert await speaker_derived.residue(run) == {}


async def test_a_quoting_memory_is_tombstoned_and_every_version_redacted(d: DerivedWorld) -> None:
    run = _run(d)
    m = d.memo("notes/ship", "draft", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    await speaker_derived.step(run)
    assert d.calls.index("record") < d.calls.index("tombstone:notes/ship")
    assert {c for c in d.calls if c.startswith("redact:")} == {
        "redact:notes/ship@100",
        "redact:notes/ship@200",
        "redact:notes/ship@300",
    }
    assert run.counts["derived_erased_memory"] == 1
    assert await speaker_derived.residue(run) == {}


async def test_a_held_document_is_left_with_a_wait_and_not_counted(d: DerivedWorld) -> None:
    run = _run(d)
    d.page(NOTES, f"Summary: {SHIP}", held=(7,))
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING])
    assert await speaker_derived.step(run) == 0
    assert d.items()[dw.doc_key(NOTES)]["held"] is True
    assert not any(c.startswith("erase_document") for c in d.calls)
    [wait] = d.waits
    assert wait["scope_type"] == speaker_derived.WAIT_ERASE and wait["docs"] == {NOTES: (7,)}
    assert run.counts["derived_erased_document"] == 0
    # The census skips it: its hold keeps every row until the release.
    assert await speaker_derived.residue(run) == {}
    # A resume leaves it to the release leg too.
    await speaker_derived.step(run)
    assert not any(c.startswith("erase_document") for c in d.calls)


async def test_a_kept_held_document_waits_with_the_revisions_its_release_deletes(
    d: DerivedWorld,
) -> None:
    run = _run(d)
    d.page(NOTES, f"Summary: {SHIP}", "Summary: the export ships soon", held=(7,))
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING])
    await speaker_derived.step(run)
    item = d.items()[dw.doc_key(NOTES)]
    assert item["action"] == "scrub" and item["revisions"] == [1] and item["held"] is True
    [wait] = d.waits
    assert wait["scope_type"] == speaker_derived.WAIT_SCRUB
    assert wait["decision_keys"] == {NOTES: ["revision:1"]}
    assert not any(c.startswith("purge_revisions") for c in d.calls)
    assert run.counts["derived_scrubbed_document"] == 0


async def test_a_row_whose_sources_were_all_left_out_is_kept(d: DerivedWorld) -> None:
    run = _run(d, selection={NS: {PLANNING: []}})
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    await speaker_derived.step(run)
    assert d.items()[dw.memo_key(m)]["action"] == "keep"
    assert not any(c.startswith(("tombstone", "redact")) for c in d.calls)


async def test_a_row_outside_the_reach_is_counted_and_left(d: DerivedWorld) -> None:
    run = _run(d, reach="scope")
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING], state="outside")
    await speaker_derived.step(run)
    assert d.items()[dw.memo_key(m)]["action"] == "outside"
    assert run.counts["derived_outside_scope"] == 1
    assert run.counts["derived_erased_memory"] == 0
    assert not any(c.startswith(("tombstone", "redact")) for c in d.calls)


async def test_a_decision_with_a_derived_from_edge_counts_once(d: DerivedWorld) -> None:
    run = _run(d)
    decision = sw.decision("ship-friday", PLANNING)
    await run.record([speaker_items.decision_item(decision.key)])
    key = speaker_derived.derived_rows.memory_key_text("memory", decision.key)
    d.memo(decision.key[4], f"Decided: {SHIP}", ns=NS, agent=decision.key[1])
    d.preview_row(key, "memory", NS, [PLANNING])
    await speaker_derived.step(run)
    assert d.items()[key]["action"] == "decision"
    assert run.counts["derived_erased_memory"] == 0
    assert not any(c.startswith("tombstone") for c in d.calls)


async def test_a_replay_applies_the_record_without_judging_again(d: DerivedWorld) -> None:
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    await speaker_derived.step(run)
    restored = d.memo("notes/ship", f"Decided: {SHIP}")  # a restore brought the row back
    replay = sw.run_of(sw.stored(sw.request(preview_id=sw.PREVIEW_ID)), replay=True)
    await speaker_derived.step(replay)
    assert restored.tombstoned and restored.redacted == {0, 1}


async def test_the_census_counts_what_an_erase_left(d: DerivedWorld) -> None:
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    await run.record(
        [
            (
                speaker_derived.ITEM,
                WIKI,
                dw.memo_key(m),
                speaker_items.dumps({"kind": "memory", "action": "erase"}),
            )
        ]
    )
    assert await speaker_derived.residue(run) == {"derived:loom.memory": 2}


def test_the_census_reopens_the_derived_step_for_its_keys() -> None:
    assert census._speaker_reopen({"derived:loom.memory"}) == {"speaker.derived"}
    assert census._speaker_reopen({"derived:loom.chunks"}) == {"speaker.derived"}


async def test_the_receipt_counts_a_released_document_only_where_readable(
    d: DerivedWorld,
) -> None:
    d.wait_rows = [
        {"namespace": WIKI, "source_uri": "a", "scope_type": "speaker_derived", "state": "done"},
        {"namespace": WIKI, "source_uri": "b", "scope_type": "speaker_derived", "state": "waiting"},
        {
            "namespace": "restricted",
            "source_uri": "c",
            "scope_type": "speaker_derived",
            "state": "done",
        },
        {
            "namespace": WIKI,
            "source_uri": "d",
            "scope_type": "speaker_derived_scrub",
            "state": "waiting",
        },
    ]
    fields = await speaker_derived.status_fields(
        sw.ORG, sw.ERASURE_ID, {"derived_erased_document": 2}
    )
    assert fields.erased["document"] == 3
    assert fields.held == [(WIKI, "b")]


def test_the_gate_is_the_comment_only_migration_of_its_number() -> None:
    [path] = (ROOT / "schemas" / "migrations").glob(f"{PERSON_DERIVED_MIGRATION}_*.sql")
    assert path.name == f"{PERSON_DERIVED_MIGRATION}_person_erasure_derived_gate.sql"
    lines = [ln.strip() for ln in path.read_text().splitlines() if ln.strip()]
    assert all(ln.startswith("--") for ln in lines)


async def test_a_confirmation_holding_a_derived_row_waits_for_the_rollout(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []

    async def fleet_at(ch: Any, migration: int) -> bool:
        asked.append(migration)
        return False

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(handlers.ch, "get_client", lambda: None)
    scope = sw.request(preview_id=sw.PREVIEW_ID)
    req = handlers.ErasureRequestInput(
        org=sw.ORG,
        scope_type="speaker",
        scope_value=json.dumps(scope),
        requester="a@example.com",
        preview_sha256="0" * 64,
    )
    # Only a decision listed: no wait.
    d.world.item_store[(sw.PREVIEW_ID, speaker_items.PREVIEW_DERIVED, NS, "k")] = (
        speaker_items.dumps({"kind": "decision"})
    )
    await handlers.require_derived_rollout(req)
    assert asked == []
    # A kept row counts too: the step scrubs its earlier versions.
    d.world.item_store[(sw.PREVIEW_ID, speaker_items.PREVIEW_DERIVED, NS, "m")] = (
        speaker_items.dumps({"kind": "memory", "state": "kept"})
    )
    with pytest.raises(OverloadedError) as e:
        await handlers.require_derived_rollout(req)
    assert e.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert asked == [PERSON_DERIVED_MIGRATION]
