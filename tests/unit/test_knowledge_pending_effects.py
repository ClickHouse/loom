"""A document that is committed but not yet published, under the Postgres authority: every
write path runs what follows the row (the links the call sent among them, which no later
pass can recover) before it answers PUBLICATION_PENDING, since the caller is told not to
repeat the call."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import errors, label_scope, leases, naming, rmt_carry
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_drafts import KnowledgeDraftDecideInput
from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput, KnowledgeUpsertInput
from server.knowledge.app import drafts, source_claims
from server.knowledge.app import writes as kh
from server.knowledge.app.anchoring import AnchorOutcome
from server.knowledge.store import documents as documents_repo
from tests.unit.source_claims_fake import FakeLeases
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_document_drafts import _row
from tests.unit.test_knowledge_bulk_entry_labels import R1
from tests.unit.test_knowledge_bulk_entry_labels import calls as calls  # the fixture
from tests.unit.test_knowledge_write_unpublished_head import (
    BULK_ADD,
    ONE,
    UPSERT,
    _add,
    _entry,
    _Kept,
    _upsert,
    _upsert_body,
)
from tests.unit.test_knowledge_write_unpublished_head import store as store  # the fixture
from tests.unit.test_label_one_document import NS, ORG, SHADOW, URI, World, _doc, _edit, _scope
from tests.unit.test_label_one_document import edits as edits  # the fixture
from tests.unit.test_label_one_document import world as world  # the fixture

SCOPE = label_scope.scope


class Effects:
    """The contexts whose effects ran; while `down`, the links they sent do not apply, and
    while `stuck` the store does not answer them."""

    def __init__(self) -> None:
        self.ran: list[Any] = []
        self.down = False
        self.stuck = False

    async def many(self, ctxs: Any) -> list[AnchorOutcome]:
        self.ran.extend(ctxs)
        if self.stuck:
            await asyncio.sleep(30)
        if self.down:
            raise errors.BackendUnavailableError("links down")
        return [AnchorOutcome() for _ in ctxs]

    async def one(self, ctx: Any) -> AnchorOutcome:
        return (await self.many([ctx]))[0]

    def links(self) -> list[tuple[str, bool]]:
        return [(c.source_uri, c.links is not None) for c in self.ran]


@pytest.fixture
def effects(monkeypatch: pytest.MonkeyPatch) -> Effects:
    e = Effects()
    monkeypatch.setattr(kh.document_effects, "after_publish", e.one)
    monkeypatch.setattr(kh.document_effects, "after_publish_many", e.many)
    return e


@pytest.fixture
def pending(store: _Kept, monkeypatch: pytest.MonkeyPatch) -> _Kept:
    """`store`, whose every commit is in and not yet published."""
    insert = documents_repo.insert_many

    async def unpublished(rows: list[Any], **kw: Any) -> int:
        await insert(rows, **kw)
        raise PublicationPending

    monkeypatch.setattr(documents_repo, "insert_many", unpublished)
    return store


@pytest.fixture
def short_claim(claims: FakeLeases, monkeypatch: pytest.MonkeyPatch) -> FakeLeases:
    """`claims` whose blocks are real and end 0.4 s after their take."""
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 0.0)
    monkeypatch.setattr(kh, "_CLAIM_RESERVE_S", 0.1, raising=False)
    claims.real_ttl_s = 1.0
    return claims


@pytest.mark.parametrize("write", [_upsert, _add])
def test_a_write_not_yet_published_applies_its_links_and_answers_pending(
    pending: _Kept, effects: Effects, write: Callable[..., Awaitable[Any]]
) -> None:
    """Fails when the refusal is answered with the write's effects not run."""
    with pytest.raises(PublicationPending):
        asyncio.run(write(derived_from=[]))
    assert effects.links() == [(ONE, True)]
    assert pending.documents[ONE].content == "new text"


def test_links_that_fail_after_a_pending_add_answer_their_own_error(
    pending: _Kept, effects: Effects
) -> None:
    """Fails when the call answers the refusal, which forbids the repeat the links need.
    `knowledge.upsert` raises them in `_write_labelled`, which the case below covers."""
    effects.down = True
    with pytest.raises(errors.BackendUnavailableError, match="links down"):
        asyncio.run(_add(derived_from=[]))
    assert pending.documents[ONE].content == "new text"


@pytest.mark.parametrize("down", [False, True])
def test_a_labelled_write_not_yet_published_replaces_and_audits(
    pending: _Kept,
    effects: Effects,
    calls: Any,
    claims: FakeLeases,
    monkeypatch: pytest.MonkeyPatch,
    down: bool,
) -> None:
    """Fails when a pending write under a label leaves the document it replaces under the
    other name live, or retires it once its claim is given up, or leaves no audit row,
    whether or not its links apply."""
    monkeypatch.setattr(kh, "handle_knowledge_upsert", UPSERT)
    removed: list[str] = []

    async def supersede(*named: str) -> None:
        assert claims.held, "the retirement waits for a claim an unanswered send may keep"
        removed.extend(named)

    monkeypatch.setattr(kh, "_supersede_other_name", supersede)
    effects.down = down
    shadow = naming.shadow_of("a")
    body = _upsert_body("new text", derived_from=[])
    body.namespace = shadow
    elsewhere: Any = (SimpleNamespace(namespace="a"),)
    w = kh._Labelled(body, R1, shadow, None, elsewhere)
    with pytest.raises(errors.BackendUnavailableError if down else PublicationPending):
        asyncio.run(kh._write_labelled("knowledge.upsert", w, duplicate_hints=False))
    assert removed == ["org-a", shadow, ONE]
    assert [(r["namespace"], r["subject"]["revision"]) for r in calls.audited] == [("a", 1)]


def test_a_labelled_bulk_entry_not_yet_published_leaves_its_audit_row(
    pending: _Kept, effects: Effects, calls: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry of knowledge.bulk_add written alone for its label is committed
    with no audit row or with its effects not run."""
    monkeypatch.setattr(kh, "handle_knowledge_upsert", UPSERT)
    monkeypatch.setattr(kh, "handle_knowledge_bulk_add", BULK_ADD)
    entries = [_entry(ONE, "new text", labels=["b"], derived_from=[])]
    with pytest.raises(PublicationPending):
        asyncio.run(
            kh.handle_knowledge_bulk_add_op(
                KnowledgeBulkAddInput(org="org-a", namespace="a", entries=entries)
            )
        )
    assert [r["subject"]["source_uri"] for r in calls.audited] == [ONE]
    assert effects.links() == [(ONE, True)]


async def test_a_metadata_edit_not_yet_published_runs_its_effects(
    world: World, edits: Any, effects: Effects, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an edit answers the refusal with the links it sent not applied."""
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    monkeypatch.setattr(kh, "_store_edit", AsyncMock(side_effect=PublicationPending()))
    with pytest.raises(PublicationPending):
        await _edit(title="New")
    assert [c.namespace for c in effects.ran] == [SHADOW]


@pytest.mark.parametrize("down", [False, True])
async def test_a_draft_publish_not_yet_published_is_recorded(
    monkeypatch: pytest.MonkeyPatch, down: bool
) -> None:
    """Fails when a draft whose text is committed stays open after the refusal, or is
    recorded published with its links not applied: a repeat then applies none."""
    draft = _row(namespace=NS, base_revision=2)
    prior = _doc(NS, 1).model_copy(update={"revision": 2})
    refusal = PublicationPending()
    refusal.answer = kh.CommitResult(3, 10, "d", [], AnchorOutcome())
    refusal.unapplied = errors.BackendUnavailableError("links down") if down else None
    monkeypatch.setattr(drafts, "_claimed_reads", AsyncMock(return_value=(draft, prior, [draft])))
    monkeypatch.setattr(drafts, "_prepared", AsyncMock(return_value=(SimpleNamespace(), None)))
    monkeypatch.setattr(drafts, "_record", AsyncMock())
    monkeypatch.setattr(drafts.store, "insert", stored := AsyncMock())
    monkeypatch.setattr(kh, "commit_text", AsyncMock(side_effect=refusal))
    decide = KnowledgeDraftDecideInput(
        org=draft.org,
        namespace=draft.namespace,
        source_uri=draft.source_uri,
        draft_id=draft.draft_id,
        decision="publish",
        approved_sha256=draft.content_sha256,
    )
    with pytest.raises(errors.BackendUnavailableError if down else PublicationPending):
        await drafts._publish_claimed(decide, None, "human:dana", "api")
    rows = [r for call in stored.await_args_list for r in call.args[0]]
    assert [(r.state, r.published_revision) for r in rows] == ([] if down else [("published", 3)])


@pytest.mark.parametrize("write", [_upsert, _add])
def test_effects_that_outlast_the_claim_leave_the_refusal(
    pending: _Kept, effects: Effects, short_claim: FakeLeases, write: Callable[..., Awaitable[Any]]
) -> None:
    """Fails when the claim's own cut answers for a committed write that sent no links: its
    caller is not told that the write is in."""
    effects.stuck = True
    with pytest.raises(PublicationPending):
        asyncio.run(write())
    assert len(effects.ran) == 1


def test_links_that_outlast_the_claim_are_answered_for_a_repeat(
    pending: _Kept, effects: Effects, short_claim: FakeLeases
) -> None:
    """Fails when links cut off answer the refusal, which forbids the repeat they need, or
    a TimeoutError, a 500."""
    effects.stuck = True
    with pytest.raises(leases.ClaimExpired, match="the links it sent were not all applied") as e:
        asyncio.run(_add(derived_from=[]))
    assert (e.value.status_code, e.value.extra["retry_after_s"]) == (503, 2)


@pytest.mark.parametrize("links", [False, True])
def test_a_labelled_write_whose_effects_outlast_the_claim_still_replaces_and_audits(
    pending: _Kept,
    effects: Effects,
    calls: Any,
    short_claim: FakeLeases,
    monkeypatch: pytest.MonkeyPatch,
    links: bool,
) -> None:
    """Fails when the claim's cut skips the audit row, or effects that use up the claim
    leave the document under the other name live."""
    monkeypatch.setattr(kh, "handle_knowledge_upsert", UPSERT)
    monkeypatch.setattr(kh, "_supersede_other_name", removed := AsyncMock())
    effects.stuck = True
    shadow = naming.shadow_of("a")
    body = _upsert_body("new text", **({"derived_from": []} if links else {}))
    body.namespace = shadow
    elsewhere: Any = (SimpleNamespace(namespace="a"),)
    w = kh._Labelled(body, R1, shadow, None, elsewhere)
    with pytest.raises(leases.ClaimExpired if links else PublicationPending):
        asyncio.run(kh._write_labelled("knowledge.upsert", w, duplicate_hints=False))
    removed.assert_awaited_once_with("org-a", shadow, ONE)
    assert [r["subject"]["revision"] for r in calls.audited] == [1]


@pytest.mark.parametrize("links", [False, True])
def test_a_pending_batch_whose_effects_outlast_the_claim_answers_it_is_committed(
    pending: _Kept, effects: Effects, short_claim: FakeLeases, links: bool
) -> None:
    """Fails when the claim's cut answers for a batch that is committed."""
    effects.stuck = True
    entry = _entry(ONE, "new text", **({"derived_from": []} if links else {}))
    body = KnowledgeBulkAddInput(org="org-a", namespace="a", entries=[entry])
    with pytest.raises(PublicationPending) as e:
        asyncio.run(BULK_ADD(body))
    assert isinstance(e.value.unapplied, leases.ClaimExpired) is links
    assert e.value.answer.outcomes[0].outcome == "published"


async def test_the_real_retirement_runs_after_a_publication_without_an_answer(
    pending: _Kept,
    effects: Effects,
    calls: Any,
    claims: FakeLeases,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the retirement asks for the source's claim once the write gave it up: a
    send without an answer keeps it, so the document under the other name stays live while
    the caller is told not to repeat the write."""
    monkeypatch.setattr(kh, "handle_knowledge_upsert", UPSERT)
    monkeypatch.setattr(kh.label_scope, "scope", SCOPE)  # `calls` stands in for it
    claims.real_ttl_s = source_claims.SOURCE_CLAIM_S
    world.put(_doc(NS, 1))
    _scope(monkeypatch, served=True)
    insert = documents_repo.insert_many

    async def unanswered(rows: list[Any], **kw: Any) -> int:
        world.put(_doc(SHADOW, 2))
        for claim in rmt_carry._claim_writes.get():
            claim.pending.add("the document row")
        return await insert(rows, **kw)

    monkeypatch.setattr(documents_repo, "insert_many", unanswered)
    monkeypatch.setattr(kh.legal_holds, "assert_not_held", AsyncMock())  # no hold
    body = KnowledgeUpsertInput(org=ORG, namespace=SHADOW, source_uri=URI, content="new text")
    w = kh._Labelled(body, R1, SHADOW, None, (_doc(NS, 1),))
    with pytest.raises(PublicationPending):
        await kh._write_labelled("knowledge.upsert", w, duplicate_hints=False)
    assert claims.busy == {source_claims.claim_name(ORG, SHADOW, URI)}
    assert (world.acted, list(world.live)) == ([NS], [SHADOW])


def test_a_repeat_after_a_pending_write_whose_links_failed_applies_them(
    pending: _Kept, effects: Effects
) -> None:
    """Fails when the repeat stores the text again, or answers `unchanged` with the links
    the first call sent still not applied."""
    effects.down = True
    with pytest.raises(PublicationPending) as first:
        asyncio.run(_upsert(derived_from=[]))
    assert isinstance(first.value.unapplied, errors.BackendUnavailableError)
    effects.down, effects.ran = False, []
    out = asyncio.run(_upsert(derived_from=[]))
    assert (out.outcome, out.written, out.revision) == ("unchanged", False, 1)
    assert effects.links() == [(ONE, True)]


@pytest.mark.parametrize("fails", ["down", "stuck"])
async def test_a_metadata_edit_whose_links_fail_beside_a_pending_commit_answers_them(
    world: World,
    edits: Any,
    effects: Effects,
    short_claim: FakeLeases,
    monkeypatch: pytest.MonkeyPatch,
    fails: str,
) -> None:
    """Fails when the edit answers the refusal, which forbids the repeat its `replaces`
    needs, or the claim's own cut."""
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    monkeypatch.setattr(kh, "_store_edit", AsyncMock(side_effect=PublicationPending()))
    links = AsyncMock(return_value=kh.link_targets.LinkPlan(replaces=()))
    monkeypatch.setattr(kh.link_targets, "resolve", links)
    setattr(effects, fails, True)
    with pytest.raises(errors.BackendUnavailableError, match="links"):
        await _edit(title="New", replaces=[])
