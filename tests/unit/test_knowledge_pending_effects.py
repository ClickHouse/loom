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
    TWO,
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


async def unanswered_send() -> None:
    """An insert the store never answers. A cut leaves it noted on every enclosing claim, as
    `rmt_carry` leaves one, so a block that then ends without an error is refused."""
    for claim in rmt_carry._claim_writes.get():
        claim.pending.add("an insert")
    await asyncio.sleep(30)


class Effects:
    """The contexts whose effects ran; while `down`, the links they sent do not apply, and
    while `stuck` the store does not answer the insert they sent."""

    def __init__(self) -> None:
        self.ran: list[Any] = []
        self.down = False
        self.stuck = False

    async def many(self, ctxs: Any) -> list[AnchorOutcome]:
        self.ran.extend(ctxs)
        if self.stuck:
            await unanswered_send()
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
    monkeypatch.setattr(kh, "_CLAIM_RESERVE_S", 0.1)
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


def _served_under_the_target(store: _Kept, monkeypatch: pytest.MonkeyPatch) -> None:
    """`store` holds a live document at ONE under the target `a`, which the request reads
    (`label_scope.scope` with no loader: the plain filter of the target, in place of the
    one `calls` stands in), so a write landing in the shadow finds it by its claim's read
    and retires it."""
    store.apart["a"] = {
        ONE: _doc(NS, 1).model_copy(update={"org": "org-a", "namespace": "a", "source_uri": ONE})
    }
    monkeypatch.setattr(kh.label_scope, "scope", SCOPE)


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
    _served_under_the_target(pending, monkeypatch)
    removed: list[str] = []

    async def supersede(*named: str) -> None:
        assert claims.held, "the retirement waits for a claim an unanswered send may keep"
        removed.extend(named)

    monkeypatch.setattr(kh, "_supersede_other_name", supersede)
    effects.down = down
    shadow = naming.shadow_of("a")
    body = _upsert_body("new text", derived_from=[])
    body.namespace = shadow
    w = kh._Labelled(body, R1, shadow, None)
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
    claimed = (draft, prior, [draft], None)
    monkeypatch.setattr(drafts, "_claimed_reads", AsyncMock(return_value=claimed))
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
    with pytest.raises(
        leases.ClaimExpired, match="the links or the confirm it sent were not all"
    ) as e:
        asyncio.run(_add(derived_from=[]))
    assert (e.value.status_code, e.value.extra["retry_after_s"]) == (503, 60)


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
    _served_under_the_target(pending, monkeypatch)
    monkeypatch.setattr(kh, "_supersede_other_name", removed := AsyncMock())
    effects.stuck = True
    shadow = naming.shadow_of("a")
    body = _upsert_body("new text", **({"derived_from": []} if links else {}))
    body.namespace = shadow
    w = kh._Labelled(body, R1, shadow, None)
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
    w = kh._Labelled(body, R1, SHADOW, None)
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


@pytest.mark.parametrize("reindex", [False, True])
@pytest.mark.parametrize("fails", ["down", "stuck"])
async def test_a_metadata_edit_whose_links_fail_beside_a_pending_commit_answers_them(
    world: World,
    edits: Any,
    effects: Effects,
    short_claim: FakeLeases,
    monkeypatch: pytest.MonkeyPatch,
    fails: str,
    reindex: bool,
) -> None:
    """Fails when the edit answers the refusal, its own or its reindex's, which forbids the
    repeat its `replaces` needs, or the claim's own cut."""
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    monkeypatch.setattr(kh, "_store_edit", AsyncMock(side_effect=PublicationPending()))
    links = AsyncMock(return_value=kh.link_targets.LinkPlan(replaces=()))
    monkeypatch.setattr(kh.link_targets, "resolve", links)
    setattr(effects, fails, True)
    with pytest.raises(errors.BackendUnavailableError, match="links"):
        await _edit(title="New", replaces=[], reindex=reindex)
    assert edits.reindexed == []  # the repeat runs it


async def test_a_metadata_edit_whose_effects_are_cut_at_a_send_answers_pending(
    world: World,
    edits: Any,
    effects: Effects,
    short_claim: FakeLeases,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the edit leaves the claim's block without its refusal: the claim then
    answers for the unanswered send, and says nothing of the commit."""
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    monkeypatch.setattr(kh, "_store_edit", AsyncMock(side_effect=PublicationPending()))
    effects.stuck = True
    with pytest.raises(PublicationPending):
        await _edit(title="New")


async def test_a_pending_edit_whose_claim_is_kept_answers_when_to_send_reindex_again(
    pending: _Kept,
    effects: Effects,
    claims: FakeLeases,
    world: World,
    edits: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the reindex waits for the claim the edit's own unanswered send keeps, and
    the call answers that nothing was written."""
    claims.real_ttl_s = source_claims.SOURCE_CLAIM_S
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    monkeypatch.setattr(kh, "handle_knowledge_upsert", UPSERT)

    async def unanswered(*_: Any, **__: Any) -> None:
        for claim in rmt_carry._claim_writes.get():
            claim.pending.add("the document row")
        raise PublicationPending

    monkeypatch.setattr(kh, "_store_edit", unanswered)
    with pytest.raises(errors.OverloadedError, match="the metadata was committed") as e:
        await _edit(title="New", reindex=True)
    assert "reindex=true again" in str(e.value)
    assert 50 <= e.value.extra["retry_after_s"] <= 60
    assert (e.value.extra["reason"], len(claims.takes)) == ("source_busy", 1)
    assert e.value.extra["committed"] is True


async def test_the_repeat_of_a_pending_edit_whose_claim_was_kept_reindexes(
    effects: Effects,
    claims: FakeLeases,
    world: World,
    edits: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the call the refusal asks for finds the metadata as sent and answers
    `unchanged` with the reindex still not run."""
    claims.real_ttl_s = source_claims.SOURCE_CLAIM_S
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    stored: list[str] = []

    async def unanswered(_live: Any, row: Any, *_: Any, **__: Any) -> None:
        stored.append(row["title"])
        world.put(_doc(SHADOW, 3).model_copy(update={"title": row["title"]}))
        for claim in rmt_carry._claim_writes.get():
            claim.pending.add("the document row")
        raise PublicationPending

    monkeypatch.setattr(kh, "_store_edit", unanswered)
    with pytest.raises(errors.OverloadedError, match="the metadata was committed"):
        await _edit(title="New", reindex=True)
    assert edits.reindexed == []
    claims.busy.clear()  # the claim expired
    out = await _edit(title="New", reindex=True)
    assert (stored, len(edits.reindexed)) == (["New"], 1)
    assert (out.outcome, out.chunks_reindexed) == ("updated", 1)


async def test_a_pending_edit_that_gave_its_claim_up_reindexes(
    world: World, edits: Any, effects: Effects, claims: FakeLeases, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when every edit not yet published leaves its reindex to a repeat."""
    claims.real_ttl_s = source_claims.SOURCE_CLAIM_S
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    monkeypatch.setattr(kh, "_store_edit", AsyncMock(side_effect=PublicationPending()))
    with pytest.raises(PublicationPending):
        await _edit(title="New", reindex=True)
    assert len(edits.reindexed) == 1


@pytest.mark.parametrize("links", [False, True])
def test_a_batch_whose_effects_are_cut_at_a_send_writes_the_rest_of_the_call(
    pending: _Kept,
    effects: Effects,
    calls: Any,
    short_claim: FakeLeases,
    monkeypatch: pytest.MonkeyPatch,
    links: bool,
) -> None:
    """Fails when the claim answers for the unanswered send: the call loses the batch's
    audit row, the entry written alone for its label and the failure of its links."""
    monkeypatch.setattr(kh, "handle_knowledge_bulk_add", BULK_ADD)
    effects.stuck = True
    sent: dict[str, Any] = {"derived_from": []} if links else {}
    entries = [_entry(ONE, "new text", **sent), _entry(TWO, "other text", labels=["b"])]
    body = KnowledgeBulkAddInput(org="org-a", namespace="a", entries=entries)
    with pytest.raises(leases.ClaimExpired if links else PublicationPending):
        asyncio.run(kh.handle_knowledge_bulk_add_op(body))
    assert [uri for _, uri in calls.alone] == [TWO]
    assert [r["subject"].get("source_uris") for r in calls.audited][0] == [ONE]


@pytest.mark.parametrize("step", ["turn map", "screen"])
@pytest.mark.parametrize("write", ["upsert", "bulk"])
def test_a_step_before_the_effects_that_outlasts_the_claim_leaves_the_refusal(
    pending: _Kept,
    effects: Effects,
    short_claim: FakeLeases,
    monkeypatch: pytest.MonkeyPatch,
    write: str,
    step: str,
) -> None:
    """Fails when only the effects are bounded: a step between the commit and them runs into
    the claim's cut, which answers for a committed write."""

    async def stuck(*_: Any, **__: Any) -> None:
        await unanswered_send()

    if step == "screen":
        monkeypatch.setattr(kh.screening, "after_stored", stuck)
    else:
        monkeypatch.setattr(kh.discussion_writes, "record_turn_map", stuck)
        monkeypatch.setattr(kh.discussion_writes, "record_turn_maps", stuck)
    body = KnowledgeBulkAddInput(
        org="org-a", namespace="a", entries=[_entry(ONE, "new text", derived_from=[])]
    )
    with pytest.raises(PublicationPending) as e:
        asyncio.run(_upsert() if write == "upsert" else BULK_ADD(body))
    assert e.value.answer is not None


async def test_an_edit_whose_confirm_is_cut_answers_for_a_repeat_and_is_audited(
    world: World,
    edits: Any,
    effects: Effects,
    short_claim: FakeLeases,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the confirm of a committed edit runs into the claim's cut, when its loss is
    answered by the refusal, which forbids the repeat it needs, or when the edit's audit
    rows are lost with it."""
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    monkeypatch.setattr(kh, "_store_edit", AsyncMock(side_effect=PublicationPending()))
    monkeypatch.setattr(
        kh, "_confirm_plan", AsyncMock(return_value=SimpleNamespace(conflict=False))
    )
    monkeypatch.setattr(kh, "_audit_edit", audited := AsyncMock())

    async def stuck(_: Any) -> None:
        await unanswered_send()

    monkeypatch.setattr(kh.marks_confirm, "apply", stuck)
    with pytest.raises(leases.ClaimExpired, match="the links or the confirm"):
        await _edit(title="New", confirm=[{"section": "", "seen_commit": "c1"}])
    audited.assert_awaited_once()


def test_the_document_named_for_a_cut_is_one_whose_links_were_sent() -> None:
    """Fails when a batch's failure names an entry that sent no links."""
    plan = kh.link_targets.LinkPlan(derived_from=())
    ctxs: Any = [
        SimpleNamespace(source_uri=ONE, links=None),
        SimpleNamespace(source_uri=TWO, links=plan),
    ]
    assert (kh._linked(ctxs), kh._linked(ctxs[:1])) == (TWO, "")
