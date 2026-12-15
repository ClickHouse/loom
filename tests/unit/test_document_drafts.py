"""Agent drafts: a draft's effective state from the live head, which draft an author's
write builds on, the limits, the publish guard, the marks a publish closes, the verdict an
agent's act gets under `document_review: agent_drafts`, and what a batch of drafts reads
and writes (`DraftBatch`)."""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.knowledge.domain import document_review as dr
from server.knowledge.domain import drafts
from server.knowledge.domain.drafts import DraftRow, Live
from server.knowledge.domain.write_outcome import draft_guard

AGENT, PERSON = "process:ci-bot", "human:dana"
AT = datetime(2026, 3, 4, 5, 6, 7)
DRAFTS_ON = dr.ReviewRules(document_review="agent_drafts")


def _row(**over: Any) -> DraftRow:
    base: dict[str, Any] = {
        "org": "o",
        "namespace": "ns",
        "source_uri": "a.md",
        "draft_id": "00000000-0000-4000-8000-000000000001",
        "agent": "ci-bot",
        "user_id": "-",
        "session_id": "s1",
        "actor": AGENT,
        "token_creator": "",
        "title": "A",
        "description": "",
        "content": "# A\n",
        "tags": (),
        "metadata": "{}",
        "source_class": "direct",
        "content_sha256": "a" * 64,
        "change_note": "",
        "base_revision": 3,
        "replaces": (),
        "derived_from": "",
        "state": "open",
        "state_note": "",
        "decided_by": "",
        "decided_channel": "",
        "decided_at": None,
        "published_revision": 0,
        "clears": (),
        "keeps_open": (),
        "anchor_commits": (),
        "created_at": AT,
        "updated_at": AT,
        "version": 1,
        "bytes": 4,
    }
    return DraftRow(**(base | over))


@pytest.mark.parametrize(
    ("row", "live", "state"),
    [
        (_row(), Live(True, 3), "open"),
        (_row(), Live(True, 4), "outdated"),
        (_row(), Live(False, 3), "outdated"),
        (_row(base_revision=0, replaces=("old.md",)), Live(False, 0), "open"),
        (_row(base_revision=0, replaces=("old.md",)), Live(True, 1), "outdated"),
        (_row(base_revision=0), Live(True, 0), "open"),
        (_row(base_revision=0), Live(True, 1), "outdated"),
        (_row(state="rejected"), Live(True, 3), "rejected"),
        (_row(state="published"), Live(True, 4), "published"),
    ],
)
def test_a_drafts_state_comes_from_the_live_head(row: DraftRow, live: Live, state: str) -> None:
    assert drafts.effective_state(row, live) == state


def test_the_outdated_note_names_what_overtook_the_draft() -> None:
    assert drafts.outdated_note(Live(True, 7)) == "revision 7 was published"
    assert drafts.outdated_note(Live(False, 7)) == "the document was deleted"


def test_an_author_builds_on_the_open_draft_it_names_else_its_sessions() -> None:
    """A write replaces the author's open draft its hash names, whatever the session
    (knowledge.get serves the newest of them), else its session's own, the newest when a
    race left two."""
    older = _row(draft_id="d1", updated_at=AT)
    newer = _row(draft_id="d2", updated_at=AT + timedelta(seconds=1))
    theirs = _row(draft_id="d3", actor="process:docs-bot", updated_at=AT + timedelta(seconds=3))
    elsewhere = _row(
        draft_id="d4",
        session_id="s2",
        content_sha256="b" * 64,
        updated_at=AT + timedelta(seconds=2),
    )
    rows = [older, newer, theirs, elsewhere]
    mine = drafts.open_of(rows, actor=AGENT, live=Live(True, 3))
    assert mine == [elsewhere, newer, older]
    assert drafts.builds_on(mine, session_id="s1", expected=None) == newer
    assert drafts.builds_on(mine, session_id="s1", expected="b" * 64) == elsewhere
    assert drafts.builds_on(mine, session_id="s3", expected="c" * 64) is None
    assert drafts.open_of(rows, actor=AGENT, live=Live(True, 4)) == []
    assert drafts.stale_open(rows, Live(True, 4)) == rows


@pytest.mark.parametrize(
    ("named", "held", "may_store"),
    [
        (None, None, True),
        (None, "a" * 64, False),
        ("a" * 64, "a" * 64, True),
        ("b" * 64, "a" * 64, False),
        ("a" * 64, None, False),
    ],
)
def test_a_write_stores_its_draft_only_on_the_draft_it_names(
    named: str | None, held: str | None, may_store: bool
) -> None:
    assert draft_guard(named, held) is may_store


def test_the_last_decision_is_the_authors_newest_ended_draft_within_the_keep() -> None:
    now = AT + timedelta(days=40)
    old = _row(draft_id="old", state="rejected", decided_at=AT)
    recent = _row(draft_id="new", state="published", decided_at=now - timedelta(days=1))
    open_ = _row(draft_id="open", base_revision=5)
    theirs = _row(draft_id="theirs", actor="process:docs-bot", state="rejected", decided_at=now)
    rows = [old, recent, open_, theirs]
    assert drafts.last_decision(rows, actor=AGENT, live=Live(True, 5), now=now) == recent
    assert drafts.last_decision([old], actor=AGENT, live=Live(True, 5), now=now) is None


def test_a_retry_of_the_same_proposal_is_recognised() -> None:
    row = _row(tags=("x",), change_note="why")
    same = {
        "content_sha256": "a" * 64,
        "title": "A",
        "description": "",
        "tags": ["x"],
        "metadata": "{}",
        "change_note": "why",
    }
    assert drafts.same_proposal(row, **same)
    assert not drafts.same_proposal(row, **(same | {"change_note": "other"}))
    assert not drafts.same_proposal(row, **(same | {"content_sha256": "b" * 64}))


def test_the_limits_count_the_authors_and_the_namespaces_waiting_drafts() -> None:
    assert drafts.limit_refusal(19, 99) == ""
    assert drafts.limit_refusal(20, 0) == "author_drafts_max"
    assert drafts.limit_refusal(0, 100) == "namespace_drafts_max"
    assert drafts.limit_count("author_drafts_max") == drafts.AUTHOR_DRAFTS_MAX
    assert drafts.limit_count("namespace_drafts_max") == drafts.NAMESPACE_DRAFTS_MAX


def test_a_publish_writes_under_the_drafts_base() -> None:
    assert drafts.publish_guard(_row()) == 3
    assert drafts.publish_guard(_row(base_revision=0, replaces=("old.md",))) == 0
    assert drafts.publish_guard(_row(base_revision=0)) is None
    row = _row(clears=(("m1", "k1"),), anchor_commits=(("code", "c0ffee"),))
    assert drafts.publish_inputs(row) == ({"code": "c0ffee"}, frozenset({("m1", "k1")}))


def test_the_review_path_opens_the_draft_in_the_library() -> None:
    path = drafts.review_path("ns", "a b.md", "d1", collection=False)
    assert path == "/library?namespace=ns&doc=a+b.md&draft=d1"
    assert drafts.review_path("c", "a.md", "d1", collection=True).startswith(
        "/library?collection=c"
    )


@pytest.mark.parametrize(
    ("route", "exists", "decision"),
    [
        ("knowledge.upsert", True, "draft"),
        ("knowledge.add", True, "draft"),
        ("knowledge.bulk_add", True, "draft"),
        ("knowledge.upsert", False, "publish"),
        ("knowledge.delete", True, "review_required"),
        ("knowledge.ingest", True, "review_required"),
        ("knowledge.ingest", False, "publish"),
        ("learnings.review", True, "review_required"),
        ("learnings.review", False, "publish"),
    ],
)
def test_under_agent_drafts_an_agents_act_is_held_or_needs_a_person(
    route: str, exists: bool, decision: str
) -> None:
    """D-42: an agent's ingest over a published document needs a person; only text
    edits are held as drafts. A promotion over one needs a person too: held as a draft,
    `learnings.review` would answer it promoted with nothing published."""
    verdict = dr.decide(
        route,
        actor=AGENT,
        owner_kind="",
        uri="a.md",
        exists=exists,
        rules=DRAFTS_ON,
    )
    assert verdict.decision == decision


@pytest.mark.parametrize(("policy", "decision"), [("agent_drafts", "draft"), ("off", "publish")])
def test_a_new_document_replacing_a_live_one_is_judged_a_draft_under_agent_drafts(
    policy: str, decision: str
) -> None:
    """FR-51: replacing a live document hides it from readers, so an agent's new document
    whose `replaces` names one is judged a draft like an edit of it, which the write
    route then refuses 403 `review_required`: a draft holds no links."""
    rules = dataclasses.replace(DRAFTS_ON, document_review=policy)
    verdict = dr.decide(
        "knowledge.upsert",
        actor=AGENT,
        owner_kind="",
        uri="new.md",
        exists=False,
        rules=rules,
        replaces_existing=True,
    )
    assert verdict.decision == decision


@pytest.mark.parametrize(
    ("sent", "answer"),
    [
        ({}, "draft"),
        ({"original_bytes_b64": "aGk="}, "review_required"),
        ({"derived_from": []}, "review_required"),
        ({"replaces": ["old.md"]}, "review_required"),
    ],
)
async def test_a_write_held_as_a_draft_carries_text_only(
    monkeypatch: pytest.MonkeyPatch, sent: dict[str, Any], answer: str
) -> None:
    """A draft row holds text: an agent's write judged a draft that sends an original or a
    link field is refused 403 `review_required` rather than held without them."""
    from server.core.errors import AuthInsufficientError
    from server.knowledge.api.models_knowledge import KnowledgeAddInput
    from server.knowledge.app import document_rules, writes
    from server.knowledge.app.link_targets import LinkPlan

    async def judged(*_a: Any, **_k: Any) -> dr.Verdict:
        return dr.Verdict("draft")

    monkeypatch.setattr(document_rules, "judge", judged)
    body = KnowledgeAddInput(org="acme", namespace="docs", source_uri="a.md", content="x", **sent)
    links = LinkPlan(replaces=()) if "replaces" in sent or "derived_from" in sent else None
    stamp = {"actor": AGENT}
    if answer == "draft":
        assert await writes._verdict("knowledge.add", body, stamp, None, None, links) == "draft"
        return
    with pytest.raises(AuthInsufficientError) as refused:
        await writes._verdict("knowledge.add", body, stamp, None, None, links)
    assert refused.value.extra["reason"] == "review_required"


async def test_a_batch_refuses_each_entry_whose_links_a_draft_cannot_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Agent drafts an agent's bulk_add judges each entry over its head: a new
    document whose `replaces` names a live one and an edit that sends `derived_from` are
    judged drafts, which hold no links, so each is refused 403 `review_required` alone,
    and the plain edit beside them is held as a draft. Nothing is embedded or published."""
    from unittest.mock import AsyncMock

    from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput
    from server.knowledge.app import document_rules, link_targets, writes
    from server.knowledge.app import drafts as app
    from server.knowledge.app.link_targets import LinkPlan, ResolvedSource, ResolvedTarget
    from server.knowledge.domain.document_links import TargetHead
    from server.knowledge.store import document_drafts as store
    from tests.unit.test_bulk_add_replace import _Store

    world = _Store(monkeypatch)
    world.documents = {uri: _head(uri) for uri in ("a.md", "built.md", "old.md", "src.md")}
    live = TargetHead(4, "f" * 64, "-", False)
    plans = {
        "new.md": LinkPlan(replaces=(ResolvedTarget(0, "ns", "old.md", 1, live, "old.md"),)),
        "built.md": LinkPlan(derived_from=(ResolvedSource(0, "ns", "src.md", 2, 4, live),)),
    }
    resolved = AsyncMock(side_effect=lambda _o, _n, sent: [plans.get(e.source_uri) for e in sent])
    monkeypatch.setattr(link_targets, "resolve_many", resolved)
    monkeypatch.setattr(document_rules, "review_actor", lambda: AGENT)
    read = AsyncMock(side_effect=lambda _o, namespaces: dict.fromkeys(namespaces, DRAFTS_ON))
    monkeypatch.setattr(document_rules, "rules_for_many", read)
    monkeypatch.setattr(document_rules, "_protections", AsyncMock(return_value={}))
    insert = AsyncMock()
    monkeypatch.setattr(store, "of_documents", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        store, "open_counts", AsyncMock(return_value={"ns": drafts.OpenCounts(0, 0, AT)})
    )
    monkeypatch.setattr(store, "insert", insert)
    monkeypatch.setattr(app, "_dry_run", AsyncMock(return_value=app._DryRun()))
    monkeypatch.setattr(app, "_token_creator", AsyncMock(return_value=""))
    entries = [
        {"source_uri": "new.md", "content": "# New\n", "title": "New", "replaces": ["old.md"]},
        {
            "source_uri": "built.md",
            "content": "# Built\n\nEdited.\n",
            "title": "Built",
            "derived_from": [{"source_uri": "src.md", "revision": 4}],
        },
        {"source_uri": "a.md", "content": "# A\n\nEdited.\n", "title": "A"},
    ]
    body = KnowledgeBulkAddInput(org="o", namespace="ns", entries=entries)
    out = await writes.handle_knowledge_bulk_add(body)
    answers = [(o.outcome, o.refused.reason if o.refused else "") for o in out.outcomes]
    assert answers == [
        ("refused", "review_required"),
        ("refused", "review_required"),
        ("draft", ""),
    ]
    assert (world.embedder.texts, world.document_inserts) == ([], 0)
    ((written,), _) = insert.await_args
    assert [(r.source_uri, r.state) for r in written] == [("a.md", "open")]


def test_a_person_and_a_namespace_without_the_policy_publish() -> None:
    mine = dr.decide("knowledge.upsert", actor=PERSON, owner_kind="", exists=True, rules=DRAFTS_ON)
    assert mine.decision == "publish"
    for rules in (dr.NO_RULES, dataclasses.replace(DRAFTS_ON, document_review="off")):
        verdict = dr.decide(
            "knowledge.upsert", actor=AGENT, owner_kind="", exists=True, rules=rules
        )
        assert verdict.decision == "publish"
    person = dr.decide(
        "knowledge.delete", actor=PERSON, owner_kind="", exists=True, rules=DRAFTS_ON
    )
    assert person.decision == "publish"


def test_an_unknown_policy_word_holds_the_policy() -> None:
    rules = dataclasses.replace(DRAFTS_ON, document_review="something_new")
    assert dr.policy_on(rules)
    verdict = dr.decide("knowledge.upsert", actor=AGENT, owner_kind="", exists=True, rules=rules)
    assert verdict.decision == "draft"


def _head(uri: str) -> Any:
    from server.knowledge.store.documents import DocumentRow

    return DocumentRow(
        org="o",
        namespace="ns",
        source_uri=uri,
        doc_id="22222222-2222-4222-8222-222222222222",
        content="# A\n",
        title="A",
        version=10,
        revision=4,
        content_sha256="f" * 64,
        ingested_at=AT,
    )


async def test_a_batch_reads_its_drafts_once_and_writes_them_in_one_insert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One statement reads every document's drafts; past the author's limit an entry reads
    nothing more; a hash of a decided draft and one no draft has are conflicts apart; one
    insert writes the new draft and the `outdated` version of the stale one it read,
    sequentially."""
    from unittest.mock import AsyncMock

    from server.core.ch import sequential_reads_active
    from server.core.errors import DraftLimitError
    from server.knowledge.app import drafts as app
    from server.knowledge.store import document_drafts as store

    stale = _row(source_uri="a.md")  # on revision 3, overtaken by 4
    rejected = _row(source_uri="d.md", draft_id="d4", state="rejected", content_sha256="d" * 64)
    reads = AsyncMock(return_value=[stale, rejected])
    counts = AsyncMock(return_value={"ns": drafts.OpenCounts(0, 0, AT)})
    full = AsyncMock(side_effect=lambda *_a: [stale] if sequential_reads_active() else [])
    insert = AsyncMock()
    for name, fake in (
        ("of_documents", reads),
        ("open_counts", counts),
        ("full_rows", full),
        ("insert", insert),
    ):
        monkeypatch.setattr(store, name, fake)
    monkeypatch.setattr(app, "_dry_run", AsyncMock(return_value=app._DryRun()))
    monkeypatch.setattr(app, "_token_creator", AsyncMock(return_value="dana"))
    monkeypatch.setattr(drafts, "AUTHOR_DRAFTS_MAX", 1)
    uris = ["a.md", "b.md", "c.md", "d.md"]
    stamp = {
        "agent": "ci-bot",
        "user_id": "-",
        "session_id": "s9",
        "actor": AGENT,
        "source_class": "direct",
    }
    batch = app.DraftBatch("o", "ns", uris, stamp=stamp, at=AT)

    def edit(expected: str | None = None) -> app.Proposal:
        return app.Proposal("A", "", "# A\n\nEdited.\n", (), "{}", "", expected)

    new = await batch.store("a.md", _head("a.md"), edit())
    with pytest.raises(DraftLimitError):
        await batch.store("b.md", _head("b.md"), edit())
    unknown = await batch.store("c.md", _head("c.md"), edit("0" * 64))
    decided = await batch.store("d.md", _head("d.md"), edit("d" * 64))
    await batch.flush()
    assert isinstance(new, app.DraftStored) and new.outcome == "draft"
    assert isinstance(unknown, app.DraftStored) and isinstance(decided, app.DraftStored)
    assert (unknown.conflict_reason, unknown.draft) == ("draft_unknown", None)
    assert (decided.conflict_reason, decided.draft) == ("draft_decided", rejected)
    assert "send it without expected_draft_sha256" in app.stored_note("c.md", unknown)
    reads.assert_awaited_once()
    assert reads.await_args.args == ("o", "ns", uris)
    counts.assert_awaited_once()
    full.assert_awaited_once_with("o", [("ns", "a.md", stale.draft_id)])
    ((written,), _) = insert.await_args
    assert [(r.source_uri, r.state, r.token_creator) for r in written] == [
        ("a.md", "outdated", ""),
        ("a.md", "open", "dana"),
    ]
    assert written[0].state_note == "revision 4 was published"


async def test_outdating_writes_over_the_newest_version_of_each_draft_still_overtaken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write's outdating lists the open drafts with a plain read, then reads their text
    sequentially and judges them again: a lagging replica's older version, stored past
    its clock, would outrank the author's newest text or a person's decision."""
    from unittest.mock import AsyncMock

    from server.core.ch import sequential_reads_active
    from server.knowledge.app import drafts as app
    from server.knowledge.store import document_drafts as store

    built_on, decided = (f"00000000-0000-4000-8000-00000000000{i}" for i in (1, 2))
    listed = [_row(draft_id=built_on), _row(draft_id=decided)]
    newest = [
        _row(draft_id=built_on, content="# A\n\nNewest.\n", version=5),
        _row(draft_id=decided, state="rejected", version=5),
    ]
    full = AsyncMock(side_effect=lambda *_a: newest if sequential_reads_active() else listed)
    insert = AsyncMock()
    monkeypatch.setattr(store, "open_of_documents", AsyncMock(return_value=listed))
    monkeypatch.setattr(store, "full_rows", full)
    monkeypatch.setattr(store, "insert", insert)
    await app.outdate_after([app.Written("o", "ns", "a.md", Live(True, 4))], at=AT)
    full.assert_awaited_once_with("o", [("ns", "a.md", built_on), ("ns", "a.md", decided)])
    ((written,), _) = insert.await_args
    assert [(r.draft_id, r.state, r.content) for r in written] == [
        (built_on, "outdated", "# A\n\nNewest.\n")
    ]


async def test_the_authors_own_draft_text_is_read_with_its_drafts_sequentially(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`draft: "mine"` reads the text of the author's drafts stored open beside the
    document's drafts, sequentially: a plain read right after the draft's write on
    another replica would serve no text, or an older version's under the newest hash.
    Another author's open draft and the author's decided one have no text read."""
    from unittest.mock import AsyncMock

    from server.core.ch import sequential_reads_active
    from server.knowledge.app import drafts as app
    from server.knowledge.store import document_drafts as store

    own, decided, theirs = (f"00000000-0000-4000-8000-00000000000{i}" for i in (1, 2, 3))
    listed = [
        _row(draft_id=own, content=""),
        _row(draft_id=decided, state="rejected", content=""),
        _row(draft_id=theirs, actor=PERSON, content=""),
    ]
    whole = _row(draft_id=own, content="# A\n\nNewest.\n")
    full = AsyncMock(
        side_effect=lambda _o, keys: [whole] if keys and sequential_reads_active() else []
    )
    monkeypatch.setattr(store, "of_document", AsyncMock(return_value=listed))
    monkeypatch.setattr(store, "full_rows", full)
    monkeypatch.setattr(app.authz, "row_reach", AsyncMock(return_value=False))
    monkeypatch.setattr(app.document_rules, "review_actor", lambda: AGENT)
    reads = await app.get_reads("o", "ns", "a.md", mine=True, draft_id=None)
    head = _head("a.md").model_copy(update={"revision": 3})
    served = await reads.served("o", head)
    full.assert_awaited_once_with("o", [("ns", "a.md", own)])
    assert served.draft is not None and served.draft.content == "# A\n\nNewest.\n"
    assert served.your_draft is not None and served.your_draft.draft_id == own
    assert served.drafts is None
    unasked = await app.get_reads("o", "ns", "a.md", mine=False, draft_id=None)
    assert (await unasked.served("o", head)).draft is None


@pytest.mark.parametrize(
    ("verdict", "author", "marked"),
    [
        (None, PERSON, True),  # the unread check alone withholds another author's draft
        (None, AGENT, False),  # the caller's own draft is served whatever the check says
        (False, PERSON, False),  # a refusal the server verified is the caller's
        (True, PERSON, False),
    ],
)
async def test_a_get_is_the_servers_when_an_unread_writer_check_alone_withholds_the_named_draft(
    monkeypatch: pytest.MonkeyPatch, verdict: bool | None, author: str, marked: bool
) -> None:
    """`draft_id` names a draft a writer of the namespace or its author reads. A writer
    check that could not be read answers another author's draft as an unknown id, and that
    request is counted as the server's; a defect this fails on is a read that hides the
    draft on an unread grant and leaves the request counted as answered."""
    from unittest.mock import AsyncMock

    from server.auth import fail_closed
    from server.core import request_work
    from server.knowledge.app import drafts as app
    from server.knowledge.store import document_drafts as store

    named = _row(actor=author, content="# A\n\nHeld.\n")
    monkeypatch.setattr(store, "of_document", AsyncMock(return_value=[named]))
    monkeypatch.setattr(store, "get", AsyncMock(return_value=named))
    monkeypatch.setattr(store, "full_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(app.authz, "row_reach", AsyncMock(return_value=verdict))
    monkeypatch.setattr(app.document_rules, "review_actor", lambda: AGENT)
    # what publishing the named draft does, which a writer is served beside it
    monkeypatch.setattr(app.document_marks, "open_of_documents", AsyncMock(return_value={}))
    monkeypatch.setattr(store, "open_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(app.document_parses, "sections_of_many", AsyncMock(return_value={}))
    request_work.begin()
    reads = await app.get_reads("o", "ns", "a.md", mine=False, draft_id=named.draft_id)
    served = await reads.served("o", _head("a.md").model_copy(update={"revision": 3}))
    assert (served.draft is not None) is (bool(verdict) or author == AGENT)
    assert fail_closed.answered_unverified() is marked


async def test_a_get_that_names_no_draft_is_not_the_servers_on_an_unread_writer_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The document is served either way: an unread writer check leaves the document's
    other drafts unlisted, and an id no draft holds answers null whoever asks. Fails when
    either marks the request, which would count every such read as an outage."""
    from unittest.mock import AsyncMock

    from server.auth import fail_closed
    from server.core import request_work
    from server.knowledge.app import drafts as app
    from server.knowledge.store import document_drafts as store

    theirs = _row(actor=PERSON, content="")
    monkeypatch.setattr(store, "of_document", AsyncMock(return_value=[theirs]))
    monkeypatch.setattr(store, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(store, "full_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(app.authz, "row_reach", AsyncMock(return_value=None))
    monkeypatch.setattr(app.document_rules, "review_actor", lambda: AGENT)
    request_work.begin()
    unknown = "00000000-0000-4000-8000-000000000009"
    head = _head("a.md").model_copy(update={"revision": 3})
    for draft_id in (None, unknown):
        reads = await app.get_reads("o", "ns", "a.md", mine=False, draft_id=draft_id)
        served = await reads.served("o", head)
        assert (served.draft, served.drafts) == (None, None)
    assert fail_closed.answered_unverified() is False


@pytest.mark.parametrize(("verdict", "marked"), [(None, True), (False, False)])
async def test_a_list_is_the_servers_when_a_listed_namespaces_writer_check_is_unread(
    monkeypatch: pytest.MonkeyPatch, verdict: bool | None, marked: bool
) -> None:
    """`has_open_draft` keeps the documents of the listed namespaces the caller writes. A
    namespace whose writer check could not be read is left out like one the caller does not
    write, and that request is counted as the server's; `my_drafts` asks no writer check.
    Fails when a list made shorter by an unread grant is counted as answered."""
    from server.auth import authz, fail_closed
    from server.core import request_work
    from server.knowledge.app import drafts as app

    async def reach(_org: str, namespace: str, _role: Any) -> bool | None:
        return True if namespace == "written" else verdict

    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr(app.document_rules, "review_actor", lambda: AGENT)
    request_work.begin()
    own = await app.list_selection("o", ["written", "other"], has_open_draft=False, my_drafts=True)
    assert own is not None and (own.writer_namespaces, own.mine) == (None, ("written", "other"))
    assert fail_closed.answered_unverified() is False
    selection = await app.list_selection(
        "o", ["written", "other"], has_open_draft=True, my_drafts=False
    )
    assert selection is not None and selection.writer_namespaces == ("written",)
    assert fail_closed.answered_unverified() is marked
