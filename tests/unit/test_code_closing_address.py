"""No document is written at a `code:closing/` address, where the code plane owns each
change's closing links and derivation record (`pr_links.OWNER_PREFIX`). A write of a
caller's text, an ingest, a metadata edit, a move and a restore there answer 422
`closing_address` before anything is written, whether or not a document is live there.
A delete removes one an earlier build stored. An exempt route (a source, an import, an
internal rewrite) is not refused, and every other route is refused or only removes.

A defect these fail on: a route that stores or rewrites a document at such an address.
The document's link wave would give the code plane's derivation record its revision and
label columns, and retract the change's closing links, as would the document's deletion."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.domain import pr_links
from server.core.errors import ValidationError
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeDeleteInput,
    KnowledgeUpdateMetadataInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import writes as kh
from server.knowledge.domain import document_review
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
assert CLOSING == "code:closing/github://o/n/pull/5"


def _refused(e: pytest.ExceptionInfo[ValidationError]) -> tuple[int, str]:
    return e.value.status_code, e.value.extra["reason"]


@pytest.mark.parametrize("exists", [False, True])
def test_every_route_but_an_exempt_one_and_a_removal_is_refused(exists: bool) -> None:
    for r in document_review.ROUTES:
        for op in r.ops:
            if r.outcome == "exempt" or op in document_review.REMOVAL_ROUTES:
                document_review.refuse_reserved_address(op, CLOSING, exists=exists)
                continue
            with pytest.raises(ValidationError) as e:
                document_review.refuse_reserved_address(op, CLOSING, exists=exists)
            assert _refused(e) == (422, "closing_address"), op
            # The prefix past an address's start is plain text.
            document_review.refuse_reserved_address(op, f"doc://{CLOSING}", exists=exists)
    assert document_review.REMOVAL_ROUTES <= {op for r in document_review.ROUTES for op in r.ops}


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


async def test_a_document_an_earlier_build_stored_there_is_rewritten_by_no_caller_and_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claimed = _Claimed(monkeypatch)
    imported = KnowledgeUpsertInput(**_body(CLOSING, "first text"))
    await kh.handle_knowledge_upsert(imported, review_route="instance.import", rewrite=True)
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
