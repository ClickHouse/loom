"""A source's `repo`: what add and update store and echo, a repository the caller cannot
read refused as an unknown one is, an update that does not name it keeping the stored
one, and the sync turn's retag of the documents the source wrote, each under its claim,
over the in-memory registry of the source ops' tests."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.app.repo_scope import Repository
from server.core.errors import BadConfigError
from server.knowledge.api.models_sources import (
    KnowledgeSourceListInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import source_retag, source_sync
from server.knowledge.app import sources as app
from server.knowledge.domain.document_gate import NO_NEW_TEXT
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, home
from server.knowledge.store.documents import DocumentRow
from tests.unit.test_knowledge_sources import NS, ORG, _add, _after_first_read, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

BILLING = Repository("0123456789", "acme/billing", "acme-billing")
PAYMENTS = Repository("abcdef0123", "acme/payments", "acme-payments")
T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)


@pytest.fixture
def readable(monkeypatch: pytest.MonkeyPatch) -> dict[str, Repository]:
    """The repositories the caller reads, by every name `readable_repo` takes."""
    known: dict[str, Repository] = {}

    async def readable_repo(org: str, ref: str) -> Repository | None:
        return known.get(ref)

    monkeypatch.setattr(app, "readable_repo", readable_repo)
    return known


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _stored(fake: _Store) -> KnowledgeSource:
    return fake.rows[(ORG, NS, "design-decks")]


def test_add_and_update_store_the_repository_id_and_echo_it(
    fake: _Store, readable: dict[str, Repository]
) -> None:
    readable.update({BILLING.name: BILLING, PAYMENTS.name: PAYMENTS})
    out = asyncio.run(app.handle_knowledge_source_add(_add(repo=BILLING.name)))
    assert (out.repo, _stored(fake).repo) == (BILLING.repo_id, BILLING.repo_id)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert [s.repo for s in listed.sources] == [BILLING.repo_id]
    probes = len(fake.probes)
    moved = asyncio.run(app.handle_knowledge_source_update(_update(repo=PAYMENTS.name)))
    assert (moved.repo, _stored(fake).repo) == (PAYMENTS.repo_id, PAYMENTS.repo_id)
    assert len(fake.probes) == probes  # a switch alone probes nothing
    same = asyncio.run(app.handle_knowledge_source_update(_update(repo=PAYMENTS.name)))
    assert same.repo == PAYMENTS.repo_id  # an update that changes nothing still echoes it
    cleared = asyncio.run(app.handle_knowledge_source_update(_update(repo="")))
    assert (cleared.repo, _stored(fake).repo) == ("", "")


def test_a_repository_the_caller_cannot_read_is_refused_as_an_unknown_one(
    fake: _Store, readable: dict[str, Repository]
) -> None:
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_add(_add(repo="acme/secret")))
    assert str(refused.value) == (
        "repo: acme/secret is unknown to this server, or you cannot read it"
    )
    assert fake.rows == {}
    asyncio.run(app.handle_knowledge_source_add(_add()))
    with pytest.raises(BadConfigError):
        asyncio.run(app.handle_knowledge_source_update(_update(repo="acme/secret")))
    assert _stored(fake).repo == ""


def test_an_update_that_names_no_repository_keeps_the_one_stored_meanwhile(
    fake: _Store, readable: dict[str, Repository]
) -> None:
    """Another call sets `repo` between this update's first read and its write: the
    update writes the source as it found it then, with that repository."""
    asyncio.run(app.handle_knowledge_source_add(_add()))

    async def set_repo(org: str, ns: str, name: str) -> None:
        held = fake.rows[(org, ns, name)]
        fake.rows[(org, ns, name)] = dataclasses.replace(held, repo=PAYMENTS.repo_id)

    _after_first_read(fake, set_repo)
    out = asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=False)))
    assert (_stored(fake).repo, _stored(fake).mine_decisions) == (PAYMENTS.repo_id, False)
    assert out.repo == PAYMENTS.repo_id


# ---- the sync turn's retag


SOURCE = KnowledgeSource(org=ORG, namespace=NS, name="decks", kind="gdrive", source_id="id-d")


def _doc(uri: str, *tags: str, actor: str = SYNC_WORKER_ACTOR) -> DocumentRow:
    _, tag = home(SOURCE)
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=uri,
        doc_id=uri,
        title="Deck",
        content="# Deck\n",
        tags=["source-kind:design_doc", *tags, tag],
        version=3,
        ingested_at=T0,
        actor=actor,
    )


class _Documents:
    """The documents `source_retag` reads, the claims it takes and what it writes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *docs: DocumentRow) -> None:
        self.docs = {d.source_uri: d for d in docs}
        self.busy: set[str] = set()
        self.asked: list[list[str]] = []
        self.written: list[tuple[dict[str, Any], Any, int]] = []
        self.effects: list[str] = []
        store = source_retag.documents

        async def candidates(org: str, ns: str, **kw: Any) -> list[str]:
            self.asked.append(kw["repo_tags"])
            return sorted(self.docs)

        async def get_one(org: str, ns: str, uri: str) -> DocumentRow | None:
            return self.docs.get(uri)

        async def insert_one(row: dict[str, Any], *, admission: Any, over: int) -> None:
            self.written.append((row, admission, over))
            uri = row["source_uri"]
            self.docs[uri] = self.docs[uri].model_copy(
                update={"tags": row["tags"], "version": row["version"]}
            )

        @contextlib.asynccontextmanager
        async def claim(org: str, ns: str, uri: str, *, wait_s: float) -> AsyncIterator[bool]:
            yield uri not in self.busy

        async def after_publish(ctx: Any) -> None:
            self.effects.append(ctx.route)

        monkeypatch.setattr(store, "retag_candidates", candidates)
        monkeypatch.setattr(store, "get_one", get_one)
        monkeypatch.setattr(store, "insert_one", insert_one)
        monkeypatch.setattr(source_retag.source_claims, "claim_source", claim)
        monkeypatch.setattr(source_retag, "after_publish", after_publish)


def test_a_retag_rewrites_each_owed_document_under_its_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Documents(
        monkeypatch,
        _doc("doc://a", "repo:0123456789"),
        _doc("doc://b", "repo:abcdef0123"),  # tagged meanwhile: owes nothing
        _doc("doc://c", "repo:0123456789", actor="ada"),  # another writer's copy
        _doc("doc://d"),
    )
    want = "repo:abcdef0123"
    assert asyncio.run(source_retag.retag_repository(SOURCE, want, "repo:0123456789"))
    assert store.asked == [[want]]
    rows = {r["source_uri"]: (r["tags"], r["version"] > 3, a, over) for r, a, over in store.written}
    tag = home(SOURCE)[1]
    assert rows == {
        "doc://a": (["source-kind:design_doc", want, tag], True, NO_NEW_TEXT, 3),
        "doc://d": (["source-kind:design_doc", want, tag], True, NO_NEW_TEXT, 3),
    }
    assert store.effects == [source_retag.ROUTE] * 2


def test_a_retag_with_a_busy_document_is_not_done_and_one_owed_nothing_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Documents(monkeypatch, _doc("doc://a", "repo:0123456789"), _doc("doc://b"))
    store.busy.add("doc://a")
    assert not asyncio.run(source_retag.retag_repository(SOURCE, "", "repo:0123456789"))
    assert [r["source_uri"] for r, _, _ in store.written] == []  # b holds no repository tag
    assert asyncio.run(source_retag.retag_repository(SOURCE, "repo:x", "repo:x"))
    assert store.asked == [[]]


@pytest.mark.parametrize(
    ("repo", "detail", "applied"),
    [
        ("", {}, ""),  # never retagged: its documents carry the trunk's tag alone
        (BILLING.repo_id, {"repo_applied": ""}, ""),
        ("", {"repo_applied": f"repo:{BILLING.repo_id}"}, f"repo:{BILLING.repo_id}"),
    ],
)
def test_a_turn_brings_its_documents_to_the_sources_repository_and_records_it(
    monkeypatch: pytest.MonkeyPatch, repo: str, detail: dict[str, str], applied: str
) -> None:
    asked: list[tuple[str, str]] = []

    async def retag(src: KnowledgeSource, wanted: str, was: str) -> bool:
        asked.append((wanted, was))
        return True

    monkeypatch.setattr(source_sync, "_repo_tag", lambda src: "")
    monkeypatch.setattr(source_retag, "retag_repository", retag)
    turn = source_sync.TurnResult()
    src = dataclasses.replace(SOURCE, repo=repo)
    asyncio.run(source_sync._retag(src, {"detail": json.dumps(detail)}, turn))
    wanted = f"repo:{repo}" if repo else ""
    assert (asked, turn.repo_applied) == ([(wanted, applied)], wanted)


def test_a_turn_whose_retag_fails_or_stops_records_it_unfinished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers: list[Any] = [False, RuntimeError("down")]
    asked: list[KnowledgeSource] = []

    async def retag(src: KnowledgeSource, wanted: str, was: str) -> bool:
        asked.append(src)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return bool(answer)

    monkeypatch.setattr(source_sync, "_repo_tag", lambda src: "")
    monkeypatch.setattr(source_retag, "retag_repository", retag)
    src = dataclasses.replace(SOURCE, repo=BILLING.repo_id)
    for _ in range(2):
        turn = source_sync.TurnResult()
        asyncio.run(source_sync._retag(src, {}, turn))
        assert turn.repo_applied == source_retag.UNFINISHED
    mirrored = dataclasses.replace(src, credential_mode="crawl")
    asyncio.run(source_sync._retag(mirrored, {}, source_sync.TurnResult()))
    assert asked == [src, src]  # a source this build does not serve is never retagged


def test_a_setting_put_back_before_its_retag_finished_brings_its_documents_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The setting moves to another repository while a document is busy, then back: the
    document the unfinished retag reached goes back to the first tag on the next turn."""
    billing, payments = f"repo:{BILLING.repo_id}", f"repo:{PAYMENTS.repo_id}"
    store = _Documents(monkeypatch, _doc("doc://a", billing), _doc("doc://b", billing))
    monkeypatch.setattr(source_sync, "_repo_tag", lambda src: "")
    detail = {"repo_applied": billing}

    def turn(repo: str) -> None:
        result = source_sync.TurnResult()
        src = dataclasses.replace(SOURCE, repo=repo)
        asyncio.run(source_sync._retag(src, {"detail": json.dumps(detail)}, result))
        if result.repo_applied is not None:  # as `_write_state` records it
            detail["repo_applied"] = result.repo_applied

    store.busy.add("doc://b")
    turn(PAYMENTS.repo_id)
    assert [d.tags[1] for d in store.docs.values()] == [payments, billing]
    store.busy.clear()
    turn(BILLING.repo_id)
    assert [d.tags[1] for d in store.docs.values()] == [billing, billing]
    assert detail == {"repo_applied": billing}
