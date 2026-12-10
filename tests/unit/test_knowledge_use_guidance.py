"""A document hit that is a copy a source's worker keeps says whether its source is
syncing (`use_guidance.freshness.source`), from the sync state the page of hits already
reads for `synced_from`. Each case starts from a copy that reads `unchanged`, so a value
built from the provenance class alone fails it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.app import knowledge_search as app
from server.knowledge.app import repo_docs, source_passages, source_retirements, synced_from
from server.knowledge.app.search import ChunkHit
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.mcp_identity import resource_digest
from server.knowledge.store.sources import AssignedRow
from server.memory.app import stack
from server.observability import degradations
from tests.unit.test_knowledge_search_synced_from import (
    MIRROR,
    ORG,
    SOURCE_ID,
    _address,
    _chunk,
    _copy,
    _copy_state,
    _mirrored,
    _row,
    _search,
    _state,
    _Store,
    _worker_copy,
)

NOW = datetime(2031, 2, 3, 12, 0, 0, tzinfo=UTC)
DAY = schedule.SILENT_SECONDS


def _ago(seconds: int) -> str:
    return (NOW - timedelta(seconds=seconds)).isoformat()


def _healthy(**detail: Any) -> dict[str, dict[str, dict[str, str]]]:
    """The sync state of the source `notes`: its last turn ended ok an hour ago."""
    return {"team": {"notes": _state(**({"status": "ok", "verified_at": _ago(3600)} | detail))}}


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(synced_from, "utc_now", lambda: NOW)


async def _source(
    monkeypatch: pytest.MonkeyPatch,
    states: dict[str, dict[str, dict[str, str]]],
    chunk: ChunkHit | None = None,
) -> str:
    """What the hit of the copy `page-1` reads as its source freshness under `states`."""
    store = _Store([_copy("team", "page-1")], states)
    out = await _search(monkeypatch, store, [chunk or _chunk("team", _address("page-1"))])
    (hit,) = out.results
    assert hit.use_guidance is not None
    return hit.use_guidance.freshness.source


async def test_a_healthy_source_verified_within_a_day_reads_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a copy whose source ended a turn ok or importing within a day reads
    anything but `unchanged`, or when the value is served as a field of the hit."""
    store = _Store([_copy("team", "page-1")], _healthy())
    out = await _search(monkeypatch, store, [_chunk("team", _address("page-1"))])
    (hit,) = out.results
    assert hit.use_guidance is not None
    assert hit.use_guidance.freshness.source == "unchanged"
    # The other facts of a document hit are not read, so they still decide the step.
    assert hit.use_guidance.next_step == "validate_lead"
    assert "source_unchanged" in hit.use_guidance.reasons
    assert "_source_state" not in hit.model_dump()
    assert await _source(monkeypatch, _healthy(status="importing")) == "unchanged"


@pytest.mark.parametrize("status", ["needs_reconnect", "blocked", "revoked", "failed"])
async def test_the_same_copy_reads_not_syncing_once_its_source_needs_a_person(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """Fails when a source that waits for a person, or whose last turn failed, still
    reads `unchanged` because a turn verified it within the day."""
    assert await _source(monkeypatch, _healthy()) == "unchanged"
    assert await _source(monkeypatch, _healthy(status=status)) == "not_syncing"
    # The status decides before the stamp: no verified turn changes nothing.
    assert await _source(monkeypatch, _healthy(status=status, verified_at="")) == "not_syncing"


async def test_the_same_copy_reads_not_syncing_once_nothing_was_verified_for_a_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a healthy status alone keeps a copy `unchanged` after its source went
    silent for more than a day."""
    assert await _source(monkeypatch, _healthy()) == "unchanged"
    assert await _source(monkeypatch, _healthy(verified_at=_ago(DAY + 1))) == "not_syncing"
    assert await _source(monkeypatch, _healthy(verified_at=_ago(3 * DAY))) == "not_syncing"


async def test_a_copy_with_no_verified_turn_reads_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a first import that has not ended, a stamp that is no time, a source
    with no state row or a status this build does not know reads `unchanged`."""
    assert await _source(monkeypatch, _healthy()) == "unchanged"
    assert await _source(monkeypatch, _healthy(verified_at="")) == "unknown"
    assert await _source(monkeypatch, _healthy(verified_at="not a time")) == "unknown"
    assert await _source(monkeypatch, _healthy(status="resting")) == "unknown"
    assert await _source(monkeypatch, {}) == "unknown"
    assert degradations.current() == []


async def test_a_worker_source_copy_reads_its_own_copied_stamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an MCP worker source's copies are judged by the source's status or its
    last check, not by each resource's own copied stamp: of two resources of one source,
    the one copied an hour ago reads `unchanged` and the one copied two days ago
    `not_syncing`; a resource with no stamp reads `unknown`."""
    copies = [_worker_copy(r) for r in ("doc:one", "doc:two", "doc:three")]
    state = _copy_state(**{"doc:one": _ago(3600), "doc:two": _ago(2 * DAY)})
    store = _Store(copies, {MIRROR: {SOURCE_ID: state}})
    out = await _search(
        monkeypatch, store, [_mirrored(r) for r in ("doc:one", "doc:two", "doc:three")]
    )
    read = {
        h.synced_from.document_id: h.use_guidance.freshness.source
        for h in out.results
        if h.synced_from and h.use_guidance
    }
    assert read == {"doc:one": "unchanged", "doc:two": "not_syncing", "doc:three": "unknown"}
    # The pure rule: the status of the state is not read for this kind.
    failed = {
        "status": "failed",
        "worker_copies": {resource_digest("doc:one"): {"copied_at": _ago(60)}},
    }
    assert (
        schedule.source_freshness(failed, worker_copy_digest=resource_digest("doc:one"), now=NOW)
        == "unchanged"
    )


async def test_an_uploaded_document_reads_not_applicable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a writer's own document reads `unknown`, as a hit built from the class
    with no source state does, or costs a sync state read."""
    assert await _source(monkeypatch, _healthy()) == "unchanged"
    uri = "docs/handbook.md"
    store = _Store([_row("team", uri, "Handbook", {})], _healthy())
    out = await _search(monkeypatch, store, [_chunk("team", uri, "asserted")])
    (hit,) = out.results
    assert hit.use_guidance is not None
    assert hit.use_guidance.freshness.source == "not_applicable"
    assert "source_asserted" in hit.use_guidance.reasons
    assert store.state_reads == []


@pytest.mark.parametrize("source_class", ["imported", "derived", "external", ""])
async def test_an_imported_document_no_worker_keeps_reads_unknown(
    monkeypatch: pytest.MonkeyPatch, source_class: str
) -> None:
    """Fails when a document no worker keeps (one the server's own sync wrote or a
    writer declared `imported`, one of class `derived` or `external`, one with no
    recorded class) reads `unchanged` or `not_applicable`; and when a copy whose stored
    document names no host id does."""
    assert await _source(monkeypatch, _healthy()) == "unchanged"
    uri = "https://decks.example.com/d/deck-1"
    store = _Store([_row("team", uri, "Deck", {"source_name": "notes"})], _healthy())
    out = await _search(monkeypatch, store, [_chunk("team", uri, source_class)])
    (hit,) = out.results
    assert hit.use_guidance is not None
    assert hit.use_guidance.freshness.source == "unknown"
    assert store.state_reads == []
    unnamed = _copy("team", "page-1", source_document_id="")
    out = await _search(
        monkeypatch, _Store([unnamed], _healthy()), [_chunk("team", _address("page-1"))]
    )
    assert out.results[0].use_guidance is not None
    assert out.results[0].use_guidance.freshness.source == "unknown"


async def test_not_syncing_asks_to_recheck_the_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `not_syncing` leaves the step the hit's other facts decide, or gets a
    reason of its own."""
    store = _Store([_copy("team", "page-1")], _healthy(status="needs_reconnect"))
    out = await _search(monkeypatch, store, [_chunk("team", _address("page-1"))])
    guidance = out.results[0].use_guidance
    assert guidance is not None
    assert guidance.next_step == "recheck_source"
    assert guidance.reasons[0] == "source_recheck_needed"
    assert "source_unchanged" not in guidance.reasons
    assert guidance.model_dump()["freshness"] == {"source": "not_syncing", "code": "not_applicable"}


async def test_search_query_carries_the_value_and_the_pack_and_the_stack_read_no_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `search.query`'s knowledge section serves another object than
    `knowledge.search` built, and when a read that reads no sync state (`context.pack`'s
    passages, `memory.stack`'s knowledge entries) says anything but `unknown` for a
    copy, or disagrees with `knowledge.search` on a writer's own document."""
    chunks = [_chunk("team", _address("page-1")), _chunk("team", "docs/own.md", "asserted")]
    rows = [_copy("team", "page-1"), _row("team", "docs/own.md", "Own", {})]
    states = _healthy(status="blocked")
    out = await _search(monkeypatch, _Store(rows, states), chunks)
    served = {h.source_uri: h.use_guidance for h in out.results}
    assert served[_address("page-1")].freshness.source == "not_syncing"
    assert served["docs/own.md"].freshness.source == "not_applicable"

    # `search.query`: the knowledge section is the search's own output.
    store = _Store(rows, states)
    await _search(monkeypatch, store, chunks)  # sets the stubs the next call runs on
    request = app.SearchRequest(
        app.KnowledgeSearchInput(org=ORG, namespace="team", query="lamp", top_k=20),
        ("team",),
        (),
    )
    found = await repo_docs.run_repo_search(
        repo_docs.RepoSearchRequest(request, None, "", 0.0), ReadPlan(ORG)
    )
    assert {h.source_uri: h.use_guidance for h in found.base.output.results} == served

    # `context.pack`: its passages are served as text and read no document or state.
    before = len(store.document_reads), len(store.state_reads)
    passages = await source_passages.collect(request, ReadPlan(ORG), "agent")
    packed = {h.source_uri: h.use_guidance.freshness.source for h in passages.hits}
    assert packed == {_address("page-1"): "unknown", "docs/own.md": "not_applicable"}
    assert (len(store.document_reads), len(store.state_reads)) == before

    # `memory.stack`: its knowledge entries are chunks, read with no document or state.
    entries = stack._render(stack._StackFill(budget=1000), chunks).entries
    assert {e.memory_key: e.use_guidance.freshness.source for e in entries} == packed
    assert entries[1].use_guidance == served["docs/own.md"]


async def test_silent_has_one_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the retirement scan and the freshness function disagree on a silent
    day: at exactly `SILENT_SECONDS` the scan counts no silent source and the copy reads
    `unchanged`; one second later both flip. Fails too when either keeps its own healthy
    set."""
    monkeypatch.setattr(source_retirements, "utc_now", lambda: NOW)
    row = AssignedRow(ORG, "team", "notes", SOURCE_ID, NOW - timedelta(days=90), "0" * 64, False)

    async def judged(ago: int, status: str = "ok") -> tuple[int, str]:
        detail = {"status": status, "verified_at": _ago(ago)}
        found = source_retirements.Expired()
        await source_retirements._judge(row, _state(**detail), found)
        return found.silent_over_day, schedule.source_freshness(
            detail, worker_copy_digest=None, now=NOW
        )

    assert await judged(DAY) == (0, "unchanged")
    assert await judged(DAY + 1) == (1, "not_syncing")
    assert await judged(DAY + 1, "importing") == (1, "not_syncing")
    assert DAY == 86_400
    assert schedule.HEALTHY == {schedule.OK, schedule.IMPORTING}
    for status in schedule.HEALTHY:
        assert await judged(60, status) == (0, "unchanged")
    # A status outside the set is never silent for the scan and never `unchanged`.
    assert await judged(DAY + 1, "resting") == (0, "not_syncing")
    assert await judged(60, "resting") == (0, "unknown")


async def test_a_failed_state_read_turns_unchanged_into_unknown_and_the_search_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a sync state that cannot be read fails the search, keeps the value a
    read a moment before gave, or is served with no note."""
    store = _Store([_copy("team", "page-1")], _healthy())
    chunk = _chunk("team", _address("page-1"))
    out = await _search(monkeypatch, store, [chunk])
    assert out.results[0].use_guidance is not None
    assert out.results[0].use_guidance.freshness.source == "unchanged"

    async def unreadable(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("read failed")

    store.read_states = unreadable  # type: ignore[method-assign]
    out = await _search(monkeypatch, store, [chunk])
    (hit,) = out.results
    assert hit.use_guidance is not None and hit.synced_from is not None
    assert hit.use_guidance.freshness.source == "unknown"
    assert hit.use_guidance.next_step == "validate_lead"
    assert "freshness_unknown" in hit.use_guidance.reasons
    assert degradations.current() == ["knowledge: synced_at_unread (RuntimeError)"]


async def test_knowledge_search_makes_the_same_statements_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the freshness costs a read of its own: a page of copies of two
    namespaces and one ordinary document makes one document read and one state read per
    namespace, and a page with no copy reads no state."""
    copies = [_copy("team", f"page-{n}") for n in range(6)]
    copies += [_copy("lab", f"page-{n}", source_name="wiki") for n in range(6, 9)]
    states = _healthy() | {"lab": {"wiki": _state(status="failed")}}
    store = _Store(copies, states)
    chunks = [_chunk(c["namespace"], c["source_uri"]) for c in copies]
    chunks.append(_chunk("team", "docs/handbook.md", "asserted"))
    out = await _search(monkeypatch, store, chunks)
    read = [h.use_guidance.freshness.source for h in out.results if h.use_guidance]
    assert sorted(read) == ["not_applicable"] + ["not_syncing"] * 3 + ["unchanged"] * 6
    assert len(store.document_reads) == 1
    assert sorted(store.state_reads) == [(ORG, "lab", ["wiki"]), (ORG, "team", ["notes"])]

    plain = _Store([], states)
    await _search(monkeypatch, plain, [_chunk("team", "docs/handbook.md", "asserted")])
    assert len(plain.document_reads) == 1 and plain.state_reads == []
