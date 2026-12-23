"""How `speaker.derived` judges a derived row against the person's words in its erased
sources: the runs a preview recorded still count once the source is gone, a row quoting
the person from an item that is not among its sources or that the request left out is
kept, one of the person's own listed documents is kept for the rewrite, a row revised to
quote none keeps its head and loses the earlier versions that quoted (on every page of
its history), and a row that only names the person goes only with the name-only option.

A defect these fail on: judging only the sources still stored (a source removed since
the preview leaves its quotes), every run of the person counted for every row (a row
built from other items erased), a left-out item's runs counted, an own document erased
as derived, a kept row's quoting versions left (or its head purged with them, or only
its first page read), or a naming row erased without the option."""

from __future__ import annotations

from typing import Any

import pytest

from server.erasure.app import speaker_derived, speaker_saga
from tests.unit import derived_world as dw
from tests.unit import speaker_world as sw
from tests.unit.derived_world import WIKI, DerivedWorld
from tests.unit.speaker_world import NS, SHIP

PLANNING = "zoom://acme/meetings/planning"
RETRO = "zoom://acme/meetings/retro"
NOTES = "wiki://acme/notes"
RETRO_SAID = "The launch checklist needs one more owner before the next sprint"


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
    d.world.preview(*meetings)
    d.copy_preview()
    return sw.run_of(sw.stored(sw.request(preview_id=sw.PREVIEW_ID, **req), reach="org"))


def _action(d: DerivedWorld, key: str) -> str:
    return str(d.items()[key]["action"])


async def test_the_runs_a_preview_recorded_judge_a_source_removed_since(d: DerivedWorld) -> None:
    run = _run(d, stored=False)
    d.preview_runs(PLANNING, [SHIP])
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
