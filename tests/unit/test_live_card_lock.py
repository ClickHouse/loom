"""A live source's schema card is written, moved, restored and deleted by its cards writer
alone: every other writer is refused (422 `LIVE_CARD_LOCKED`) before anything is read, but
for a text write that leaves the card exactly as it is and sends no links and no change
note, as `loom rechunk` sends. No document replaces a card: its `replaces` field naming
one is refused (422 `replaces_unknown`), and its frontmatter entry naming one is a link
warning.

A defect these fail on: a document write route that stores, moves, restores or removes a
document at a `live-card:` address without the lock, so an agent could change text the
cards writer builds from an approved spec; a lock that refuses the cards writer; an
operator command over every document of a namespace that fails on its cards; or another
document that takes a card's place in what a read serves by replacing it."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

from server.cli.ops import rechunk_documents
from server.core.errors import ValidationError
from server.knowledge.api.models_knowledge import (
    KnowledgeBulkAddInput,
    KnowledgeBulkDeleteInput,
    KnowledgeDedupResolveInput,
    KnowledgeDeleteInput,
    KnowledgeIngestInput,
    KnowledgeMoveInput,
    KnowledgeRestoreInput,
    KnowledgeUpdateMetadataInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import dedup, ingest, link_targets, move, restore, writes
from server.knowledge.domain import document_review
from server.knowledge.domain.sources import (
    LIVE_CARDS_ACTOR,
    LIVE_CARDS_REVIEW_ROUTE,
    require_live_card_writer,
)
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentHead
from server.memory.domain.provenance import pipeline_actor
from tests.unit.ch_fake import RecordingCH
from tests.unit.embedder_tokens import TokenEmbedder
from tests.unit.rechunk_stubs import offline
from tests.unit.source_claims_fake import FakeLeases
from tests.unit.test_document_row_builder import _doc
from tests.unit.test_knowledge_writes import _Store
from tests.unit.test_link_targets import _World as _LinkWorld

CARD = "live-card:events:db.events"
ORG, NS = "acme", "team"
PAGE = "docs/events.md"  # another writer's document beside the card

# Each document route that can name a live-card address, and the function that refuses
# it there. A text write is refused by the plan every text write makes.
LOCKED: dict[str, Callable[..., Any]] = {
    "knowledge.upsert": writes._plan,
    "knowledge.add": writes._plan,
    "knowledge.bulk_add": writes._plan,
    "knowledge.ingest": ingest.handle_knowledge_ingest,
    "knowledge.update_metadata": writes._update_metadata,
    "knowledge.delete": writes.handle_knowledge_delete,
    "knowledge.bulk_delete": writes.handle_knowledge_bulk_delete_op,
    "knowledge.move": move.handle_knowledge_move,
    "knowledge.restore": restore.handle_knowledge_restore,
    "knowledge.dedup_resolve": dedup.handle_knowledge_dedup_resolve,
}
# Routes outside the lock, each with why no live-card text changes through it.
NOT_LOCKED = {
    "learnings.review": "writes a new learning:// document only",
    "knowledge.dataset_approve": "approves a data set of a file's extraction; a card has none",
    "knowledge.draft_decide": "publishes a draft through the text write's plan",
    "collection.document_rules_set": "sets a namespace's review rules and writes no document",
    "internal:code_draft": "stores a code draft, published only through knowledge.draft_decide",
}


# The routes never refused by a document's review, each with why it never meets the lock
# on a card, or passes it.
EXEMPT = {
    "knowledge.source.worker.put": "writes at its own source's addresses only",
    "knowledge.source.worker.put_batch": "writes at its own source's addresses only",
    "knowledge.source.worker.commit": "writes at its own source's addresses only",
    "knowledge.source.worker.claim": "writes at its own source's addresses only",
    "knowledge.source.remove": "retires its source's copies, which a card is not",
    "knowledge.source.consolidate": "retires a source's copies, which a card is not",
    "knowledge.source.exclude": "retires its source's copies, which a card is not",
    "knowledge.source.set_rules": "retires its source's copies, which a card is not",
    "knowledge.source.held": "rewrites its source's held values; a card has no source",
    "instance.import": "leaves a card out: the bundle carries no live source",
    "internal:repo-documents": "writes a repository's documents at their own addresses",
    LIVE_CARDS_REVIEW_ROUTE: "the cards writer",
    "internal:source-sync": "writes its source's copies at their own addresses",
    "internal:source-retire": "retires a source's copies, which a card is not",
    "internal:rechunk": "stores the card exactly as it is, which the lock lets through",
    "internal:reindex": "follows knowledge.update_metadata, which refuses a card",
    "internal:recheck-hidden": "re-reads an ingested file, which a card never is",
    "internal:erasure": "rewrites the turns of a discussion; a card has none",
    "internal:retention": "removes a source's copies, which a card is not",
    "internal:privacy-removal": "removes a source's or a discussion's copies, which a card is not",
    "internal:namespace-delete": "deletes the namespace's rows directly, through no write route",
    "internal:attribution-opt-out": "rewrites the turns of a discussion; a card has none",
    "internal:held-release": "rewrites a source's held value; a card has no source",
    "internal:held-purge": "rewrites a source's held value; a card has no source",
}


def test_every_document_write_route_is_locked_or_says_why_not() -> None:
    routed = {op for r in document_review.ROUTES if r.outcome != "exempt" for op in r.ops}
    assert sorted(routed) == sorted(set(LOCKED) | set(NOT_LOCKED))
    assert set(LOCKED) & set(NOT_LOCKED) == set()
    for name, fn in LOCKED.items():
        assert "require_live_card_writer(" in inspect.getsource(fn), name
    exempt = {op for r in document_review.ROUTES if r.outcome == "exempt" for op in r.ops}
    assert sorted(exempt) == sorted(EXEMPT)


def test_only_the_cards_writer_passes() -> None:
    require_live_card_writer(CARD, LIVE_CARDS_ACTOR)
    require_live_card_writer("docs/readme.md", "human:dana@example.com")
    for writer in ("human:dana@example.com", "agent:helper", "worker:source-sync", ""):
        with pytest.raises(ValidationError) as e:
            require_live_card_writer(CARD, writer)
        assert e.value.to_detail()["code"] == "LIVE_CARD_LOCKED"
        assert "approved spec" in e.value.message


def test_the_text_write_plan_refuses_a_card_for_any_other_writer() -> None:
    body = KnowledgeUpsertInput(org=ORG, namespace=NS, source_uri=CARD, content="# db.events\n")
    stamp = {
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": "human:dana@example.com",
        "source_class": "asserted",
    }
    with pytest.raises(ValidationError) as e:
        writes._plan(None, body, stamp)
    assert e.value.to_detail()["code"] == "LIVE_CARD_LOCKED"
    plan = writes._plan(None, body, {**stamp, "actor": LIVE_CARDS_ACTOR, "source_class": "derived"})
    assert plan.author["actor"] == LIVE_CARDS_ACTOR


def _card(**over: Any) -> Any:
    """A card as its writer stored it."""
    fields = {
        "org": ORG,
        "namespace": NS,
        "source_uri": CARD,
        "title": "events (live table of events)",
        "description": "Error events.",
        "content": "# db.events\nError events.\n",
        "tags": ["live-card", "live:events"],
        "metadata": '{"source_kind": "live_table", "source_revision": "abc"}',
        "actor": LIVE_CARDS_ACTOR,
        "source_class": "derived",
        "blob_path": "",
        "blob_size": 0,
        "blob_content_type": "",
        "original_filename": "",
        "blob_erased_at": None,
    }
    return _doc(**(fields | over))


def _as_stored(head: Any, **over: Any) -> KnowledgeUpsertInput:
    """The upsert of `head`'s own fields, as a rechunk sends it, with `over` changed."""
    fields = {
        "org": head.org,
        "namespace": head.namespace,
        "source_uri": head.source_uri,
        "content": head.content,
        "title": head.title,
        "description": head.description,
        "tags": list(head.tags),
        "metadata": {"source_kind": "live_table", "source_revision": "abc"},
    }
    return KnowledgeUpsertInput(**(fields | over))


@pytest.mark.parametrize(
    "change",
    [
        {"content": "# db.events\nMine.\n"},
        {"title": "Mine"},
        {"description": "Mine."},
        {"tags": ["live-card"]},
        {"metadata": {"source_kind": "live_table", "source_revision": "abc", "team": "x"}},
        {"original_bytes_b64": "aGVsbG8="},
        # Links apply to the card whatever its fields: its own fields with them are refused.
        {"replaces": ["docs/old.md"]},
        {"replaces": []},
        {"derived_from": [{"source_uri": "docs/a.md", "revision": 1}]},
        # A revision stores and serves its note as the card's author wrote it.
        {"change_note": "Mine."},
    ],
    ids=[
        "content",
        "title",
        "description",
        "tags",
        "metadata",
        "original",
        "replaces",
        "replaces-none",
        "derived_from",
        "change_note",
    ],
)
def test_a_write_that_leaves_the_card_as_it_is_passes_and_any_change_is_refused(
    change: dict[str, Any],
) -> None:
    stamp = {
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": "human:dana@example.com",
        "source_class": "asserted",
    }
    head = _card()
    plan = writes._plan(head, _as_stored(head), stamp)
    assert plan.author["actor"] == LIVE_CARDS_ACTOR  # the card stays its writer's
    changed = _as_stored(head, **change)
    with pytest.raises(ValidationError) as e:
        # The plan is handed the original its body sends, as `prepare_text` hands it.
        writes._plan(head, changed, stamp, writes._fresh_original(changed))
    assert e.value.to_detail()["code"] == "LIVE_CARD_LOCKED"
    # A deleted card is no card to keep: writing its last text again is refused.
    with pytest.raises(ValidationError):
        writes._plan(_card(superseded_at=head.ingested_at), _as_stored(head), stamp)


@pytest.mark.parametrize("declared", ["imported", "external"])
def test_a_write_that_declares_a_cards_text_copied_is_refused(declared: str) -> None:
    """Fails when another writer's request that sends a card's own fields again under a
    copied class passes the lock: the card would stay the cards writer's and store a
    class that writer never gave it. An internal rewrite's stamp declares nothing of the
    text it keeps, so under any stamp it stores the card's class and passes; over a card
    that stores no class, where a copied stamp would store one, it is refused."""
    stamp = {
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": "human:dana@example.com",
        "source_class": declared,
    }
    head = _card()
    with pytest.raises(ValidationError) as e:
        writes._plan(head, _as_stored(head), stamp)
    assert e.value.to_detail()["code"] == "LIVE_CARD_LOCKED"
    for stamped in (stamp, {**stamp, "source_class": "asserted"}):
        rewritten = writes._plan(head, _as_stored(head), stamped, keep_kind=True)
        assert (rewritten.author["actor"], rewritten.author["source_class"]) == (
            LIVE_CARDS_ACTOR,
            "derived",
        )
    unclassed = _card(source_class="")
    with pytest.raises(ValidationError) as e:
        writes._plan(unclassed, _as_stored(unclassed), stamp, keep_kind=True)
    assert e.value.to_detail()["code"] == "LIVE_CARD_LOCKED"


def _card_entry(head: Any) -> dict[str, Any]:
    """A `knowledge.bulk_add` entry of `head`'s own fields."""
    sent = _as_stored(head)
    fields = ("source_uri", "content", "title", "description", "tags", "metadata")
    return {f: getattr(sent, f) for f in fields}


@pytest.mark.parametrize("declared", ["imported", "external"])
def test_a_bulk_add_that_declares_a_cards_text_copied_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, declared: str
) -> None:
    """`knowledge.bulk_add` plans each entry as a single write is planned, so the card's
    lock decides an entry at a card's address. Fails when a batch whose entry sends the
    card's own fields under a copied class stores a row or a chunk: the card would stay
    the cards writer's under a class that writer never gave it. The same entry under the
    writer's own class leaves the card as it is, so it passes, and the row it stores is
    the cards writer's with the card's class."""
    head = _card()
    store = _Store(monkeypatch, head)
    FakeLeases.install(monkeypatch)
    entries = [_card_entry(head)]
    copied = KnowledgeBulkAddInput(org=ORG, namespace=NS, source_class=declared, entries=entries)
    with pipeline_actor("human:dana@example.com"):
        with pytest.raises(ValidationError) as e:
            asyncio.run(writes.handle_knowledge_bulk_add(copied))
        assert e.value.to_detail()["code"] == "LIVE_CARD_LOCKED"
        assert (store.documents, store.chunks) == ([], [])
        own = KnowledgeBulkAddInput(org=ORG, namespace=NS, entries=entries)
        asyncio.run(writes.handle_knowledge_bulk_add(own))
    [row] = store.documents
    assert (row["source_uri"], row["actor"], row["source_class"], row["content"]) == (
        CARD,
        LIVE_CARDS_ACTOR,
        "derived",
        head.content,
    )
    assert store.chunks and {c["source_class"] for c in store.chunks} == {"derived"}


def test_a_rechunk_over_a_namespace_holding_a_card_cuts_it_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`loom rechunk` sends a card's own fields again as the operator: the card is cut
    under the current windows and embedder, and stays the cards writer's."""
    head = _card()
    store = _Store(monkeypatch, head)
    FakeLeases.install(monkeypatch)

    async def listed(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [{"source_uri": CARD, "ingested_at": head.ingested_at}]

    monkeypatch.setattr(documents_repo, "live_addresses", listed)
    offline(monkeypatch, TokenEmbedder(dim=4))
    with pipeline_actor("human:dana@example.com"):
        out = asyncio.run(rechunk_documents(ORG, NS, dry_run=False))
    assert (out.rewritten, out.failed) == (1, [])
    [row] = store.documents
    assert (row["source_uri"], row["actor"], row["content"]) == (
        CARD,
        LIVE_CARDS_ACTOR,
        head.content,
    )


@pytest.fixture
def no_reads(monkeypatch: pytest.MonkeyPatch) -> Iterator[RecordingCH]:
    """A store that fails any statement, and a person as the writer: a refusal before
    the first read is the only way through."""
    ch = RecordingCH().install(monkeypatch)
    with pipeline_actor("human:dana@example.com"):
        yield ch


_CALLS: dict[str, Callable[[], Awaitable[Any]]] = {
    "update_metadata": lambda: writes.handle_knowledge_update_metadata(
        KnowledgeUpdateMetadataInput(org=ORG, namespace=NS, source_uri=CARD, title="Mine")
    ),
    "delete": lambda: writes.handle_knowledge_delete(
        KnowledgeDeleteInput(org=ORG, namespace=NS, source_uri=CARD)
    ),
    "bulk_delete": lambda: writes.handle_knowledge_bulk_delete_op(
        KnowledgeBulkDeleteInput(org=ORG, namespace=NS, source_uris=["docs/a.md", CARD])
    ),
    "move": lambda: move.handle_knowledge_move(
        KnowledgeMoveInput(org=ORG, namespace=NS, source_uris=[CARD], to_namespace="other")
    ),
    "restore": lambda: restore.handle_knowledge_restore(
        KnowledgeRestoreInput(org=ORG, namespace=NS, source_uri=CARD)
    ),
    "ingest": lambda: ingest.handle_knowledge_ingest(
        KnowledgeIngestInput(org=ORG, namespace=NS, source_uri=CARD, upload_id="up-1")
    ),
    "dedup_resolve": lambda: dedup.handle_knowledge_dedup_resolve(
        KnowledgeDedupResolveInput(
            org=ORG,
            namespace=NS,
            canonical_uri="docs/events.md",
            duplicate_uri=CARD,
            decision="keep_canonical",
            confirm_duplicate_uri=CARD,
        )
    ),
}


@pytest.mark.parametrize("route", sorted(_CALLS))
async def test_a_route_refuses_a_card_before_any_read(route: str, no_reads: RecordingCH) -> None:
    with pytest.raises(ValidationError) as e:
        await _CALLS[route]()
    assert e.value.to_detail()["code"] == "LIVE_CARD_LOCKED"
    assert no_reads.calls == []


# ---- a card named as a replaced document


@pytest.fixture
def links(monkeypatch: pytest.MonkeyPatch) -> _LinkWorld:
    """The reads a link resolution makes, over a card and another document of the page's
    namespace, which its writer may write."""
    w = _LinkWorld()
    w.reach[NS] = w.writes[NS] = True  # a writer of another namespace may write it too
    w.heads[(NS, CARD)] = DocumentHead(50, "h1", "-", 1)
    w.heads[(NS, "docs/old.md")] = DocumentHead(51, "h1", "-", 1)
    w.install(monkeypatch)
    return w


async def test_a_documents_replaces_field_never_names_a_card(links: _LinkWorld) -> None:
    """Fails when another document's `replaces` links a card: a read would then serve the
    card as replaced by that document, ranked below its peers and pointing to it."""
    plan = await link_targets.resolve(ORG, NS, PAGE, derived_from=None, replaces=["docs/old.md"])
    assert plan is not None and [r.source_uri for r in plan.replaces or ()] == ["docs/old.md"]
    with pytest.raises(ValidationError) as e:
        await link_targets.resolve(ORG, NS, PAGE, derived_from=None, replaces=["docs/old.md", CARD])
    assert e.value.extra == {"reason": "replaces_unknown", "index": 1}
    with pytest.raises(ValidationError) as named:
        await link_targets.resolve(
            ORG, "other", PAGE, derived_from=None, replaces=[f"knowledge:{NS}/{CARD}"]
        )
    assert named.value.extra == {"reason": "replaces_unknown", "index": 0}


async def test_a_frontmatter_entry_naming_a_card_is_a_warning(links: _LinkWorld) -> None:
    doc = link_targets.Declared((NS, PAGE), (), (("supersedes", CARD), ("replaces", "docs/old.md")))
    got = await link_targets.frontmatter_targets(ORG, [doc], {})
    assert [r.target_uri for r in got.resolved[doc.key]] == ["docs/old.md"]
    assert [(w.code, w.key, w.declared) for w in got.warnings[doc.key]] == [
        ("replaces_unknown", "supersedes", CARD)
    ]
    newly, refused = await link_targets.newly_replaced(ORG, doc, [CARD])
    assert [t.source_uri for t in newly] == ["docs/old.md"] and refused == [(NS, CARD)]


async def test_a_metadata_edit_never_names_a_card_as_replaced(
    links: _LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def get_one(*_: Any, **__: Any) -> Any:
        return _doc(org=ORG, namespace=NS, source_uri=PAGE, format="")

    monkeypatch.setattr(documents_repo, "get_one", get_one)
    edit = KnowledgeUpdateMetadataInput(org=ORG, namespace=NS, source_uri=PAGE, replaces=[CARD])
    with pipeline_actor("human:dana@example.com"), pytest.raises(ValidationError) as e:
        await writes.handle_knowledge_update_metadata(edit)
    assert e.value.extra == {"reason": "replaces_unknown", "index": 0}
