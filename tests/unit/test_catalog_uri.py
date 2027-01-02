"""A catalogue card's address, `catalog://<namespace>/<card>` or for a provider's card
`catalog://<namespace>/<type>/<card>`, and `knowledge.get` of one: the address round-trips
any name, only Loom's own spelling parses, a typed address reads the card of its type, the
address of a card the reader is not shown answers as a missing document, any other address
of the scheme reads the document stored there, a field of a document's past, drafts, turns
or hidden text is refused, a writer stores no new document at an address of the scheme,
and a document stored at one is still rewritten."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.errors import ValidationError
from server.knowledge.api.models_catalog import (
    CatalogCard,
    CatalogItem,
    ExampleResult,
    ModeView,
    ProbeView,
    RungView,
)
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeGetInput,
    KnowledgeUpdateMetadataInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import catalog, catalog_fetch, document_reads, source_access
from server.knowledge.app import writes as kh
from server.knowledge.domain.catalog_card import (
    CardExample,
    CardType,
    ExpectedCall,
    ExpectedProperty,
    card_uri,
    parse_card_uri,
)
from server.knowledge.store import documents
from tests.unit.test_knowledge_write_claims import _Claimed

ORG, NS = "acme", "support"


@pytest.mark.parametrize(
    ("namespace", "card"),
    [
        ("support", "handbook"),
        ("support", "team/notes"),
        ("support", "repo:example/api"),
        ("support", "100% done"),
        ("a b", "ünïcode name"),
    ],
)
def test_an_address_round_trips_any_name(namespace: str, card: str) -> None:
    uri = card_uri(namespace, card)
    assert uri.startswith("catalog://") and uri.count("/") == 3
    assert parse_card_uri(uri) == (namespace, card, "source")
    typed = card_uri(namespace, card, "registration")
    assert typed.count("/") == 4 and "/registration/" in typed
    assert parse_card_uri(typed) == (namespace, card, "registration")


@pytest.mark.parametrize(
    "uri",
    [
        "catalog://",
        "catalog://support",
        "catalog://support/",
        "catalog:///handbook",
        "catalog://support/team/notes",  # a '/' in the card is spelled %2F
        "catalog://support/team%2fnotes",  # not the spelling Loom serves
        "catalog://support/source/handbook",  # a source's card is addressed bare
        "catalog://support/widget/handbook",  # no card has the type
        "catalog://support/repository_set/api",  # no reader serves the card at an address
        "catalog://support/registration/a/b",
        "catalog://support/registration/",
        "catalog://support/%ZZ",
        "catalog://support/%C3%28",  # not UTF-8
        "doc://support/handbook",
        "handbook",
    ],
)
def test_an_address_in_any_other_spelling_does_not_parse(uri: str) -> None:
    assert parse_card_uri(uri) is None


def _card(**over: Any) -> CatalogCard:
    rung = RungView(name="rolling", days=28)
    fields: dict[str, Any] = {
        "name": "handbook",
        "namespace": NS,
        "kind": "gdrive",
        "engine": "native",
        "owner": "namespace",
        "state": "current",
        "description": "Policies and how-to pages for the support team.",
        "facet_prefixes": ["folder:", "author:"],
        "mode": ModeView(
            computed=rung,
            capability_ceiling=RungView(name="index"),
            terms_ceiling=RungView(name="cache", ttl_s=600),
        ),
        "quality_tier": "rolling",
        "items": [
            CatalogItem(key="folder:1", name="Refunds", visibility="full", description="How.")
        ],
    }
    return CatalogCard(**(fields | over))


@pytest.fixture
def cards(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str, str]]:
    """`catalog.full_card` answering the one card `handbook` of each type, each call
    recorded."""
    asked: list[tuple[str, str, str, str]] = []

    async def full_card(
        org: str, namespace: str, card: str, card_type: str = "source"
    ) -> CatalogCard | None:
        asked.append((org, namespace, card, card_type))
        return _card(type=card_type) if card == "handbook" else None

    monkeypatch.setattr(catalog, "full_card", full_card)
    return asked


def _get(uri: str, **over: Any) -> KnowledgeGetInput:
    return KnowledgeGetInput(org=ORG, namespace=NS, source_uri=uri, **over)


async def test_the_card_of_an_address_is_served_as_markdown(cards: list[Any]) -> None:
    out = await document_reads.handle_knowledge_get(_get(card_uri(NS, "handbook")))
    assert out.found and out.format == "markdown" and out.title == "handbook (gdrive)"
    assert out.metadata == {"card_type": "source", "namespace": NS}
    assert out.complete and out.content == catalog_fetch.render_card(_card())
    content = out.content or ""
    assert "Policies and how-to pages for the support team." in content
    assert "- Mode: rolling(28) (ceilings: capability index, terms cache(600s))" in content
    assert "- Quality tier: rolling" in content
    assert "- `folder:`" in content and "- `author:`" in content
    assert "- Refunds (`folder:1`): How." in content
    assert cards == [(ORG, NS, "handbook", "source")]


async def test_a_typed_address_reads_the_card_of_its_type(cards: list[Any]) -> None:
    """Fails when a provider's card is looked up by its name alone, so a source of the
    same name answers in its place."""
    out = await document_reads.handle_knowledge_get(_get(card_uri(NS, "handbook", "registration")))
    assert out.found and out.metadata == {"card_type": "registration", "namespace": NS}
    assert cards == [(ORG, NS, "handbook", "registration")]


def test_the_card_text_names_each_examples_read_its_expectation_and_the_cards_place() -> None:
    """Fails when an agent reading the card misses the read an example expects, what its
    answer must show, where the catalogue ranked the card for it, or the Hit@1 line, which
    counts the ranked examples alone."""
    examples = [
        CardExample(
            query="Where is the refund policy?",
            expected_call=ExpectedCall(op="knowledge.search", arguments={"top_k": 3}),
            expected_property=ExpectedProperty(min_hits=2, contains="annual"),
        ),
        CardExample(query="Who is on call?", expected_property=ExpectedProperty(from_source=False)),
        CardExample(query="open incidents"),
    ]
    probe = ProbeView(
        ran_at=datetime(2026, 3, 2, 12, 0, tzinfo=UTC),
        failing=True,
        examples=[
            ExampleResult(example=0, outcome="ok", card_rank=1),
            ExampleResult(example=1, outcome="no_hit", reason="from_source", card_rank=0),
            ExampleResult(example=2, outcome="unknown", reason="BACKEND_UNAVAILABLE"),
        ],
        hit_at_1=0.5,
    )
    text = catalog_fetch.render_card(_card(examples=examples, probe=probe))
    assert text.split("## Examples\n")[1].split("\n\n")[0].splitlines() == [
        "- Where is the refund policy?",
        '  - Call: `knowledge.search` with {"top_k":3}',
        '  - Expects: at least 2 hits from this source holding "annual"',
        "- Who is on call?",
        "  - Expects: at least 1 hit",
        "- open incidents",
    ]
    assert text.split("## Probe\n")[1].splitlines() == [
        "- Last run 2026-03-02T12:00:00+00:00: failing",
        "- Example 1: ok, card ranked 1",
        "- Example 2: no_hit (from_source), card not in the first 10 catalogue hits",
        "- Example 3: unknown (BACKEND_UNAVAILABLE)",
        "- Hit@1 on the examples: 1 of 2",
    ]


@pytest.mark.parametrize(
    ("documents", "withheld", "line"),
    [(7, False, "- Documents: 7"), (None, True, "- Documents: withheld"), (None, False, None)],
)
def test_the_card_text_says_where_its_documents_are_withheld(
    documents: int | None, withheld: bool, line: str | None
) -> None:
    """Fails when the card text of a card whose counts are withheld from its reader
    (`counts_withheld`) leaves the documents line out, as for a card with no count, so an
    agent cannot tell a withheld count from a source never counted; or when it names a
    count or says withheld elsewhere."""
    text = catalog_fetch.render_card(_card(documents=documents, counts_withheld=withheld))
    assert [ln for ln in text.splitlines() if ln.startswith("- Documents:")] == (
        [line] if line else []
    )


def _stored(monkeypatch: pytest.MonkeyPatch, uri: str) -> documents.DocumentRow:
    """The document an earlier build stored at `uri` in the request's namespace, the one
    document the store holds."""
    row = documents.DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=uri,
        doc_id="22222222-2222-4222-8222-222222222222",
        content="The notes the team kept before the catalogue.",
        title="Team notes",
        version=4,
        revision=1,
        content_sha256="a" * 64,
        ingested_at=datetime(2025, 1, 1, tzinfo=UTC),
    )

    async def own(org: str, namespace: str, source_uri: str, **_: Any) -> Any:
        return row if (org, namespace, source_uri) == (ORG, NS, uri) else None

    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=SimpleNamespace(marked=False))
    )
    monkeypatch.setattr(documents, "get_one", AsyncMock(side_effect=own))
    return row


@pytest.mark.parametrize("card_type", ["source", "registration"])
async def test_a_card_address_whose_card_the_reader_is_not_shown_reads_its_document(
    cards: list[Any], monkeypatch: pytest.MonkeyPatch, card_type: CardType
) -> None:
    """Fails when a document an earlier build stored at a card's own address
    (`catalog://<namespace>/<name>`, or a provider's typed one) cannot be read because no
    card of that type and name is shown to the reader (none exists, or the reader may not
    see it): the read goes on to the document, and with none there answers as a missing
    document."""
    uri = card_uri(NS, "absent", card_type)
    row = _stored(monkeypatch, uri)
    out = await document_reads.handle_knowledge_get(_get(uri))
    assert out.found and out.complete and out.title == "Team notes"
    assert out.content == row.content
    assert cards == [(ORG, NS, "absent", card_type)]
    other = card_uri(NS, "missing", card_type)
    out = await document_reads.handle_knowledge_get(_get(other))
    assert not out.found and out.source_uri == other


@pytest.mark.parametrize(
    "uri",
    [
        card_uri("finance", "handbook"),  # a card of another namespace than the request's
        "catalog://support/team/notes",  # not Loom's spelling of a card's address
        "catalog://support",
    ],
)
async def test_an_address_that_names_no_card_of_the_namespace_reads_its_document(
    cards: list[Any], monkeypatch: pytest.MonkeyPatch, uri: str
) -> None:
    """Fails when a document an earlier build stored at a `catalog://` address that names
    no card of its namespace cannot be read in full, or when such a read asks for a card."""
    row = _stored(monkeypatch, uri)
    out = await document_reads.handle_knowledge_get(_get(uri))
    assert out.found and out.complete and out.title == "Team notes"
    assert out.content == row.content
    assert cards == []


@pytest.mark.parametrize(
    "over",
    [
        {"include_superseded": True},
        {"known_as_of": datetime(2026, 1, 1, tzinfo=UTC)},
        {"revision": 2},
        {"draft": "mine"},
        {"draft_id": "0" * 36},
        {"include_turns": True},
        {"turns_cursor": "t"},
        {"include_hidden": True},
    ],
)
async def test_a_field_of_a_documents_past_drafts_turns_or_hidden_text_is_refused(
    cards: list[Any], over: dict[str, Any]
) -> None:
    """Fails when a read of a card the reader is shown takes a field of a document's
    past, drafts, turns or hidden text, which a card has none of."""
    with pytest.raises(ValidationError) as refused:
        await document_reads.handle_knowledge_get(_get(card_uri(NS, "handbook"), **over))
    assert refused.value.message == catalog_fetch.CARD_FIELDS_REFUSED
    assert cards == [(ORG, NS, "handbook", "source")]


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"lines": {"start": 5, "end": 2}}, "bad_lines"),
        ({"lines": {"start": 1, "end": 2}, "chars": {"start": 0, "end": 10}}, "chars_with_lines"),
        ({"chars": {"start": 10, "end": 5}}, "bad_chars"),
    ],
)
async def test_a_span_a_document_read_refuses_is_refused_on_a_card(
    cards: list[Any], over: dict[str, Any], reason: str
) -> None:
    """Fails when a read of a card the reader is shown serves `lines` or `chars` that a
    read of one document refuses. A card write checks an example's call as a document's
    read and leaves the card's address to the card's answer, which must refuse them too
    (`catalog_probe.check_before_read`)."""
    with pytest.raises(ValidationError) as refused:
        await document_reads.handle_knowledge_get(_get(card_uri(NS, "handbook"), **over))
    assert refused.value.extra["reason"] == reason
    assert cards == [(ORG, NS, "handbook", "source")]


async def test_a_long_card_pages_by_chars(cards: list[Any]) -> None:
    out = await document_reads.handle_knowledge_get(
        _get(card_uri(NS, "handbook"), chars={"start": 0, "end": 20})
    )
    assert out.found and out.content == catalog_fetch.render_card(_card())[:20]
    assert not out.complete


CARD = card_uri("n", "handbook")  # in `_Claimed`'s namespace


def _body(content: str, uri: str = CARD) -> dict[str, Any]:
    return {"org": "o", "namespace": "n", "source_uri": uri, "content": content, "title": "T"}


async def _write(op: str, uri: str) -> Any:
    if op == "add":
        return await kh.handle_knowledge_add(KnowledgeAddInput(**_body("x", uri)))
    if op == "upsert":
        return await kh.handle_knowledge_upsert(KnowledgeUpsertInput(**_body("x", uri)))
    entry = {"source_uri": uri, "content": "x", "title": "T"}
    body = {"org": "o", "namespace": "n", "entries": [entry]}
    return await kh.handle_knowledge_bulk_add(KnowledgeBulkAddInput.model_validate(body))


@pytest.mark.parametrize("op", ["add", "upsert", "bulk_add"])
@pytest.mark.parametrize(
    ("uri", "reason"),
    [(CARD, "card_address"), ("Entity:service/billing", "entity_address")],
)
async def test_a_new_document_at_a_card_or_entity_address_is_refused(
    monkeypatch: pytest.MonkeyPatch, op: str, uri: str, reason: str
) -> None:
    """Fails when a writer stores a new document at an address `knowledge.get` reads as a
    card's or an entity record's, where no read finds it again, or when the scheme
    elsewhere in an address is refused."""
    store = _Claimed(monkeypatch)
    with pytest.raises(ValidationError) as refused:
        await _write(op, uri)
    assert (refused.value.status_code, refused.value.extra["reason"]) == (422, reason)
    assert uri not in store.documents and store.at_embed == []
    plain = f"doc://handbook/{uri}"  # plain text past the start
    await _write(op, plain)
    assert plain in store.documents


async def test_a_document_stored_at_a_card_address_is_rewritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write over a live document at a `catalog://` address, which an earlier
    release or an instance import stored, is refused: a speaker erasure's rewrite, the
    reindex `knowledge.update_metadata` runs, and its writer's own upsert."""
    store = _Claimed(monkeypatch)
    imported = KnowledgeUpsertInput(**_body("first text"))
    await kh.handle_knowledge_upsert(imported, review_route="instance.import", rewrite=True)
    rewrite = KnowledgeUpsertInput(**_body("second text"))
    version = store.documents[CARD].version
    await kh.handle_knowledge_upsert(
        rewrite, read_version=version, review_route="internal:erasure", rewrite=True
    )
    edit = KnowledgeUpdateMetadataInput(org="o", namespace="n", source_uri=CARD, reindex=True)
    assert (await kh.handle_knowledge_update_metadata(edit)).outcome == "updated"
    await kh.handle_knowledge_upsert(KnowledgeUpsertInput(**_body("third text")))
    assert store.documents[CARD].revision == 4
    assert store.documents[CARD].content == "third text"
