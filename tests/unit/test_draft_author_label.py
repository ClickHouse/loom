"""A draft publishes under the label its author's write computed, as that author's direct
write of the same text would store it. The draft records the label in the head columns
(`label_recorded` says what they hold), computed before the write's claim; the publish,
which reads no label scope, stores it on the row as the author's write over the row it
builds on would: in place of that row's label, with the removals of a live one joined,
alone over a deleted one. It records the label's removal entries before the row, and names
the label on its audit row, as a reject and a publish of links alone name the label a
publish would store over the address's row. A draft that records no label (one a build
that records none wrote) is refused at publish unless the live revision already holds it,
and its author's write of the same text stores a version that records it. A write that
computes no label (`knowledge.add`, an in-process writer) records that (`carried`), and
its publish keeps the label of the row it builds on, as that writer's own write does.

The seam, the documents in memory and the draft writes are `test_hidden_head_draft_work`'s,
and the publish `test_hidden_head_draft_publish`'s.

A defect these fail on: a draft written under a label that drops a namespace's reach,
whose publish stores the label of the row it lands over, or none at a new address, so the
document is served to readers the author's direct write would not reach; a publish that
stores such a row before its removal entries, so a lapsed entry hides it from no reader;
an audit row of the publish served to those readers; and a draft that records no label
published under a guessed one."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import audit_label, label_scope
from server.core.errors import NotFoundError, PreconditionFailedError
from server.knowledge.api.models_drafts import KnowledgeDraftDecideInput
from server.knowledge.api.models_knowledge import (
    KnowledgeBulkAddInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import drafts as drafts_app
from server.knowledge.app import source_claims, writes
from server.knowledge.app.link_targets import LinkPlan
from server.knowledge.domain import drafts
from server.knowledge.store import document_drafts
from server.knowledge.store.documents import DocumentRow
from server.memory.app import labels as write_labels
from server.memory.domain.labels import LabelSet
from server.observability import audit
from tests.unit.test_hidden_head_draft_publish import _deciding, _published, _served_everything
from tests.unit.test_hidden_head_draft_work import URI, _mine, _upsert, _world
from tests.unit.test_hidden_head_draft_work import _theirs as _head
from tests.unit.test_hidden_head_write_work import MINE, _emptied, _Seam
from tests.unit.test_link_effects import NS, ORG

DROPPED = "hr#3:declassified"  # a removal entry the author's reads add, which it holds
KEPT = "fin#0:everyone"  # a removal entry of a deleted row, which the author holds
# The author's label: it names no namespace, so the write is stored in the target, and it
# drops `hr`'s reach.
AUTHOR = LabelSet((), (DROPPED,), "bot", "service_account", derived_from_run="run-1")


def _authored(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, tuple[str, ...]]]:
    """Every write's reads computed as `AUTHOR`, which the write's label joins with the
    label of the document it revises when its author is served that document, as
    `labels.label_for_write` does (`labels.revised`); returns the label records a write or
    a publish stores, as (org, target, removal entries), each taken before any row is
    stored at the address."""
    recorded: list[tuple[str, str, tuple[str, ...]]] = []

    async def label_for_write(ctx: Any, declared: Any, *, replaced: Any = None) -> LabelSet:
        return AUTHOR if replaced is None else write_labels.revised(replaced, AUTHOR)

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        recorded.append((org, target, tuple(label.reach_removed)))

    monkeypatch.setattr(write_labels, "label_for_write", label_for_write)
    monkeypatch.setattr(write_labels, "record_write", record_write)
    return recorded


async def _bulk(uri: str = URI) -> Any:
    """The code drafter's bulk add of one entry at `uri`, which its label writes alone."""
    entry = {"source_uri": uri, "title": "Mine", "content": MINE}
    return await writes.handle_knowledge_bulk_add_op(
        KnowledgeBulkAddInput(org=ORG, namespace=NS, entries=[entry], agent=drafts.CODE_DRAFT_AGENT)
    )


_OPS: dict[str, Callable[..., Awaitable[Any]]] = {"upsert": _upsert, "bulk": _bulk}


def _label(row: DocumentRow) -> dict[str, Any]:
    """The label columns of a stored document."""
    return {c: getattr(row, c) for c in label_scope.HEAD_COLUMNS}


def _served_head() -> DocumentRow:
    """A live document at the address under no label, which the author is served."""
    return _head(removed=True, reach_removed=[])


# What the address holds before the author's write: nothing, a live document the author is
# served, under no label or carrying a removal the author holds, whose removal the
# author's write keeps, or a deleted row the author is served (no recorded unserved
# version), whose removal the author's direct write does not keep.
_OVER: dict[str, Callable[[], DocumentRow | None]] = {
    "nothing": lambda: None,
    "served": _served_head,
    "labelled": lambda: _head(removed=True, reach_removed=[KEPT]),
    "deleted": lambda: _head(removed=False, reach_removed=[KEPT]),
}


def _set(names: dict[str, dict[str, DocumentRow]], row: DocumentRow | None) -> None:
    if row is not None:
        names[NS][URI] = row


def _serving(monkeypatch: pytest.MonkeyPatch, names: dict[str, dict[str, DocumentRow]]) -> None:
    """The documents a bulk add labels its entries over (`source_claims.served_documents`)
    read from the seam's addresses: the live document at each, every one served."""

    async def served(org: str, namespace: str, uris: Any) -> dict[str, dict[str, Any]]:
        heads = {u: names[NS].get(u) for u in uris}
        return {u: h.model_dump() for u, h in heads.items() if h and h.superseded_at is None}

    monkeypatch.setattr(source_claims, "served_documents", served)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the publish's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("op", sorted(_OPS))
@pytest.mark.parametrize("over", sorted(_OVER))
async def test_a_published_draft_stores_the_label_its_authors_write_would_store(
    monkeypatch: pytest.MonkeyPatch, op: str, over: str
) -> None:
    """Fails when the publish of a draft written under a label that drops a namespace's
    reach stores the label of the row it lands over, or none at an address that holds
    nothing: readers the author's direct write would not reach are served the document;
    or when over a deleted row it keeps that row's removal, which the direct write drops:
    readers that write reaches lose the document. The published row carries the label a
    direct write of the same text by the same author stores, the removals of a live
    document it revises joined, and the publish records the label's removal entries before
    the row."""
    docs, seam, names, switch = await _world(monkeypatch, _OPS[op])
    recorded = _authored(monkeypatch)
    _deciding(monkeypatch, seam)
    _serving(monkeypatch, names)
    _set(names, _OVER[over]())
    await _OPS[op]()
    head = names[NS].get(URI)
    recorded.clear()
    await _published(seam, monkeypatch)
    published = names[NS][URI]
    on_publish = list(recorded)
    _emptied(docs, seam, names)
    _set(names, _OVER[over]())
    switch["on"] = False
    await _OPS[op]()
    direct = names[NS][URI]
    removals = [KEPT, DROPPED] if over == "labelled" else [DROPPED]
    assert _label(published) == _label(direct)
    assert _label(direct)["reach_removed"] == removals
    assert published.revision == (head.revision + 1 if head is not None else 1)
    assert on_publish == [(ORG, NS, tuple(removals))]


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the publish's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
async def test_a_publish_records_its_label_before_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the publish stores its row before the label's removal entries: an entry
    the target's summary lacks, or holds cleared while the draft waited, hides the row from
    no reader. The publish's record of the label runs while the address holds no row."""
    _, seam, names, _ = await _world(monkeypatch, _upsert)
    _authored(monkeypatch)
    _deciding(monkeypatch, seam)
    await _upsert()
    seen: list[DocumentRow | None] = []

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        seen.append(names[NS].get(URI))

    monkeypatch.setattr(write_labels, "record_write", record_write)
    await _published(seam, monkeypatch)
    assert seen == [None]
    assert names[NS][URI].reach_removed == [DROPPED]


def _audited(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The subjects of the audit rows the decisions write, in order."""
    subjects: list[dict[str, Any]] = []

    async def emit_strict(event_type: str, **k: Any) -> None:
        subjects.append(k["subject"])

    monkeypatch.setattr(audit, "emit_strict", emit_strict)
    return subjects


async def _drafted_as(seam: _Seam, recorded: str) -> dict[str, Any]:
    """The author's draft of `MINE` at the address, as its write records its label:
    `computed` by the code drafter's write; `carried` by an in-process writer's, which
    computes none; `unrecorded`, the former as a build that records no label stores it."""
    if recorded == "carried":
        await writes.handle_knowledge_upsert(
            KnowledgeUpsertInput(org=ORG, namespace=NS, source_uri=URI, title="Mine", content=MINE)
        )
    else:
        await _upsert()
    if recorded == "unrecorded":
        _unrecorded(seam)
    mine = _mine(seam)
    assert mine["label_recorded"] == ("" if recorded == "unrecorded" else recorded)
    return mine


def _decide(mine: dict[str, Any], decision: str) -> KnowledgeDraftDecideInput:
    """The person's `decision` on the author's draft: a reject with a note, or a publish
    of its text."""
    reject = decision == "reject"
    return KnowledgeDraftDecideInput(
        org=ORG,
        namespace=NS,
        source_uri=URI,
        draft_id=str(mine["draft_id"]),
        decision="reject" if reject else "publish",
        approved_sha256="" if reject else mine["content_sha256"],
        note="Not this one." if reject else "",
    )


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the publish's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize(
    ("recorded", "decision"),
    [
        *((r, d) for r in ("computed", "carried") for d in ("publish", "reject", "links")),
        ("unrecorded", "reject"),
    ],
)
async def test_a_decisions_audit_row_carries_the_label_of_the_draft(
    monkeypatch: pytest.MonkeyPatch, recorded: str, decision: str
) -> None:
    """Fails when the audit row of a decision on a draft over a document whose label drops
    a namespace's reach names the draft and its document with no label: it names the
    draft's hash, which confirms a guess of its text, and would be served to the readers
    the label leaves out. A publish's row carries the label of the row it stores; a
    reject's, and that of a publish of links alone (`_publish_links`), the label a publish
    stores over the address's row: the author's joined with the live document's removals,
    or, for a draft that records no label of its own (a write that computes none, or a
    build that records none), the document's own. A reject of a draft that records
    nothing names no hash of it, as its author's label is not known."""
    _, seam, names, _ = await _world(monkeypatch, _upsert)
    _authored(monkeypatch)
    _deciding(monkeypatch, seam)
    subjects = _audited(monkeypatch)

    async def publish_links(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(marks_cleared=[])

    monkeypatch.setattr(writes, "publish_links", publish_links)
    head = _OVER["labelled"]()
    assert head is not None
    names[NS][URI] = head
    mine = await _drafted_as(seam, recorded)
    decide = _decide(mine, decision)
    if decision == "links":
        draft = document_drafts.decoded(mine | {"bytes": len(MINE.encode())})
        columns = drafts.published_label(draft)
        assert columns is not None
        publish = drafts_app._publish_of(draft, "human:publisher", "http")
        await drafts_app._publish_links(decide, draft, head, publish, LinkPlan(), columns)
    else:
        await drafts_app.handle_knowledge_draft_decide(decide)
    (subject,) = subjects
    removals = [KEPT, DROPPED] if recorded == "computed" else [KEPT]
    entry = {"namespace": NS, "input_namespaces": [], "label_set_id": 0, "reach_removed": removals}
    # A draft that records nothing names no hash: its author's label is not known.
    hashed = mine["content_sha256"] if recorded != "unrecorded" else None
    assert (subject[audit_label.FIELD], subject.get("content_sha256")) == ([entry], hashed)


BASE_ONLY = "hr#3:x"  # a removal entry of the revision a draft is written over alone


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the publish's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("recorded", ["computed", "carried", "unrecorded"])
@pytest.mark.parametrize("overtaking", [[], [KEPT]], ids=["unlabelled", "labelled"])
async def test_a_reject_of_an_outdated_draft_names_its_hash_under_the_label_it_was_written_under(
    monkeypatch: pytest.MonkeyPatch, recorded: str, overtaking: list[str]
) -> None:
    """Fails when the reject of an outdated draft that records no label of its own names
    the draft's hash under the label of the revision that overtook it: the draft is
    written over B, revision 5, whose label carries a removal; B is deleted and R7 written
    there without it, so R7's label serves the hash, which confirms a guess of the text,
    to the readers B's label leaves out. The row the draft was written over is not
    read again (a merge keeps a document's newest version alone), so the audit row of such
    a draft leaves the hash out and carries R7's label alone, its own removal when it
    carries one, and only a person whose label scope leaves out no row of the namespace
    is served the draft (`drafts.label_served`): another is answered as for a missing
    draft, with no audit row. A draft that records its author's label, which joined B's
    removals when it was written, keeps the hash under that label joined with R7's
    removals."""
    _, seam, names, _ = await _world(monkeypatch, _upsert)
    _authored(monkeypatch)
    _deciding(monkeypatch, seam)
    subjects = _audited(monkeypatch)
    names[NS][URI] = _head(removed=True, reach_removed=[BASE_ONLY], revision=5)
    mine = await _drafted_as(seam, recorded)
    assert mine["base_revision"] == 5
    names[NS][URI] = _head(removed=True, reach_removed=overtaking, revision=7, version=12)
    if recorded != "computed":
        with pytest.raises(NotFoundError, match="no such draft"):
            await drafts_app.handle_knowledge_draft_decide(_decide(mine, "reject"))
        assert subjects == []
        monkeypatch.setattr(label_scope, "_loader", _served_everything)
    out = await drafts_app.handle_knowledge_draft_decide(_decide(mine, "reject"))
    assert out.outcome == "rejected"
    (subject,) = subjects
    if recorded == "computed":
        (entry,) = subject[audit_label.FIELD]
        assert sorted(entry["reach_removed"]) == sorted([BASE_ONLY, DROPPED, *overtaking])
        assert subject["content_sha256"] == mine["content_sha256"]
    else:
        entries = [
            {
                "namespace": NS,
                "input_namespaces": [],
                "label_set_id": 0,
                "reach_removed": overtaking,
            }
        ]
        assert (subject.get(audit_label.FIELD), "content_sha256" in subject) == (
            entries if overtaking else None,
            False,
        )


def _unrecorded(seam: _Seam) -> None:
    """The author's open draft as a build that records no label stores it, or writes it
    again."""
    _mine(seam).update(label_scope.head_defaults(), label_recorded="")


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the publish's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
async def test_a_draft_that_records_no_label_is_refused_at_publish_until_written_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a draft that records no label is published under the label of the row it
    lands over, which may serve readers its author's write would not reach, or when its
    author's write of the same text stores nothing, which leaves it unpublishable. The
    publish is refused 409 `draft_label_unknown`, nothing is stored and the draft stays
    open; the author's write of the same text stores a version that records its label,
    whose publish lands under it."""
    _, seam, names, _ = await _world(monkeypatch, _upsert)
    recorded = _authored(monkeypatch)
    _deciding(monkeypatch, seam)
    await _upsert()
    _unrecorded(seam)
    recorded.clear()
    with pytest.raises(PreconditionFailedError) as refused:
        await _published(seam, monkeypatch)
    assert refused.value.extra["reason"] == "draft_label_unknown"
    assert (names[NS].get(URI), _mine(seam)["state"], recorded) == (None, "open", [])
    earlier = _mine(seam)
    await writes.handle_knowledge_upsert_op(
        KnowledgeUpsertInput(
            org=ORG,
            namespace=NS,
            source_uri=URI,
            title="Mine",
            content=MINE,
            agent=earlier["agent"],
            expected_draft_sha256=earlier["content_sha256"],
        )
    )
    again = _mine(seam)
    assert (again["draft_id"], again["version"] > earlier["version"]) == (
        earlier["draft_id"],
        True,
    )
    await _published(seam, monkeypatch)
    assert names[NS][URI].reach_removed == [DROPPED]


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the publish's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize(
    ("when", "live", "reason"),
    [
        ("before", True, "draft_live"),
        ("claim", True, "draft_live"),
        ("claim", False, "draft_label_unknown"),
    ],
    ids=["live-text", "live-text-by-the-claim", "rewritten-by-the-claim"],
)
async def test_a_draft_that_records_no_label_of_the_live_text_answers_as_live_text(
    monkeypatch: pytest.MonkeyPatch, when: str, live: bool, reason: str
) -> None:
    """Fails when a draft that records no label, whose text the live revision already
    holds, is refused `draft_label_unknown`: its remedy cannot work, as its author's write
    of that text is `unchanged` and stores nothing. It answers `draft_live`, as a draft
    that records its label does, whether that holds before the claim or only under it;
    and a draft a build that records no label wrote again between the read before the
    claim and the claim is refused under it. Nothing is stored and the draft stays open."""
    _, seam, names, _ = await _world(monkeypatch, _upsert)
    _authored(monkeypatch)
    _deciding(monkeypatch, seam)
    head = names[NS][URI] = _served_head()
    await _upsert()
    holding = head.model_copy(update={"title": "Mine", "content": MINE})

    def rewritten() -> None:
        _unrecorded(seam)
        if live:
            names[NS][URI] = holding

    if when == "before":
        rewritten()
    else:
        claimed = source_claims.holding_source

        @contextlib.asynccontextmanager
        async def rewritten_by_the_claim(*a: Any, **k: Any) -> AsyncIterator[None]:
            async with claimed(*a, **k):
                rewritten()
                yield

        monkeypatch.setattr(source_claims, "holding_source", rewritten_by_the_claim)
    with pytest.raises(PreconditionFailedError) as refused:
        await _published(seam, monkeypatch)
    assert refused.value.extra["reason"] == reason
    assert (names[NS][URI], _mine(seam)["state"]) == (holding if live else head, "open")


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the publish's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
async def test_a_draft_whose_write_computed_no_label_keeps_the_heads_on_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the draft of a write that computes no label (`knowledge.add`, an
    in-process writer) records none, so its publish is refused, or publishes under another
    label than the one that writer's own write stores: the label of the row it builds on."""
    docs, seam, names, switch = await _world(monkeypatch, _upsert)
    _authored(monkeypatch)
    _deciding(monkeypatch, seam)
    held = _head(removed=True, reach_removed=[DROPPED])

    async def in_process() -> None:
        await writes.handle_knowledge_upsert(
            KnowledgeUpsertInput(org=ORG, namespace=NS, source_uri=URI, title="Mine", content=MINE)
        )

    names[NS][URI] = held
    await in_process()
    assert _mine(seam)["label_recorded"] == "carried"
    await _published(seam, monkeypatch)
    published = names[NS][URI]
    _emptied(docs, seam, names)
    names[NS][URI] = held
    switch["on"] = False
    await in_process()
    assert _label(published) == _label(names[NS][URI]) == _label(held)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the publish's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
async def test_a_draft_built_on_the_authors_draft_keeps_its_removals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a new version of the author's draft, written in a run that read nothing
    restricted, records only that run's label: text drawn from a draft written under a
    label that drops a namespace's reach would publish to the readers it dropped, where a
    revision of a published document keeps the removals of the one it replaces. The new
    version joins the removals of the version it builds on, and a retry of it stores
    nothing and keeps them, as a write the live revision holds keeps that revision's."""
    _, seam, names, _ = await _world(monkeypatch, _upsert)
    _authored(monkeypatch)
    _deciding(monkeypatch, seam)
    await _upsert()
    first = _mine(seam)

    async def unlabelled(ctx: Any, declared: Any, *, replaced: Any = None) -> LabelSet:
        return LabelSet((), (), "bot", "service_account")

    monkeypatch.setattr(write_labels, "label_for_write", unlabelled)
    edited = MINE + "\nMore.\n"

    async def edit(expected: str) -> None:
        await writes.handle_knowledge_upsert_op(
            KnowledgeUpsertInput(
                org=ORG,
                namespace=NS,
                source_uri=URI,
                title="Mine",
                content=edited,
                agent=drafts.CODE_DRAFT_AGENT,
                expected_draft_sha256=expected,
            )
        )

    await edit(first["content_sha256"])
    (second,) = seam.newest("document_drafts", lambda r: r["content"] == edited)
    await edit(second["content_sha256"])  # the retry names the new version
    (retried,) = seam.newest("document_drafts", lambda r: r["content"] == edited)
    assert (second["label_recorded"], second["reach_removed"]) == ("computed", [DROPPED])
    assert retried == second
    decide = KnowledgeDraftDecideInput(
        org=ORG,
        namespace=NS,
        source_uri=URI,
        draft_id=str(second["draft_id"]),
        decision="publish",
        approved_sha256=second["content_sha256"],
    )
    await drafts_app.handle_knowledge_draft_decide(decide)
    assert names[NS][URI].reach_removed == [DROPPED]
