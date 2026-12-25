"""`native_write.write_native`, the one path from a native kind's composed document into a
sync write, over the in-memory document store of test_knowledge_source_sync with the
card tags computed for real: what reaches the upsert, through `write_item` for a
document with a turn map and `write_document` for one without, and what it refuses before
any write."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.core.secrets_at_rest import seal
from server.knowledge.app import discussion_writes, native_write, source_sync
from server.knowledge.domain import kinds
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.kinds import github
from server.knowledge.domain.kinds.issues import IgnoreLists, compose_issue
from server.knowledge.domain.sources import KnowledgeSource
from tests.unit.test_knowledge_source_sync import _source, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture

REPO = "acme/api"
URI = "github://acme/api/issues/12"


def _github() -> KnowledgeSource:
    return dataclasses.replace(
        _source(),
        kind="github",
        config={},
        items=[{"type": "repository", "id": REPO, "owner": "acme", "name": "api"}],
        credential_enc=seal("knowledge_sources.credential", "unused"),
    )


def _entry() -> dict[str, Any]:
    return {
        "number": 12,
        "title": "Planner picks the wrong join",
        "html_url": "https://github.com/acme/api/issues/12",
        "state": "open",
        "labels": [{"name": "bug"}],
        "user": {"login": "ana", "id": 501, "type": "User"},
        "body": "The planner picks a nested loop.",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-02-03T04:05:06Z",
    }


def _doc(*, mapped: bool = True) -> kinds.NativeDocument:
    record = github.record_of(_entry(), [], REPO)
    composed = compose_issue(record, IgnoreLists(), store_kind="github")
    assert composed is not None
    doc = github.document(_entry(), composed, REPO, digest="")
    return doc if mapped else dataclasses.replace(doc, turn_map=None)


@pytest.fixture
def paths(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Which write path each write took."""
    taken: list[str] = []
    item, document = discussion_writes.write_item, source_sync.write_document

    async def write_item(*a: Any, **kw: Any) -> bool:
        taken.append("write_item")
        return await item(*a, **kw)

    async def write_document(*a: Any, **kw: Any) -> bool:
        taken.append("write_document")
        return await document(*a, **kw)

    monkeypatch.setattr(discussion_writes, "write_item", write_item)
    monkeypatch.setattr(source_sync, "write_document", write_document)
    return taken


@pytest.mark.parametrize("mapped", [True, False], ids=["turn-map", "plain"])
def test_the_upsert_carries_the_kind_s_tags_the_managed_tags_and_the_stamps(
    world: _World, paths: list[str], mapped: bool
) -> None:
    extra = {"text_sha256": "abc"}
    out = asyncio.run(
        native_write.write_native(_github(), _doc(mapped=mapped), extra_metadata=extra)
    )
    assert out == "written"
    assert paths == (["write_item", "write_document"] if mapped else ["write_document"])
    [(inp, _)] = world.upserts
    assert inp.source_uri == URI and inp.title == "#12 Planner picks the wrong join"
    assert inp.tags == [
        "source-kind:design_doc",
        "source:decks",
        "repository:acme/api",
        "state:open",
        "label:bug",
        "author:ana",
        "created:2026-01",
        "repo:abc",
    ]
    meta = inp.metadata
    assert meta["ingested_format"] == "markdown" and meta["ingested_from"] == "acme/api#12"
    assert meta["source_revision"] == "2026-02-03T04:05:06Z"
    assert meta["source_created_at"] == "2026-01-02T03:04:05+00:00"
    assert meta["source_author"] == "ana" and meta["source_item_type"] == "issue_thread"
    assert meta["source_status"] == "current" and meta["text_sha256"] == "abc"
    assert inp.source_modified_at is not None
    assert (world.turn_maps[URI] is not None) is mapped


def test_a_tag_outside_the_kind_s_prefixes_is_refused_before_any_write(
    world: _World, paths: list[str]
) -> None:
    doc = dataclasses.replace(_doc(), tags=(*_doc().tags, "topic:planner"))
    with pytest.raises(ValueError, match="topic:planner"):
        asyncio.run(native_write.write_native(_github(), doc))
    assert world.upserts == [] and paths == []


@pytest.mark.parametrize("mapped", [True, False])
def test_the_document_s_own_metadata_rides_the_write_and_takes_source_keys_alone(
    world: _World, paths: list[str], mapped: bool
) -> None:
    doc = dataclasses.replace(_doc(mapped=mapped), metadata={"source_document_id": "I_12"})
    asyncio.run(native_write.write_native(_github(), doc, extra_metadata={"text_sha256": "abc"}))
    [(inp, _)] = world.upserts
    assert inp.metadata["source_document_id"] == "I_12" and inp.metadata["text_sha256"] == "abc"
    stray = dataclasses.replace(doc, metadata={"ingested_from": "elsewhere"})
    with pytest.raises(ValueError, match="ingested_from"):
        asyncio.run(native_write.write_native(_github(), stray))
    assert len(world.upserts) == 1


@pytest.mark.parametrize("store_kind", ["", "slack"])
def test_a_participant_keyed_by_another_kind_is_refused_before_any_write(
    world: _World, paths: list[str], store_kind: str
) -> None:
    doc = _doc()
    assert doc.turn_map is not None
    stray = Participant("ana", "", "501", False, store_kind)
    turn_map = dataclasses.replace(doc.turn_map, participants=(stray,))
    with pytest.raises(ValueError, match="store id"):
        asyncio.run(
            native_write.write_native(_github(), dataclasses.replace(doc, turn_map=turn_map))
        )
    assert world.upserts == [] and paths == []


def test_an_address_another_writer_took_answers_refused(world: _World) -> None:
    world.docs[URI] = {"actor": "agent:someone", "tags": [], "metadata": {}}
    out = asyncio.run(native_write.write_native(_github(), _doc()))
    assert out == "refused:taken_or_excluded"
    assert world.upserts == []


def test_a_refused_write_reaches_the_caller(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*_: Any, **__: Any) -> None:
        raise ValidationError("refused", code="SECRET_REFUSED")

    monkeypatch.setattr(source_sync.writes, "handle_knowledge_upsert", refuse)
    with pytest.raises(ValidationError):
        asyncio.run(native_write.write_native(_github(), _doc()))
