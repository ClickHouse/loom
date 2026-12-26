"""How `speaker.derived` judges a derived row against the person's words in its erased
sources: the runs a preview recorded still count once the source is gone, a row quoting
the person from an item that is not among its sources or that the request left out is
kept, and so is one quoting a namesake whose label the request's narrowing left in a
source, one of the person's own listed documents is kept for the rewrite, a row revised
to quote none keeps its head and loses the earlier versions that quoted (on every page
of its history), and a row that only names the person goes only with the name-only
option. A memory is judged on its value as `memory.set` stores it, its JSON decoded, and
a row its writer deleted on every version it still stores.

A defect these fail on: judging only the sources still stored (a source removed since
the preview leaves its quotes), every run of the person counted for every row (a row
built from other items erased), a left-out item's runs counted, the runs the preview
recorded under a label the narrowing left counted, an own document erased as derived, a
kept row's quoting versions left (or its head purged with them, or only its first page
read), a naming row erased without the option, a quote with a character JSON escapes
missed in a stored value, or a deleted row kept while a stored version still quotes the
person."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from server.erasure.app import speaker_derived, speaker_saga
from server.knowledge.app import speaker_documents
from tests.unit import derived_world as dw
from tests.unit import speaker_world as sw
from tests.unit.derived_world import WIKI, DerivedWorld
from tests.unit.speaker_world import NS, SHIP

PLANNING = "zoom://acme/meetings/planning"
RETRO = "zoom://acme/meetings/retro"
NOTES = "wiki://acme/notes"
RETRO_SAID = "The launch checklist needs one more owner before the next sprint"
NAMESAKE_SAID = "The budget review waits until the finance team signs off next week"
# Characters a stored value's JSON escapes: a curly apostrophe, an accent, an em dash.
ACCENTED = "We\u2019ll ship the export apr\u00e8s the review \u2014 on Friday"


@pytest.fixture
def d(monkeypatch: pytest.MonkeyPatch) -> DerivedWorld:
    return dw.install(monkeypatch)


def _planning() -> Any:
    return sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", sw.DEMO)])


def _retro() -> Any:
    return sw.meeting(RETRO, [("Ana Ruiz", RETRO_SAID)])


def _run(
    d: DerivedWorld, *meetings: Any, stored: bool = True, **req: Any
) -> speaker_saga.SpeakerRun:
    meetings = meetings or (_planning(),)
    if stored:
        d.world.add(*meetings)
    d.world.preview(*meetings, names=req.get("names", ()))
    d.copy_preview()
    return sw.run_of(sw.stored(sw.request(preview_id=sw.PREVIEW_ID, **req), reach="org"))


def _action(d: DerivedWorld, key: str) -> str:
    return str(d.items()[key]["action"])


async def test_the_runs_a_preview_recorded_judge_a_source_removed_since(d: DerivedWorld) -> None:
    run = _run(d, stored=False)
    d.preview_runs(PLANNING)
    d.page(NOTES, f"Summary: {SHIP}")
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING])
    await speaker_derived.step(run)
    assert _action(d, dw.doc_key(NOTES)) == "erase"
    assert run.counts["derived_erased_document"] == 1


async def test_a_source_removed_with_no_recorded_runs_quotes_nothing(d: DerivedWorld) -> None:
    run = _run(d, stored=False)
    d.page(NOTES, f"Summary: {SHIP}")
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING])
    await speaker_derived.step(run)
    assert _action(d, dw.doc_key(NOTES)) == "keep"


async def test_a_row_quoting_another_item_of_the_person_not_among_its_sources_is_kept(
    d: DerivedWorld,
) -> None:
    run = _run(d, _planning(), _retro())
    m = d.memo("notes/retro", f"Next: {RETRO_SAID}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    await speaker_derived.step(run)
    assert _action(d, dw.memo_key(m)) == "keep"
    assert not any(c.startswith(("tombstone", "redact")) for c in d.calls)


async def test_a_row_quoting_another_speaker_of_its_source_is_kept(d: DerivedWorld) -> None:
    run = _run(d)
    d.page(NOTES, f"Summary: {sw.DEMO}")
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING])
    await speaker_derived.step(run)
    assert _action(d, dw.doc_key(NOTES)) == "keep"


async def test_a_row_quoting_only_a_left_out_source_is_kept(d: DerivedWorld) -> None:
    run = _run(d, _planning(), _retro(), selection={NS: {PLANNING: []}})
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING, RETRO])
    await speaker_derived.step(run)
    assert _action(d, dw.memo_key(m)) == "keep"
    # The same row quoting the erased source goes.
    other = d.memo("notes/retro", f"Next: {RETRO_SAID}")
    d.preview_row(dw.memo_key(other), "memory", WIKI, [PLANNING, RETRO])
    await speaker_derived.step(run)
    assert _action(d, dw.memo_key(other)) == "erase"


async def test_a_narrowing_names_no_label_the_preview_did_not_match_there(
    d: DerivedWorld,
) -> None:
    """A stored narrowing that names only another speaker's label in a source leaves the
    source out, as `SpeakerRun.selection` reads it: a row quoting the person's words the
    preview recorded there is kept."""
    run = _run(d, selection={NS: {PLANNING: ["Ben Ode"]}})
    d.preview_runs(PLANNING)
    m = d.memo("notes/ship", f"Decided: {SHIP}")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    await speaker_derived.step(run)
    assert _action(d, dw.memo_key(m)) == "keep"
    assert await run.selection(NS) == {PLANNING: ()}


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "removed-since"])
async def test_a_label_the_narrowing_leaves_in_a_source_adds_none_of_its_runs(
    d: DerivedWorld, stored: bool
) -> None:
    """A source listed with the person's label and a namesake's, the namesake's left by
    the request's narrowing: a row quoting only the namesake's turn is kept, whether the
    source is still stored or removed since and judged on the runs the preview recorded,
    and a row quoting the person's turn there goes."""
    planning = sw.meeting(
        PLANNING, [("Ana Ruiz", SHIP), ("Ana", NAMESAKE_SAID), ("Ben Ode", sw.DEMO)]
    )
    run = _run(d, planning, stored=stored, names=["Ana"], selection={NS: {PLANNING: ["Ana Ruiz"]}})
    d.preview_runs(PLANNING)
    theirs = d.memo("notes/budget", f"Noted: {NAMESAKE_SAID}")
    hers = d.memo("notes/ship", f"Decided: {SHIP}")
    for m in (theirs, hers):
        d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    await speaker_derived.step(run)
    assert _action(d, dw.memo_key(theirs)) == "keep"
    assert _action(d, dw.memo_key(hers)) == "erase"
    assert run.counts["derived_erased_memory"] == 1


async def test_one_of_the_persons_own_listed_documents_is_kept(d: DerivedWorld) -> None:
    run = _run(d, _planning(), _retro())
    d.page(RETRO, f"Recap: {SHIP}", ns=NS)
    d.preview_row(dw.doc_key(RETRO, NS), "document", NS, [PLANNING])
    await speaker_derived.step(run)
    assert _action(d, dw.doc_key(RETRO, NS)) == "keep"
    assert not any(c.startswith(("erase_document", "purge_revisions")) for c in d.calls)


async def test_a_memory_revised_to_quote_none_loses_its_quoting_versions(
    d: DerivedWorld,
) -> None:
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}", "Decided: the export ships soon")
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    await speaker_derived.step(run)
    item = d.items()[dw.memo_key(m)]
    assert item["action"] == "scrub" and item["versions"] == [["id-notes/ship", 100]]
    assert [c for c in d.calls if c.startswith(("tombstone", "redact"))] == [
        "redact:notes/ship@100"
    ]
    assert run.counts["derived_scrubbed_memory"] == 1
    assert run.counts["derived_erased_memory"] == 0
    assert await speaker_derived.residue(run) == {}


async def test_a_document_revised_to_quote_none_loses_its_quoting_revisions(
    d: DerivedWorld,
) -> None:
    run = _run(d)
    d.page(NOTES, f"Summary: {SHIP}", "Summary: tidy", "Summary: the export ships soon")
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING])
    await speaker_derived.step(run)
    item = d.items()[dw.doc_key(NOTES)]
    assert item["action"] == "scrub" and item["revisions"] == [1] and item["versions"] == [10]
    assert d.calls.index("record") < d.calls.index(f"purge_revisions:{NOTES}@[1]")
    assert sorted(d.pages[(WIKI, NOTES)].revisions) == [2, 3]
    assert run.counts["derived_scrubbed_document"] == 1
    assert run.counts["derived_erased_document"] == 0
    assert await speaker_derived.residue(run) == {}


async def test_the_heads_of_a_page_of_documents_are_read_and_judged_a_page_at_a_time(
    d: DerivedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the heads of every document of a page of the record are read in one
    call, so the judgement holds more bodies than a page at once."""
    run = _run(d)
    uris = [f"wiki://acme/p{i:02}" for i in range(speaker_saga.PAGE + 1)]
    for uri in uris[:-2]:
        d.page(uri, f"Summary: {SHIP}")
    d.page(uris[-2], f"Summary: {SHIP}", "Summary: tidy")
    d.page(uris[-1], f"Summary: {SHIP}", "Summary: the export ships soon", deleted=True)
    for uri in uris:
        d.preview_row(dw.doc_key(uri), "document", WIKI, [PLANNING])
    heads, asked = speaker_documents.derived_heads, []

    async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        asked.append(len(uris))
        return await heads(org, ns, uris)

    monkeypatch.setattr(speaker_documents, "derived_heads", derived_heads)
    await speaker_derived.step(run)
    assert sorted(asked) == [1, speaker_saga.PAGE]
    actions = [_action(d, dw.doc_key(uri)) for uri in uris]
    assert actions == ["erase"] * (speaker_saga.PAGE - 1) + ["scrub", "erase"]
    assert d.items()[dw.doc_key(uris[-2])]["revisions"] == [1]


async def test_a_quoting_version_past_the_first_page_of_a_history_is_scrubbed(
    d: DerivedWorld,
) -> None:
    run = _run(d)
    texts = (f"Decided: {SHIP}", "Decided: tidy", f"Again: {SHIP}", "Decided: done")
    m = d.memo("notes/ship", *texts)
    d.page(NOTES, *texts)
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING])
    await speaker_derived.step(run)
    assert d.items()[dw.memo_key(m)]["versions"] == [["id-notes/ship", 100], ["id-notes/ship", 300]]
    assert d.items()[dw.doc_key(NOTES)]["revisions"] == [1, 3]
    assert sorted(d.pages[(WIKI, NOTES)].revisions) == [2, 4]
    assert await speaker_derived.residue(run) == {}


async def test_a_row_that_only_names_the_person_is_kept_without_the_option(
    d: DerivedWorld,
) -> None:
    run = _run(d, names=["Ana Ruiz"])
    d.page(NOTES, "Ana Ruiz owns the launch checklist")
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING])
    await speaker_derived.step(run)
    assert _action(d, dw.doc_key(NOTES)) == "keep"


async def test_a_row_that_only_names_the_person_goes_with_the_option(d: DerivedWorld) -> None:
    run = _run(d, names=["Ana Ruiz"], include_naming=True)
    d.page(NOTES, "Ana Ruiz owns the launch checklist")
    m = d.memo("notes/owner", "Owner: Ana Ruiz")
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING])
    d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    await speaker_derived.step(run)
    assert _action(d, dw.doc_key(NOTES)) == "erase"
    assert _action(d, dw.memo_key(m)) == "erase"
    assert run.counts["derived_erased_document"] == 1
    assert run.counts["derived_erased_memory"] == 1


async def test_a_memory_value_stored_as_json_is_judged_on_its_text(d: DerivedWorld) -> None:
    accented = sw.meeting(PLANNING, [("Ana Ruiz", ACCENTED), ("Ben Ode", sw.DEMO)])
    run = _run(d, accented)
    said = d.memo("notes/ship", f"Decided: {ACCENTED}")
    brief = d.memo("notes/brief", {"brief": {"quotes": [ACCENTED]}, "owner": "Ben"})
    revised = d.memo("notes/later", f"Draft: {ACCENTED}", "Decided: the export ships soon")
    for m in (said, brief, revised):
        d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    await speaker_derived.step(run)
    assert _action(d, dw.memo_key(said)) == _action(d, dw.memo_key(brief)) == "erase"
    item = d.items()[dw.memo_key(revised)]
    assert item["action"] == "scrub" and item["versions"] == [["id-notes/later", 100]]
    assert run.counts["derived_erased_memory"] == 2
    assert run.counts["derived_scrubbed_memory"] == 1
    assert await speaker_derived.residue(run) == {}


async def test_a_row_its_writer_deleted_goes_while_a_stored_version_quotes(
    d: DerivedWorld,
) -> None:
    run = _run(d)
    m = d.memo("notes/ship", f"Decided: {SHIP}", "Decided: the export ships soon")
    m.tombstoned = True
    d.page(NOTES, f"Summary: {SHIP}", "Summary: the export ships soon", deleted=True)
    tidy = d.memo("notes/tidy", "Decided: tidy the backlog")
    tidy.tombstoned = True
    for key in (dw.memo_key(m), dw.memo_key(tidy)):
        d.preview_row(key, "memory", WIKI, [PLANNING])
    d.preview_row(dw.doc_key(NOTES), "document", WIKI, [PLANNING])
    await speaker_derived.step(run)
    assert _action(d, dw.memo_key(m)) == _action(d, dw.doc_key(NOTES)) == "erase"
    assert _action(d, dw.memo_key(tidy)) == "keep"
    # Its tombstone stays the head, no other written; every version is redacted.
    assert len(m.values) == 2 and m.redacted == {0, 1}
    assert f"erase_document:{NOTES}" in d.calls
    assert run.counts["derived_erased_memory"] == run.counts["derived_erased_document"] == 1
    assert await speaker_derived.residue(run) == {}


async def test_the_census_counts_a_page_of_erased_keys_at_once(d: DerivedWorld) -> None:
    run = _run(d)
    memos = [d.memo(f"notes/{i}", f"Decided: {SHIP}") for i in range(3)]
    for m in memos:
        d.preview_row(dw.memo_key(m), "memory", WIKI, [PLANNING])
    await speaker_derived.step(run)
    d.calls.clear()
    assert await speaker_derived.residue(run) == {}
    assert [c for c in d.calls if c.startswith("erased_left")] == ["erased_left:3"]
