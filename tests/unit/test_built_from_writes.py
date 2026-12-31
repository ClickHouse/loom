"""The write routes of a page built from other documents: `derived_from` decides the class
the text is stored as, a write of the text the page holds applies its list without a new
revision (a rebuild) by the same rule before and under the claim, and `bulk_add` answers
how many sources the entries it wrote or rebuilt name.

A defect these fail on: an unguarded replacing load that rebuilds a page whose original
was erased answering 409 on every retry (the claim judged it by another rule than the
read before it); a write that adds or drops `derived_from` over the same text keeping
the old class; an unguarded rebuild over a head another write moved storing nothing and
answering success, or, in a batch, applying its list to that head; `sources_linked`
counting an entry that stored nothing."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import datetime
from typing import Any

import pytest

from server.core import label_scope
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import source_claims
from server.knowledge.app import writes as kh
from server.knowledge.store.pg_documents import HeadMoved
from tests.fixtures.built_from_writes import CLEARED, SOURCE, BuiltFromWrites

pytestmark = pytest.mark.overtaken_check

PAGE = "doc-a"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> BuiltFromWrites:
    return BuiltFromWrites(monkeypatch)


BUILT = [{"source_uri": SOURCE, "revision": 2}]


def _entry(**over: Any) -> dict[str, Any]:
    return {"source_uri": PAGE, "content": "page text", "title": "T", **over}


def _load(*entries: dict[str, Any], replace: bool = True) -> Any:
    body = KnowledgeBulkAddInput(org="o", namespace="n", entries=list(entries), replace=replace)
    return asyncio.run(kh.handle_knowledge_bulk_add(body))


def _upsert(**over: Any) -> Any:
    fields = {"source_uri": PAGE, "content": "page text", "title": "T", **over}
    body = KnowledgeUpsertInput(org="o", namespace="n", **fields)
    return asyncio.run(kh.handle_knowledge_upsert(body))


@pytest.mark.parametrize(
    "original",
    [
        {"blob_path": "f" * 64, "blob_erased_at": datetime(2024, 5, 1, 10)},
        {"blob_content_type": "application/pdf", "original_filename": "a.pdf"},
    ],
    ids=["erased", "content-type-without-bytes"],
)
def test_a_replacing_rebuild_is_settled_under_the_claim_by_the_rule_before_it(
    world: BuiltFromWrites, original: dict[str, Any]
) -> None:
    """An unguarded replacing entry is `unchanged` when the page holds its fields,
    whatever original it keeps: the claim must not judge it by the guarded rule, which
    an erased or bare original fails, and refuse a head that never moved."""
    _load(_entry(derived_from=BUILT))
    held = world.documents[PAGE]
    world.documents[PAGE] = held.model_copy(update=original)
    inserts, world.effects = world.document_inserts, []
    out = _load(_entry(derived_from=BUILT))
    (outcome,) = out.outcomes
    assert (outcome.outcome, outcome.written, out.unchanged) == ("unchanged", False, [PAGE])
    assert outcome.marks_cleared == [CLEARED] and out.sources_linked == 1
    assert world.document_inserts == inserts
    (rebuilt,) = world.effects
    assert rebuilt.row is rebuilt.prior and rebuilt.row is not None
    assert rebuilt.links is not None
    assert [s.source_uri for s in rebuilt.links.derived_from] == [SOURCE]


def test_sources_linked_counts_the_entries_written_or_rebuilt(world: BuiltFromWrites) -> None:
    _load(_entry(derived_from=BUILT), _entry(source_uri="doc-b", expected_revision=0))
    out = _load(
        _entry(derived_from=BUILT),  # rebuilt
        _entry(source_uri="doc-b", content="other", derived_from=BUILT),  # written
        _entry(source_uri="doc-c", derived_from=BUILT, expected_revision=4),  # conflict
    )
    assert [o.outcome for o in out.outcomes] == ["unchanged", "published", "conflict"]
    assert out.sources_linked == 2


def test_the_class_follows_the_sent_list_over_the_same_text(world: BuiltFromWrites) -> None:
    """Adding `derived_from` to a page of the same text stores it as `derived`, and `[]`
    stores it as the writer's class again; a resend of the list stores nothing."""
    _load(_entry())
    assert world.documents[PAGE].source_class == "asserted"
    out = _load(_entry(derived_from=BUILT))
    assert out.outcomes[0].outcome == "published"
    assert world.documents[PAGE].source_class == "derived"
    assert _load(_entry(derived_from=BUILT)).outcomes[0].outcome == "unchanged"
    out = _load(_entry(derived_from=[]))
    assert out.outcomes[0].outcome == "published" and out.sources_linked == 0
    assert world.documents[PAGE].source_class == "asserted"
    single = _upsert(derived_from=BUILT)
    assert (single.outcome, world.documents[PAGE].source_class) == ("published", "derived")


def _moved_before_the_claim(world: BuiltFromWrites, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another write stores other text at the page once this one has read it, before a
    single write's claim or a batch's."""
    one, many = source_claims.holding_source, source_claims.holding_sources

    def move() -> None:
        held = world.documents[PAGE]
        world.documents[PAGE] = held.model_copy(
            update={
                "content": "other text",
                "content_sha256": "other",
                "version": held.version + 1,
                "revision": held.revision + 1,
            }
        )

    @contextlib.asynccontextmanager
    async def moved_first(org: str, ns: str, uri: str, **kw: Any) -> AsyncIterator[None]:
        move()
        async with one(org, ns, uri, **kw):
            yield

    @contextlib.asynccontextmanager
    async def moved_first_of_many(
        org: str, ns: str, uris: Sequence[str], **kw: Any
    ) -> AsyncIterator[None]:
        move()
        async with many(org, ns, uris, **kw):
            yield

    monkeypatch.setattr(source_claims, "holding_source", moved_first)
    monkeypatch.setattr(source_claims, "holding_sources", moved_first_of_many)


def _rebuild_one(**over: Any) -> Any:
    return _upsert(derived_from=BUILT, **over)


def _rebuild_in_a_batch(**over: Any) -> Any:
    (outcome,) = _load(_entry(derived_from=BUILT, **over)).outcomes
    return outcome


REBUILDS = pytest.mark.parametrize("rebuild", [_rebuild_one, _rebuild_in_a_batch])


@REBUILDS
def test_an_unguarded_rebuild_over_a_head_another_write_moved_is_retried(
    world: BuiltFromWrites, monkeypatch: pytest.MonkeyPatch, rebuild: Callable[..., Any]
) -> None:
    """The text was never embedded, so there is nothing to store over the new head: the
    call answers 409 for the caller to send it again, and applies no list."""
    _upsert(derived_from=BUILT)
    world.effects = []
    _moved_before_the_claim(world, monkeypatch)
    with pytest.raises(HeadMoved):
        rebuild()
    assert world.effects == []


@REBUILDS
def test_a_guarded_rebuild_over_a_head_another_write_moved_is_a_conflict(
    world: BuiltFromWrites, monkeypatch: pytest.MonkeyPatch, rebuild: Callable[..., Any]
) -> None:
    _upsert(derived_from=BUILT)
    world.effects = []
    _moved_before_the_claim(world, monkeypatch)
    out = rebuild(expected_revision=1)
    assert (out.outcome, out.revision) == ("conflict", 2)
    assert world.effects == []


def test_an_adds_rebuild_over_a_head_its_caller_is_no_longer_served_is_retried(
    world: BuiltFromWrites, monkeypatch: pytest.MonkeyPatch
) -> None:
    """knowledge.add rebuilds under the label scope it read the head with: a removal its
    caller lacks that came to cover the head once the add read it, before its claim, has
    the rebuild read the head as none, so the call answers 409 for the caller to send it
    again and applies no list. Fails when the rebuild reads the head as stored: the list
    applies to a document the caller is not served."""
    _upsert(derived_from=BUILT)
    world.effects = []
    removal = "fin#0:x"

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, org=org, unheld={"n": (removal,)})

    monkeypatch.setattr(label_scope, "_loader", loader)
    one = source_claims.holding_source

    @contextlib.asynccontextmanager
    async def removed_first(org: str, ns: str, uri: str, **kw: Any) -> AsyncIterator[None]:
        held = world.documents[PAGE]
        update = {"reach_removed": [removal], "version": held.version + 1}
        world.documents[PAGE] = held.model_copy(update=update)
        async with one(org, ns, uri, **kw):
            yield

    monkeypatch.setattr(source_claims, "holding_source", removed_first)
    body = KnowledgeAddInput.model_validate(
        {"org": "o", "namespace": "n", **_entry(derived_from=BUILT)}
    )
    with pytest.raises(HeadMoved):
        asyncio.run(kh.handle_knowledge_add(body))
    assert world.effects == []
