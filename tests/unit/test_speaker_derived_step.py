"""`speaker.derived` over a world in memory (`derived_world`): each judged row is
recorded before any write, an erase ends only the head it was judged on (a write since
is judged again, and one after the erase is no residue), a row still rewritten at every
judgement or a document its purge left waits for a later run without holding back the
rest of the record, and a row whose last judgement asks for no write waits for none, the
cached answers of each namespace where a row was erased or scrubbed are dropped, a held
document is left to its hold with a wait row (erased whole at the release, losing its
quoting revisions when kept, or only those up to the judged one when revised during the
hold, its namespace's cached answers dropped then), a row whose sources were all left
out or sit only behind a mirror line the request leaves is kept (one built from a copy
behind a line it includes is erased), one outside the reach is counted and left, a write
held to a row's key is judged as its next version (deleted when it quotes, the row erased
when it is held to the row's own identity, an erase judged again when a write is held to the
row's own identity since the judgement or a version stands over the tombstone that ends its
head, and none read off the Postgres authority), a decision is counted once, the census
skips held documents and counts an erased one by the removal that took it, the receipts of a
list read their wait rows together, a withheld mirror receipt answers no derived field, and
a confirmation of a preview holding a derived row in any state waits for the rollout, its
record read only then.

A defect these fail on: a purge before its record (a resume loses the count), a write
the erasure never judged tombstoned, redacted or counted as residue, one rewritten row
or one document a purge left that stops every later one, a later run asked for a row
with nothing left to write, cached answers left in a namespace whose rows went, a held
document erased or counted, a wait row with no revisions for a kept one, a decision
counted as a derived memory too, a row outside the reach erased, a held write that quotes
the person left to be admitted after the erasure, a census that counts a held document's
rows or looks for the document as judged rather than as removed (a revision written between
the two never reads clean), a held document's address on a withheld receipt, or a
confirmation accepted while an earlier build runs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.auth import machines
from server.core import naming
from server.core.errors import OverloadedError
from server.erasure.app import handlers, hold_waits, speaker_derived, speaker_saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.scopes import PERSON_DERIVED_MIGRATION
from server.erasure.store import census, derived_rows, speaker_items
from server.erasure.store import hold_waits as waits_store
from server.knowledge.app import document_removals, document_state, speaker_documents
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.removals import Removal
from server.knowledge.store import document_purge
from server.memory.app import derived_erasure
from tests.unit import derived_world as dw
from tests.unit import speaker_world as sw
from tests.unit.derived_world import WIKI, DerivedWorld
from tests.unit.principals import acting_as, principal
from tests.unit.speaker_world import NS, SHIP

PLANNING = "zoom://acme/meetings/planning"
NOTES = "wiki://acme/notes"
LATER = "wiki-later"  # a namespace the record applies after WIKI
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
    assert d.items()[dw.doc_key(NOTES)]["action"] == "erase"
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
    item = d.items()[dw.memo_key(m)]
    assert (item["head"], item["through"]) == (200, 300)
    assert await speaker_derived.residue(run) == {}


async def test_a_write_after_the_erase_is_neither_residue_nor_erased(d: DerivedWorld) -> None:
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    await speaker_derived.step(run)
    m.write("Decided: the export ships soon")  # its writer sets the key again
    assert await speaker_derived.residue(run) == {}
    await speaker_derived.step(run)  # a resume
    assert not m.tombstoned and m.redacted == {0, 1}


def _write_after_judging(monkeypatch: pytest.MonkeyPatch, write: Any) -> None:
    """A writer's write between the judgement and the apply."""
    judge = speaker_derived._judge

    async def judge_then_write(run: speaker_saga.SpeakerRun) -> None:
        await judge(run)
        write()

    monkeypatch.setattr(speaker_derived, "_judge", judge_then_write)


async def test_a_memory_written_after_its_judgement_is_judged_again(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    _write_after_judging(monkeypatch, lambda: m.write("Decided: the export ships soon"))
    await speaker_derived.step(run)
    # The new head quotes nobody: kept, and only the judged version that quoted goes.
    item = d.items()[dw.memo_key(m)]
    assert item["action"] == "scrub" and item["versions"] == [["id-notes/ship", 100]]
    assert not m.tombstoned and m.redacted == {0}
    assert run.counts["derived_erased_memory"] == 0
    assert run.counts["derived_scrubbed_memory"] == 1


async def test_a_quoting_write_after_the_judgement_is_erased_at_its_own_head(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    _write_after_judging(monkeypatch, lambda: m.write(f"Decided again: {SHIP}"))
    await speaker_derived.step(run)
    item = d.items()[dw.memo_key(m)]
    assert (item["action"], item["head"], item["through"]) == ("erase", 200, 300)
    assert m.tombstoned and m.redacted == {0, 1, 2}
    assert await speaker_derived.residue(run) == {}


async def test_a_row_rewritten_at_every_judgement_waits_without_holding_back_the_rest(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run applies every other row of the record, drops their namespaces' cached
    answers, and only then asks for a later run for the row still being rewritten."""
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    later = d.memo("notes/later", f"Decided: {SHIP}", ns=LATER)
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    d.preview_row(dw.memo_key(later), "memory", LATER, [PLANNING])
    tombstone = derived_erasure.tombstone

    async def write_first(org: str, key: Any, *, at: int, trace: str) -> int | None:
        if key == m.key:
            m.write(f"Decided once more: {SHIP}")
        return await tombstone(org, key, at=at, trace=trace)

    monkeypatch.setattr(derived_erasure, "tombstone", write_first)
    with pytest.raises(speaker_saga.SpeakerPurgeIncomplete):
        await speaker_derived.step(run)
    assert not m.tombstoned and not m.redacted
    assert later.tombstoned and later.redacted == {0, 1}
    assert d.dropped == [{LATER}]


async def test_a_row_whose_last_judgement_asks_for_no_write_waits_for_no_later_run(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rewritten at every judgement but the last, before which its key went: nothing is
    left to write, so the step ends rather than asking for another run."""
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    writes = iter([f"Decided once more: {SHIP}", f"Decided again: {SHIP}"])

    async def write_first(org: str, key: Any, *, at: int, trace: str) -> int | None:
        if (value := next(writes, None)) is None:
            del d.memos[m.key]  # the key is purged: nothing stored
        else:
            m.write(value)
        return None

    monkeypatch.setattr(derived_erasure, "tombstone", write_first)
    assert await speaker_derived.step(run) == 0
    assert d.items()[dw.memo_key(m)]["action"] == "gone"


async def test_a_document_its_purge_left_waits_without_holding_back_the_rest(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The purge's back-pressure leaves the document for a later run: the run first
    applies every later row of the record and drops the cached answers of both
    namespaces."""
    run = _run(d)
    d.page(NOTES, f"Summary: {SHIP}")
    later = d.memo("notes/later", f"Decided: {SHIP}", ns=LATER)
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING])
    d.preview_row(dw.memo_key(later), "memory", LATER, [PLANNING])
    erase = speaker_documents.erase_derived

    async def purge_left(org: str, ns: str, revisions: Any, **kw: Any) -> Any:
        res, revised = await erase(org, ns, revisions, **kw)
        res.left = list(res.done)
        return res, revised

    monkeypatch.setattr(speaker_documents, "erase_derived", purge_left)
    with pytest.raises(speaker_saga.SpeakerPurgeIncomplete):
        await speaker_derived.step(run)
    assert later.tombstoned and later.redacted == {0, 1}
    assert d.dropped == [{WIKI, LATER}]


@pytest.mark.parametrize(
    ("texts", "held"),
    [
        ((f"Summary: {SHIP}",), ()),  # erased
        ((f"Summary: {SHIP}", "Summary: soon"), ()),  # kept, a revision scrubbed
        ((f"Summary: {SHIP}",), (7,)),  # held: its release drops them
    ],
)
async def test_a_document_changed_outside_the_scope_drops_its_namespaces_cached_answers(
    d: DerivedWorld, texts: tuple[str, ...], held: tuple[int, ...]
) -> None:
    """The scope names only the meeting's namespace: a summary erased or scrubbed in
    another one takes that namespace's cached answers, which may quote the person."""
    run = _run(d)
    d.page(NOTES, *texts, held=held)
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING])
    await speaker_derived.step(run)
    assert WIKI not in run.scope.namespaces
    if held:
        assert not any(WIKI in dropped for dropped in d.dropped)
    else:
        assert d.dropped == [{WIKI}]


async def test_a_document_revised_after_its_judgement_is_judged_again(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run(d)
    page = d.page(NOTES, f"Summary: {SHIP}")
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING])
    _write_after_judging(monkeypatch, lambda: page.revisions.update({2: "Summary: soon"}))
    await speaker_derived.step(run)
    item = d.items()[dw.doc_key(NOTES)]
    assert item["action"] == "scrub" and item["revisions"] == [1]
    assert d.pages[(WIKI, NOTES)].revisions == {2: "Summary: soon"}
    assert run.counts["derived_erased_document"] == 0


async def test_a_held_document_is_left_with_a_wait_and_not_counted(d: DerivedWorld) -> None:
    run = _run(d)
    d.page(NOTES, f"Summary: {SHIP}", held=(7,))
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING])
    assert await speaker_derived.step(run) == 0
    assert d.items()[dw.doc_key(NOTES)]["held"] is True
    assert not any(c.startswith("erase_document") for c in d.calls)
    [wait] = d.waits
    assert wait["scope_type"] == waits_store.DERIVED_ERASE and wait["docs"] == {NOTES: (7,)}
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
    assert wait["scope_type"] == waits_store.DERIVED_SCRUB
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


@pytest.mark.parametrize("stored", [WIKI, naming.shadow_of(WIKI)])
async def test_a_quoting_write_held_to_a_row_goes_and_has_the_row_erased(
    d: DerivedWorld, stored: str
) -> None:
    """The row quotes nobody now, but a write held to it does: committed at its hold, it
    would be the head the erase ends. The held write that quotes nobody stays held. A row
    in the derived shadow has the writes held to its key under the target judged with it."""
    run = _run(d)
    m = d.memo("notes/ship", "draft", ns=stored)
    d.preview_row(dw.memo_key(m), "memory", stored, [PLANNING])
    d.hold("h1", "notes/ship", f"Decided: {SHIP}")
    d.hold("h2", "notes/ship", "Decided: the export ships soon")
    await speaker_derived.step(run)
    item = d.items()[dw.memo_key(m)]
    assert (item["action"], item["held_writes"], item["held_writes_seen"]) == (
        "erase",
        ["h1"],
        ["h1", "h2"],
    )
    assert d.calls.index("erase_held:h1") < d.calls.index("tombstone:notes/ship")
    assert set(d.held) == {"h2"} and m.tombstoned
    assert run.counts["derived_erased_memory"] == 1


async def test_a_write_held_under_another_identity_is_judged_with_the_rows_at_its_key(
    d: DerivedWorld,
) -> None:
    run = _run(d)
    m = d.memo("notes/ship", "draft")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    d.hold("h1", "notes/ship", f"Decided: {SHIP}", agent="other")
    await speaker_derived.step(run)
    item = d.items()[dw.memo_key(m)]
    assert (item["action"], item["held_writes"], item["held_writes_seen"]) == ("keep", ["h1"], [])
    assert not d.held and not m.tombstoned


@pytest.mark.parametrize("stored", [WIKI, naming.shadow_of(WIKI)])
async def test_a_write_held_to_an_erased_rows_key_since_its_judgement_has_it_judged_again(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}", ns=stored)
    d.preview_row(dw.memo_key(m), "memory", stored, [PLANNING])
    _write_after_judging(monkeypatch, lambda: d.hold("h1", "notes/ship", "Decided: later"))
    await speaker_derived.step(run)
    item = d.items()[dw.memo_key(m)]
    assert (item["action"], item["held_writes"], item["held_writes_seen"]) == ("erase", [], ["h1"])
    assert d.calls.count("tombstone:notes/ship") == 1 and m.tombstoned
    assert set(d.held) == {"h1"}  # it quotes nobody: admitted over the tombstone


async def _authority_heads(org: str, keys: Any) -> dict[Any, derived_erasure.HeadNow]:
    """The world's heads, as the Postgres authority answers them."""
    heads = await derived_rows.memory_heads_at(org, keys)
    return {
        k: derived_erasure.HeadNow(
            h.memory_id, h.version, h.value, h.label_set_id, h.tombstoned, False, ""
        )
        for k, h in heads.items()
    }


@pytest.mark.parametrize("admitted", [False, True])
async def test_a_write_held_before_the_tombstone_s_commit_has_the_row_judged_again(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch, admitted: bool
) -> None:
    """A quoting write held after the erase read the key's held writes, before its
    tombstone's commit, is carried over the tombstone: still held, or admitted over it
    since (the head then, as any write over the tombstone), it has the row judged again,
    as a commit then would have, and so goes."""
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    tombstone = derived_erasure.tombstone

    async def held_first(org: str, key: Any, *, at: int, trace: str) -> int | None:
        if len(m.values) == 1:
            d.hold("h1", "notes/ship", f"Decided again: {SHIP}")
        ended = await tombstone(org, key, at=at, trace=trace)
        if admitted and d.held:
            d.held.clear()
            m.write(f"Decided again: {SHIP}")
        return ended

    monkeypatch.setattr(derived_erasure, "tombstone", held_first)
    monkeypatch.setattr(derived_erasure, "authority_heads", _authority_heads)
    await speaker_derived.step(run)
    item = d.items()[dw.memo_key(m)]
    assert (item["action"], item["head"]) == ("erase", 300 if admitted else 200)
    assert m.tombstoned and not d.held


async def test_a_write_admitted_over_a_tombstone_the_step_did_not_write_has_it_judged_again(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another pass ended the judged head (an expiry, or an earlier run that stopped before
    it recorded its next judgement), and its tombstone's commit carried a quoting write
    held since, admitted over it before the step reads the key: the row is judged again as
    it reads now, and the write goes."""
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    tombstone = derived_erasure.tombstone

    async def ended_before(org: str, key: Any, *, at: int, trace: str) -> int | None:
        if len(m.values) == 1:
            m.values.append(m.values[-1])  # the other pass's tombstone
            m.tombstoned = True
            m.write(f"Decided again: {SHIP}")
        return await tombstone(org, key, at=at, trace=trace)

    monkeypatch.setattr(derived_erasure, "tombstone", ended_before)
    monkeypatch.setattr(derived_erasure, "authority_heads", _authority_heads)
    await speaker_derived.step(run)
    item = d.items()[dw.memo_key(m)]
    assert (item["action"], item["head"]) == ("erase", 300)
    assert m.tombstoned


async def test_a_resume_past_its_own_tombstone_judges_a_write_admitted_since_again(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step failed once its tombstone, which carried a quoting write held since the
    erase read the key, was written, before it recorded anything: the write admitted over
    the tombstone before the resume has the row judged again, and so goes."""
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    tombstone = derived_erasure.tombstone

    async def failed_after(org: str, key: Any, *, at: int, trace: str) -> int | None:
        if len(m.values) > 1:
            return await tombstone(org, key, at=at, trace=trace)
        d.hold("h1", "notes/ship", f"Decided again: {SHIP}")
        await tombstone(org, key, at=at, trace=trace)
        raise RuntimeError("the step stopped after the tombstone's commit")

    monkeypatch.setattr(derived_erasure, "tombstone", failed_after)
    monkeypatch.setattr(derived_erasure, "authority_heads", _authority_heads)
    with pytest.raises(RuntimeError):
        await speaker_derived.step(run)
    d.held.clear()  # admitted over the tombstone
    m.write(f"Decided again: {SHIP}")
    await speaker_derived.step(run)
    item = d.items()[dw.memo_key(m)]
    assert (item["action"], item["head"]) == ("erase", 300)
    assert m.tombstoned


@pytest.mark.parametrize("how", ["committed", "held"])
async def test_a_write_over_a_head_its_writer_deleted_has_it_judged_again(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """A head its writer deleted ends at itself. A quoting write to the row's identity made
    after the step read the held writes, before it read the head, has the row judged
    again, whether held or committed, and so goes."""
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    m.values.append(m.values[-1])  # its writer's delete, carrying the text
    m.tombstoned = True
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    tombstone = derived_erasure.tombstone
    written: list[bool] = []

    async def written_first(org: str, key: Any, *, at: int, trace: str) -> int | None:
        if not written:
            written.append(True)
            if how == "held":
                d.hold("h1", "notes/ship", f"Decided again: {SHIP}")
            else:
                m.write(f"Decided again: {SHIP}")
        return await tombstone(org, key, at=at, trace=trace)

    monkeypatch.setattr(derived_erasure, "tombstone", written_first)
    monkeypatch.setattr(derived_erasure, "authority_heads", _authority_heads)
    await speaker_derived.step(run)
    item = d.items()[dw.memo_key(m)]
    assert item["action"] == "erase"
    assert not d.held and m.tombstoned


async def test_a_write_held_under_another_identity_leaves_the_erase_as_judged(
    d: DerivedWorld,
) -> None:
    """Only a write held to the row's own identity would have superseded its head: one held
    under another identity that quotes nobody stays held and the row is erased once."""
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    d.hold("h1", "notes/ship", "Decided: later", agent="other")
    await speaker_derived.step(run)
    item = d.items()[dw.memo_key(m)]
    assert (item["action"], item["held_writes"], item["held_writes_seen"]) == ("erase", [], [])
    assert d.calls.count("tombstone:notes/ship") == 1 and m.tombstoned
    assert set(d.held) == {"h1"}


async def test_a_held_write_off_the_reach_or_its_erased_sources_is_left(d: DerivedWorld) -> None:
    run = _run(d, reach="scope")
    m = d.memo("notes/ship", "draft")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING], state="outside")
    d.hold("h1", "notes/ship", f"Decided: {SHIP}")
    await speaker_derived.step(run)
    assert "held_writes" not in d.items()[dw.memo_key(m)] and set(d.held) == {"h1"}


async def test_no_held_write_is_read_or_deleted_off_the_postgres_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_read(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("read Postgres")

    monkeypatch.setattr(derived_erasure.pg, "enabled", lambda: False)
    monkeypatch.setattr(derived_erasure.pg_held, "held_values", no_read)
    monkeypatch.setattr(derived_erasure.pg_held, "erase", no_read)
    assert await derived_erasure.held_writes("o", "n", ["k"]) == []
    assert await derived_erasure.held_since("o", ("n", "a", "-", "-", "k"), ()) is False
    monkeypatch.setattr(derived_erasure.memory_repo, "memory_rows_by_identity_keys", no_read)
    assert await derived_erasure.moved_past("o", ("n", "a", "-", "-", "k"), (), 1) is False
    assert await derived_erasure.erase_held("o", ["h1"]) == 0


async def test_a_write_admitted_between_the_two_reads_is_the_head_at_the_second(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`moved_past` reads the held writes before the head: a write admitted as the first
    read runs is no longer held, but it is the head when the second reads it."""
    key = ("n", "a", "-", "-", "k")
    head = 200

    async def held_writes(org: str, namespace: str, keys: Any) -> list[Any]:
        nonlocal head
        head = 300  # admitted over the tombstone at 200
        return []

    async def authority_heads(org: str, keys: Any) -> dict[Any, derived_erasure.HeadNow]:
        return {key: derived_erasure.HeadNow("m", head, "{}", 0, False, False, "")}

    monkeypatch.setattr(derived_erasure, "held_writes", held_writes)
    monkeypatch.setattr(derived_erasure, "authority_heads", authority_heads)
    assert await derived_erasure.moved_past("o", key, (), 200)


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
                speaker_items.dumps({"kind": "memory", "action": "erase", "head": 100}),
            )
        ]
    )
    # Its judged head still holds its text, and is still the live head.
    assert await speaker_derived.residue(run) == {"derived:loom.memory": 2}


def test_the_census_reopens_the_derived_step_for_its_keys() -> None:
    assert census._speaker_reopen({"derived:loom.memory"}) == {"speaker.derived"}
    assert census._speaker_reopen({"derived:loom.chunks"}) == {"speaker.derived"}


def _wait(
    ns: str,
    uri: str,
    scope_type: str,
    state: str,
    erasure_id: str = sw.ERASURE_ID,
    keys: tuple[str, ...] = (),
) -> Any:
    return {
        "erasure_id": erasure_id,
        "namespace": ns,
        "source_uri": uri,
        "scope_type": scope_type,
        "state": state,
        "decision_keys": list(keys),
    }


async def test_the_receipt_counts_a_released_document_only_where_readable(
    d: DerivedWorld,
) -> None:
    other = "00000000-0000-0000-0000-0000000000e2"
    d.wait_rows = [
        _wait(WIKI, "a", "speaker_derived", "done"),
        _wait(WIKI, "b", "speaker_derived", "waiting"),
        _wait("restricted", "c", "speaker_derived", "done"),
        _wait(WIKI, "d", "speaker_derived_scrub", "waiting"),
        _wait(WIKI, "e", "speaker_derived", "done", other),
        # Revised during its hold: the release kept it.
        _wait(WIKI, "f", "speaker_derived", "done", keys=("revision:1", speaker_derived.KEPT_KEY)),
    ]
    counts = {sw.ERASURE_ID: {"derived_erased_document": 2}, other: {}}
    fields = await speaker_derived.status_fields(sw.ORG, counts, named=True)
    assert fields[sw.ERASURE_ID].erased["document"] == 3
    assert fields[sw.ERASURE_ID].held == [(WIKI, "b")]
    assert fields[sw.ERASURE_ID].held_total == 1
    # Each erasure of a list is answered its own wait rows, counted in one statement.
    assert fields[other].erased["document"] == 1 and fields[other].held == []
    # A list counts the held documents and names none.
    counted = await speaker_derived.status_fields(sw.ORG, counts)
    assert counted[sw.ERASURE_ID].held == [] and counted[sw.ERASURE_ID].held_total == 1
    assert counted[sw.ERASURE_ID].erased == fields[sw.ERASURE_ID].erased


async def test_the_receipt_names_the_first_held_documents_and_counts_every_one(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the receipt names every held document of a hold over many, or names
    some without counting the rest."""
    monkeypatch.setattr(speaker_derived, "LISTED_MAX", 2)
    d.wait_rows = [_wait(WIKI, uri, "speaker_derived", "waiting") for uri in ("c", "a", "b")]
    fields = await speaker_derived.status_fields(sw.ORG, {sw.ERASURE_ID: {}}, named=True)
    assert fields[sw.ERASURE_ID].held == [(WIKI, "a"), (WIKI, "b")]
    assert fields[sw.ERASURE_ID].held_total == 3


async def test_a_held_document_the_reader_cannot_read_answers_the_same_across_its_release(
    d: DerivedWorld,
) -> None:
    """A reader who does not administer the document's namespace gets the same receipt
    while it waits and once its release erased it: nothing that tells the two apart."""
    d.wait_rows = [_wait("restricted", "c", "speaker_derived", "waiting", keys=("revision:1",))]
    before = await speaker_derived.status_fields(sw.ORG, {sw.ERASURE_ID: {}}, named=True)
    d.wait_rows = [{**d.wait_rows[0], "state": "done"}]
    after = await speaker_derived.status_fields(sw.ORG, {sw.ERASURE_ID: {}}, named=True)
    assert before == after
    assert after[sw.ERASURE_ID].held == [] and after[sw.ERASURE_ID].erased["document"] == 0


def test_the_gate_is_the_comment_only_migration_of_its_number() -> None:
    [path] = (ROOT / "schemas" / "migrations").glob(f"{PERSON_DERIVED_MIGRATION}_*.sql")
    assert path.name == f"{PERSON_DERIVED_MIGRATION}_person_erasure_derived_gate.sql"
    lines = [ln.strip() for ln in path.read_text().splitlines() if ln.strip()]
    assert all(ln.startswith("--") for ln in lines)


async def test_a_confirmation_holding_a_derived_row_waits_for_the_rollout(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []
    at = False

    async def fleet_at(ch: Any, migration: int) -> bool:
        asked.append(migration)
        return at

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
    assert asked == [PERSON_DERIVED_MIGRATION]
    # A kept row counts too: the step scrubs its earlier versions.
    d.world.item_store[(sw.PREVIEW_ID, speaker_items.PREVIEW_DERIVED, NS, "m")] = (
        speaker_items.dumps({"kind": "memory", "state": "kept"})
    )
    with pytest.raises(OverloadedError) as e:
        await handlers.require_derived_rollout(req)
    assert e.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert d.calls.count("preview_holds") == 2
    # Once the fleet runs the step, the preview record is not read.
    at = True
    await handlers.require_derived_rollout(req)
    assert d.calls.count("preview_holds") == 2


async def test_the_census_reads_the_document_the_erasures_own_removal_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The census counts the rows of the doc_id this erasure's privacy record names, the
    head its removal took. One another pass removed first is counted by that pass's
    record, and an address with no record counts as left only while a head is stored
    there."""

    def removal(pass_id: str, doc_id: str) -> Removal:
        return Removal(
            removal_id=f"r-{pass_id}",
            kind="privacy",
            cause="erasure",
            state="purged",
            source_name="",
            item_type="",
            item_time=None,
            hold_ids=(),
            pass_id=pass_id,
            doc_id=doc_id,
            changed_at=sw.WHEN,
        )

    records = {
        # Newest first: an earlier removal of another pass, under this erasure's.
        NOTES: [removal(sw.ERASURE_ID, "doc-removed"), removal("other-pass", "doc-older")],
        "wiki://acme/other": [removal("other-pass", "doc-other")],
    }
    stored = {"wiki://acme/live"}
    asked: dict[str, Any] = {}

    async def removed_records_of(org: str, ns: str, uris: Any) -> dict[str, Any]:
        return {u: records[u] for u in uris if u in records}

    async def head_facts(org: str, ns: str, uris: Any) -> dict[str, Any]:
        return {u: object() for u in uris if u in stored}

    async def residue(org: str, ns: str, uris: Any, **kw: Any) -> dict[str, int]:
        asked.update(kw["removed_doc_ids"])
        return {}

    monkeypatch.setattr(document_removals, "removed_records_of", removed_records_of)
    monkeypatch.setattr(document_purge, "residue", residue)
    monkeypatch.setattr(document_state, "head_facts", head_facts)
    uris = [NOTES, "wiki://acme/other", "wiki://acme/gone", "wiki://acme/live"]
    left = await speaker_documents.derived_residue(sw.ORG, WIKI, uris, erasure_id=sw.ERASURE_ID)
    assert asked == {NOTES: {"doc-removed"}, "wiki://acme/other": {"doc-other"}}
    assert left == {"loom.documents": 1}


async def test_a_document_revised_during_its_hold_loses_only_what_was_judged(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The release cannot judge the newer text: it deletes the revisions up to the judged
    one, keeps the document and marks its wait row, which the receipt then counts
    nowhere."""
    d.page(NOTES, f"Summary: {SHIP}", f"Summary again: {SHIP}", "Summary: soon")
    noted: list[list[str]] = []

    async def note_decision_keys(row: dict[str, Any], keys: Any) -> None:
        noted.append(list(keys))
        row["decision_keys"] = sorted({*row["decision_keys"], *keys})

    monkeypatch.setattr(hold_waits, "note_decision_keys", note_decision_keys)
    row = _wait(WIKI, NOTES, "speaker_derived", "waiting", keys=("revision:2",))
    await speaker_derived.release_erase(sw.ORG, WIKI, [NOTES], erasure_id=sw.ERASURE_ID, rows=[row])
    assert d.pages[(WIKI, NOTES)].revisions == {3: "Summary: soon"}
    assert f"purge_revisions:{NOTES}@[1, 2]" in d.calls
    assert noted == [[speaker_derived.KEPT_KEY]]
    assert d.dropped == [{WIKI}]
    d.wait_rows = [{**row, "state": "done"}]
    fields = await speaker_derived.status_fields(sw.ORG, {sw.ERASURE_ID: {}})
    assert fields[sw.ERASURE_ID].erased["document"] == 0


async def test_a_held_document_unchanged_at_its_release_is_erased(d: DerivedWorld) -> None:
    d.page(NOTES, f"Summary: {SHIP}")
    row = _wait(WIKI, NOTES, "speaker_derived", "waiting", keys=("revision:1",))
    await speaker_derived.release_erase(sw.ORG, WIKI, [NOTES], erasure_id=sw.ERASURE_ID, rows=[row])
    assert (WIKI, NOTES) not in d.pages
    assert row["decision_keys"] == ["revision:1"]
    assert d.dropped == [{WIKI}]


async def test_a_kept_held_document_loses_its_named_revisions_at_its_release(
    d: DerivedWorld,
) -> None:
    """The purge asks for the vector purge itself: a rebuild of the release's own would
    count the kept head's vectors and keep the row waiting."""
    d.page(NOTES, f"Summary: {SHIP}", "Summary: soon")
    row = _wait(WIKI, NOTES, "speaker_derived_scrub", "waiting", keys=("revision:1",))
    due: set[str] = set()
    token = hold_waits._INDEX_DUE.set(due)  # as `run_released` calls it
    try:
        await speaker_derived.release_scrub(
            sw.ORG, WIKI, [NOTES], erasure_id=sw.ERASURE_ID, rows=[row]
        )
    finally:
        hold_waits._INDEX_DUE.reset(token)
    assert d.pages[(WIKI, NOTES)].revisions == {2: "Summary: soon"}
    assert d.dropped == [{WIKI}]
    assert due == set()


def _serve_status(monkeypatch: pytest.MonkeyPatch, **fields: Any) -> dict[str, Any]:
    """The ledger row `erasure.status` reads, a speaker saga's, its caller admitted."""
    row: dict[str, Any] = {
        "id": sw.ERASURE_ID,
        "org": sw.ORG,
        "scope_type": "speaker",
        "scope_value": json.dumps(sw.request(preview_id=sw.PREVIEW_ID)),
        "requester": "ops",
        "status": "completed",
        "current_step": 9,
        "failure_reason": "",
        "requested_at": sw.WHEN,
        "completed_at": sw.WHEN,
        "detail": json.dumps({"counts": {"derived_erased_document": 1}}),
        "steps_completed": ["speaker.decisions"],
        **fields,
    }

    async def fetch(*_: Any, **__: Any) -> dict[str, Any]:
        return row

    async def allowed(*_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(handlers.erasure_ledger, "fetch_request_status", fetch)
    monkeypatch.setattr(handlers, "_authorize_status_read", allowed)
    return row


async def test_a_receipt_answers_derived_fields_only_once_its_saga_ran_the_step(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A saga a build before the step ran, or one that has not reached it, answers no
    derived field, not a zero it never judged."""
    from server.erasure.api.erasure import ErasureStatusInput

    row = _serve_status(monkeypatch)
    status = ErasureStatusInput(erasure_id=sw.ERASURE_ID)
    out = await handlers.handle_erasure_status(status)
    assert out.derived_erased is None and out.derived_line is None
    row["steps_completed"] = ["speaker.decisions", speaker_derived.STEP]
    out = await handlers.handle_erasure_status(status)
    assert out.derived_erased == {"document": 1, "memory": 0, "shadow": 0}
    assert out.derived_line == handlers.DERIVED_LINE


async def test_a_withheld_mirror_receipt_answers_no_derived_field(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mirror-marked speaker receipt read by a namespace admin is withheld whole, as
    `erasure.list` withholds the same row: no derived count and no held document."""
    from server.erasure.api.erasure import ErasureStatusInput

    _serve_status(monkeypatch, steps_completed=[speaker_derived.STEP], mirror_marked=1)
    d.wait_rows = [_wait(WIKI, NOTES, "speaker_derived", "waiting", keys=("revision:1",))]
    status = ErasureStatusInput(erasure_id=sw.ERASURE_ID)
    with acting_as(principal("admin", org=sw.ORG, namespaces=(NS, WIKI))):
        out = await handlers.handle_erasure_status(status)
    assert out.found and out.documents_rewritten == 0
    withheld = (
        "derived_erased",
        "derived_scrubbed",
        "derived_outside_scope",
        "held_derived",
        "held_derived_total",
    )
    for name in (*withheld, "held_sentence", "derived_line"):
        assert getattr(out, name) is None, name


async def test_a_list_answers_derived_counts_only_for_sagas_that_ran_the_step(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.erasure.api.erasure import ErasureListInput

    def saga_row(erasure_id: str, steps: list[str]) -> dict[str, Any]:
        return {
            "id": erasure_id,
            "scope_type": "speaker",
            "scope_value": "",
            "speaker_namespaces": [NS],
            "requester": "ops",
            "status": "completed",
            "requested_at": sw.WHEN,
            "completed_at": sw.WHEN,
            "speaker_counts": {"derived_erased_memory": 2},
            "steps_completed": steps,
        }

    earlier = "00000000-0000-0000-0000-0000000000e3"
    mirror = "00000000-0000-0000-0000-0000000000e4"
    rows = [
        saga_row(sw.ERASURE_ID, [speaker_derived.STEP]),
        saga_row(earlier, []),
        # Withheld from a reader who is not a platform admin, as `erasure.status` does.
        {**saga_row(mirror, [speaker_derived.STEP]), "mirror_marked": 1},
    ]

    async def list_scope(org: str) -> tuple[str, dict[str, Any]]:
        return "", {}

    async def list_requests(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return rows

    async def hold_fields(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(handlers, "_list_scope", list_scope)
    monkeypatch.setattr(handlers.erasure_ledger, "list_requests", list_requests)
    monkeypatch.setattr(handlers, "_hold_fields", hold_fields)
    with acting_as(principal("admin", org=sw.ORG, namespaces=(NS,))):
        out = await handlers.handle_erasure_list(ErasureListInput(org=sw.ORG))
    derived = {r.erasure_id: r.derived_erased for r in out.rows}
    assert derived == {
        sw.ERASURE_ID: {"document": 0, "memory": 2, "shadow": 0},
        earlier: None,
        mirror: None,
    }


# ============================================================
# Per-item rows: stored in a mirror, or with a label that carries items
# ============================================================

MIRROR = "acl-0123456789abcdef01234567"


async def test_a_per_item_row_is_erased_and_counted_on_its_line_alone(d: DerivedWorld) -> None:
    """The requester's lists may not admit it: purging shows nothing, so it is erased as
    any row in reach, and counted on its mirror line, in no other figure."""
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING], state="per_item", line=MIRROR)
    assert await speaker_derived.step(run) == 0
    item = d.items()[dw.memo_key(m)]
    assert (item["action"], item["per_item"], item["line"]) == ("erase", True, MIRROR)
    assert m.tombstoned
    assert run.counts[f"mirror_derived:{MIRROR}"] == 1
    assert run.counts["derived_erased_memory"] == 0
    # Its namespace is no namespace the receipt names as reached.
    assert WIKI not in run.detail.get("reached", [])
    assert speaker_derived.line_counts(run.counts) == {MIRROR: 1}


async def test_a_per_item_row_with_no_line_is_counted_nowhere(d: DerivedWorld) -> None:
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING], state="per_item", line="")
    await speaker_derived.step(run)
    assert d.items()[dw.memo_key(m)]["action"] == "erase" and m.tombstoned
    assert speaker_derived.line_counts(run.counts) == {}
    assert run.counts["derived_erased_memory"] == 0


async def test_a_row_in_a_mirror_an_earlier_build_recorded_with_no_flag_is_per_item(
    d: DerivedWorld,
) -> None:
    """A preview of a build before the per-item flag records a row stored in a mirror with
    none: it is per-item whatever its flag, so it is erased and counted in no figure."""
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}", ns=MIRROR)
    d.preview_row(dw.memo_key(m), "memory", MIRROR, [PLANNING])
    await speaker_derived.step(run)
    item = d.items()[dw.memo_key(m)]
    assert (item["action"], item["per_item"], item["line"]) == ("erase", True, "")
    assert m.tombstoned and run.counts["derived_erased_memory"] == 0
    assert speaker_derived.line_counts(run.counts) == {}


async def test_a_per_item_row_outside_the_reach_is_recorded_per_item(d: DerivedWorld) -> None:
    """It is left and recorded so a later confirmation judges it, marked per-item so no
    later preview lists or counts it, and counted on its line alone."""
    run = _run(d, reach="scope")
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING], state="per_item", line=MIRROR)
    await speaker_derived.step(run)
    assert d.items()[dw.memo_key(m)]["action"] == "outside"
    [left] = d.world.outside.values()
    assert left.per_item and left.row_key == dw.memo_key(m)
    assert run.counts["derived_outside_scope"] == 0
    assert run.counts[f"mirror_derived:{MIRROR}"] == 1
    assert not m.tombstoned


async def test_a_per_item_row_left_outside_is_judged_per_item_by_a_later_confirmation(
    d: DerivedWorld,
) -> None:
    first = _run(d, reach="scope")
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING], state="per_item", line=MIRROR)
    await speaker_derived.step(first)
    assert not m.tombstoned
    [left] = d.world.outside.values()
    assert (left.per_item, left.mirror_line) == (True, MIRROR)
    # A later org-wide confirmation whose record holds no row of it judges the row left,
    # still per-item and on the line it was recorded with.
    gone = {"derived", "outside", speaker_items.PREVIEW_DERIVED}
    for key in [k for k in d.world.item_store if k[0] == sw.ERASURE_ID and k[1] in gone]:
        del d.world.item_store[key]
    run = sw.run_of(sw.stored(sw.request(preview_id=sw.PREVIEW_ID), reach="org"))
    await speaker_derived.step(run)
    item = d.items()[dw.memo_key(m)]
    assert (item["action"], item["per_item"], item["line"]) == ("erase", True, MIRROR)
    assert m.tombstoned and run.counts["derived_erased_memory"] == 0
    assert speaker_derived.line_counts(run.counts) == {MIRROR: 1}


COPY = "drive://acme/planning-copy"  # one of the person's items behind the mirror line


def _copy_recorded(d: DerivedWorld, words: str, *, stored: bool = False) -> None:
    """The copy as the saga holds it: the run row of the person's `words` there, which
    `speaker.suppress` copies from the preview record of a mirror its request includes
    (never the copy's `preview_doc` row, so the mirror keeps no selection). With `stored`,
    no run row: the copy as stored now holds the words instead."""
    if stored:
        d.world.add(sw.meeting(COPY, [("Ana Ruiz", words)], ns=MIRROR))
        return
    runs = {"runs": sorted(sm.text_run_hashes(sw.ORG, [words]))}
    key = (sw.ERASURE_ID, speaker_items.PREVIEW_RUNS, MIRROR, COPY)
    d.world.item_store[key] = speaker_items.dumps(runs)


@pytest.mark.parametrize("stored", [False, True])
async def test_a_row_built_from_a_copy_behind_an_included_line_is_erased(
    d: DerivedWorld, stored: bool
) -> None:
    """A confirmation that includes the line erases the person's copies behind it: a row
    whose only source is one, quoting the person's words there as the preview recorded
    them or as the copy reads now, is erased as any row built from an erased item, and
    counted on the line alone."""
    run = _run(d, mirrors={MIRROR: "include"})
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    _copy_recorded(d, SHIP, stored=stored)
    d.preview_row(dw.memo_key(m), "memory", WIKI, [(MIRROR, COPY)], state="per_item", line=MIRROR)
    await speaker_derived.step(run)
    item = d.items()[dw.memo_key(m)]
    assert (item["action"], item["per_item"], item["line"]) == ("erase", True, MIRROR)
    assert item["sources"] == [[MIRROR, COPY]]
    assert m.tombstoned and speaker_derived.line_counts(run.counts) == {MIRROR: 1}
    assert run.counts["derived_erased_memory"] == 0


@pytest.mark.parametrize("mirrors", [None, {MIRROR: "leave"}])
async def test_a_row_whose_sources_sit_only_behind_a_left_line_is_kept(
    d: DerivedWorld, mirrors: dict[str, str] | None
) -> None:
    """The copies a person erasure leaves with their line, unnamed or left, are no source
    it erases, even with the person's words recorded in them: a row built only from them
    is kept, and counted nowhere."""
    run = _run(d, mirrors=mirrors)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    _copy_recorded(d, SHIP)
    _copy_recorded(d, SHIP, stored=True)
    d.preview_row(dw.memo_key(m), "memory", WIKI, [(MIRROR, COPY)], state="per_item", line=MIRROR)
    await speaker_derived.step(run)
    item = d.items()[dw.memo_key(m)]
    assert (item["action"], item["per_item"], item["line"]) == ("keep", True, MIRROR)
    assert not m.tombstoned and speaker_derived.line_counts(run.counts) == {}
    assert not any(c.startswith(("tombstone", "redact")) for c in d.calls)


@pytest.mark.parametrize(("choice", "action"), [("leave", "keep"), ("include", "erase")])
async def test_a_row_is_judged_against_the_sources_its_confirmation_erases(
    d: DerivedWorld, choice: str, action: str
) -> None:
    """The words it quotes are recorded only in the copy behind the mirror line: the listed
    meeting it also names does not hold them, so it is kept when the request leaves the
    line, and erased when it includes it."""
    run = _run(d, mirrors={MIRROR: choice})
    words = "The launch moves to the second week of March."
    m = d.memo("notes/launch", f"Decided: {words}")
    _copy_recorded(d, words)
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING, (MIRROR, COPY)])
    await speaker_derived.step(run)
    assert d.items()[dw.memo_key(m)]["action"] == action
    assert m.tombstoned is (action == "erase")


@pytest.mark.parametrize("include_naming", [False, True])
async def test_a_row_built_from_a_copy_naming_the_person_by_a_name_alone_is_kept(
    d: DerivedWorld, include_naming: bool
) -> None:
    """A copy behind an included line whose turn map names the person by a name alone
    holds a namesake's words as far as the erasure knows: the preview records no run of
    them, and the copy as stored now gives none, so it is no source the request erases and
    a row quoting them is kept, even one that names the person with
    `include_naming_decisions` (a record an earlier build wrote lists such a copy among a
    row's sources)."""
    run = _run(d, mirrors={MIRROR: "include"}, names=["Ana Ruiz"], include_naming=include_naming)
    unmapped = Participant("Ana Ruiz", "", "")
    d.world.add(sw.meeting(COPY, [("Ana Ruiz", SHIP)], (unmapped, sw.BEN), ns=MIRROR))
    m = d.memo("notes/ship", f"Ana Ruiz decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [(MIRROR, COPY)], state="per_item", line=MIRROR)
    await speaker_derived.step(run)
    assert d.items()[dw.memo_key(m)]["action"] == "keep" and not m.tombstoned


async def test_a_mirror_past_a_search_bound_is_no_source_a_confirmation_erases(
    d: DerivedWorld,
) -> None:
    """A document linked past a search's bound records the mirror with no address among
    its sources (`speaker_derived._past_bound`), which stands for no copy the request
    erases, even behind a line it includes: a document with that source alone is kept
    though it names the person, one with a listed item too is judged on that item alone,
    and no copy is read at the empty address."""
    run = _run(d, mirrors={MIRROR: "include"}, names=["Ana Ruiz"], include_naming=True)
    named = "wiki://acme/owner"
    d.page(named, "Ana Ruiz owns the launch checklist")
    d.page(NOTES, f"Summary: {SHIP}")
    past = (MIRROR, "")
    for uri, sources in ((named, [past]), (NOTES, [PLANNING, past])):
        d.preview_row(dw.doc_key(uri), "document", WIKI, sources, state="per_item", line=MIRROR)
    await speaker_derived.step(run)
    items = d.items()
    assert (items[dw.doc_key(named)]["action"], items[dw.doc_key(NOTES)]["action"]) == (
        "keep",
        "erase",
    )
    assert f"erase_document:{named}" not in d.calls
    assert ("current", "") not in d.world.loads


async def _held_per_item(d: DerivedWorld, line: str) -> tuple[Any, ...]:
    """A per-item document on hold with its mirror line `line`: the step's line counts, its
    wait row's keys, and the receipt's fields while it waits, once its release erased it,
    and once a release kept it, revised during the hold."""
    run = _run(d)
    d.page(NOTES, f"Summary: {SHIP}", held=(7,))
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING], state="per_item", line=line)
    await speaker_derived.step(run)
    [wait] = d.waits
    keys = tuple(wait["decision_keys"][NOTES])
    d.wait_rows = [_wait(WIKI, NOTES, "speaker_derived", "waiting", keys=keys)]
    counts = {sw.ERASURE_ID: run.counts}
    waiting = await speaker_derived.status_fields(sw.ORG, counts, named=True)
    d.wait_rows = [{**d.wait_rows[0], "state": "done"}]
    released = await speaker_derived.status_fields(sw.ORG, counts, named=True)
    d.wait_rows = [{**d.wait_rows[0], "decision_keys": [*keys, speaker_derived.KEPT_KEY]}]
    kept = await speaker_derived.status_fields(sw.ORG, counts, named=True)
    lines = speaker_derived.line_counts(run.counts)
    return lines, keys, *(f[sw.ERASURE_ID] for f in (waiting, released, kept))


async def test_a_held_per_item_document_is_neither_named_nor_counted_on_the_receipt(
    d: DerivedWorld,
) -> None:
    lines, keys, waiting, released, kept = await _held_per_item(d, "")
    assert lines == {} and keys == ("revision:1", speaker_derived.PER_ITEM_KEY)
    assert waiting == released == kept
    assert released.held == [] and released.erased["document"] == 0 and released.lines == {}


async def test_a_held_per_item_document_counts_on_its_line_only_once_released(
    d: DerivedWorld,
) -> None:
    """As an ordinary held document counts only at its release, and never once its writer
    revised it during the hold, so does its mirror line's figure."""
    lines, keys, waiting, released, kept = await _held_per_item(d, MIRROR)
    assert lines == {} and keys == ("revision:1", f"{speaker_derived.PER_ITEM_KEY}{MIRROR}")
    assert (waiting.lines, released.lines, kept.lines) == ({}, {MIRROR: 1}, {})
    for fields in (waiting, released, kept):
        assert fields.held == [] and fields.erased["document"] == 0


async def test_a_confirmation_holding_a_per_item_row_waits_for_the_rollout(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.erasure.domain.per_item_rows import PERSON_PER_ITEM_MIGRATION

    asked: list[int] = []
    at = False

    async def fleet_at(ch: Any, migration: int) -> bool:
        asked.append(migration)
        return at

    def request(mirrors: dict[str, str] | None = None) -> handlers.ErasureRequestInput:
        return handlers.ErasureRequestInput(
            org=sw.ORG,
            scope_type="speaker",
            scope_value=json.dumps(sw.request(preview_id=sw.PREVIEW_ID, mirrors=mirrors)),
            requester="a@example.com",
            preview_sha256="0" * 64,
        )

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(handlers.ch, "get_client", lambda: None)
    req = request({MIRROR: "include"})
    record = d.world.item_store
    # A derived row that is not per-item: no wait here.
    record[(sw.PREVIEW_ID, speaker_items.PREVIEW_DERIVED, NS, "m")] = speaker_items.dumps(
        {"kind": "memory", "state": "listed"}
    )
    await handlers.require_per_item_rollout(req)
    assert asked == [PERSON_PER_ITEM_MIGRATION]
    # A hidden per-item row in any state waits, nothing erased.
    record[(sw.PREVIEW_ID, speaker_items.PREVIEW_DERIVED, NS, "s")] = speaker_items.dumps(
        {"kind": "shadow", "state": "kept", "per_item": True, "line": ""}
    )
    with pytest.raises(OverloadedError) as e:
        await handlers.require_per_item_rollout(req)
    assert e.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert d.calls.count("preview_holds") == 2
    assert d.calls.count("preview_holds_copies") == 1
    # A copy of the person's behind a line the request includes waits too, which a build
    # before it takes as no source of the rows built from it. One behind a line the
    # request leaves, or does not name, is no source on either build: no read of copies.
    del record[(sw.PREVIEW_ID, speaker_items.PREVIEW_DERIVED, NS, "s")]
    await handlers.require_per_item_rollout(req)
    record[(sw.PREVIEW_ID, speaker_items.PREVIEW_DOC, MIRROR, COPY)] = speaker_items.dumps(
        {"state": speaker_items.MIRROR_STATE}
    )
    for left in (request({MIRROR: "leave"}), request()):
        await handlers.require_per_item_rollout(left)
    assert d.calls.count("preview_holds_copies") == 2
    with pytest.raises(OverloadedError):
        await handlers.require_per_item_rollout(req)
    assert d.calls.count("preview_holds_copies") == 3
    # Once the fleet tells per-item rows apart, the record is not read.
    at = True
    await handlers.require_per_item_rollout(req)
    assert (d.calls.count("preview_holds"), d.calls.count("preview_holds_copies")) == (6, 3)


async def test_a_receipts_mirror_lines_reach_a_platform_admin_alone(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org admin, a namespace admin and a viewer read the same receipt whether or not
    the erasure counted rows behind a mirror; a platform admin reads each line's count, the
    request's lines and a `leave` line for a mirror it did not name."""
    from server.erasure.api.erasure import ErasureStatusInput

    named = "acl-fedcba9876543210fedcba98"
    counts = {"derived_erased_memory": 1, f"mirror_derived:{MIRROR}": 3}
    row = _serve_status(
        monkeypatch,
        scope_value=json.dumps(sw.request(preview_id=sw.PREVIEW_ID, mirrors={named: "include"})),
        steps_completed=[speaker_derived.STEP],
        detail=json.dumps({"counts": counts}),
    )
    status = ErasureStatusInput(erasure_id=sw.ERASURE_ID)
    readers = [
        principal("org_admin", org=sw.ORG, namespaces=("*",)),
        principal("admin", org=sw.ORG, namespaces=(NS,)),
        principal("viewer", org=sw.ORG, namespaces=(NS,)),
    ]
    for reader in readers:
        with acting_as(reader):
            hidden = (await handlers.handle_erasure_status(status)).model_dump()
        row["detail"] = json.dumps({"counts": {"derived_erased_memory": 1}})
        with acting_as(reader):
            none = (await handlers.handle_erasure_status(status)).model_dump()
        row["detail"] = json.dumps({"counts": counts})
        assert hidden == none
        assert hidden["mirror_lines"] == [
            {"code": named, "choice": "include", "count": None, "derived": None}
        ]
        assert hidden["derived_erased"] == {"document": 0, "memory": 1, "shadow": 0}
    with acting_as(principal("platform_admin", org=sw.ORG, namespaces=("*",))):
        out = await handlers.handle_erasure_status(status)
    assert [(m.code, m.choice, m.derived) for m in out.mirror_lines or []] == [
        (MIRROR, "leave", 3),
        (named, "include", 0),
    ]
    assert out.derived_erased == {"document": 0, "memory": 1, "shadow": 0}


async def test_a_list_answers_mirror_lines_to_a_platform_admin_alone(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.erasure.api.erasure import ErasureListInput

    row = {
        "id": sw.ERASURE_ID,
        "scope_type": "speaker",
        "scope_value": json.dumps(
            {
                "v": "speaker:fence",
                "namespaces": [NS],
                "decisions_reach": "scope",
                "mirrors": {MIRROR: "include"},
            }
        ),
        "speaker_namespaces": [NS],
        "requester": "ops",
        "status": "completed",
        "requested_at": sw.WHEN,
        "completed_at": sw.WHEN,
        "speaker_counts": {f"mirror_derived:{MIRROR}": 2},
        "steps_completed": [speaker_derived.STEP],
    }

    async def list_scope(org: str) -> tuple[str, dict[str, Any]]:
        return "", {}

    async def list_requests(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [row]

    async def hold_fields(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(handlers, "_list_scope", list_scope)
    monkeypatch.setattr(handlers.erasure_ledger, "list_requests", list_requests)
    monkeypatch.setattr(handlers, "_hold_fields", hold_fields)
    with acting_as(principal("admin", org=sw.ORG, namespaces=(NS,))):
        [listed] = (await handlers.handle_erasure_list(ErasureListInput(org=sw.ORG))).rows
    assert listed.mirror_lines is None
    assert listed.derived_erased == {"document": 0, "memory": 0, "shadow": 0}
    with acting_as(principal("platform_admin", org=sw.ORG, namespaces=("*",))):
        [listed] = (await handlers.handle_erasure_list(ErasureListInput(org=sw.ORG))).rows
    assert [(m.code, m.choice, m.derived) for m in listed.mirror_lines or []] == [
        (MIRROR, "include", 2)
    ]
