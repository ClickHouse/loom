"""A caller's write stores no document at a `code:closing/` address, where the code plane
owns each change's closing links and derivation record (`pr_links.OWNER_PREFIX`). A write of a
caller's text, an ingest, a metadata edit, a move and a restore there answer 422
`closing_address` before anything is written, whether or not a document is live there.
A delete removes one an earlier build stored. An exempt route (a source, an import, an
internal rewrite) is not refused, and every other route is refused or only removes.

A defect these fail on: a route that stores or rewrites a document at such an address.
The document's link wave would give the code plane's derivation record its revision and
label columns, and retract the change's closing links, as would the document's deletion."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.domain import pr_links
from server.core.errors import ValidationError
from server.core.hashing import sha256_document_text
from server.knowledge.api.models_drafts import KnowledgeDraftDecideInput
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeBulkDeleteInput,
    KnowledgeDedupResolveInput,
    KnowledgeDeleteInput,
    KnowledgeUpdateMetadataInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import client_channel, dedup, document_rules, drafts, field_masking
from server.knowledge.app import writes as kh
from server.knowledge.domain import document_review
from server.knowledge.store import document_drafts
from server.memory.app import provenance
from server.observability import audit
from tests.unit.test_document_drafts import _row as _draft
from tests.unit.test_knowledge_ingest import World, _ingest, _upload
from tests.unit.test_knowledge_ingest import world as world  # the fixture
from tests.unit.test_knowledge_move import _doc as _moved_doc
from tests.unit.test_knowledge_move import _run as _move
from tests.unit.test_knowledge_move import store as store  # the fixture
from tests.unit.test_knowledge_restore import _doc as _deleted_doc
from tests.unit.test_knowledge_restore import _restore
from tests.unit.test_knowledge_restore import _World as _Restores
from tests.unit.test_knowledge_write_claims import _Claimed

CLOSING = pr_links.owner_of(pr_links.change_address("o/n", 5))
OTHER = "doc-b"
assert CLOSING == "code:closing/github://o/n/pull/5"


def _refused(e: pytest.ExceptionInfo[ValidationError]) -> tuple[int, str]:
    return e.value.status_code, e.value.extra["reason"]


REMOVALS = {"knowledge.delete", "knowledge.bulk_delete", "knowledge.dedup_resolve"}


@pytest.mark.parametrize("exists", [False, True])
def test_every_route_but_an_exempt_one_and_a_removal_is_refused(exists: bool) -> None:
    assert document_review.REMOVAL_ROUTES == REMOVALS
    for r in document_review.ROUTES:
        for op in r.ops:
            if r.outcome == "exempt" or op in REMOVALS:
                document_review.refuse_reserved_address(op, CLOSING, exists=exists)
                continue
            with pytest.raises(ValidationError) as e:
                document_review.refuse_reserved_address(op, CLOSING, exists=exists)
            assert _refused(e) == (422, "closing_address"), op
            # The prefix past an address's start is plain text.
            document_review.refuse_reserved_address(op, f"doc://{CLOSING}", exists=exists)
    assert REMOVALS <= {op for r in document_review.ROUTES for op in r.ops}


def _body(uri: str, content: str = "x") -> dict[str, Any]:
    return {"org": "o", "namespace": "n", "source_uri": uri, "content": content, "title": "T"}


async def _write(op: str, uri: str) -> Any:
    if op == "add":
        return await kh.handle_knowledge_add(KnowledgeAddInput(**_body(uri)))
    if op == "upsert":
        return await kh.handle_knowledge_upsert(KnowledgeUpsertInput(**_body(uri)))
    entry = {"source_uri": uri, "content": "x", "title": "T"}
    body = {"org": "o", "namespace": "n", "entries": [entry]}
    return await kh.handle_knowledge_bulk_add(KnowledgeBulkAddInput.model_validate(body))


@pytest.mark.parametrize("op", ["add", "upsert", "bulk_add"])
async def test_a_text_write_there_is_refused_before_it_embeds(
    monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    claimed = _Claimed(monkeypatch)
    with pytest.raises(ValidationError) as e:
        await _write(op, CLOSING)
    assert _refused(e) == (422, "closing_address")
    assert CLOSING not in claimed.documents and claimed.at_embed == []
    await _write(op, f"doc://{CLOSING}")
    assert f"doc://{CLOSING}" in claimed.documents


async def _stored_there(monkeypatch: pytest.MonkeyPatch) -> _Claimed:
    """A world holding a document at CLOSING, as an import stores one, and one at OTHER."""
    claimed = _Claimed(monkeypatch)
    imported = KnowledgeUpsertInput(**_body(CLOSING, "first text"))
    await kh.handle_knowledge_upsert(imported, review_route="instance.import", rewrite=True)
    await kh.handle_knowledge_upsert(KnowledgeUpsertInput(**_body(OTHER, "first text")))
    return claimed


async def test_a_document_an_earlier_build_stored_there_is_rewritten_by_no_caller_and_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claimed = await _stored_there(monkeypatch)
    stored = claimed.documents[CLOSING]
    with pytest.raises(ValidationError) as e:
        await kh.handle_knowledge_upsert(KnowledgeUpsertInput(**_body(CLOSING, "second text")))
    assert _refused(e) == (422, "closing_address")
    edit = KnowledgeUpdateMetadataInput(org="o", namespace="n", source_uri=CLOSING, title="New")
    with pytest.raises(ValidationError) as e:
        await kh.handle_knowledge_update_metadata(edit)
    assert _refused(e) == (422, "closing_address")
    assert claimed.documents[CLOSING] == stored
    out = await kh.handle_knowledge_delete(
        KnowledgeDeleteInput(org="o", namespace="n", source_uri=CLOSING)
    )
    assert out.deleted and claimed.documents[CLOSING].superseded_at is not None


async def test_a_bulk_delete_and_a_duplicate_resolution_remove_a_document_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bulk delete tombstones the document, and a duplicate resolution that keeps the
    other document retires its chunks under its claim."""
    claimed = await _stored_there(monkeypatch)
    out = await kh.handle_knowledge_bulk_delete(
        KnowledgeBulkDeleteInput(org="o", namespace="n", source_uris=[CLOSING])
    )
    assert [d.source_uri for d in out.deleted] == [CLOSING]
    assert claimed.documents[CLOSING].superseded_at is not None
    claimed = await _stored_there(monkeypatch)
    claimed.at_insert.clear()
    resolved = await dedup.handle_knowledge_dedup_resolve(
        KnowledgeDedupResolveInput(
            org="o",
            namespace="n",
            canonical_uri=OTHER,
            duplicate_uri=CLOSING,
            confirm_duplicate_uri=CLOSING,
            decision="keep_canonical",
        )
    )
    assert resolved.superseded_uri == CLOSING
    assert claimed.at_insert == [{f"knowledge-source:o:n:{CLOSING}"}]


async def test_a_draft_held_there_is_refused_its_publish_and_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A draft an earlier build held at the address: its publish answers 422 before it
    embeds or writes, and a reject still clears it."""
    claimed = await _stored_there(monkeypatch)
    stored = claimed.documents[CLOSING]
    text = "second text"
    draft = _draft(
        org="o",
        namespace="n",
        source_uri=CLOSING,
        base_revision=stored.revision,
        content=text,
        content_sha256=sha256_document_text(text),
    )
    inserted: list[Any] = []

    async def insert(rows: list[Any]) -> None:
        inserted.extend(rows)

    async def none(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(provenance, "deciding_actor", lambda: "human:dana")
    monkeypatch.setattr(document_rules, "require_person", lambda *_, **__: None)
    monkeypatch.setattr(client_channel, "resolve", lambda *_, **__: "http")
    monkeypatch.setattr(document_drafts, "get", AsyncMock(return_value=draft))
    monkeypatch.setattr(document_drafts, "of_document", AsyncMock(return_value=[draft]))
    monkeypatch.setattr(document_drafts, "insert", insert)
    monkeypatch.setattr(audit, "emit_strict", none)
    monkeypatch.setattr(field_masking, "mask_decision", none)
    embeds = len(claimed.at_embed)

    def decide(decision: str, **kw: Any) -> KnowledgeDraftDecideInput:
        ids = {"org": "o", "namespace": "n", "source_uri": CLOSING, "draft_id": draft.draft_id}
        return KnowledgeDraftDecideInput(**ids, decision=decision, **kw)

    with pytest.raises(ValidationError) as e:
        await drafts.handle_knowledge_draft_decide(
            decide("publish", approved_sha256=draft.content_sha256)
        )
    assert _refused(e) == (422, "closing_address")
    assert claimed.documents[CLOSING] == stored
    assert len(claimed.at_embed) == embeds and inserted == []
    out = await drafts.handle_knowledge_draft_decide(decide("reject", note="not here"))
    assert out.outcome == "rejected" and [r.state for r in inserted] == ["rejected"]
    assert claimed.documents[CLOSING] == stored


def test_an_ingest_there_is_refused_at_submit(world: World) -> None:
    jobs = len(world.jobs)
    with pytest.raises(ValidationError) as e:
        _ingest(world, _upload(world), source_uri=CLOSING)
    assert _refused(e) == (422, "closing_address")
    assert len(world.jobs) == jobs


async def test_a_move_of_a_document_there_is_refused_before_it_copies(
    store: dict[str, Any],
) -> None:
    store["src"] = {CLOSING: _moved_doc("src", CLOSING)}
    with pytest.raises(ValidationError) as e:
        await _move(uris=[CLOSING])
    assert _refused(e) == (422, "closing_address")
    assert store["copied"] == [] and store["deleted"] == []


def test_a_restore_there_is_refused_before_it_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _Restores(monkeypatch, _deleted_doc(source_uri=CLOSING))
    with pytest.raises(ValidationError) as e:
        _restore(source_uri=CLOSING)
    assert _refused(e) == (422, "closing_address")
    assert w.inserted == [] and w.unretired == []
