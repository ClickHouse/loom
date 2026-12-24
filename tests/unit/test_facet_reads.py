"""knowledge.get and an item's facets (`facet_reads`): the values by field, the explain
entries with their spans and excerpts, and the answer without them. A defect these fail
on: a read of an item no source's sync wrote or before the writers run, a span or an
excerpt of another revision's text or of a passage the answer leaves out, no span or
excerpt for a value a derive of the served revision left in place, a span or an excerpt
of a later revision's value beside a record of the served one, the values read before
the record or without the writes before them, a span that counts the passages or the
machine-written text the answer leaves out, an explain entry sent without `explain`, a
failed facet read failing the get, and an answer that carries empty facet keys."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import ch
from server.knowledge.api.models_knowledge import KnowledgeFacetExplain, KnowledgeGetInput
from server.knowledge.app import document_reads, drafts, facet_reads, item_links_write
from server.knowledge.app import source_access as access
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import document_facets, documents
from server.knowledge.store.document_facets import FacetsRecord, ItemFacet
from server.observability import degradations
from server.settings import settings

URI = "https://tracker.example.com/acme/41"
TEXT = "Severity: SEV-2 and more."


def _row(**over: Any) -> documents.DocumentRow:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "eng",
        "source_uri": URI,
        "doc_id": "22222222-2222-4222-8222-222222222222",
        "content": TEXT,
        "title": "[P1] Checkout fails",
        "tags": ["source:tickets"],
        "actor": SYNC_WORKER_ACTOR,
        "version": 10,
        "revision": 3,
        "content_sha256": "a" * 64,
        "ingested_at": datetime(2026, 12, 1, tzinfo=UTC),
    }
    return documents.DocumentRow(**(fields | over))


SEV = ItemFacet("severity", "SEV-2", "keyword", "sev", 3, {"input": "text", "span": [10, 15]})
PRI = ItemFacet(
    "priority", "High", "enum", "pri", 3, {"input": "title", "span": [1, 3], "entry": 0}
)
TOOK = ItemFacet(
    "took", "86400", "duration", "took", 3, {"input": "derived", "inputs": ["opened", "closed"]}
)


async def _item_facets(
    row: documents.DocumentRow, *, explain: bool, cuts: list[tuple[int, int]] | None = None
) -> tuple[facet_reads.Facets | None, list[KnowledgeFacetExplain] | None]:
    """A fetch's two steps: the read, then the answer over the served text's `cuts`."""
    read = await facet_reads.read_facets(row, explain=explain)
    return facet_reads.item_facets(read, row, cuts or ())


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str, int]]:
    """The writers run, and the item holds SEV, PRI and TOOK; each read's (org,
    namespace, address, limit)."""
    reads: list[tuple[str, str, str, int]] = []

    async def item_facets(org: str, ns: str, uri: str, *, limit: int) -> list[ItemFacet]:
        reads.append((org, ns, uri, limit))
        return [PRI, SEV, TOOK]

    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=True))
    monkeypatch.setattr(document_facets, "item_facets", item_facets)
    monkeypatch.setattr(document_facets, "facets_record", AsyncMock(return_value=None))
    return reads


async def test_the_values_come_by_field_without_explain(
    stored: list[tuple[str, str, str, int]],
) -> None:
    by_field, explained = await _item_facets(_row(), explain=False)
    assert by_field == {"priority": ["High"], "severity": ["SEV-2"], "took": ["86400"]}
    assert explained is None
    assert stored == [("acme", "eng", URI, settings.knowledge_facets_per_item_max)]


async def test_each_value_is_explained_with_its_excerpt(
    stored: list[tuple[str, str, str, int]],
) -> None:
    _, explained = await _item_facets(_row(), explain=True)
    assert [e.model_dump() for e in explained or ()] == [
        {
            "field": "priority",
            "value": "High",
            "type": "enum",
            "rule_id": "pri",
            "input": "title",
            "span": (1, 3),
            "excerpt": "P1",
            "entry": 0,
        },
        {
            "field": "severity",
            "value": "SEV-2",
            "type": "keyword",
            "rule_id": "sev",
            "input": "text",
            "span": (10, 15),
            "excerpt": "SEV-2",
        },
        {
            "field": "took",
            "value": "86400",
            "type": "duration",
            "rule_id": "took",
            "input": "derived",
            "inputs": ["opened", "closed"],
        },
    ]


async def test_no_span_or_excerpt_of_another_revision_or_a_left_out_passage(
    stored: list[tuple[str, str, str, int]],
) -> None:
    """Revision 4 is served and no derive of it confirmed the values read from 3: their
    spans index 3's title and text, which this answer does not serve."""
    _, newer = await _item_facets(_row(revision=4), explain=True)
    assert [(e.span, e.excerpt) for e in newer or ()] == [(None, None)] * 3
    assert (newer or [])[0].entry == 0  # what does not index the text stays
    _, hidden = await _item_facets(_row(), explain=True, cuts=[(12, 20)])
    assert [(e.span, e.excerpt) for e in hidden or ()][:2] == [((1, 3), "P1"), (None, None)]


async def test_a_value_a_derive_of_the_served_revision_left_in_place_keeps_its_excerpt(
    stored: list[tuple[str, str, str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """SEV was written at revision 3; revision 4 edits the text after it, and the derive of
    4 gave it again unchanged, so it kept its row and that row's revision."""
    edited = _row(revision=4, content=f"{TEXT} A note below.")
    current = FacetsRecord(4, "current", "facets=0123456789abcdef;links=fedcba9876543210", 0)
    record = AsyncMock(return_value=current)
    monkeypatch.setattr(document_facets, "facets_record", record)
    _, explained = await _item_facets(edited, explain=True)
    assert [(e.span, e.excerpt) for e in explained or ()] == [
        ((1, 3), "P1"),
        ((10, 15), "SEV-2"),
        (None, None),
    ]
    record.assert_awaited_once_with("acme", "eng", URI, count="facet:rule_unknown")
    for unconfirmed in (
        current._replace(counted=1),  # a stored rule the derive did not read: its values stay
        current._replace(state="pending"),
        current._replace(revision=3),
        current._replace(profile_digest="facets=;links=fedcba9876543210"),
    ):
        record.return_value = unconfirmed
        _, explained = await _item_facets(edited, explain=True)
        assert [(e.span, e.excerpt) for e in explained or ()] == [(None, None)] * 3, unconfirmed
    record.reset_mock()
    await _item_facets(edited, explain=False)
    record.assert_not_awaited()


async def test_a_value_of_a_later_revision_than_the_one_served_has_no_span_or_excerpt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The text served is revision 3. A derive of revision 4 lands after the item's read:
    the values' read sees its SEV at 4, while the record, read before it, still says
    current at 3. Fails when that record lets SEV's span, of revision 4's text, index or
    quote revision 3's."""
    later = SEV._replace(revision=4, explain={"input": "text", "span": [0, 8]})
    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=True))
    monkeypatch.setattr(document_facets, "item_facets", AsyncMock(return_value=[PRI, later]))
    current = FacetsRecord(3, "current", "facets=0123456789abcdef;links=fedcba9876543210", 0)
    monkeypatch.setattr(document_facets, "facets_record", AsyncMock(return_value=current))
    _, explained = await _item_facets(_row(), explain=True)
    assert [(e.span, e.excerpt) for e in explained or ()] == [((1, 3), "P1"), (None, None)]


async def test_an_explaining_read_reads_the_record_then_the_values_after_their_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A derive of the served revision moved SEV's span and wrote it, then its record.
    Fails when the values are read before the record, or either on a replica behind the
    writes acknowledged before it: the record could name that derive while the values
    still hold SEV at its old span, which would quote the wrong text."""
    reads: list[tuple[str, bool]] = []

    async def record(*_: Any, **__: Any) -> FacetsRecord:
        reads.append(("record", ch.sequential_reads_active()))
        return FacetsRecord(3, "current", "facets=0123456789abcdef", 0)

    async def values(*_: Any, **__: Any) -> list[ItemFacet]:
        reads.append(("values", ch.sequential_reads_active()))
        return [SEV]

    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=True))
    monkeypatch.setattr(document_facets, "facets_record", record)
    monkeypatch.setattr(document_facets, "item_facets", values)
    await _item_facets(_row(), explain=True)
    assert reads == [("record", True), ("values", True)]
    reads.clear()
    await _item_facets(_row(), explain=False)  # no excerpt: one plain read
    assert reads == [("values", False)]


async def test_a_text_span_indexes_the_text_the_answer_serves(
    stored: list[tuple[str, str, str, int]],
) -> None:
    cuts = [(0, 4), (6, 9), (20, 25)]  # two passages left out before the value, one after
    _, explained = await _item_facets(_row(), explain=True, cuts=cuts)
    pri, sev, _ = explained or ()
    served = "".join(TEXT[a:b] for a, b in [(4, 6), (9, 20)])
    assert sev.span is not None and (sev.span, sev.excerpt) == ((3, 8), "SEV-2")
    assert served[slice(*sev.span)] == "SEV-2"
    assert pri.span == (1, 3)  # the title is served whole


async def test_an_item_no_source_wrote_or_before_the_writers_run_reads_nothing(
    stored: list[tuple[str, str, str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person's edit of a synced item keeps its tags; a build without facets leaves its
    facet values live. Fails when the read tells a sync's item by its tags alone and
    serves those values for the text the person wrote."""
    assert await _item_facets(_row(tags=[]), explain=True) == (None, None)
    edited = _row(actor="ada@example.com")
    assert await _item_facets(edited, explain=True) == (None, None)
    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=False))
    assert await _item_facets(_row(), explain=True) == (None, None)
    assert stored == []


async def test_an_item_with_no_facet_answers_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=True))
    monkeypatch.setattr(document_facets, "item_facets", AsyncMock(return_value=[]))
    monkeypatch.setattr(document_facets, "facets_record", AsyncMock(return_value=None))
    assert await _item_facets(_row(), explain=True) == (None, None)


def _get(monkeypatch: pytest.MonkeyPatch, row: documents.DocumentRow) -> None:
    monkeypatch.setattr(access, "prepare", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(documents, "get_one", AsyncMock(return_value=row))
    monkeypatch.setattr(drafts, "get_reads", AsyncMock(return_value=None))


async def test_the_get_returns_and_explains_the_facets(
    stored: list[tuple[str, str, str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _get(monkeypatch, _row())
    inp = {"org": "acme", "namespace": "eng", "source_uri": URI}
    out = await document_reads.handle_knowledge_get(KnowledgeGetInput(**inp))
    wire = out.model_dump()
    assert wire["facets"] == {"priority": ["High"], "severity": ["SEV-2"], "took": ["86400"]}
    assert "facet_explain" not in wire
    out = await document_reads.handle_knowledge_get(KnowledgeGetInput(**inp, explain="facets"))
    assert [(e.field, e.rule_id, e.excerpt) for e in out.facet_explain or ()] == [
        ("priority", "pri", "P1"),
        ("severity", "sev", "SEV-2"),
        ("took", "took", None),
    ]


async def test_a_span_indexes_the_text_left_once_machine_text_is_cut(
    stored: list[tuple[str, str, str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bot wrote the item and the read excludes machine text: none of its text is served.
    Fails when the spans are placed before that cut, pointing into text the answer does
    not hold."""
    _get(monkeypatch, _row(author_kind="bot"))
    inp = {"org": "acme", "namespace": "eng", "source_uri": URI, "explain": "facets"}
    out = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(**inp, machine_authored="exclude")
    )
    assert out.content == "" and out.machine_omitted == 1
    spans = {e.field: (e.span, e.excerpt) for e in out.facet_explain or ()}
    assert spans["severity"] == (None, None)
    assert spans["priority"] == ((1, 3), "P1")  # the title is served whole


async def test_a_read_of_the_past_names_explain_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a read at a past time drops `explain` without a word: its caller could
    not tell an item with no facet from facets left unread."""
    from server.knowledge.api.models_knowledge import KnowledgeGetOutput
    from server.knowledge.app import past_time

    async def get_past(inp: Any) -> KnowledgeGetOutput:
        return KnowledgeGetOutput(found=True, source_uri=inp.source_uri)

    monkeypatch.setattr(past_time, "get_past", get_past)
    inp = {"org": "acme", "namespace": "eng", "source_uri": URI, "revision": 1}
    out = await document_reads.handle_knowledge_get(KnowledgeGetInput(**inp, explain="facets"))
    assert out.ignored_args == ["explain"] and out.facet_explain is None
    out = await document_reads.handle_knowledge_get(KnowledgeGetInput(**inp, links={}))
    assert out.ignored_args == ["links"]
    out = await document_reads.handle_knowledge_get(KnowledgeGetInput(**inp))
    assert out.ignored_args is None


async def test_a_failed_facet_read_leaves_the_facets_out(monkeypatch: pytest.MonkeyPatch) -> None:
    _get(monkeypatch, _row())
    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=True))
    monkeypatch.setattr(
        document_facets, "item_facets", AsyncMock(side_effect=ConnectionError("cut off"))
    )
    monkeypatch.setattr(document_facets, "facets_record", AsyncMock(return_value=None))
    degradations.begin()
    out = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(org="acme", namespace="eng", source_uri=URI, explain="facets")
    )
    assert out.found and out.content == TEXT
    wire = out.model_dump()
    assert "facets" not in wire and "facet_explain" not in wire
    assert "knowledge.get: facets_unread (ConnectionError)" in degradations.current()
