"""What a read serves of a classed field to a caller whose access does not include the
class: its cells read `masked`, and so does every spelling of a value the item holds under
it in the item's text; a read whose masking cannot be decided refuses."""

from __future__ import annotations

import dataclasses
import types
import typing
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

from server.auth import authz, fail_closed, field_access, reach, sharing
from server.core import ch_params
from server.core.errors import AuthInsufficientError, NotFoundError, ValidationError
from server.core.evidence import TextRange
from server.core.field_classes import EVERY, MASKED, Declaration, Held, OrgClasses
from server.insights.api.models_analysis import InsightsQueryInput
from server.insights.app import analysis
from server.knowledge.api import (
    models_anchors,
    models_covering,
    models_inspect,
    models_knowledge,
)
from server.knowledge.api.models_anchors import AutomaticOut, DraftOut, MarkOut, OpenDraftOut
from server.knowledge.api.models_citations import (
    Citation,
    CitationAnswer,
    CitationRef,
    KnowledgeCitationsCheckInput,
    KnowledgeCitationsCheckOutput,
)
from server.knowledge.api.models_covering import CheckoutLinesOut
from server.knowledge.api.models_discussion import DiscussionDocument, DiscussionHit, Turn
from server.knowledge.api.models_docset import DocSetSpec
from server.knowledge.api.models_grep import GrepLine
from server.knowledge.api.models_knowledge import (
    DatasetOut,
    KnowledgeDatasetGetInput,
    KnowledgeDatasetGetOutput,
    KnowledgeFacetExplain,
    KnowledgeGetOutput,
    KnowledgeIngestStatusInput,
    KnowledgeIngestStatusOutput,
    KnowledgeListOutput,
    KnowledgeOutlineOutput,
    KnowledgeSynthesizeInput,
    _CitedChunk,
    _KnowledgeListEntry,
    _OutlineEntry,
    _SearchHit,
)
from server.knowledge.api.models_links import Graph, GraphEdge, GraphNode
from server.knowledge.app import (
    citations,
    copy_freshness,
    datasets,
    discussion_hits,
    facet_reads,
    field_masking,
    ingest,
    ingest_jobs,
    ingest_run,
    item_labels,
    sources,
    synthesize,
)
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.domain import convert, unfurl
from server.knowledge.domain.citations import compared_text
from server.knowledge.domain.discussion import CitedSpan
from server.knowledge.domain.docset import FacetPredicate
from server.knowledge.domain.extract.artifact import Artifact, Block, Coverage
from server.knowledge.domain.facet_counts import DeclaredField
from server.knowledge.domain.grep_match import CUT, LINE_CHARS_MAX
from server.knowledge.domain.hidden_text import Served
from server.knowledge.store import datasets as datasets_store
from server.knowledge.store import document_facets, mirrors
from server.knowledge.store import documents as documents_store
from server.knowledge.store import field_classes as store
from server.knowledge.store import sources as sources_store
from server.live.app import broker
from server.live.domain.jsonrows import rows_sha256
from server.live.domain.model import LegResult, ResultTable
from server.memory.domain import prompt_fence
from server.memory.domain.corpus_synthesis import CorpusChunk
from server.memory.domain.read_receipts import ReceiptedDocument
from server.observability import sli
from server.operations.base import Role
from server.operations.content import content_names
from server.operations.registry import ALL_OPERATIONS
from server.settings import settings
from tests.unit._field_class_world import ClassedWorld, classed_world
from tests.unit.ch_fake import RecordingCH, Statement
from tests.unit.principals import acting_as, over_http, principal

ORG = "acme"
DECLARED = [Declaration("support", "customer", "customer_id", "facet:tickets/customer")]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> ClassedWorld:
    return classed_world(monkeypatch, DECLARED)


def _hit(content: str, ns: str = "support", uri: str = "t/1", **kw: Any) -> _SearchHit:
    return _SearchHit(
        source_uri=uri,
        chunk_idx=0,
        content=content,
        tags=kw.pop("tags", []),
        distance=0.1,
        similarity=0.9,
        namespace=ns,
        **kw,
    )


# --------------------------------------------------------------------------- the plan


async def test_a_name_is_hidden_where_it_is_declared_and_the_caller_lacks_the_class(
    world: ClassedWorld,
) -> None:
    masking = await field_masking.masking_for(ORG, ["support", "sales"])
    assert masking.names("support") == {"customer": "customer_id"}
    assert masking.names("sales") == {}
    world.held["support"] = EVERY
    assert (await field_masking.masking_for(ORG, ["support"])).empty()


async def test_a_mirror_reads_its_namespaces_declarations_and_a_shadow_its_targets(
    world: ClassedWorld,
) -> None:
    mirror = "acl-0123456789abcdef01234567"
    world.owners[(ORG, mirror)] = "support"
    masking = await field_masking.masking_for(ORG, [mirror, "support~derived"])
    assert masking.names(mirror) == masking.names("support~derived") == {"customer": "customer_id"}


async def test_an_org_with_no_declaration_masks_nothing_and_reads_nothing(
    world: ClassedWorld,
) -> None:
    world.declared = []
    hits = [_hit("Order for ACME-7")]
    await field_masking.mask_search_hits(ORG, hits)
    assert hits[0].content == "Order for ACME-7" and world.reads == []


async def test_a_class_granted_in_one_namespace_leaves_another_masked(world: ClassedWorld) -> None:
    world.declared.append(Declaration("sales", "customer", "customer_id", "facet:deals/customer"))
    world.held["support"] = Held(False, frozenset({"customer_id"}))
    world.value("t/1", "ACME-7")
    world.value("s/1", "ACME-7", ns="sales")
    granted, other = _hit("Order for ACME-7"), _hit("Order for ACME-7", ns="sales", uri="s/1")
    await field_masking.mask_search_hits(ORG, [granted, other])
    assert granted.content == "Order for ACME-7"
    assert other.content == f"Order for {MASKED}"


async def test_one_orgs_declarations_and_mirror_owners_never_answer_for_another(
    monkeypatch: pytest.MonkeyPatch, _no_field_classes: Any
) -> None:
    from server.core import grant_cache

    mirror = "acl-0123456789abcdef01234567"
    declared = {
        ORG: DECLARED,
        "globex": [Declaration("sales", "customer", "customer_id", "facet:deals/customer")],
    }
    owners_read: list[list[tuple[str, str]]] = []

    async def declarations(org: str, **_: Any) -> list[Declaration]:
        return list(declared.get(org, ()))

    async def owners_of(keys: Any, **_: Any) -> dict[tuple[str, str], str]:
        owners_read.append(list(keys))
        return {k: "support" for k in keys if k[0] == ORG}

    async def held(org: str, namespace: str) -> Held:
        return Held(False)

    # The cached lookup itself, which the suite replaces with one that declares nothing.
    monkeypatch.setattr(field_masking, "org_classes", _no_field_classes)
    monkeypatch.setattr(store, "declarations", declarations)
    monkeypatch.setattr(mirrors, "owners_of", owners_of)
    monkeypatch.setattr(field_access, "held", held)
    grant_cache.clear()
    field_masking._MIRROR_OWNERS.clear()
    try:
        acme = await field_masking.masking_for(ORG, ["support", mirror])
        globex = await field_masking.masking_for("globex", ["support", mirror, "sales"])
    finally:
        grant_cache.clear()
        field_masking._MIRROR_OWNERS.clear()
    assert acme.names("support") == acme.names(mirror) == {"customer": "customer_id"}
    assert globex.names("support") == globex.names(mirror) == {}
    assert globex.names("sales") == {"customer": "customer_id"}
    assert owners_read == [[(ORG, mirror)], [("globex", mirror)]]


async def test_a_masked_answer_leaves_no_value_for_its_ledger_row(world: ClassedWorld) -> None:
    """The ledger row keeps identifiers of the answer (`project_result`: a fetch's `tags`),
    and the masking changes the answer before the transport projects it. A read receipt
    names items by address and revision, and a knowledge read writes no search trace."""
    from server.knowledge.api.models_knowledge import KnowledgeSearchOutput
    from server.memory.app.read_receipts import knowledge_items
    from server.observability.event_args import project_result

    world.value("t/1", "ACME-7")
    out = _fetched("Ticket for ACME-7.")
    out.tags = ["customer:ACME-7"]
    assert "ACME-7" in str(project_result(out, op_name="knowledge.get")), "the control"
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert "ACME-7" not in str(project_result(out, op_name="knowledge.get"))
    hits = [_hit("Order for ACME-7", tags=["customer:ACME-7"], title="ACME-7")]
    await field_masking.mask_search_hits(ORG, hits)
    search = KnowledgeSearchOutput(results=hits, embedding_model="m")
    assert "ACME-7" not in str(project_result(search, op_name="knowledge.search"))
    receipts = knowledge_items(SimpleNamespace(namespace="support"), search)
    assert receipts and "ACME-7" not in repr(receipts)


# --------------------------------------------------------------------------- search


async def test_a_search_hit_masks_the_items_values_in_its_text_and_moves_its_span(
    world: ClassedWorld,
) -> None:
    world.value("t/1", "ACME-7")
    content = "Ticket for ACME-7. The order shipped late."
    hit = _hit(
        content,
        title="ACME-7 escalation",
        tags=["customer:ACME-7"],
        span="The order shipped late.",
        span_start=19,
        span_end=len(content),
    )
    other = _hit("ACME-7 in sales", ns="sales", uri="s/1")
    await field_masking.mask_search_hits(ORG, [hit, other])
    assert hit.content == f"Ticket for {MASKED}. The order shipped late."
    assert hit.content[hit.span_start : hit.span_end] == hit.span == "The order shipped late."
    assert hit.title == f"{MASKED} escalation" and hit.tags == [f"customer:{MASKED}"]
    assert other.content == "ACME-7 in sales"  # its namespace declares nothing
    (items, pairs, limit) = world.reads[0]
    assert items == [("support", "t/1")] and pairs == [("support", "customer")]
    assert ("customer_id", "search", 3) in world.counted


async def test_a_hits_facets_read_a_hidden_field_as_masked_in_their_declared_shape(
    world: ClassedWorld,
) -> None:
    """Fails when a hidden field's cell reads a bare MASKED, which no typed client of
    `facets` (a field to its values) decodes, or another field's value keeps the hidden
    one in its text."""
    world.value("t/1", "ACME-7")
    hit = _hit("Ticket", facets={"customer": ["ACME-7"], "component": ["A", "ACME-7 tier"]})
    await field_masking.mask_search_hits(ORG, [hit])
    assert hit.facets == {"customer": [MASKED], "component": ["A", f"{MASKED} tier"]}
    hit.model_dump(mode="json", warnings="error")  # the declared type, serialized
    assert ("customer_id", "search", 2) in world.counted  # the cell and the other value


async def test_a_mirrored_hit_is_masked_under_the_address_that_stores_it(
    world: ClassedWorld,
) -> None:
    mirror = "acl-0123456789abcdef01234567"
    world.owners[(ORG, mirror)] = "support"
    world.value("t/1#src", "ACME-7", ns=mirror)
    hit = _hit("ACME-7 called")
    hit._stored_at = (mirror, "t/1#src")
    await field_masking.mask_search_hits(ORG, [hit])
    assert hit.content == f"{MASKED} called"


async def test_a_parked_page_masks_its_hits_as_the_search_did(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app import parked_reads
    from server.knowledge.app.search import ChunkHit

    world.value("t/1", "ACME-7")

    async def readable(org: str, namespace: str, namespaces: list[str]) -> set[str]:
        return set(namespaces)

    async def own(input: Any, model: str, refs: Any) -> dict[int, ChunkHit]:
        return {
            i: ChunkHit("support", ref["uri"], 0, "Ticket for ACME-7.", [], 0.1) for i, ref in refs
        }

    async def dressed(input: Any, hits: list[Any], **_: Any) -> list[Any]:
        return hits

    monkeypatch.setattr(parked_reads, "readable_subset", readable)
    monkeypatch.setattr(parked_reads, "_own_chunks", own)
    monkeypatch.setattr(parked_reads, "dressed_hits", dressed)
    monkeypatch.setattr(parked_reads, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    asked = KnowledgeSearchInput(org=ORG, namespace="support", query="ticket")
    served, failed, _ = await parked_reads.serve_parked_chunks(
        asked, [(0, {"ns": "support", "uri": "t/1"})]
    )
    assert [hit.content for _, hit in served] == [f"Ticket for {MASKED}."] and failed == 0


async def test_values_past_one_reads_bound_mask_every_text_of_the_item_whole(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_facets_per_item_max", 0)
    world.value("t/1", "ACME-7")
    world.value("t/1", "ACME-8")
    hit = _hit("Nothing here names a value", title="A title")
    await field_masking.mask_search_hits(ORG, [hit])
    assert hit.content == MASKED and hit.title == MASKED


async def test_an_unread_declaration_list_or_item_value_refuses_the_read(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def capped(org: str, **_: Any) -> list[Declaration]:
        raise store.DeclarationsCapped

    async def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("down")

    monkeypatch.setattr(store, "declarations", capped)
    with pytest.raises(field_masking.FieldClassesUnavailable) as refused:
        await field_masking._load(ORG)
    assert refused.value.extra["reason"] == "field_classes_unavailable"
    assert refused.value.extra["retry_after_s"] == 5
    monkeypatch.setattr(store, "declarations", down)
    with pytest.raises(field_masking.FieldClassesUnavailable):
        await field_masking._load(ORG)
    monkeypatch.setattr(store, "item_values", down)
    with pytest.raises(field_masking.FieldClassesUnavailable):
        await field_masking.mask_search_hits(ORG, [_hit("ACME-7")])


# --------------------------------------------------------------------------- fetch


def _fetched(text: str) -> KnowledgeGetOutput:
    out = KnowledgeGetOutput(
        found=True,
        source_uri="t/1",
        title="ACME-7 escalation",
        content=text,
        content_sha256="0" * 64,
        body_total=len(text),
        metadata={"customer": "ACME-7", "owner": {"note": "for ACME-7"}, "n": 3},
        properties={"customer": "ACME-7", "summary": "ACME-7 waits"},
        facets={"customer": ["ACME-7"], "priority": ["high"]},
        facet_explain=[
            KnowledgeFacetExplain(
                field="customer",
                value="ACME-7",
                type="keyword",
                rule_id="customer",
                input="text",
                span=(11, 17),
                excerpt="for ACME-7",
            ),
            KnowledgeFacetExplain(
                field="priority", value="high", type="enum", rule_id="p", input="title"
            ),
        ],
    )
    out._served = Served(text=text, omitted=0, passages=(), stale=False)
    return out


async def test_a_fetch_masks_its_cells_and_text_and_drops_the_text_digest(
    world: ClassedWorld,
) -> None:
    world.value("t/1", "ACME-7")
    out = _fetched("Ticket for ACME-7.")
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.content == f"Ticket for {MASKED}." and out._served is not None
    assert out._served.text == out.content and out.body_total == len(out.content)
    assert out.content_sha256 is None
    assert out.title == f"{MASKED} escalation"
    assert out.metadata == {"customer": MASKED, "owner": {"note": f"for {MASKED}"}, "n": 3}
    assert out.properties == {"customer": MASKED, "summary": f"{MASKED} waits"}
    assert out.facets == {"customer": [MASKED], "priority": ["high"]}
    assert out.facet_explain is not None
    hidden, shown = out.facet_explain
    assert (hidden.value, hidden.span, hidden.excerpt) == (MASKED, None, None)
    assert shown.value == "high"
    # Content, title, two metadata and two properties texts, and the hidden field's one
    # cell, in `facets` and its explanation alike.
    assert world.counted == [("customer_id", "fetch", 7)]


async def test_a_fetch_whose_text_holds_no_value_keeps_its_digest(world: ClassedWorld) -> None:
    out = _fetched("Ticket text.")
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.content == "Ticket text." and out.content_sha256 == "0" * 64
    assert out.facets == {"customer": [MASKED], "priority": ["high"]}


@pytest.mark.parametrize(("past_start", "machine"), [(0, False), (1, True)])
async def test_a_program_turn_moves_with_the_masked_text_a_page_counts(
    world: ClassedWorld, past_start: int, machine: bool
) -> None:
    """A masked value shorter than the one it replaces comes before the bot's turn. A page
    of the masked text that ends at the turn's start serves none of it, and one that ends a
    character past its start serves part of it, so only that page is machine-authored."""
    world.value("t/1", "ACME-1234")
    text = "Ana: ACME-1234 is late.\nBot: Filed it."
    bot = text.index("Bot")
    out = _fetched(text)
    out.discussion = DiscussionDocument(
        kind="chat",
        time_precision="turn",
        turns=[
            Turn(turn_id=1, speaker="Ana", char_start=0, char_end=bot - 1),
            Turn(turn_id=2, speaker="Bot", author_kind="bot", char_start=bot, char_end=len(text)),
        ],
    )
    out.discussion._machine_spans = ((bot, len(text)),)
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.content == f"Ana: {MASKED} is late.\nBot: Filed it." and out.discussion
    turn = out.discussion.turns[1]
    assert out.content[turn.char_start : turn.char_end] == "Bot: Filed it."
    out.range = TextRange(char_start=0, char_end=turn.char_start + past_start)
    assert item_labels.served_by_machine(out) is machine


def _draft(title: str, content: str) -> DraftOut:
    at = datetime(2030, 1, 2, tzinfo=UTC)
    return DraftOut(
        draft_id="d1",
        namespace="support",
        source_uri="t/1",
        title=title,
        author="agent:writer",
        author_kind="agent",
        session_id="-",
        base_revision=1,
        content_sha256="1" * 64,
        state="open",
        created_at=at,
        updated_at=at,
        content=content,
    )


# --------------------------------------------------------------------------- list


async def test_a_lists_drafts_are_masked_and_unhashed_under_their_own_address(
    world: ClassedWorld,
) -> None:
    """Fails when a list serves a draft's title or notes, or the hash of its text, where a
    fetch of the draft's address masks them."""
    world.value("t/1", VALUE)
    held = _draft(f"{VALUE} follow-up", "")
    held.note = f"{VALUE} asked twice"
    other = held.model_copy(update={"source_uri": "t/2", "title": f"{VALUE} elsewhere"})
    row = _KnowledgeListEntry(
        namespace="support",
        source_uri="t/1",
        title=f"{VALUE} escalation",
        tags=[],
        ingested_at=datetime(2030, 1, 2, tzinfo=UTC),
        chunk_count=1,
        superseded=False,
    )
    out = KnowledgeListOutput(rows=[row], drafts=[held, other])
    await field_masking.mask_list(ORG, out)
    masked, kept = out.drafts
    assert (masked.title, masked.note) == (f"{MASKED} follow-up", f"{MASKED} asked twice")
    assert masked.content_sha256 == ""
    # t/2 holds no value: its draft is served as it stands.
    assert (kept.title, kept.content_sha256) == (f"{VALUE} elsewhere", "1" * 64)
    assert held.title == f"{VALUE} follow-up"  # a copy: a cache may share the draft
    assert row.title == f"{MASKED} escalation"
    assert len(world.reads) == 1  # the rows and the drafts in one read


async def test_a_list_row_is_masked_under_the_address_that_stores_it(world: ClassedWorld) -> None:
    world.value("t/1", "ACME-7")
    row = _KnowledgeListEntry(
        namespace="support",
        source_uri="t/1",
        title="ACME-7 escalation",
        content_preview="Ticket for ACME-7",
        tags=["ACME-7"],
        ingested_at=datetime(2030, 1, 2, tzinfo=UTC),
        chunk_count=1,
        superseded=False,
        properties={"customer": "ACME-7"},
    )
    row._receipt = ReceiptedDocument("support", "t/1", 1)
    await field_masking.mask_list_rows(ORG, [row])
    assert row.title == f"{MASKED} escalation" and row.content_preview == f"Ticket for {MASKED}"
    assert row.tags == [MASKED] and row.properties == {"customer": MASKED}


# --------------------------------------------------------------------------- live


def _leg(table: ResultTable, ns: str = "support") -> LegResult:
    return LegResult(
        id="l1",
        namespace=ns,
        registration_id="r1",
        source_name="db",
        engine="clickhouse",
        operation_id="op",
        credential_mode="service",
        state="ok",  # type: ignore[arg-type]
        reason=None,
        rows=len(table.rows),
        bytes=0,
        locators=(),
        table=table,
    )


async def test_a_live_row_masks_hidden_cells_and_the_rows_own_values_elsewhere(
    world: ClassedWorld,
) -> None:
    rows = (("ACME-7", "ACME-7 called", {"customer": "ACME-9", "x": 1}),)
    table = ResultTable(
        columns=(("customer", "String"), ("note", "String"), ("extra", "JSON")),
        rows=rows,
        total=1,
        total_exact=True,
        rows_sha256=rows_sha256(rows),
    )
    (out,) = await field_masking.mask_live_results([(ORG, _leg(table))])
    assert out.table is not None
    assert out.table.rows == ((MASKED, f"{MASKED} called", {"customer": MASKED, "x": 1}),)
    # A list keeps its shape, under a hidden column as under a hidden key.
    listed = ((["ACME-7", "ACME-8"], "y", {"customer": ["ACME-9", "ACME-8"]}),)
    (out,) = await field_masking.mask_live_results(
        [(ORG, _leg(dataclasses.replace(table, rows=listed)))]
    )
    assert out.table is not None
    assert out.table.rows == (([MASKED], "y", {"customer": [MASKED]}),)
    assert out.table.rows_sha256 == rows_sha256(out.table.rows)
    (untouched,) = await field_masking.mask_live_results([(ORG, _leg(table, ns="sales"))])
    assert untouched.table is table


# --------------------------------------------------------------------------- facets

COUNTED = {
    "customer": DeclaredField(frozenset({"keyword"})),
    "component": DeclaredField(frozenset({"keyword"})),
}


async def test_a_facet_filter_on_a_hidden_field_is_refused_and_a_count_of_it_is_served(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search keeps the items a filter on a hidden field selects, which would
    confirm the value, or refuses a count of the field, a filter where the caller reads
    the class, or one in a namespace that hides nothing."""

    async def declared(org: str, namespaces: Any, **_: Any) -> dict[str, DeclaredField]:
        return COUNTED

    monkeypatch.setattr(facet_reads, "declared", declared)
    with pytest.raises(AuthInsufficientError) as refused:
        await facet_reads.resolve(ORG, ["sales", "support"], {"customer": "ACME-7"}, None, None)
    assert refused.value.extra == {"reason": "field_class_not_granted", "field": "customer"}
    assert "customer_id" in refused.value.message and "support" in refused.value.message
    assert "ACME-7" not in refused.value.message
    ask = await facet_reads.resolve(ORG, ["support"], {"component": "A"}, ["customer"], None)
    assert ask.count_fields == ("customer",) and [f.field for f in ask.filters] == ["component"]
    await facet_reads.resolve(ORG, ["sales"], {"customer": "ACME-7"}, None, None)
    # A source filter keeps the items of the namespaces its sources are registered in.
    await facet_reads.resolve(
        ORG, ["sales", "support"], {"customer": "ACME-7"}, None, None, sources={("sales", "crm")}
    )
    with pytest.raises(AuthInsufficientError):
        await facet_reads.resolve(
            ORG,
            ["sales", "support"],
            {"customer": "ACME-7"},
            None,
            None,
            sources={("sales", "crm"), ("support", "tickets")},
        )
    world.held["support"] = Held(False, frozenset({"customer_id"}))
    await facet_reads.resolve(ORG, ["support"], {"customer": "ACME-7"}, None, None)


async def test_the_source_list_marks_a_declared_field_hidden_from_the_caller(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `knowledge.source.list` does not mark a declared field whose class the
    caller lacks in the namespace, so a client offers a filter the search refuses, marks
    one the caller reads, or answers declared fields whose masking could not be read."""

    async def declared(org: str, namespaces: Any, **_: Any) -> dict[str, DeclaredField]:
        return COUNTED

    async def unread(org: str, storage: Any) -> Any:
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(facet_reads, "declared", declared)
    marked = [(f.field, f.masked) for f in await sources._facet_fields(ORG, "support") or ()]
    assert marked == [("component", False), ("customer", True)]
    assert not any(f.masked for f in await sources._facet_fields(ORG, "sales") or ())
    world.held["support"] = Held(False, frozenset({"customer_id"}))
    assert not any(f.masked for f in await sources._facet_fields(ORG, "support") or ())
    monkeypatch.setattr(field_masking, "masking_for", unread)
    assert await sources._facet_fields(ORG, "support") is None


async def test_facet_counts_group_a_hidden_field_under_masked_where_it_is_stored(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the counts statement is not told which (storage namespace, field) pairs
    to count under MASKED, a mirror's copy among them, or the masking goes uncounted."""
    mirror = "acl-0123456789abcdef01234567"
    world.owners[(ORG, mirror)] = "support"
    sent: list[list[tuple[str, str]]] = []

    async def count_set(q: Any, plan: Any) -> facet_reads.CountSet:
        return facet_reads.CountSet(["x"], {}, (mirror,), None)

    async def counts(*_: Any, masked: Any = (), **__: Any) -> list[dict[str, Any]]:
        sent.append(list(masked))
        return [
            {"part": "v", "field": "customer", "value": MASKED, "n": 2, "pairs": 2,
             "distinct_values": 1, "f": 2},
            {"part": "t", "field": "", "value": "", "n": 3, "pairs": 0, "distinct_values": 0,
             "f": 0},
        ]  # fmt: skip

    monkeypatch.setattr(facet_reads, "count_set", count_set)
    monkeypatch.setattr(document_facets, "counts", counts)
    q = HybridSearchQuery(
        org=ORG, namespaces=("sales", "support"), embedding_model="m", query_vec=[], top_k=1
    )
    ask = facet_reads.FacetAsk(count_fields=("customer", "component"), count_values=5)
    got = await facet_reads.counts(q, ask, None)
    assert sent == [[(mirror, "customer"), ("support", "customer")]]
    assert got.counts["customer"].values[0].value == MASKED
    assert world.counted == [("customer_id", "aggregate", 1)]  # once per statement
    world.held["support"] = Held(False, frozenset({"customer_id"}))
    await facet_reads.counts(q, ask, None)
    assert sent[1] == [] and len(world.counted) == 1


# --------------------------------------------------------------------------- declarations


async def test_a_rule_giving_a_field_another_class_in_the_namespace_is_refused(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rule that gives a field a second class in the namespace is stored, when
    the source that holds the first may not change it, or when a refusal names a rule of a
    removed source, which keeps its class, without saying so and how to replace it."""
    live = ["tickets"]

    async def declarations(org: str, **_: Any) -> list[Declaration]:
        return DECLARED

    async def active_names_in(org: str, namespaces: list[str], **_: Any) -> list[str]:
        assert namespaces == ["support"]
        return live

    monkeypatch.setattr(store, "declarations", declarations)
    monkeypatch.setattr(sources_store, "active_names_in", active_names_in)
    adding = [Declaration("support", "customer", "contact", "facet:crm/c")]
    with pytest.raises(ValidationError) as refused:
        await field_masking.check_declarations(ORG, adding, replacing="facet:crm/")
    assert refused.value.extra["reason"] == "field_class_conflict"
    assert refused.value.extra["classes"] == ["contact", "customer_id"]
    assert refused.value.message.endswith("or change facet:tickets/customer first.")
    live.clear()
    with pytest.raises(ValidationError) as removed:
        await field_masking.check_declarations(ORG, adding, replacing="facet:crm/")
    assert "facet:tickets/customer, a rule of the removed source 'tickets'" in (
        removed.value.message
    )
    assert removed.value.message.endswith(
        "or add a source named 'tickets' again: its first profile replaces the rules the "
        "removed one left."
    )
    # The source that holds the first declaration may change it.
    await field_masking.check_declarations(ORG, adding, replacing="facet:tickets/")


# --------------------------------------------------------------------------- every field

VALUE = "ACME-7"
SAID = f"{VALUE} said so"


def _filled[M: BaseModel](kind: type[M], path: tuple[type, ...] = ()) -> M:
    """`kind` built unchecked with every string, at any depth, reading SAID, and every
    nested model naming the item ("support", "t/1"), so each content field the census
    knows holds the item's value."""
    fields = {}
    for name, info in kind.model_fields.items():
        if name == "namespace":
            fields[name] = "support"
        elif name in ("source_uri", "address"):
            fields[name] = "t/1"
        else:
            fields[name] = _sample(info.annotation, (*path, kind))
    return kind.model_construct(**fields)


def _sample(t: Any, path: tuple[type, ...]) -> Any:
    origin, args = typing.get_origin(t), typing.get_args(t)
    if origin is typing.Annotated:
        return _sample(args[0], path)
    if origin in (types.UnionType, typing.Union):
        options = [a for a in args if a is not type(None)]
        found = [s for a in options if (s := _sample(a, path)) is not None]
        return next(
            (s for s in found if not isinstance(s, int | float)), found[0] if found else None
        )
    if origin is typing.Literal:
        return args[0]
    if origin in (list, set, frozenset, tuple, Sequence):
        if origin is tuple and args and args[-1] is not Ellipsis:
            return tuple(_sample(a, path) for a in args)
        item = _sample(args[0], path) if args else SAID
        return [] if item is None else [item]
    if origin in (dict, Mapping):
        return {"note": _sample(args[1], path) if args else SAID}
    if isinstance(t, type) and issubclass(t, BaseModel):
        return None if t in path else _filled(t, path)
    if t is str or t is Any or t is object:
        return SAID
    if t is bool:
        return False
    if t in (int, float):
        return 0
    if t is datetime:
        return datetime(2030, 1, 2, tzinfo=UTC)
    if isinstance(t, typing.TypeAliasType):
        return _sample(t.__value__, path)
    return None


def _unmasked(m: Any, at: str = "") -> list[str]:
    """Where a content field of `m`, at any depth, still holds VALUE."""
    out: list[str] = []
    if isinstance(m, BaseModel):
        kind = type(m)
        text = content_names(kind) | field_masking._ITEM_TEXT.get(kind, frozenset())
        for name in kind.model_fields:
            v = getattr(m, name, None)
            if name in text:
                out += [f"{at}.{name}" for s in _strings(v) if VALUE.lower() in s.lower()]
            out += _unmasked(v, f"{at}.{name}")
    elif isinstance(m, list | tuple):
        for i, v in enumerate(m):
            out += _unmasked(v, f"{at}[{i}]")
    elif isinstance(m, dict):
        for k, v in m.items():
            out += _unmasked(v, f"{at}[{k}]")
    return out


def _strings(v: Any) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, list | tuple):
        return [s for x in v for s in _strings(x)]
    if isinstance(v, dict):
        return [s for x in v.values() for s in _strings(x)]
    return []


@pytest.mark.parametrize(
    "kind",
    [KnowledgeGetOutput, _SearchHit, _KnowledgeListEntry, GrepLine, KnowledgeOutlineOutput],
)
async def test_every_content_field_an_answer_serves_is_masked(
    world: ClassedWorld, kind: type[BaseModel]
) -> None:
    world.value("t/1", VALUE)
    answer = _filled(kind)
    assert _unmasked(answer)  # the sample reaches content fields
    if isinstance(answer, KnowledgeGetOutput):
        await field_masking.mask_document(ORG, answer, ("support", "t/1"))
    elif isinstance(answer, _SearchHit):
        await field_masking.mask_search_hits(ORG, [answer])
    elif isinstance(answer, _KnowledgeListEntry):
        await field_masking.mask_list_rows(ORG, [answer])
    elif isinstance(answer, GrepLine):
        await field_masking.mask_grep_lines(ORG, [answer])
    else:
        assert isinstance(answer, KnowledgeOutlineOutput)
        await field_masking.mask_outline(ORG, answer, ("support", "t/1"))
    assert _unmasked(answer) == []


async def test_a_linked_node_is_masked_by_its_own_items_values(world: ClassedWorld) -> None:
    world.value("t/1", VALUE)
    world.value("t/2", "ACME-9")
    seed = GraphNode(address="t/1", title=f"{VALUE} escalation", kind="doc", state="live", hop=0)
    seed._stored_at = ("support", "t/1")
    linked = GraphNode(address="t/2", title="ACME-9 and ACME-7", kind="doc", state="live", hop=1)
    linked._stored_at = ("support", "t/2")
    out = _fetched("Ticket text.")
    out.graph = Graph(nodes=[seed, linked], edges=[])
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.graph is not None
    masked_seed, masked_linked = out.graph.nodes
    assert masked_seed.title == f"{MASKED} escalation"
    # Each node by its own item's values: ACME-7 is no value of t/2.
    assert masked_linked.title == f"{MASKED} and ACME-7"
    assert seed.title == f"{VALUE} escalation"  # a copy: a cache may share the node


async def test_the_graph_of_several_documents_masks_a_node_by_its_item_and_an_edge_by_its_items(
    world: ClassedWorld,
) -> None:
    """Each node is masked by its own item, and an edge by the items it records, here its
    two ends: its attribute reads `masked` in the place of each one's value. Fails when
    an edge is masked by the node it is from alone."""
    world.value("t/1", VALUE)
    world.value("t/2", "ACME-9")
    one = GraphNode(address="t/1", title=f"{VALUE} escalation", kind="doc", state="live", hop=0)
    one._stored_at = ("support", "t/1")
    two = GraphNode(address="t/2", title="ACME-9 and ACME-7", kind="doc", state="live", hop=0)
    two._stored_at = ("support", "t/2")
    edge = GraphEdge(
        from_="t/2",
        to="t/1",
        relation="mentions",
        direction="out",
        authority="strong",
        basis="stated",
        asserters=["stated:text"],
        attributes={"note": "ACME-9 and ACME-7"},
        hop=1,
    )
    edge._masked_under = (("support", "t/2"), ("support", "t/1"))
    out = KnowledgeGetOutput(found=True, source_uri="")
    out.graph = Graph(nodes=[one, two], edges=[edge])
    await field_masking.mask_graph(ORG, out)
    assert out.graph is not None
    # A node by its own item: ACME-7 is no value of t/2.
    assert [n.title for n in out.graph.nodes] == [f"{MASKED} escalation", f"{MASKED} and ACME-7"]
    assert out.graph.edges[0].attributes == {"note": f"{MASKED} and {MASKED}"}
    assert one.title == f"{VALUE} escalation"  # a copy: a cache may share the node
    assert edge.attributes == {"note": "ACME-9 and ACME-7"}


async def test_an_edge_is_masked_once_by_the_names_and_values_of_every_item_it_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An edge that records two items stored in namespaces that hide different names
    reads `masked` under each name and in the place of each item's value, a value that
    holds the other item's among them, each cell and the one text counted once under the
    fetch's surface; an item it records whose namespace hides no name adds nothing, and
    the one values read names the two that do. With the values past one read's bound the
    text reads `masked` whole. Fails when the graph's values read leaves out an item only
    an edge records, or the edge is masked in a pass per item."""
    declared = [*DECLARED, Declaration("sales", "owner", "contact", "facet:deals/owner")]
    world = classed_world(monkeypatch, declared)
    world.value("t/1", "ACME")
    world.value("d/1", "ACME-7", ns="sales", field="owner")
    keys = (("support", "t/1"), ("sales", "d/1"), ("open", "x/1"))

    async def served(attributes: dict[str, str]) -> dict[str, str]:
        """The attributes a graph of the one edge serves, the edge recording `keys`."""
        edge = GraphEdge(
            from_="d/1",
            to="t/1",
            relation="mentions",
            direction="in",
            authority="strong",
            basis="stated",
            asserters=["stated:text"],
            attributes=attributes,
            hop=1,
        )
        edge._masked_under = keys
        out = KnowledgeGetOutput(found=True, source_uri="")
        out.graph = Graph(nodes=[], edges=[edge])
        await field_masking.mask_graph(ORG, out)
        assert out.graph is not None
        return out.graph.edges[0].attributes

    joint = await served({"customer": "c", "owner": "o", "note": "ACME-7 for ACME"})

    assert joint == {"customer": MASKED, "owner": MASKED, "note": f"{MASKED} for {MASKED}"}
    assert world.counted == [("contact", "fetch", 2), ("customer_id", "fetch", 2)]
    assert [sorted(items) for items, _, _ in world.reads] == [sorted(keys[:2])]
    monkeypatch.setattr(settings, "knowledge_facets_per_item_max", 0)
    assert await served({"note": "nothing here names a value"}) == {"note": MASKED}


@pytest.mark.parametrize("several", [False, True], ids=["fetch", "several_documents"])
async def test_an_edge_is_masked_by_the_item_stored_where_it_records_beside_a_copy_shown_there(
    world: ClassedWorld, several: bool
) -> None:
    """An edge records where its items are stored. An answer that serves a mirrored copy
    shows it at the address of the namespace's own document, and an edge of the copy's
    node that the document asserts records both: its attribute reads `masked` in the
    place of each one's value, and the one values read names the two. Fails when an item
    an edge records is read as the copy an answer shows at its address."""
    mirror = "acl-0123456789abcdef01234567"
    world.owners[(ORG, mirror)] = "support"
    copy, own = (mirror, "t/1#src"), ("support", "t/1")
    world.value(copy[1], VALUE, ns=mirror)
    world.value(own[1], "ACME-9")
    seed = GraphNode(
        address="t/1",
        namespace="support",
        title=f"{VALUE} escalation",
        kind="doc",
        state="live",
        hop=0,
    )
    seed._stored_at = copy
    edge = GraphEdge(
        from_="t/1",
        to="t/2",
        relation="mentions",
        direction="out",
        authority="strong",
        basis="stated",
        asserters=["stated:text"],
        attributes={"note": "ACME-9 for ACME-7"},
        hop=1,
    )
    edge._masked_under = (copy, own)
    out = _fetched("Ticket text.")
    out.namespace = "support"
    out.graph = Graph(nodes=[seed], edges=[edge])
    if several:
        await field_masking.mask_graph(ORG, out)
    else:
        await field_masking.mask_document(ORG, out, copy)
    assert out.graph is not None
    assert out.graph.nodes[0].title == f"{MASKED} escalation"
    assert out.graph.edges[0].attributes == {"note": f"{MASKED} for {MASKED}"}
    assert [sorted(items) for items, _, _ in world.reads] == [sorted([copy, own])]


@pytest.mark.parametrize("several", [False, True], ids=["fetch", "several_documents"])
async def test_a_node_and_a_derived_links_projected_are_masked_by_the_item_stored_where_each_records_beside_a_copy_shown_there(
    world: ClassedWorld, several: bool
) -> None:
    """A node and a derived link's `projected` each record where their item is stored. An
    answer that serves a mirrored copy shows it at the address of the namespace's own
    document: a node that records the own document reads `masked` in the place of that
    document's value and keeps the copy's, a node that records the copy the reverse, and
    a `projected` read from the own document is masked by its values, with one values
    read that names the two. Fails when a place a node or a derived link records is read
    as the copy an answer shows at its address."""
    mirror = "acl-0123456789abcdef01234567"
    world.owners[(ORG, mirror)] = "support"
    copy, own = (mirror, "t/1#src"), ("support", "t/1")
    world.value(copy[1], VALUE, ns=mirror)
    world.value(own[1], "ACME-9")
    node = GraphNode(
        address="t/1",
        namespace="support",
        title="ACME-9 and ACME-7",
        kind="doc",
        state="live",
        hop=0,
    )
    edge = GraphEdge(
        from_="c/1",
        to="t/1",
        relation="fix_lines",
        direction="out",
        authority="strong",
        basis="inferred",
        asserters=[],
        hop=1,
        derived=True,
        via=[],
        projected={"summary": ["about ACME-9", "about ACME-7"]},
    )
    edge._projected_from = own
    out = _fetched("Ticket text.")
    out.namespace = "support"
    out.graph = Graph(nodes=[node], edges=[edge])
    if several:
        node._stored_at = copy
        await field_masking.mask_graph(ORG, out)
    else:
        node._stored_at = own
        await field_masking.mask_document(ORG, out, copy)
    assert out.graph is not None
    title = f"ACME-9 and {MASKED}" if several else f"{MASKED} and ACME-7"
    assert out.graph.nodes[0].title == title
    assert out.graph.edges[0].projected == {"summary": [f"about {MASKED}", "about ACME-7"]}
    assert [sorted(items) for items, _, _ in world.reads] == [sorted([copy, own])]


async def _values_read(
    items: Sequence[tuple[str, str]], pairs: Sequence[tuple[str, str]]
) -> Statement:
    """The one statement a values read of `items` under `pairs` sends, with the limit 7."""
    ch = RecordingCH().on("FROM loom.document_facet_items", [])
    assert await store.item_values(ORG, items, pairs, limit=7, ch=ch) == []
    [sent] = ch.calls
    return sent


@pytest.mark.parametrize("split", ["items", "pairs"])
async def test_the_values_read_binds_each_list_in_as_many_parameters_as_it_needs(
    split: str,
) -> None:
    """A list longer than one form field carries is bound in several parameters of the
    one statement: each fits a field, together they hold the list in its order, each
    value once, and their terms are joined inside one pair of parentheses, so the other
    list and the limit still bound every row. Fails when one parameter holds the list
    whole, which ClickHouse refuses past its field limit."""
    long = [("support", f"t/{n:06d}") for n in range(4_000)]
    short = [("support", "t/1")]
    assert not ch_params.fits(long)

    sent = await _values_read(*((long, short) if split == "items" else (short, long)))

    names = [name for name in sent.params if name == split or name.startswith(f"{split}_")]
    bound = [sent.params[name] for name in names]
    assert len(bound) > 1 and all(ch_params.fits(part) for part in bound)
    assert [value for part in bound for value in part] == long
    column = "(namespace, source_uri)" if split == "items" else "(namespace, field)"
    terms = " OR ".join(f"{column} IN {{{name}:Array(Tuple(String, String))}}" for name in names)
    assert f" AND ({terms}) " in sent.sql
    other = "pairs" if split == "items" else "items"
    assert sent.params[other] == short and f"{{{other}:Array(Tuple(String, String))}}" in sent.sql
    assert sent.sql.endswith(" LIMIT {lim:UInt32}") and sent.params["lim"] == 7
    assert set(sent.params) == {"org", "lim", other, *names}


async def test_a_values_read_whose_lists_fit_binds_each_whole_in_the_same_statement() -> None:
    """Two lists that each fit one form field are bound whole, one parameter each, in
    the statement the analyzer corpus holds for this read."""
    items, pairs = [("support", "t/1"), ("support", "t/2")], [("support", "customer")]

    sent = await _values_read(items, pairs)

    assert sent.sql == (
        "SELECT DISTINCT namespace, source_uri, field, value, toString(value_type) AS value_type "
        "FROM loom.document_facet_items "
        "WHERE org = {org:String} "
        "AND (namespace, source_uri) IN {items:Array(Tuple(String, String))} "
        "AND (namespace, field) IN {pairs:Array(Tuple(String, String))} "
        "LIMIT {lim:UInt32}"
    )
    assert sent.params == {"org": ORG, "items": items, "pairs": pairs, "lim": 7}


def _derived_edge(to: str, values: list[str], end: tuple[str, str] | None) -> GraphEdge:
    edge = GraphEdge(
        from_="c/1",
        to=to,
        relation="fix_lines",
        direction="out",
        authority="strong",
        basis="inferred",
        asserters=[],
        hop=1,
        derived=True,
        via=[],
        projected={"customer": values},
    )
    edge._projected_from = end
    return edge


def _derived_graph(*edges: GraphEdge) -> KnowledgeGetOutput:
    """An answer read in `eng` whose derived links reach `ops/i/9` and `eng/c/2`."""
    nodes = []
    for ns, uri in (("eng", "c/1"), ("ops", "i/9"), ("eng", "c/2")):
        node = GraphNode(address=uri, namespace=ns, title="Item", kind="doc", state="live", hop=0)
        node._stored_at = (ns, uri)
        nodes.append(node)
    out = KnowledgeGetOutput(found=True, source_uri="c/1", namespace="eng", content="Change.")
    out.graph = Graph(nodes=nodes, edges=list(edges))
    return out


@pytest.mark.parametrize("several", [False, True], ids=["fetch", "several_documents"])
async def test_a_derived_links_projected_values_are_masked_by_the_end_they_were_read_from(
    world: ClassedWorld, several: bool
) -> None:
    """The path starts in `eng`, which classes nothing, and ends in `ops`, which classes
    `customer`: the end's values read masked there, and the values of an end in `eng`
    read as stored, whichever item the edge is from."""
    world.declared = [Declaration("ops", "customer", "customer_id", "facet:incidents/customer")]
    world.value("i/9", VALUE, ns="ops")
    out = _derived_graph(
        _derived_edge("i/9", [VALUE], ("ops", "i/9")),
        _derived_edge("c/2", ["ACME-1"], ("eng", "c/2")),
    )
    if several:
        await field_masking.mask_graph(ORG, out)
    else:
        await field_masking.mask_document(ORG, out, ("eng", "c/1"))
    assert out.graph is not None
    assert [e.projected for e in out.graph.edges] == [
        {"customer": [MASKED]},
        {"customer": ["ACME-1"]},
    ]


@pytest.mark.parametrize("several", [False, True], ids=["fetch", "several_documents"])
async def test_a_derived_links_projected_values_from_an_unknown_end_are_withheld(
    world: ClassedWorld, several: bool
) -> None:
    world.declared = [Declaration("ops", "customer", "customer_id", "facet:incidents/customer")]
    world.value("i/9", VALUE, ns="ops")
    out = _derived_graph(_derived_edge("i/9", [VALUE], None))
    if several:
        await field_masking.mask_graph(ORG, out)
    else:
        await field_masking.mask_document(ORG, out, ("eng", "c/1"))
    assert out.graph is not None and out.graph.edges[0].projected is None


async def test_the_drafts_of_an_address_that_holds_no_document_are_masked(
    world: ClassedWorld,
) -> None:
    world.value("t/1", VALUE)
    out = KnowledgeGetOutput(found=False, source_uri="t/1")
    out.drafts = [_draft(f"{VALUE} follow-up", f"Call {VALUE} back.")]
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.drafts is not None
    (d,) = out.drafts
    assert (d.title, d.content) == (f"{MASKED} follow-up", f"Call {MASKED} back.")
    assert d.content_sha256 == ""  # a hash of the masked text would confirm a guess


async def test_a_model_naming_a_mirrored_copys_address_is_masked_by_the_copys_values(
    world: ClassedWorld,
) -> None:
    mirror = "acl-0123456789abcdef01234567"
    world.owners[(ORG, mirror)] = "support"
    world.value("t/1#src", VALUE, ns=mirror)
    out = _fetched("Ticket text.")
    out.namespace = "support"
    seed = GraphNode(
        address="t/1",
        namespace="support",
        title=f"{VALUE} escalation",
        kind="doc",
        state="live",
        hop=0,
    )
    out.graph = Graph(nodes=[seed], edges=[])
    await field_masking.mask_document(ORG, out, (mirror, "t/1#src"))
    assert out.graph is not None and out.graph.nodes[0].title == f"{MASKED} escalation"


async def test_every_draft_of_an_item_that_holds_a_value_drops_its_hash(
    world: ClassedWorld,
) -> None:
    """One draft is served with its text by `draft_id` and in `drafts` without it: a hash
    kept on either would confirm a value guessed into the masked text."""
    world.value("t/1", VALUE)
    out = _fetched("Ticket text.")
    out.draft = _draft("Draft", "Nothing classed.")
    out.drafts = [_draft("Draft", "")]
    shared = out.drafts[0]
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.draft is not None and out.draft.content_sha256 == ""
    assert [d.content_sha256 for d in out.drafts] == [""]
    assert shared.content_sha256 == "1" * 64  # a copy: a cache may share the draft


async def test_a_draft_of_an_item_that_holds_no_value_keeps_its_hash(world: ClassedWorld) -> None:
    out = _fetched("Ticket text.")
    out.draft = _draft("Draft", "Nothing classed.")
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.facets == {"customer": [MASKED], "priority": ["high"]}
    assert out.draft is not None and out.draft.content_sha256 == "1" * 64


async def test_a_fetch_whose_title_alone_holds_a_value_drops_the_text_digest(
    world: ClassedWorld,
) -> None:
    world.value("t/1", VALUE)
    out = _fetched("Ticket text.")
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.content == "Ticket text." and out.title == f"{MASKED} escalation"
    assert out.content_sha256 is None


async def test_a_fetch_moves_a_kept_facets_text_span_into_the_masked_text(
    world: ClassedWorld,
) -> None:
    world.value("t/1", VALUE)
    text = "For ACME-7: priority high."
    out = _fetched(text)
    out.facet_explain = [
        KnowledgeFacetExplain(
            field="priority",
            value="high",
            type="enum",
            rule_id="p",
            input="text",
            span=(text.index("high"), text.index("high") + 4),
        )
    ]
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.facet_explain is not None and out.content is not None
    (e,) = out.facet_explain
    assert e.span is not None and out.content[e.span[0] : e.span[1]] == "high"


async def test_a_search_hit_whose_item_may_be_masked_serves_no_text_range(
    world: ClassedWorld,
) -> None:
    world.value("t/1", VALUE)
    hit = _hit("A chunk with nothing classed.", text_range=TextRange(char_start=40, char_end=69))
    await field_masking.mask_search_hits(ORG, [hit])
    assert hit.text_range is None
    placed = TextRange(char_start=0, char_end=8)
    plain = _hit("A chunk.", ns="sales", uri="s/1", text_range=placed)
    await field_masking.mask_search_hits(ORG, [plain])
    assert plain.text_range == placed


async def test_a_span_outside_the_chunk_is_counted_once(world: ClassedWorld) -> None:
    world.value("t/1", VALUE)
    hit = _hit(f"Order for {VALUE} shipped", span=f"for {VALUE}", span_start=0, span_end=3)
    await field_masking.mask_search_hits(ORG, [hit])
    assert hit.span == f"for {MASKED}"
    assert hit.content[hit.span_start : hit.span_end] == hit.span
    assert world.counted == [("customer_id", "search", 1)]


async def test_a_grep_line_and_its_context_are_masked(world: ClassedWorld) -> None:
    world.value("t/1", VALUE)
    line = GrepLine(
        namespace="support",
        source_uri="t/1",
        line=2,
        text=f"Customer {VALUE}",
        context_before=[f"{VALUE} called"],
        context_after=["Nothing here"],
    )
    await field_masking.mask_grep_lines(ORG, [line])
    assert line.text == f"Customer {MASKED}" and line.context_before == [f"{MASKED} called"]
    assert line.context_after == ["Nothing here"]
    assert world.counted == [("customer_id", "grep", 2)]


async def test_a_grep_line_cut_around_its_match_masks_the_value_the_cut_splits(
    world: ClassedWorld,
) -> None:
    """A line past LINE_CHARS_MAX is served cut, with CUT on each cut side: a value the
    cut splits is masked in part past the mark, and an uncut line's ends are whole."""
    world.value("t/1", "alice@example.com")
    world.value("t/1", "ACME-7")
    kept = "x" * (LINE_CHARS_MAX - len("ice@example.com, ") - len(", ACM"))
    line = GrepLine(
        namespace="support",
        source_uri="t/1",
        line=1,
        text=f"{CUT}ice@example.com, {kept}, ACM{CUT}",
        context_before=["ACM is a word here"],
    )
    await field_masking.mask_grep_lines(ORG, [line])
    assert line.text == f"{CUT}{MASKED}, {kept}, {MASKED}{CUT}"
    assert line.context_before == ["ACM is a word here"]


async def test_an_outline_masks_its_title_and_section_text(world: ClassedWorld) -> None:
    world.value("t/1", VALUE)
    out = KnowledgeOutlineOutput(
        found=True,
        source_uri="t/1",
        title=f"{VALUE} runbook",
        section_content=f"Call {VALUE} first.",
    )
    await field_masking.mask_outline(ORG, out, ("support", "t/1"))
    assert (out.title, out.section_content) == (f"{MASKED} runbook", f"Call {MASKED} first.")


async def test_an_outline_masks_a_value_as_a_heading_and_a_compared_text_spell_it(
    world: ClassedWorld,
) -> None:
    """Fails when the title, the path or the address of an outline's section holds a value
    of a class the caller lacks with each run of whitespace one space, as a heading is
    cleaned, or in the form quotes are compared in, or when the outline is not counted
    once."""
    stored = "\uff21\uff23\uff2d\uff25\u00a0Corp"
    spaced, compared = " ".join(stored.split()), compared_text(stored)
    assert len({stored, spaced, compared}) == 3
    world.value("t/1", stored)

    def section(heading: str) -> _OutlineEntry:
        return _OutlineEntry(
            path=["Plans", heading],
            title=heading,
            depth=2,
            chunk_idxs=[0],
            chars=40,
            address=heading,
        )

    out = KnowledgeOutlineOutput(
        found=True,
        source_uri="t/1",
        sections=[section(f"{spaced} renewal"), section(f"{compared} terms")],
    )
    await field_masking.mask_outline(ORG, out, ("support", "t/1"))
    assert [(s.title, s.path, s.address) for s in out.sections] == [
        (f"{MASKED} renewal", ["Plans", f"{MASKED} renewal"], f"{MASKED} renewal"),
        (f"{MASKED} terms", ["Plans", f"{MASKED} terms"], f"{MASKED} terms"),
    ]
    # One count for the answer, of the three texts of each section.
    assert world.counted == [("customer_id", "outline", 6)]


# A heading as it is cleaned, with a letter beside the value where its markup stood.
_JOINED = "ACME CorpTM renewal"
_JOINED_MASKED = f"{MASKED} renewal"


async def test_an_outline_masks_a_value_inside_a_longer_word_of_a_cleaned_heading(
    world: ClassedWorld,
) -> None:
    """Fails when the path, the title or the address of an outline's section, or the
    section or the path a mark of it names, holds a value of a class the caller lacks
    inside a longer word and does not read `masked` in place of that word; or when the
    outline's title, its section text or the mark's note reads `masked` in place of a
    longer word that begins with the value."""
    world.value("t/1", "ACME Corp")
    at = datetime(2030, 1, 2, tzinfo=UTC)
    mark = MarkOut(
        mark_id="m1",
        cause="code",
        section=_JOINED,
        section_path=["Plans", _JOINED],
        state="changed",
        demotes=True,
        sorts_last=False,
        change_readable=True,
        since=at,
        changed_at=at,
        note="ACME Corporation moved; ACME Corp did not",
    )
    entry = _OutlineEntry(
        path=["Plans", _JOINED],
        title=_JOINED,
        depth=2,
        chunk_idxs=[0],
        chars=40,
        address=_JOINED,
        mark=mark,
    )
    out = KnowledgeOutlineOutput(
        found=True,
        source_uri="t/1",
        title="ACME Corporation runbook for ACME Corp",
        section_content="ACME Corporation and ACME Corp",
        sections=[entry],
    )

    await field_masking.mask_outline(ORG, out, ("support", "t/1"))

    (served,) = out.sections
    assert served.mark is not None
    assert (served.path, served.title, served.address) == (
        ["Plans", _JOINED_MASKED],
        _JOINED_MASKED,
        _JOINED_MASKED,
    )
    assert (served.mark.section, served.mark.section_path) == (
        _JOINED_MASKED,
        ["Plans", _JOINED_MASKED],
    )
    assert served.mark.note == f"ACME Corporation moved; {MASKED} did not"
    assert out.title == f"ACME Corporation runbook for {MASKED}"
    assert out.section_content == f"ACME Corporation and {MASKED}"


async def test_a_hit_masks_a_value_inside_a_longer_word_of_its_section(
    world: ClassedWorld,
) -> None:
    """Fails when a hit's section or its path holds a value of a class the caller lacks
    inside a longer word and does not read `masked` in place of that word, or when its
    content reads `masked` in place of a longer word that begins with the value."""
    world.value("t/1", "ACME Corp")
    hit = _hit("ACME Corporation and ACME Corp", section=_JOINED, section_path=["Plans", _JOINED])

    await field_masking.mask_search_hits(ORG, [hit])

    assert (hit.section, hit.section_path) == (_JOINED_MASKED, ["Plans", _JOINED_MASKED])
    assert hit.content == f"ACME Corporation and {MASKED}"


async def test_a_fetch_masks_a_value_inside_a_longer_word_of_a_heading_line(
    world: ClassedWorld,
) -> None:
    """A text rendered from a file's blocks writes each heading in a line of its own, as
    it is cleaned. Fails when the heading line of a fetched text holds a value of a class
    the caller lacks inside a longer word and does not read `masked` in place of that
    word, when the paragraph that holds the value on whole words does not read `masked`
    at it, or when the answer is not counted as a fetch of that text is."""
    world.value("t/1", "ACME Corp")
    out = _fetched(f"Customer: ACME Corp\n\n## {_JOINED}\n\nThe plan is the annual one.")

    await field_masking.mask_document(ORG, out, ("support", "t/1"))

    assert out.content == (
        f"Customer: {MASKED}\n\n## {_JOINED_MASKED}\n\nThe plan is the annual one."
    )
    assert out._served is not None and out._served.text == out.content
    assert (out.body_total, out.content_sha256) == (len(out.content), None)
    # The content, and the hidden field's cell in `metadata`, in `properties` and, once
    # for `facets` and its explanation, there.
    assert world.counted == [("customer_id", "fetch", 4)]


async def test_a_grep_line_masks_a_value_inside_a_longer_word_of_a_heading_line(
    world: ClassedWorld,
) -> None:
    """Fails when a matched line or a context line of a grep that is a heading line holds
    a value of a class the caller lacks inside a longer word and does not read `masked`
    in place of that word, or when the two are not counted."""
    world.value("t/1", "ACME Corp")
    line = GrepLine(
        namespace="support",
        source_uri="t/1",
        line=3,
        text=f"## {_JOINED}",
        context_before=[f"## {_JOINED}"],
        context_after=["Nothing here"],
    )

    await field_masking.mask_grep_lines(ORG, [line])

    assert (line.text, line.context_before) == (f"## {_JOINED_MASKED}", [f"## {_JOINED_MASKED}"])
    assert line.context_after == ["Nothing here"]
    assert world.counted == [("customer_id", "grep", 2)]


async def test_a_list_preview_cut_inside_a_heading_line_masks_a_value_inside_a_longer_word(
    world: ClassedWorld,
) -> None:
    """Fails when the preview of a list row ends inside a heading line, its third line,
    that holds a value of a class the caller lacks inside a longer word, and does not
    read `masked` in place of that word, or is not counted once."""
    world.value("t/1", "ACME Corp")
    row = _KnowledgeListEntry(
        namespace="support",
        source_uri="t/1",
        title="Plans",
        content_preview=f"# Plans\n\n## {_JOINED[:-4]}",
        tags=[],
        ingested_at=datetime(2030, 1, 2, tzinfo=UTC),
        chunk_count=1,
        superseded=False,
    )
    assert row.content_preview == "# Plans\n\n## ACME CorpTM ren"

    await field_masking.mask_list_rows(ORG, [row])

    assert row.content_preview == f"# Plans\n\n## {MASKED} ren"
    assert world.counted == [("customer_id", "list", 1)]


async def test_a_heading_a_renderer_of_a_files_blocks_writes_masks_a_value_inside_a_longer_word(
    world: ClassedWorld,
) -> None:
    """Fails when the line either renderer of a file's blocks writes for a heading, or
    that line as a quoted page holds it, holds a value of a class the caller lacks
    inside a longer word and does not read `masked` in place of that word, or when the
    three texts are not counted."""
    world.value("t/1", "ACME Corp")
    artifact = Artifact(
        format="html",
        parser="test",
        parser_version="1",
        blocks=(Block(id="b0", type="heading", text=_JOINED, depth=2),),
        coverage=Coverage(unit="chars", total=len(_JOINED), extracted=len(_JOINED)),
    )
    text = ingest_run.render_text(artifact).content
    markdown = convert.artifact_markdown(artifact).content
    url = "https://a.example.com/x"
    quoted = unfurl.quote_block(url, datetime(2030, 1, 2, tzinfo=UTC), markdown)

    masked = await field_masking.masked_texts(
        ORG, [(("support", "t/1"), t) for t in (text, markdown, quoted)], "fetch"
    )

    assert [m.text for m in masked] == [
        f"## {_JOINED_MASKED}",
        f"## {_JOINED_MASKED}",
        f"> Unfurled from {url} at 2030-01-02T00:00:00Z\n>\n> ## {_JOINED_MASKED}",
    ]
    assert world.counted == [("customer_id", "fetch", 3)]


async def test_a_request_that_reads_the_class_reads_a_cleaned_heading_as_stored(
    world: ClassedWorld,
) -> None:
    world.value("t/1", "ACME Corp")
    world.held["support"] = Held(False, frozenset({"customer_id"}))
    path = f"Plans > {_JOINED}"

    (m,) = await field_masking.masked_texts(
        ORG, [(("support", "t/1"), path)], "outline", cleaned=True
    )

    assert (m.text, m.cuts, world.reads, world.counted) == (path, (), [], [])


def test_every_field_read_as_a_cleaned_heading_is_a_content_field_of_its_model() -> None:
    """Fails when a model renames a field, or stops tagging it as content, and the tables
    of the fields that spell cleaned headings keep its name."""
    for kind, names in field_masking._CLEANED.items():
        assert names <= set(kind.model_fields) & content_names(kind), kind
    models = [
        kind
        for module in (models_anchors, models_covering, models_inspect, models_knowledge)
        for kind in vars(module).values()
        if isinstance(kind, type) and issubclass(kind, BaseModel)
    ]
    for name in field_masking._CLEANED_NAMES:
        assert any(name in kind.model_fields and name in content_names(kind) for kind in models)


def test_every_field_read_as_a_composed_line_is_a_content_field_of_its_model() -> None:
    """Fails when a model renames a field, or stops tagging it as content, and the table
    of the lines the file hook composes keeps its name; or when that table names a field
    that is also read as a text that spells cleaned headings or as one cut out of a
    longer text."""
    for kind, names in field_masking._COMPOSED.items():
        assert names <= set(kind.model_fields) & content_names(kind), kind
        read_otherwise = (
            field_masking._CLEANED_NAMES
            | field_masking._CLEANED.get(kind, frozenset())
            | field_masking._WINDOWS.get(kind, frozenset())
        )
        assert names.isdisjoint(read_otherwise), kind


def test_every_mapping_keyed_by_a_text_is_a_content_mapping_of_its_model() -> None:
    """Fails when a model renames a field, or stops tagging it as content, and the table
    of the mappings keyed by a text of the item keeps its name; or when that table names
    a field that is no mapping from a text to a text."""
    for kind, names in field_masking._TEXT_KEYED.items():
        assert names <= set(kind.model_fields) & content_names(kind), kind
        for name in names:
            assert kind.model_fields[name].annotation == dict[str, str], (kind, name)


_FENCED_LINE = "  - x (title: <<data title 9b6d5193>> Billing spec <</data 9b6d5193>>)"


async def test_a_composed_line_is_read_as_one_text_but_its_marker_words_and_counted_once(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A line the file hook composes is read as one text by whole words, with the marker
    words of its `data` blocks left as composed. Fails when the `<<data`, the `<</data`
    or the code of a marker that is a value of a class the caller lacks reads `masked` in
    such a line; when the label of a marker or a word of the fenced text that is a value
    does not; when the line is counted once for each range replaced; when the keyword is
    lost in a mapping of lines or reaches a field the table of composed lines does not
    name; or when the line of an item whose values could not all be read does not read
    `masked` whole."""
    for value in ("data", "9b6d5193", "title", "Billing"):
        world.value("t/1", value)
    item = ("support", "t/1")
    masking = await field_masking.page_masking(ORG, [], also=[item])
    assert masking is not None

    composed = masking.text(item, _FENCED_LINE, composed=True)

    assert composed == (
        f"  - x ({MASKED}: <<data {MASKED} 9b6d5193>> {MASKED} spec <</data 9b6d5193>>)"
    )
    assert masking.counts() == {"customer_id": 1}
    by_whole_words = masking.text(item, _FENCED_LINE)
    assert by_whole_words == (
        f"  - x ({MASKED}: <<{MASKED} {MASKED} {MASKED}>> {MASKED} spec <</{MASKED} {MASKED}>>)"
    )
    lines = CheckoutLinesOut(
        marking_commit="0" * 40,
        gone_names=["data", _FENCED_LINE],
        changes="  - x: the checkout changes the section",
        still_names={"validate": _FENCED_LINE},
        predates="  - x: the checkout predates the mark",
    )
    await field_masking.mask_answers(ORG, [(item, lines)], "outline")
    assert lines.still_names == {"validate": composed}
    assert lines.gone_names == [MASKED, by_whole_words]

    monkeypatch.setattr(settings, "knowledge_facets_per_item_max", 0)
    unread = await field_masking.page_masking(ORG, [], also=[item])
    assert unread is not None and unread.text(item, _FENCED_LINE, composed=True) == MASKED


def _still(names: Mapping[str, str]) -> CheckoutLinesOut:
    """Checkout lines that hold `names`, each gone name with its line, and no other text
    a value stands in."""
    return CheckoutLinesOut(
        marking_commit="0" * 40, gone_names=[], changes="c", still_names=dict(names), predates="p"
    )


async def test_a_mapping_keyed_by_a_text_leaves_out_each_entry_whose_key_the_mask_replaces_any_of(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mapping keyed by a text of the item (`_TEXT_KEYED`) is walked without each entry
    whose key the item's masking replaces any of: the key is read by whole words and
    counted as any text is, and the line under it is not read. Fails when the line of an
    entry is read before its key is, or a key is read and not counted; when a key is read
    with a cut side, or is compared with its masked text in place of the ranges replaced;
    when the value under a key that is the name of a hidden field does not read `masked`;
    when a mapping that keeps every entry is copied; or when a key is read only for an
    item whose values were all read."""
    world.value("t/1", "validate")
    world.value("t/1", "masked")
    item = ("support", "t/1")
    kept = "  - x: the section still names validated"
    dated = "  - x: the section still names date"
    lines = _still(
        {
            "validate": "  - x: the section still names validate",
            "parse.validate": "  - x: the section still names parse.validate",
            "validated": kept,
            "masked": "  - x: the section still names masked",
            "date": dated,
            "customer": "  - x: the section still names customer",
        }
    )

    await field_masking.mask_answers(ORG, [(item, lines)], "outline")

    assert lines.still_names == {"validated": kept, "date": dated, "customer": MASKED}
    assert world.counted == [("customer_id", "outline", 4)]  # three keys and one cell

    world.counted.clear()
    whole = _still({"validated": kept, "parse": "  - x: the section still names parse"})
    built = whole.still_names
    await field_masking.mask_answers(ORG, [(item, whole)], "outline")
    assert whole.still_names is built and world.counted == []

    monkeypatch.setattr(settings, "knowledge_facets_per_item_max", 0)
    unread = _still({"validated": kept})
    await field_masking.mask_answers(ORG, [(item, unread)], "outline")
    assert (unread.still_names, unread.changes) == ({}, MASKED)


@pytest.mark.parametrize(
    ("value", "read"),
    [
        pytest.param(
            "title 9b6d5193",
            f"  - x (title: <<data {MASKED} 9b6d5193>> Billing spec <</data 9b6d5193>>)",
            id="the label and the code",
        ),
        pytest.param(
            "data title",
            f"  - x (title: <<data {MASKED} 9b6d5193>> Billing spec <</data 9b6d5193>>)",
            id="data and the label",
        ),
        pytest.param(
            "spec <</data",
            f"  - x (title: <<data title 9b6d5193>> Billing {MASKED}<</data 9b6d5193>>)",
            id="a word and the marker word after it",
        ),
        pytest.param(
            "title: <<data title 9b6d5193>> Billing",
            f"  - x ({MASKED}<<data {MASKED} 9b6d5193>>{MASKED} spec <</data 9b6d5193>>)",
            id="a whole opening marker",
        ),
        pytest.param(
            "spec <</data 9b6d5193>>)",
            f"  - x (title: <<data title 9b6d5193>> Billing {MASKED}<</data 9b6d5193>>{MASKED}",
            id="a whole closing marker",
        ),
        pytest.param(
            _FENCED_LINE,
            f"{MASKED}<<data {MASKED} 9b6d5193>>{MASKED}<</data 9b6d5193>>{MASKED}",
            id="the whole line",
        ),
        pytest.param("9b6d5193", _FENCED_LINE, id="the code alone"),
        pytest.param("data", _FENCED_LINE, id="data alone"),
    ],
)
async def test_a_value_across_a_marker_word_of_a_composed_line_reads_masked_on_each_side(
    world: ClassedWorld, value: str, read: str
) -> None:
    """A composed line is read as one text by whole words. Fails when a value of a class
    the caller lacks that runs across a marker word of a `data` block (the label and the
    code, `data` and the label, a word and the marker word after it, a whole opening
    marker, a whole closing marker, the whole line) does not read `masked` in each piece
    of it outside the marker words; when a marker word it runs over, or the blank that
    leads the label, does not stand as composed, so that the line no longer holds its
    opening or its closing marker; when the line is not counted once; or when a marker
    word that is a value (the code, `data`) does not stand as composed, is counted, or
    leaves a line that is not the one handed in."""
    world.value("t/1", value)
    item = ("support", "t/1")
    masking = await field_masking.page_masking(ORG, [], also=[item])
    assert masking is not None

    composed = masking.text(item, _FENCED_LINE, composed=True)

    assert composed == read and prompt_fence.has_fence(composed)
    unchanged = read == _FENCED_LINE
    assert masking.counts() == ({} if unchanged else {"customer_id": 1})
    assert (composed is _FENCED_LINE) == unchanged


async def test_an_open_drafts_cleared_sections_and_a_markers_off_sections_mask_a_value_inside_a_longer_word(
    world: ClassedWorld,
) -> None:
    """Fails when a section address an open draft clears or a section a marker turns
    off holds a value of a class the caller lacks inside a longer word and does not read
    `masked` in place of that word; or when the draft's change note, a name a checkout
    lists as gone or a checkout line, which the file hook composes around a location it
    has read, reads `masked` in place of a longer word that begins with the value."""
    world.value("t/1", "ACME Corp")
    item = ("support", "t/1")
    draft = OpenDraftOut(
        draft_id="d1",
        author="human:u1",
        author_kind="person",
        age_s=60,
        clears_marks=[f"Plans > {_JOINED}"],
        change_note="ACME Corporation moved; ACME Corp did not",
    )
    lines = CheckoutLinesOut(
        marking_commit="0" * 40,
        gone_names=["ACME Corporation"],
        changes=f"  - {_JOINED_MASKED}: ACME Corporation moved; ACME Corp did not",
        still_names={"validate": f"  - {_JOINED_MASKED}: it still names ACME Corporation"},
        predates=f"  - {_JOINED_MASKED}: the checkout predates ACME Corporation",
    )
    automatic = AutomaticOut(allowed=True, off_sections=[_JOINED])

    await field_masking.mask_answers(
        ORG, [(item, draft), (item, lines), (item, automatic)], "outline"
    )

    assert draft.clears_marks == [f"Plans > {_JOINED_MASKED}"]
    assert draft.change_note == f"ACME Corporation moved; {MASKED} did not"
    assert (lines.changes, lines.still_names, lines.predates) == (
        f"  - {_JOINED_MASKED}: ACME Corporation moved; {MASKED} did not",
        {"validate": f"  - {_JOINED_MASKED}: it still names ACME Corporation"},
        f"  - {_JOINED_MASKED}: the checkout predates ACME Corporation",
    )
    assert lines.gone_names == ["ACME Corporation"]
    assert automatic.off_sections == [_JOINED_MASKED]


async def test_a_download_masks_the_text_and_refuses_an_original_with_a_value(
    world: ClassedWorld,
) -> None:
    world.value("t/1", VALUE)
    item = await field_masking.item_masking(ORG, ("support", "t/1"))
    assert item is not None and item.value_classes == {"customer_id"}
    assert item.text(f"Call {VALUE}") == f"Call {MASKED}"
    refused = field_masking.original_refused(item)
    assert refused.status_code == 403 and refused.extra["reason"] == "field_class_not_granted"
    assert '"customer_id"' in refused.message
    # An item that holds no value under a hidden name serves its original.
    clean = await field_masking.item_masking(ORG, ("support", "t/2"))
    assert clean is not None and not clean.value_classes
    world.held["support"] = EVERY
    assert await field_masking.item_masking(ORG, ("support", "t/1")) is None


async def test_texts_kept_unmasked_are_masked_as_new_lists(world: ClassedWorld) -> None:
    world.value("t/1", VALUE)
    kept = [f"{VALUE} notes", "Plain"]
    (masked, other) = await field_masking.mask_texts(
        ORG, [(("support", "t/1"), kept), (("sales", "s/1"), ["ACME-7"])], "list"
    )
    assert masked == [f"{MASKED} notes", "Plain"] and other == ["ACME-7"]
    assert kept == [f"{VALUE} notes", "Plain"]
    assert world.counted == [("customer_id", "list", 1)]


async def test_a_live_run_whose_masking_cannot_be_read_serves_no_rows(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("down")

    monkeypatch.setattr(field_masking, "mask_live_results", down)
    rows = (("ACME-7",),)
    table = ResultTable(
        columns=(("customer", "String"),),
        rows=rows,
        total=1,
        total_exact=True,
        rows_sha256=rows_sha256(rows),
    )
    leg = SimpleNamespace(registration=SimpleNamespace(org=ORG))
    empty = dataclasses.replace(_leg(table), id="l2", table=None, rows=0)
    (refused, kept) = await broker._masked([leg, leg], [_leg(table), empty])  # type: ignore[list-item]
    assert (refused.state, refused.reason, refused.retry_after_s) == (
        "unavailable",
        "reach_unverified",
        5.0,
    )
    assert refused.table is None and refused.rows == 0
    assert kept is empty


# Every op a viewer or a writer calls that answers content is in exactly one of the four sets
# below, by what it does where a field class is hidden from the request: it masks the
# documents' titles and text it answers (`MASKING_OPS`), it refuses (`REFUSING_READS`), it
# serves no item (`WITHHOLDING_READS`), or its answer holds no document's title or text
# (`NO_DOCUMENT_TEXT`). A knowledge op may be named in the limits of the sharing page
# instead. An op that masks one part of its answer and reads a tracker binding for another
# is named once, among those that mask.
# The ops of another plane that mask: the documents part of a file read, the titles of the
# documents the labelled lists and a declassification's dry run name, the knowledge entries
# of a stack and of a context pack's, the passages of a run's reliance record, the
# documents a decision's answers name (those that rest on it and the one it was mined
# from), the passages an answer synthesizes from (`memory.ask`, and `memory.brief` over
# it), the rows of a live call, the repository docs a code context pack lists, the
# passages and the citations of an assistant's answer, and the headings a worklist's stale
# sections spell, with the notes and cleared sections of their documents' open drafts.
MASKING_OPS = {
    "memory.for_file", "governance.labelled_list", "governance.declassify", "memory.stack",
    "context.pack", "run.reliance", "decision.record", "decision.outcome", "memory.backlinks",
    "decision.review_queue", "search.query", "memory.history", "memory.get", "memory.get_by_id",
    "memory.ask", "memory.brief", "live.query", "code.context_pack", "assistant.ask",
    "namespace.worklist",
    "knowledge.search",
    "knowledge.get",
    "knowledge.list",
    "knowledge.grep",
    "knowledge.outline",
    "knowledge.source.live",
    "knowledge.synthesize",
    "knowledge.ingest_status",
    "knowledge.dataset_get",
    "knowledge.dataset_approve",
    "knowledge.covering",
    "knowledge.citations.check",
    "knowledge.update_metadata",
    "knowledge.draft_decide",
    *(f"knowledge.corrections.{verb}" for verb in ("open", "get", "cancel", "checkpoint", "close")),
}  # fmt: skip
# Each read that refuses, with the arguments its input needs beside org and namespace.
# `knowledge.query` first reads which of its items the caller reads (`_live_items`). The
# preview of an erasure names its namespaces in a list (`_refusing_input`).
REFUSING_READS: dict[str, dict[str, Any]] = {
    "knowledge.inspect": {},
    "knowledge.dedup_list": {},
    "knowledge.links.audit": {"action": "sample", "source": "tickets", "extractor": "ticket_refs"},
    "knowledge.source.inspect": {"name": "tickets"},
    "knowledge.source.held": {"name": "tickets"},
    "knowledge.query": {"datasets": [{"source_uri": "t/1", "dataset_id": "d1"}]},
    "insights.query": {"sql": "SELECT title FROM documents"},
    "erasure.speaker_preview": {
        "namespaces": ["support"],
        "identifiers": {"emails": ["u1@example.com"]},
    },
}
# Each read whose answer names the items of a tracker binding, read through the binding's
# gate: over Loom's store the gate serves no item where a class is hidden from the request
# in a read namespace it views (`loom_gate.read_scope`), and the list of backport gaps
# stores no row of such a binding.
WITHHOLDING_READS = frozenset({
    "tracker.answer", "tracker.component", "tracker.duplicate_check", "tracker.flaky",
    "tracker.item", "tracker.links", "tracker.release", "tracker.similar",
    "tracker.test_signal", "code.ask", "code.backport_gap", "code.backport_gaps",
    "code.bisect_candidates", "code.blame_range", "code.edit_context", "code.first_build",
    "code.grep", "code.history", "code.review_brief", "code.search", "code.symbol",
    "code.symbol_history", "code.why",
})  # fmt: skip
# Each op whose answer holds no document's title or text: its content is the text of its
# own plane (a memory, a decision's record, a task, a run, a skill, a conversation, a code
# index row, a namespace's card), an address, a count or a rule.
NO_DOCUMENT_TEXT = frozenset({
    "blacklist.list", "code.agent_use", "code.branch.diff", "code.callees", "code.callers",
    "code.catch_up", "code.changed_paths", "code.context_packs", "code.conventions",
    "code.coverage.watch", "code.coverage_claim", "code.diagram", "code.draft_doc",
    "code.draft_targets", "code.enclosing", "code.examples", "code.files", "code.impact",
    "code.index_errors", "code.index_status", "code.map", "code.outline", "code.path_guards",
    "code.pr_check", "code.read", "code.recent_commits", "code.rename_plan",
    "code.repo_group.list", "code.repo_group.set", "code.repos", "code.session_timeline",
    "code.setting_facts", "code.test_gate", "code.test_home", "code.tests_for", "code.trace",
    "code.verify", "code.verify_citations", "collection.list", "conflicts.allowlist_list",
    "conflicts.list", "conflicts.propose_revision", "context.fetch", "context.offload",
    "conversation.get", "conversation.list", "conversation.list_saved_messages",
    "conversation.search", "conversation.search_saved_messages", "conversation.threads",
    "decision.pr_block", "decision.precedents", "decision.review", "entity.history",
    "experiment.record", "facts.list", "facts.path", "facts.related", "facts.traverse",
    "hypothesis.record", "inbox.list", "learnings.list", "live.source.list", "memory.aggregate",
    "memory.append_batch", "memory.auto_retirements", "memory.bulk_get", "memory.bulk_set",
    "memory.chain", "memory.change_requests", "memory.changes", "memory.clean_up",
    "memory.consolidate", "memory.definitions.disputes", "memory.demonstrate", "memory.digests",
    "memory.evidence", "memory.export_evidence", "memory.health", "memory.import_curated",
    "memory.inspect", "memory.instructions_plan", "memory.lineage", "memory.list",
    "memory.move", "memory.outline", "memory.pin", "memory.proposals", "memory.provenance",
    "memory.recall", "memory.record.conflicts", "memory.record.history", "memory.record.query",
    "memory.record.write", "memory.related", "memory.search", "memory.search_trace",
    "memory.search_trace_log", "memory.set", "memory.set_aside", "memory.set_from_messages",
    "memory.suggestions", "memory.timeline", "memory.user_corrections.list",
    "memory_schema.list", "namespace.browse", "namespace.export_ontology", "namespace.get",
    "namespace.guide_get", "namespace.guide_history", "namespace.guide_set",
    "namespace.list_categories", "namespace.list_mine", "namespace.list_ontology",
    "namespace.ontology_verbs", "namespace.plan_ontology", "namespace.search_categories",
    "namespace.summary", "namespace.taxonomy", "namespace.try_ontology", "namespace.tune",
    "namespace.validate", "observe.record", "policy.list",
    "procedure.evolve", "procedure.fork", "procedure.list", "procedure.locate",
    "procedure.match", "procedure.revise", "profile.render", "profile.structured",
    "question.answer", "question.ask", "requirement.record", "run.active", "run.get",
    "run.intent", "run.list", "session.brief_get", "session.brief_list", "session.brief_save",
    "session.receipt", "skill.check", "skill.fork", "skill.get", "skill.list", "skill.save",
    "stewardship.get", "stewardship.list", "stewardship.review", "task.accept", "task.block",
    "task.cancel", "task.claim", "task.complete", "task.create", "task.defer", "task.fail",
    "task.get", "task.heartbeat", "task.history", "task.list", "task.progress", "task.pull",
    "task.reassign", "task.reopen", "task.resume", "task.unblock", "task.update",
    "task.updates", "task.wont_do", "tracker.contract", "working_memory.get",
    "working_memory.render",
})  # fmt: skip


def _refusing_input(op: str) -> dict[str, Any]:
    """The input of a refusing read of `support`: its arguments beside org and namespace,
    with no `namespace` for a read that names its namespaces in a list."""
    arguments = REFUSING_READS[op]
    place = {} if "namespaces" in arguments else {"namespace": "support"}
    return {"org": ORG, **place, **arguments}


def test_every_op_below_admin_that_answers_content_masks_refuses_withholds_or_holds_no_document() -> (
    None
):
    """Every op a viewer or a writer calls that returns content, a read or a write, audited
    or not, is in exactly one set: it masks, it refuses
    (`test_a_read_that_cannot_mask_refuses_where_a_class_is_hidden`), it serves no item, or
    its answer holds no document's title or text. A knowledge op may instead be named in
    the limits operators restrict a namespace by, and none holds no document: a namespace
    admin reads every class. Fails by name for an op in no set, a name the registry lacks
    and a name in two sets."""
    doc = (Path(__file__).resolve().parents[2] / "docs/architecture/sharing.md").read_text()
    limits = doc[doc.index("Limits, each served as it stands:") :]
    limits = limits[: limits.index("\n#")]
    sets = [MASKING_OPS, set(REFUSING_READS), WITHHOLDING_READS, NO_DOCUMENT_TEXT]
    placed = [name for names in sets for name in names]
    below = {
        op.name for op in ALL_OPERATIONS if op.required_role <= Role.WRITER and op.returns_content
    }
    in_no_set = sorted(
        name
        for name in below - set(placed)
        if not (name.startswith("knowledge.") and f"`{name}`" in limits)
    )
    assert in_no_set == []
    assert sorted(set(placed) - {op.name for op in ALL_OPERATIONS}) == []
    assert sorted(name for name in set(placed) if placed.count(name) > 1) == []
    assert sorted(name for name in NO_DOCUMENT_TEXT if name.startswith("knowledge.")) == []


def _live_items(
    monkeypatch: pytest.MonkeyPatch, *, absent: Sequence[str] = (), hidden: Sequence[str] = ()
) -> None:
    """The namespace's documents as `knowledge.query` reads them before any dataset row,
    `absent` holding none live and `hidden` left out by the label condition; a dataset row
    read fails the test."""

    async def served(_org: str, _ns: str, uris: Any, **_: Any) -> list[str]:
        return list(uris)

    async def live_versions(_org: str, _ns: str, uris: Any, **_: Any) -> dict[str, int]:
        return {u: 1 for u in uris if u not in absent}

    async def label_hidden(_org: str, _ns: str, uris: Any, **_: Any) -> set[str]:
        return set(uris) & set(hidden)

    async def at_version(*_: Any, **__: Any) -> Any:
        raise AssertionError("a dataset row was read")

    monkeypatch.setattr(copy_freshness, "served", served)
    monkeypatch.setattr(documents_store, "live_versions", live_versions)
    monkeypatch.setattr(documents_store, "label_hidden", label_hidden)
    monkeypatch.setattr(datasets_store, "at_version", at_version)


@pytest.mark.parametrize("op", sorted(REFUSING_READS))
async def test_a_read_that_cannot_mask_refuses_where_a_class_is_hidden(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Refused before any read of the items' text or rows, none of which the test stubs.
    Each is called as a person over HTTP, which a sample of the links audit needs."""
    monkeypatch.setattr(settings, "ch_analysis_enabled", True)
    _live_items(monkeypatch)
    world.value("t/1", VALUE)
    (declared,) = [o for o in ALL_OPERATIONS if o.name == op]
    body = declared.input_model.model_validate(_refusing_input(op))
    person = principal(
        "admin", org=ORG, namespaces=("support",), subject="ci", service_account=False
    )
    with acting_as(person), over_http(), pytest.raises(AuthInsufficientError) as refused:
        await declared.handler(body)
    assert refused.value.extra["reason"] == "field_class_not_granted"
    assert "customer_id" in refused.value.message


async def test_a_caller_who_reads_the_class_or_an_item_with_no_value_is_not_refused(
    world: ClassedWorld,
) -> None:
    world.value("t/1", VALUE)
    await field_masking.refuse_classed_items(ORG, [("support", "t/2")], "knowledge.query")
    await field_masking.refuse_hidden(ORG, ["sales"], "knowledge.inspect")
    world.held["support"] = Held(False, frozenset({"customer_id"}))
    await field_masking.refuse_hidden(ORG, ["support"], "knowledge.inspect")
    await field_masking.refuse_classed_items(ORG, [("support", "t/1")], "knowledge.query")


async def test_each_field_class_refusal_names_the_grants_that_may_lack_the_class(
    world: ClassedWorld,
) -> None:
    """Fails when a `field_class_not_granted` refusal says the caller's grant lacks the
    class, or names a value: a request reads a class only where each of its parties does,
    so each of the four names the grants that may lack it and not which one does."""
    world.value("t/1", VALUE)
    with pytest.raises(AuthInsufficientError) as hidden:
        await field_masking.refuse_hidden(ORG, ["support"], "knowledge.inspect")
    masking = await field_masking.masking_for(ORG, ["support"])
    with pytest.raises(AuthInsufficientError) as filtered:
        field_masking.refuse_hidden_filters(
            masking, [FacetPredicate(field="customer", values=(VALUE,))]
        )
    with pytest.raises(AuthInsufficientError) as computed:
        await field_masking.refuse_classed_items(ORG, [("support", "t/1")], "knowledge.query")
    item = await field_masking.item_masking(ORG, ("support", "t/1"))
    assert item is not None
    refusals = [hidden.value, filtered.value, computed.value, field_masking.original_refused(item)]
    grants = (
        "yours",
        "a bot or trusted caller the request runs through",
        "the audience it reads for",
    )
    for refused in refusals:
        assert refused.status_code == 403
        assert field_masking._GRANT_STEP in refused.message and "customer_id" in refused.message
        assert all(w in refused.message for w in grants)
        assert not any(w in refused.message for w in ("your access", "your grant", VALUE))
    assert [r.extra for r in refusals] == [
        {"reason": "field_class_not_granted"},
        {"reason": "field_class_not_granted", "field": "customer"},
        {"reason": "field_class_not_granted"},
        {"reason": "field_class_not_granted"},
    ]


@pytest.mark.parametrize("op", sorted(REFUSING_READS))
async def test_a_read_that_cannot_mask_answers_unavailable_where_a_role_could_not_be_read(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Where the class is hidden in a namespace whose classes were read while a role they
    rest on could not be, each read that refuses answers 503 `field_classes_unavailable`
    with its retry hint, in words that name neither the namespace nor the class."""
    monkeypatch.setattr(settings, "ch_analysis_enabled", True)
    _live_items(monkeypatch)
    world.value("t/1", VALUE)
    world.unverified.add("support")
    (declared,) = [o for o in ALL_OPERATIONS if o.name == op]
    body = declared.input_model.model_validate(_refusing_input(op))
    person = principal(
        "admin", org=ORG, namespaces=("support",), subject="ci", service_account=False
    )
    with (
        acting_as(person),
        over_http(),
        pytest.raises(field_masking.FieldClassesUnavailable) as refused,
    ):
        await declared.handler(body)
    e = refused.value
    assert (e.status_code, e.extra["reason"]) == (503, "field_classes_unavailable")
    assert e.extra["retry_after_s"] == 5
    assert "customer_id" not in e.message and "support" not in e.message


async def test_each_refusing_helper_answers_unavailable_where_a_role_could_not_be_read(
    world: ClassedWorld,
) -> None:
    """Each of the four answers 503 `field_classes_unavailable`, which the ledger files as
    the server's, where the class is hidden only in a namespace whose classes were read
    while a role they rest on could not be; the failed read is no note of the request's."""
    world.value("t/1", VALUE)
    world.unverified.add("support")
    with pytest.raises(field_masking.FieldClassesUnavailable) as hidden:
        await field_masking.refuse_hidden(ORG, ["support"], "knowledge.inspect")
    masking = await field_masking.masking_for(ORG, ["support"])
    with pytest.raises(field_masking.FieldClassesUnavailable) as filtered:
        field_masking.refuse_hidden_filters(
            masking, [FacetPredicate(field="customer", values=(VALUE,))]
        )
    with pytest.raises(field_masking.FieldClassesUnavailable) as computed:
        await field_masking.refuse_classed_items(ORG, [("support", "t/1")], "knowledge.query")
    item = await field_masking.item_masking(ORG, ("support", "t/1"))
    assert item is not None
    refusals = [hidden.value, filtered.value, computed.value, field_masking.original_refused(item)]
    for refused in refusals:
        assert isinstance(refused, field_masking.FieldClassesUnavailable)
        assert (refused.status_code, refused.extra["retry_after_s"]) == (503, 5)
        assert refused.extra["reason"] == "field_classes_unavailable"
        assert sli.status_class(False, refused.code, refused) == "server"
    assert all(r.extra == refusals[0].extra for r in refusals)
    assert "field" not in refusals[1].extra
    assert not fail_closed.unreadable()


async def test_a_class_hidden_with_every_role_read_refuses_whatever_else_could_not_be_read(
    world: ClassedWorld,
) -> None:
    """A class hidden in a namespace whose roles were all read is a 403 that names that
    namespace, field and class, whatever is hidden in a namespace read while a role could
    not be: that one alone answers 503. A mirror and a shadow are marked by the namespace
    that declares for them, and a namespace that hides no name is never marked."""
    world.declared.append(Declaration("sales", "account", "contact", "facet:plans/account"))
    world.unverified.add("sales")
    world.value("t/1", VALUE)
    world.value("s/1", "ACCT-9", ns="sales", field="account")
    masking = await field_masking.masking_for(ORG, ["sales", "support"])
    assert masking.unverified == frozenset({"sales"})

    with pytest.raises(AuthInsufficientError) as hidden:
        await field_masking.refuse_hidden(ORG, ["sales", "support"], "knowledge.inspect")
    assert "'support'" in hidden.value.message and "'customer_id'" in hidden.value.message
    assert "sales" not in hidden.value.message and "contact" not in hidden.value.message
    with pytest.raises(field_masking.FieldClassesUnavailable):
        await field_masking.refuse_hidden(ORG, ["sales"], "knowledge.inspect")

    mirror, shadow = "acl-0123456789abcdef01234567", "sales~derived"
    world.owners[(ORG, mirror)] = "sales"
    copies = await field_masking.masking_for(ORG, [mirror, shadow, "support~derived"])
    assert copies.unverified == frozenset({mirror, shadow})

    both = [
        FacetPredicate(field="account", values=("ACCT-9",)),
        FacetPredicate(field="customer", values=(VALUE,)),
    ]
    with pytest.raises(AuthInsufficientError) as filtered:
        field_masking.refuse_hidden_filters(masking, both)
    assert filtered.value.extra == {"reason": "field_class_not_granted", "field": "customer"}
    with pytest.raises(field_masking.FieldClassesUnavailable):
        field_masking.refuse_hidden_filters(masking, both[:1])

    items = [("sales", "s/1"), ("support", "t/1")]
    with pytest.raises(AuthInsufficientError) as computed:
        await field_masking.refuse_classed_items(ORG, items, "knowledge.query")
    assert "'customer_id'" in computed.value.message and "contact" not in computed.value.message
    with pytest.raises(field_masking.FieldClassesUnavailable):
        await field_masking.refuse_classed_items(ORG, items[:1], "knowledge.query")

    world.held["sales"] = EVERY
    assert (await field_masking.masking_for(ORG, ["sales"])).unverified == frozenset()


async def test_a_read_that_masks_is_served_where_a_role_could_not_be_read(
    world: ClassedWorld,
) -> None:
    """A read that masks serves its items with the class masked and counted where the
    namespace's classes were read while a role they rest on could not be, and the item's
    masking carries the mark for a read that refuses."""
    world.value("t/1", VALUE)
    world.unverified.add("support")
    hit = _hit(f"Order for {VALUE}")
    await field_masking.mask_search_hits(ORG, [hit])
    assert hit.content == f"Order for {MASKED}"
    assert world.counted == [("customer_id", "search", 1)]
    item = await field_masking.item_masking(ORG, ("support", "t/1"))
    assert item is not None and item.unverified
    assert item.text(f"Call {VALUE}") == f"Call {MASKED}"
    assert not fail_closed.unreadable()


async def test_an_item_whose_values_meet_one_reads_bound_carries_the_mark_of_its_namespace(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an item whose values meet one read's bound loses the mark of a namespace
    whose classes were read while a role they rest on could not be: its texts read masked
    whole, and a read that refuses answers 503 for it as for an item under the bound."""
    monkeypatch.setattr(settings, "knowledge_facets_per_item_max", 0)
    world.value("t/1", VALUE)
    world.unverified.add("support")
    item = await field_masking.item_masking(ORG, ("support", "t/1"))
    assert item is not None and item.unverified
    assert item.text("Nothing here names a value") == MASKED
    with pytest.raises(field_masking.FieldClassesUnavailable):
        await field_masking.refuse_classed_items(ORG, [("support", "t/1")], "knowledge.query")
    assert isinstance(field_masking.original_refused(item), field_masking.FieldClassesUnavailable)


async def test_a_failure_noted_earlier_in_the_request_leaves_a_refusal_as_it_is(
    world: ClassedWorld,
) -> None:
    """Fails when a failed read the request noted before the class check (the gate's,
    another check's) marks a namespace whose roles were all read, or is forgotten by the
    check: the refusal is the 403 and the note stays."""
    fail_closed.note_unreadable()
    with pytest.raises(AuthInsufficientError) as refused:
        await field_masking.refuse_hidden(ORG, ["support"], "knowledge.inspect")
    assert refused.value.extra == {"reason": "field_class_not_granted"}
    assert fail_closed.unreadable()


async def test_a_read_that_masks_nothing_refuses_an_admin_whose_audience_lacks_a_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read that masks nothing serves an admin of the namespace a request
    narrowed to a group whose grants do not list a declared class, or refuses the admin's
    request for itself. `field_access.held` is the real one here: the gate admits the
    caller as admin, and the grants of the group's principals list no class."""

    async def org_classes(org: str) -> OrgClasses:
        return OrgClasses.build(DECLARED)

    async def admitted(org: str, namespace: str, role: Role) -> bool:
        return True

    async def granted_classes(org: str, subjects: Any, namespace: str) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(field_masking, "org_classes", org_classes)
    monkeypatch.setattr(authz, "row_reach", admitted)
    monkeypatch.setattr(sharing, "granted_classes", granted_classes)
    group = reach.Reach(ORG, audience=reach.Audience("group", "g", "group:g"))
    with acting_as(principal("viewer", subject="u1", service_account=False)):
        await field_masking.refuse_hidden(ORG, ["support"], "knowledge.inspect")
        with reach.bound(group), pytest.raises(AuthInsufficientError) as refused:
            await field_masking.refuse_hidden(ORG, ["support"], "knowledge.inspect")
    assert refused.value.extra["reason"] == "field_class_not_granted"
    assert "customer_id" in refused.value.message


async def test_an_analysis_is_refused_only_where_its_rows_can_serve_a_documents_title(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an analysis that names document sets, or whose statement spells the
    documents table, runs for a caller a class is hidden from, whose rows would serve the
    titles and tags unmasked; or when a statement over other tables, or a caller who reads
    the class, is refused."""
    ran: list[str] = []

    async def run(input: InsightsQueryInput, report: Any) -> Any:
        ran.append(input.sql)

    monkeypatch.setattr(settings, "ch_analysis_enabled", True)
    monkeypatch.setattr(analysis, "_ready", True)
    monkeypatch.setattr(analysis, "_running", {})
    monkeypatch.setattr(analysis, "_run", run)
    sets = InsightsQueryInput(
        org=ORG, namespace="support", sql="SELECT title FROM docs_x", doc_sets={"x": DocSetSpec()}
    )
    with pytest.raises(AuthInsufficientError) as refused:
        await analysis.handle_insights_query(sets)
    assert refused.value.extra["reason"] == "field_class_not_granted"
    assert "doc_sets" in refused.value.message and ran == []
    statement = "SELECT title FROM documents"
    with pytest.raises(AuthInsufficientError):
        await analysis.handle_insights_query(
            InsightsQueryInput(org=ORG, namespace="support", sql=statement)
        )
    other = "SELECT count() FROM memory WHERE namespace = 'support'"
    await analysis.handle_insights_query(
        InsightsQueryInput(org=ORG, namespace="support", sql=other)
    )
    world.held["support"] = Held(False, frozenset({"customer_id"}))
    await analysis.handle_insights_query(sets)
    assert ran == [other, sets.sql]


@pytest.mark.parametrize("unread", [{"absent": ["t/1"]}, {"hidden": ["t/1"]}])
async def test_a_query_over_an_item_the_caller_cannot_read_answers_it_absent(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch, unread: dict[str, list[str]]
) -> None:
    """Fails when a query that names a deleted document, or one the label condition hides,
    is refused for a value it held, which confirms the document exists and holds one."""
    _live_items(monkeypatch, **unread)
    world.value("t/1", VALUE)
    body = {"org": ORG, "namespace": "support", **REFUSING_READS["knowledge.query"]}
    (declared,) = [o for o in ALL_OPERATIONS if o.name == "knowledge.query"]
    with pytest.raises(NotFoundError):
        await declared.handler(declared.input_model.model_validate(body))


async def test_a_synthesis_is_refused_over_the_datasets_it_resolves_before_a_model(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a model reads the schema of a dataset whose item holds a value, or when
    a dataset the caller cannot read is refused for its value instead of not found."""
    world.value("t/1", VALUE)
    world.value("t/2", VALUE)

    async def dataset_get(input: KnowledgeDatasetGetInput) -> KnowledgeDatasetGetOutput:
        if input.source_uri == "t/2":  # a document the caller cannot read
            return KnowledgeDatasetGetOutput(found=False)
        found = DatasetOut(
            dataset_id="d1",
            source_uri="t/1",
            name="orders",
            revision=1,
            snapshot_id="s1",
            schema_state="approved",
            columns=[],
            row_count=2,
        )
        return KnowledgeDatasetGetOutput(found=True, revision=1, datasets=[found])

    monkeypatch.setattr(synthesize, "handle_knowledge_dataset_get", dataset_get)

    def body(uri: str) -> KnowledgeSynthesizeInput:
        return KnowledgeSynthesizeInput.model_validate(
            {
                "org": ORG,
                "namespace": "support",
                "task": "How many tickets?",
                "datasets": [{"source_uri": uri, "dataset_id": "d1"}],
            }
        )

    with pytest.raises(AuthInsufficientError) as refused:  # no model: `llm` is None
        await synthesize._calculate(body("t/1"), llm=None, model="")
    assert refused.value.extra["reason"] == "field_class_not_granted"
    with pytest.raises(NotFoundError):
        await synthesize._calculate(body("t/2"), llm=None, model="")


async def test_an_ingest_status_masks_the_files_name_under_its_item(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.value("t/1", VALUE)

    async def job(*_: Any) -> dict[str, Any]:
        return {"ingestion_id": "j"}

    async def not_cancelled(*_: Any) -> bool:
        return False

    monkeypatch.setattr(ingest_jobs, "get", job)
    monkeypatch.setattr(ingest_jobs, "cancel_requested", not_cancelled)
    monkeypatch.setattr(
        ingest,
        "_status",
        lambda *_: KnowledgeIngestStatusOutput(
            found=True, ingestion_id="j", source_uri="t/1", filename=f"{VALUE} export.csv"
        ),
    )
    out = await ingest.handle_knowledge_ingest_status(
        KnowledgeIngestStatusInput(
            org=ORG, namespace="support", ingestion_id="00000000-0000-4000-8000-000000000001"
        )
    )
    assert out.filename == f"{MASKED} export.csv"
    assert world.counted == [("customer_id", "ingest_status", 1)]


async def test_a_datasets_rows_are_masked_under_the_document_that_holds_them(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.value("t/1", VALUE)
    dataset = DatasetOut(
        dataset_id="d1",
        source_uri="t/1",
        name="orders",
        sheet=f"{VALUE} orders",
        revision=1,
        snapshot_id="s1",
        schema_state="approved",
        columns=[],
        row_count=2,
        rows=[{"customer": "ACME-9", "note": f"for {VALUE}"}, {"total": 3}],
    )

    async def no(*_: Any, **__: Any) -> bool:
        return False

    async def doc(*_: Any, **__: Any) -> Any:
        return SimpleNamespace(namespace="support", version=1, revision=1)

    async def at_version(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [{"dataset_id": "d1"}]

    async def samples(*_: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(copy_freshness, "hidden", no)
    monkeypatch.setattr(documents_store, "get_one", doc)
    monkeypatch.setattr(datasets_store, "at_version", at_version)
    monkeypatch.setattr(datasets, "_samples", samples)
    monkeypatch.setattr(datasets, "_out", lambda *_: dataset)
    out = await datasets.handle_knowledge_dataset_get(
        KnowledgeDatasetGetInput(org=ORG, namespace="support", source_uri="t/1")
    )
    (got,) = out.datasets
    assert got.sheet == f"{MASKED} orders"
    assert got.rows == [{"customer": MASKED, "note": f"for {MASKED}"}, {"total": 3}]


async def test_a_found_citations_discussion_is_masked_under_the_item_that_stores_it(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.value("t/1", "Jane Doe")
    found = CitationAnswer(
        verdict="found",
        discussion=DiscussionHit(
            kind="meeting",
            time_precision="turn",
            title="Call with Jane Doe",
            turns=[Turn(turn_id=1, speaker="Jane Doe", char_start=0, char_end=8)],
            speakers=["Jane Doe"],
        ),
    )
    found._cited = _cited_span("t/1")
    output = KnowledgeCitationsCheckOutput(
        citations=[found, CitationAnswer(verdict="unchecked", reason="missing")],
        verdict_counts={},
        note="",
    )

    async def checked(*_: Any, **__: Any) -> KnowledgeCitationsCheckOutput:
        return output

    async def attached(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(citations, "check_citations", checked)
    monkeypatch.setattr(discussion_hits, "attach_discussion", attached)
    # The op pairs each answer with its citation, and refuses a request with no citation or draft.
    cited = [
        Citation(ref=CitationRef(key=key), quote="Call with Jane Doe") for key in ("t/1", "t/2")
    ]
    out = await citations.handle_knowledge_citations_check(
        KnowledgeCitationsCheckInput.model_construct(
            org=ORG, namespace="support", citations=cited, include_turns=True
        )
    )
    discussion = out.citations[0].discussion
    assert discussion is not None
    assert (discussion.title, discussion.speakers) == (f"Call with {MASKED}", [MASKED])
    assert [t.speaker for t in discussion.turns] == [MASKED]


async def test_live_legs_of_one_namespace_read_its_masking_once(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[tuple[str, list[str]]] = []
    masking_for = field_masking.masking_for

    async def counted(org: str, storage: Any) -> Any:
        read.append((org, list(storage)))
        return await masking_for(org, storage)

    monkeypatch.setattr(field_masking, "masking_for", counted)
    rows = (("ACME-7",),)
    table = ResultTable(
        columns=(("customer", "String"),),
        rows=rows,
        total=1,
        total_exact=True,
        rows_sha256=rows_sha256(rows),
    )
    legs = [(ORG, _leg(table)), (ORG, dataclasses.replace(_leg(table), id="l2"))]
    out = await field_masking.mask_live_results(legs)
    assert [r.table.rows for r in out if r.table is not None] == [((MASKED,),)] * 2
    assert read == [(ORG, ["support"])]


# --------------------------------------------------------------------------- synthesis


def _cited_span(uri: str) -> CitedSpan:
    return CitedSpan(
        namespace="support",
        source_uri=uri,
        revision=0,
        doc_start=0,
        doc_end=8,
        narrow=None,
        base=0,
        limit=None,
        kind=None,
        title="",
        source_link=None,
        item_time=None,
        link_source=None,
    )


async def test_a_synthesis_masks_each_chunk_before_a_model_reads_it(world: ClassedWorld) -> None:
    mirror = "acl-0123456789abcdef01234567"
    world.owners[(ORG, mirror)] = "support"
    world.value("t/1", VALUE)
    world.value("t/2#src", "BETA-2", ns=mirror)
    chunks = [
        CorpusChunk("t/1", 0, f"Ticket for {VALUE}, then ACM"),
        CorpusChunk("t/2", 0, "BETA-2 waits", stored_at=(mirror, "t/2#src")),
        CorpusChunk("s/1", 0, f"{VALUE} in sales"),
    ]
    first, mirrored, plain = await synthesize._unclassed(ORG, "support", chunks)
    assert first.text == f"Ticket for {MASKED}, then {MASKED}"  # a chunk is cut on both sides
    assert mirrored.text == f"{MASKED} waits"
    assert plain is chunks[2]  # its item holds no value
    assert world.counted == [("customer_id", "synthesize", 2)]  # one per text masked


async def test_a_cited_chunk_is_masked_under_the_item_that_stores_it(world: ClassedWorld) -> None:
    world.value("t/1", "Jane Doe")
    cited = _CitedChunk(
        source_uri="t/1",
        chunk_idx=0,
        locator={"key": "Jane Doe"},
        discussion=DiscussionHit(
            kind="meeting",
            time_precision="turn",
            turns=[Turn(turn_id=1, speaker="Jane Doe", char_start=0, char_end=8)],
            speakers=["Jane Doe"],
        ),
    )
    cited._cited = _cited_span("t/1")
    await field_masking.mask_cited_chunks(ORG, [cited])
    assert cited.locator == {"key": MASKED}
    assert cited.discussion is not None and cited.discussion.speakers == [MASKED]
    assert [t.speaker for t in cited.discussion.turns] == [MASKED]
