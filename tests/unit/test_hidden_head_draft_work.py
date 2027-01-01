"""A document write judged a draft at an address whose head its writer is not served (a
target document under a removal its caller does not hold) holds the draft as at an
address that holds nothing: a live such head goes first, unserved and as private work, so
the draft reads open and its publish can land; no draft another author wrote there is
stored outdated by the write's counted work; and its stored dry run plans the publish as
over no parse record and no open mark, reading neither. The answer and the statements the
request counts are those of the same write at an empty address. A bulk entry judged a
draft over such a head has it removed with the batch's other such heads, as private
work, and holds the same draft. The draft differs from an empty address's in one field:
it records the version of the deleted row it left over the row its author was not served
(`unserved_version`), which its publish decides over as none
(`test_hidden_head_draft_publish`).

The seam, the documents in memory and the counting are `test_hidden_head_write_work`'s.

The draft is decided before the removal and written after it: a draft refused (a limit, a
conflict with the author's own draft) removes nothing, and a removal refused (a hold
placed since the claim, a head moved, an unfinished erasure) writes no draft. While an
unfinished erasure holds a document write of the target back, a draft under a scope that
may leave out the target's documents is refused wherever its address.

A defect these fail on: a draft stored while the hidden head stays live, which reads
outdated against it everywhere; a write that stores another author's open draft there
outdated, or reads its text to do so, as counted work; a dry run that reads the hidden
document's anchor rows, or keeps its open marks in the draft's `keeps_open`; a hidden
document removed under a draft that is then refused, or a draft written over one that
stays; and a draft refused by an unfinished erasure only where a hidden document stood."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import label_scope
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import (
    DocumentLockedError,
    LegalHoldError,
    LoomServerError,
    ValidationError,
)
from server.erasure.domain import stored_hold
from server.knowledge.api.models_knowledge import (
    KnowledgeBulkAddInput,
    KnowledgeBulkAddOutput,
    KnowledgeUpsertInput,
    KnowledgeUpsertOutput,
)
from server.knowledge.app import code_drafts, document_rules, mark_writes, writes
from server.knowledge.app.drafts import live_of
from server.knowledge.app.mark_writes import WavePlan
from server.knowledge.domain import document_review, drafts, marks
from server.knowledge.domain.drafts import Live
from server.knowledge.domain.marks import Mark, PartChange
from server.knowledge.store import document_drafts, erasure_hold
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.document_marks import DocIdentity
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.pg_documents import HeadMoved
from tests.unit.document_store_fake import DocumentWrites
from tests.unit.test_hidden_head_write_work import (
    AHEAD_NS,
    MINE,
    PLAIN,
    REMOVAL,
    THEIRS,
    UNJUDGED,
    Sent,
    _counted,
    _counted_as,
    _draft,
    _emptied,
    _held_by_a_hold,
    _op_world,
    _refused,
    _Seam,
    _sent,
    _unjudged,
)
from tests.unit.test_link_effects import AT, HIDDEN, NS, ORG, _doc

URI = HIDDEN[1]  # the address, under the target
# The fields of a stored draft that differ between two writes of one text.
_OWN = {"draft_id", "created_at", "updated_at", "version", "token_creator"}


def _recorded(left: DocumentRow) -> dict[str, int]:
    """What a draft over a head its author is not served records of its address for its
    publish (`DraftRow.unserved_version`): the version of `left`, the deleted row there
    once the write is done, where the same draft at an empty address records 0."""
    return {"unserved_version": left.version}


def _drafted(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """The review holds the code drafter's writes as drafts while the switch is on, and
    publishes every other write (the warm write in the shadow among them)."""
    switch = {"on": True}

    async def judge(*_a: Any, **k: Any) -> document_review.Verdict:
        held = switch["on"] and k["uri"] != "kb/warm.md"
        return document_review.Verdict("draft" if held else "publish")

    monkeypatch.setattr(document_rules, "judge", judge)
    return switch


OTHER = "kb/other.md"  # another address of the target, which holds nothing
EARLIER = "# Mine\n\nMy earlier text.\n"


async def _upsert(
    uri: str = URI, *, content: str = MINE, expected_revision: int | None = None
) -> KnowledgeUpsertOutput:
    """The code drafter's write of its text at `uri` in the target: a draft at a new
    address (`drafts.creates`)."""
    return await writes.handle_knowledge_upsert_op(
        KnowledgeUpsertInput(
            org=ORG,
            namespace=NS,
            source_uri=uri,
            title="Mine",
            content=content,
            agent=drafts.CODE_DRAFT_AGENT,
            expected_revision=expected_revision,
        )
    )


async def _bulk(
    uri: str = URI, *more: str, content: str = MINE, expected_revision: int | None = None
) -> KnowledgeBulkAddOutput:
    """The code drafter's bulk add of an entry at `uri` and at each of `more`, which the
    batch holds, each sending `expected_revision`."""
    entries = [
        {
            "source_uri": u,
            "title": "Mine",
            "content": content,
            "expected_revision": expected_revision,
        }
        for u in (uri, *more)
    ]
    body = {"org": ORG, "namespace": NS, "entries": entries, "agent": drafts.CODE_DRAFT_AGENT}
    return await writes.handle_knowledge_bulk_add_op(KnowledgeBulkAddInput.model_validate(body))


async def _world(
    monkeypatch: pytest.MonkeyPatch,
    op: Callable[[str], Awaitable[Any]],
    *,
    postgres: bool = False,
) -> tuple[DocumentWrites, _Seam, dict[str, dict[str, DocumentRow]], dict[str, bool]]:
    """`_op_world` for `op`, held as a draft, under a scope whose caller does not hold
    `REMOVAL`, a removal entry of the target."""
    switch = _drafted(monkeypatch)
    docs, seam, names = await _op_world(monkeypatch, PLAIN, op, postgres=postgres)

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, shadows={}, unheld={NS: (REMOVAL,)})

    monkeypatch.setattr(label_scope, "_loader", loader)
    return docs, seam, names, switch


def _theirs(*, removed: bool, **over: Any) -> DocumentRow:
    """A document at the address under the removal: live for the write to remove, else
    deleted before."""
    fields = {"namespace": NS, "reach_removed": [REMOVAL], "user_id": "hid"} | over
    return _doc(URI, superseded_at=None if removed else naive_utc_now_ms(), **fields)


def _mine(seam: _Seam) -> dict[str, Any]:
    """The write's own draft, its newest version."""
    (row,) = seam.newest("document_drafts", lambda r: r["content"] == MINE)
    return row


def _answer(out: KnowledgeUpsertOutput, row: dict[str, Any]) -> dict[str, Any]:
    """The answer without what names the draft's id."""
    return out.model_dump(exclude={"draft_id", "note"}) | {
        "note": out.note.replace(str(row["draft_id"]), "-")
    }


def _stored(row: dict[str, Any]) -> dict[str, Any]:
    """Every field of a stored draft but those two writes of one text differ in."""
    return {k: v for k, v in row.items() if k not in _OWN}


def _state(row: dict[str, Any], head: DocumentRow) -> str:
    """The effective state of a stored draft against the address's row."""
    decoded = document_drafts.decoded(row | {"bytes": len(row["content"].encode())})
    return drafts.effective_state(decoded, live_of(head))


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_draft_over_a_hidden_head_removes_it_as_private_work(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a write judged a draft over a live document its writer is not served
    stores the draft while that document stays live: the draft, of a new address, reads
    outdated against it for every reader and no publish can land it, where at an empty
    address it reads open. The document goes first, as private work, and the draft is the
    one stored at an empty address, answered alike."""
    docs, seam, names, _ = await _world(monkeypatch, _upsert, postgres=postgres)
    names[NS][URI] = _theirs(removed=True)
    out, over_hidden = await _sent(seam, _upsert)
    head, mine = names[NS][URI], _mine(seam)
    _emptied(docs, seam, names)
    first, at_empty = await _sent(seam, _upsert)
    fresh = _mine(seam)
    assert head.superseded_at is not None
    assert _state(mine, head) == "open"
    assert _stored(mine) == _stored(fresh) | _recorded(head)
    assert _answer(out, mine) == _answer(first, fresh)
    assert _counted(over_hidden) == _counted(at_empty)
    assert ("store documents.insert_one", True) in over_hidden  # the removal's tombstone


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_draft_over_a_hidden_head_outdates_none_of_its_drafts_as_counted_work(
    monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when a write judged a draft over a document its writer is not served stores
    that document's open draft, another author's, outdated in its counted work: the read of
    that draft's text and its outdated version run only because the hidden document left
    an open draft, which a write at an empty address never finds. A live document's delete
    outdates it, as private work; one deleted before, whose delete's effects have not run,
    leaves it to them."""
    docs, seam, names, _ = await _world(monkeypatch, _upsert)
    hidden = names[NS][URI] = _theirs(removed=removed)
    theirs = _draft(hidden)
    seam.tables["document_drafts"].append(theirs)
    _, over_hidden = await _sent(seam, _upsert)
    (after,) = seam.newest("document_drafts", lambda r: r["draft_id"] == theirs["draft_id"])
    _emptied(docs, seam, names)
    _, at_empty = await _sent(seam, _upsert)
    assert _counted(over_hidden) == _counted(at_empty)
    assert after["state"] == ("outdated" if removed else "open")
    # The delete's outdated version as private work, then the write's own draft.
    inserts = [private for what, private in over_hidden if what == "insert document_drafts"]
    assert inserts == ([True, False] if removed else [False])


def _mark(at: Any) -> Mark:
    """An open code mark of the hidden document's own section."""
    change = PartChange(
        key="k1",
        kind="symbol",
        channel="inline",
        declared="src/billing.py#charge",
        state="changed",
        change_kind="body",
        commit="c" * 40,
        author="ada",
        place=None,
        was=None,
    )
    m = marks.raise_parts(
        None,
        [change],
        namespace=NS,
        source_uri=URI,
        cause="code",
        section_key="their-section",
        section_path=("Mine",),
        section_sha256="h1",
        at=at,
        mark_id="their-mark",
    )
    assert m is not None
    return m


async def _their_state(
    seam: _Seam, names: dict[str, dict[str, DocumentRow]], switch: dict[str, bool]
) -> DocumentRow:
    """The hidden document, written by its own writer: a parse record that counts
    anchors, written by an older parse version, a clock ahead and its own section key, and
    an open code mark of that section. Returns the live document."""
    switch["on"] = False
    await writes.handle_knowledge_upsert_op(
        KnowledgeUpsertInput(org=ORG, namespace=NS, source_uri=URI, title="Mine", content=THEIRS)
    )
    switch["on"] = True
    (record,) = seam.tables["document_parses"]
    record |= {
        "sections": [s._replace(key="their-section") for s in record["sections"]],
        "explicit_anchors": 2,
        "parse_version": 1,
        "version": record["version"] + AHEAD_NS,
    }
    live = names[NS][URI]
    at = naive_utc_now_ms()
    wave = WavePlan()
    identity = DocIdentity(live.agent, live.user_id, live.session_id)
    wave.marks.add(ORG, identity, before=None, after=_mark(at), actor=live.actor)
    await mark_writes.write_wave(wave, at=at)
    return live


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_draft_over_a_hidden_head_plans_its_publish_as_over_no_document(
    monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when the dry run a draft over a document its writer is not served stores
    plans over that document's parse record and open marks: a record that counts anchors
    adds a read of the anchor rows, and the hidden document's open mark is kept in the
    draft's `keeps_open`, which its review and its publish address. At an empty address
    the dry run reads neither and keeps no mark."""
    docs, seam, names, switch = await _world(monkeypatch, _upsert)
    live = await _their_state(seam, names, switch)
    gone = {} if removed else {"version": live.version + 1, "superseded_at": naive_utc_now_ms()}
    names[NS][URI] = live.model_copy(update={"reach_removed": [REMOVAL], **gone})
    _, over_hidden = await _sent(seam, _upsert)
    mine = _mine(seam)
    _emptied(docs, seam, names)
    _, at_empty = await _sent(seam, _upsert)
    fresh = _mine(seam)
    assert (
        (mine["keeps_open"], mine["clears"]) == (fresh["keeps_open"], fresh["clears"]) == ([], [])
    )
    assert _counted(over_hidden) == _counted(at_empty)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the document's own write runs its effects
@pytest.mark.document_drafts  # the drafts store runs, on the seam
async def test_a_draft_over_a_document_its_writer_is_served_names_the_marks_its_publish_keeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the dry run of a draft over a document its writer is served fails: the
    draft is stored all the same, and names none of the open marks its publish keeps."""
    _, seam, names, switch = await _world(monkeypatch, _upsert)
    await _their_state(seam, names, switch)
    await _sent(seam, _upsert)
    mine = _mine(seam)
    assert (mine["keeps_open"], mine["clears"]) == (["their-mark"], [])


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the batch's removal runs its delete effects
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_bulk_draft_over_a_hidden_head_removes_it_and_holds_as_at_an_empty_address(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a bulk entry judged a draft over a live document its caller is not
    served is held while that document stays live (its draft reads outdated against it),
    holds a draft whose dry run kept that document's open mark, or has that document
    removed, or its address read again after, as counted work: its tombstone, its
    delete's effects and the re-read would show in the request's counted statements,
    which the same call at an empty address does not send. The batch removes the document
    with its other such heads before any draft is stored, as private work, and the entry
    holds the draft an empty address holds, answered and counted alike."""
    docs, seam, names, switch = await _world(monkeypatch, _bulk, postgres=postgres)
    live = await _their_state(seam, names, switch)
    names[NS][URI] = live.model_copy(update={"reach_removed": [REMOVAL]})
    out, over_hidden = await _sent(seam, _bulk)
    head, mine = names[NS][URI], _mine(seam)
    _emptied(docs, seam, names)
    first, at_empty = await _sent(seam, _bulk)
    fresh = _mine(seam)
    assert head.superseded_at is not None
    assert _state(mine, head) == "open"
    assert _stored(mine) == _stored(fresh) | _recorded(head)
    assert [o.model_dump(exclude={"draft_id"}) for o in out.outcomes or ()] == [
        o.model_dump(exclude={"draft_id"}) for o in first.outcomes or ()
    ]
    assert _counted(over_hidden) == _counted(at_empty)
    assert ("store documents.insert_many", True) in over_hidden  # the removal's tombstone


def _plain(out: Any, seam: _Seam) -> str:
    """`out` as JSON, each draft id the seam holds replaced: the two worlds' drafts differ
    in their ids alone."""
    text = json.dumps(out.model_dump(mode="json"), sort_keys=True)
    for r in seam.tables["document_drafts"]:
        text = text.replace(str(r["draft_id"]), "-")
    return text


async def _outcome(seam: _Seam, op: Callable[[], Awaitable[Any]]) -> tuple[str, Sent]:
    """What `op` answers (`_plain`), or the refusal it raises, and the statements it
    sent."""
    start = len(seam.sent)
    try:
        out, _ = await _sent(seam, op)
    except LoomServerError as e:
        whole = getattr(e, "whole_namespace", None)
        return f"{type(e).__name__}: {e} {sorted(e.extra.items())} {whole}", seam.sent[start:]
    return _plain(out, seam), seam.sent[start:]


def _written(seam: _Seam) -> list[dict[str, Any]]:
    """The drafts of the write's text at the address."""
    return seam.newest("document_drafts", lambda r: (r["source_uri"], r["content"]) == (URI, MINE))


Op = Callable[..., Awaitable[Any]]


@pytest.mark.asyncio
@pytest.mark.document_anchors  # a removal would run its delete effects
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("op", [_upsert, _bulk], ids=["upsert", "bulk"])
@pytest.mark.parametrize("why", ["limit", "own-draft"])
async def test_a_refused_draft_over_a_hidden_head_removes_nothing(
    monkeypatch: pytest.MonkeyPatch, op: Op, why: str
) -> None:
    """Fails when a write judged a draft over a live document its writer is not served
    removes that document while its draft is refused: past the author's drafts limit, or
    as a conflict with the author's own open draft there. Nothing is stored, the document
    stays live, and the write answers and counts as at an address that holds nothing,
    with no private work."""
    docs, seam, names, _ = await _world(monkeypatch, op)
    if why == "limit":
        monkeypatch.setattr(drafts, "AUTHOR_DRAFTS_MAX", 0)

    async def run(hidden: bool) -> tuple[str, Sent]:
        if why == "own-draft":  # the author's open draft, of an address that held nothing
            await op(content=EARLIER)
        if hidden:
            names[NS][URI] = _theirs(removed=True)
        return await _outcome(seam, op)

    said, over_hidden = await run(hidden=True)
    head, written = names[NS][URI], _written(seam)
    _emptied(docs, seam, names)
    first, at_empty = await run(hidden=False)
    assert head.superseded_at is None
    assert written == []
    assert not any(private for _, private in over_hidden)
    assert said == first
    assert _counted(over_hidden) == _counted(at_empty)


def _erasure_unfinished(monkeypatch: pytest.MonkeyPatch) -> None:
    """An erasure of the target is unfinished: the ledger lists it at every read."""

    async def hold(org: str, namespace: str, *, what: str, sessions: Any = (), **_: Any) -> None:
        listed = [{"scope_type": "namespace", "scope_value": NS}]
        stored_hold.refuse_held(listed, namespace, sessions, what=what)

    monkeypatch.setattr(erasure_hold, "hold", hold)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # a removal would run its delete effects
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("op", [_upsert, _bulk], ids=["upsert", "bulk"])
async def test_an_unfinished_erasure_refuses_a_draft_whatever_its_address_holds(
    monkeypatch: pytest.MonkeyPatch, op: Op
) -> None:
    """Fails when, while an erasure of the target is unfinished, a write judged a draft
    under a scope that may leave out the target's documents is refused only over a live
    document its writer is not served (whose removal the erasure refuses) and stored at
    an address that holds nothing, so the answer tells the two apart; a bulk call whose
    entries are all drafts too. Both are refused alike before anything is decided, and
    the document stays live."""
    docs, seam, names, _ = await _world(monkeypatch, op)
    _erasure_unfinished(monkeypatch)
    names[NS][URI] = _theirs(removed=True)
    said, over_hidden = await _outcome(seam, op)
    head, written = names[NS][URI], _written(seam)
    _emptied(docs, seam, names)
    first, at_empty = await _outcome(seam, op)
    assert said.startswith("ErasureUnfinished: A document write waits")
    assert head.superseded_at is None
    assert written == _written(seam) == []
    assert said == first
    assert _counted(over_hidden) == _counted(at_empty)


def _tombstone_refused(monkeypatch: pytest.MonkeyPatch, refusal: Callable[[], Exception]) -> None:
    """The store refuses the tombstone of the address's document with `refusal`, met since
    the write's claim: a hold placed since, a head moved since, an erasure recorded
    since."""
    one, many = documents_repo.insert_one, documents_repo.insert_many

    def refuses(rows: Any) -> bool:
        return any(r["superseded_at"] is not None and r["source_uri"] == URI for r in rows)

    async def insert_one(row: Any, **kw: Any) -> Any:
        if refuses([row]):
            raise refusal()
        return await one(row, **kw)

    async def insert_many(rows: Any, *a: Any, **kw: Any) -> Any:
        if refuses(rows):
            raise refusal()
        return await many(rows, *a, **kw)

    monkeypatch.setattr(documents_repo, "insert_one", insert_one)
    monkeypatch.setattr(documents_repo, "insert_many", insert_many)


_REFUSALS: dict[str, Callable[[], Exception]] = {
    "held since": lambda: LegalHoldError("on hold", namespace=NS, held=[URI]),
    "moved": lambda: HeadMoved(URI),
    "moved, guarded": lambda: HeadMoved(URI),
    "erasure since": lambda: stored_hold.unfinished("A document delete", whole_namespace=True),
}
_ANSWERS = {
    "held since": "ValidationError: ",
    "moved": "HeadMoved: ",
    "moved, guarded": "{",
    "erasure since": "ErasureUnfinished: A document write waits",
}


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects would run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("why", list(_REFUSALS))
async def test_a_draft_whose_removal_is_refused_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Fails when a write judged a draft over a live document its writer is not served,
    whose removal the store refuses after the claim, writes its draft: over a document
    that stays live a draft of a new address reads outdated to every reader. The write is
    refused as one that stores its row is: 422 `row_key_held` for a hold placed since,
    HeadMoved (409) for a moved head, a guarded write's `conflict`, and the write's own
    wording of an unfinished erasure; no draft is written."""
    _, seam, names, _ = await _world(monkeypatch, _upsert)
    live = names[NS][URI] = _theirs(removed=True)
    _tombstone_refused(monkeypatch, _REFUSALS[why])
    guard = 0 if why == "moved, guarded" else None
    said, _ = await _outcome(seam, lambda: _upsert(expected_revision=guard))
    assert said.startswith(_ANSWERS[why])
    if why == "held since":
        assert "('reason', 'row_key_held')" in said
    if why == "moved, guarded":
        assert json.loads(said)["outcome"] == "conflict"
    assert names[NS][URI] == live
    assert _written(seam) == []


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the batch's removal would run its delete effects
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("why", ["held since", "moved, guarded"])
async def test_a_bulk_draft_whose_removal_is_refused_writes_nothing_and_the_others_hold(
    monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Fails when a bulk entry judged a draft over a live document its caller is not
    served, whose removal the store refuses after the claims, has its draft written, or
    when that refusal keeps the batch's other drafts from being written. The entry answers
    as a single write whose removal is refused (422 `row_key_held` for a hold placed
    since, a guarded entry's `conflict` for a head moved since), and the entry at an
    address that holds nothing holds its draft."""
    _, seam, names, _ = await _world(monkeypatch, _bulk)
    live = names[NS][URI] = _theirs(removed=True)
    _tombstone_refused(monkeypatch, _REFUSALS[why])
    guard = 0 if why == "moved, guarded" else None
    out, _ = await _sent(seam, lambda: _bulk(URI, OTHER, expected_revision=guard))
    by_uri = {o.source_uri: o for o in out.outcomes or ()}
    if why == "held since":
        refused = by_uri[URI].refused
        assert refused is not None and refused.reason == "row_key_held"
    else:
        assert (by_uri[URI].outcome, by_uri[URI].conflict) == ("conflict", True)
    assert by_uri[OTHER].outcome == "draft"
    assert names[NS][URI] == live
    assert _written(seam) == []
    (other,) = seam.newest("document_drafts", lambda r: r["source_uri"] == OTHER)
    assert (other["content"], other["state"]) == (MINE, "open")


@pytest.mark.asyncio
@pytest.mark.document_anchors  # a removal would run its delete effects
@pytest.mark.document_drafts  # the drafts store runs, on the seam
async def test_a_draft_over_a_served_head_reads_no_erasure_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write judged a draft over a live document its writer is served reads
    the erasure hold: no hidden document can stand at such an address, so the draft is
    held as before, and an unfinished erasure refuses only a draft over no served head."""
    _, seam, names, _ = await _world(monkeypatch, _upsert)
    _erasure_unfinished(monkeypatch)
    names[NS][URI] = _theirs(removed=True, reach_removed=[])
    out, _ = await _sent(seam, _upsert)
    assert out.outcome == "draft"
    (mine,) = _written(seam)
    assert mine["state"] == "open"


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
async def test_a_draft_whose_insert_fails_after_the_removal_is_stored_by_its_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a retry of a write judged a draft, whose draft insert failed after the
    hidden document went, finds that document live or removes anything again: the
    document stays removed, and the retry stores the draft as over a deleted head, open
    against it."""
    _, seam, names, _ = await _world(monkeypatch, _upsert)
    names[NS][URI] = _theirs(removed=True)
    inserted = document_drafts.insert
    failed: list[bool] = []

    async def insert(rows: Any, **kw: Any) -> None:
        if not failed and any(r.content == MINE for r in rows):  # the write's own draft
            failed.append(True)
            raise RuntimeError("the drafts insert failed")
        await inserted(rows, **kw)

    monkeypatch.setattr(document_drafts, "insert", insert)
    with pytest.raises(RuntimeError):
        await _sent(seam, _upsert)
    removed = names[NS][URI]
    assert removed.superseded_at is not None
    assert _written(seam) == []
    out, retried = await _sent(seam, _upsert)
    (mine,) = _written(seam)
    assert out.outcome == "draft"
    assert names[NS][URI] == removed
    assert not any(private for _, private in retried)
    assert _state(mine, removed) == "open"


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects would run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
async def test_a_bulk_draft_over_a_hidden_head_deleted_before_holds_as_at_an_empty_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a bulk entry judged a draft over a document its caller is not served,
    deleted before, holds a draft other than an empty address holds, answers otherwise,
    or stores that document's open draft, another author's, outdated in its counted work:
    the delete's effects outdate it. Nothing is removed."""
    docs, seam, names, _ = await _world(monkeypatch, _bulk)
    hidden = names[NS][URI] = _theirs(removed=False)
    theirs = _draft(hidden)
    seam.tables["document_drafts"].append(theirs)
    said, over_hidden = await _outcome(seam, _bulk)
    (after,) = seam.newest("document_drafts", lambda r: r["draft_id"] == theirs["draft_id"])
    (mine,) = _written(seam)
    _emptied(docs, seam, names)
    first, at_empty = await _outcome(seam, _bulk)
    (fresh,) = _written(seam)
    assert after["state"] == "open"
    assert _state(mine, hidden) == "open"
    assert _stored(mine) == _stored(fresh) | _recorded(hidden)
    assert said == first
    assert not any(private for _, private in over_hidden)
    assert _counted(over_hidden) == _counted(at_empty)


async def _code_draft(uri: str = URI) -> code_drafts.CodeDraftResult:
    """The code drafter's own write of its text at `uri` in the target
    (`code_drafts.write_code_draft`)."""
    return await code_drafts.write_code_draft(
        ORG,
        NS,
        uri,
        title="Mine",
        content=MINE,
        tags=[],
        metadata={},
        change_note="",
        source_class="derived",
        expected_draft_sha256=None,
    )


def _unnamed(out: code_drafts.CodeDraftResult) -> code_drafts.CodeDraftResult:
    """`out` without what names its draft."""
    return replace(out, draft_id="", review_url="")


async def _hidden_own_text(
    seam: _Seam, names: dict[str, dict[str, DocumentRow]], switch: dict[str, bool]
) -> DocumentRow:
    """The code drafter's own text published at the address (a write the review lets
    through answers no code draft, so the drafter refuses to report it), then under the
    removal its caller does not hold: a live document holding what the drafter sends."""
    switch["on"] = False
    with pytest.raises(AssertionError, match="answered published"):
        await _sent(seam, _code_draft)
    switch["on"] = True
    names[NS][URI] = names[NS][URI].model_copy(update={"reach_removed": [REMOVAL]})
    return names[NS][URI]


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("text", ["theirs", "own"])
async def test_the_code_drafters_write_over_a_hidden_head_removes_it_as_at_an_empty_address(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """`code_drafts.write_code_draft` runs under its caller's label scope. Fails when it
    holds its draft over a live document the caller is not served as over that document:
    the draft is built on that document's revision, so it reads outdated where the code
    drafter's state reads the address as holding nothing and every rerun writes again;
    the document stays live under a draft no publish can land; and the text that
    document holds (`own`) answers `unchanged`, which tells the caller what a document it
    is not served holds. The document goes first, as private work, and the draft, its
    answer and the counted statements are those at an empty address, the target's holds
    read once before the claim and once under it in both. No hold covers the document, so
    `refuse_held` passes."""
    docs, seam, names, switch = await _world(monkeypatch, _code_draft)
    _holds_counted(monkeypatch, seam)
    if text == "own":
        await _hidden_own_text(seam, names, switch)
    else:
        names[NS][URI] = _theirs(removed=True)
    await _sent(seam, lambda: code_drafts.refuse_held(ORG, NS, URI))
    out, over_hidden = await _sent(seam, _code_draft)
    head = names[NS][URI]
    assert (out.outcome, out.base_revision) == ("draft", 0)
    assert head.superseded_at is not None
    mine = _mine(seam)
    _emptied(docs, seam, names)
    first, at_empty = await _sent(seam, _code_draft)
    fresh = _mine(seam)
    decoded = document_drafts.decoded(mine | {"bytes": len(mine["content"].encode())})
    assert drafts.effective_state(decoded, Live(False, 0)) == "open"  # as the state reads it
    assert _stored(mine) == _stored(fresh) | _recorded(head)
    assert _unnamed(out) == _unnamed(first)
    assert _counted(over_hidden) == _counted(at_empty)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects would run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
async def test_the_code_drafters_write_over_a_held_hidden_head_is_refused_as_refuse_held_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the code drafter's write over a live document its caller is not served,
    which a hold of the target covers, holds a draft or changes that document, or when
    `refuse_held`, which runs before any text is made, answers otherwise than the write:
    both refuse 422 `row_key_held`, the document stays live and no draft is stored."""
    docs, seam, names, _ = await _world(monkeypatch, _code_draft)
    theirs = names[NS][URI] = _theirs(removed=True)
    _held_by_a_hold(monkeypatch)
    for call in (_code_draft, lambda: code_drafts.refuse_held(ORG, NS, URI)):
        with pytest.raises(ValidationError) as refused:
            await _sent(seam, call)
        assert refused.value.extra["reason"] == "row_key_held"
    assert names[NS][URI] == theirs
    assert not seam.tables["document_drafts"]


def _holds_counted(monkeypatch: pytest.MonkeyPatch, seam: _Seam) -> None:
    """Each read of the target's holds counts at the seam as the statement it sends."""
    held_set = writes.legal_holds.held_set
    counted = _counted_as(seam, "legal_holds.held_set", lambda _a, _k: True, held_set)
    monkeypatch.setattr(writes.legal_holds, "held_set", counted)


def _protection_judged(monkeypatch: pytest.MonkeyPatch) -> list[DocumentRow | None]:
    """The review as it judges an agent's code draft, over the row each judgement is
    given: 423 over a live protected document, else a draft. Returns those rows."""
    judged: list[DocumentRow | None] = []

    async def judge(_route: str, **k: Any) -> document_review.Verdict:
        prior = k["prior"]
        judged.append(prior)
        if prior is not None and prior.superseded_at is None and prior.protected_by:
            raise DocumentLockedError("protected", reason="document_protected")
        return document_review.Verdict("draft")

    monkeypatch.setattr(document_rules, "judge", judge)
    monkeypatch.setattr(document_rules, "review_actor", lambda: "agent:claude")
    return judged


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("plan", ["model", "no-model"])
@pytest.mark.parametrize("served", [False, True], ids=["hidden", "served"])
async def test_the_code_drafters_write_judges_a_protected_head_as_its_caller_is_served_it(
    monkeypatch: pytest.MonkeyPatch, plan: str, served: bool
) -> None:
    """An agent's code draft over a live document a person protected, with a model (the
    checks before the text, then the write) or with none (the write alone). Fails when
    that document's protection refuses an agent it is not served, or when one plan
    refuses where the other holds the draft: the write judges that document as none, so
    the draft is held as at an address that holds nothing and the document goes, under
    either plan. A protected document the agent is served refuses both plans 423 and
    stays."""
    docs, seam, names, _ = await _world(monkeypatch, _code_draft)
    judged = _protection_judged(monkeypatch)
    label = {"reach_removed": []} if served else {}
    theirs = _theirs(removed=True, protected_by="human:bob", protected_at=AT, **label)
    names[NS][URI] = theirs

    async def drafted() -> code_drafts.CodeDraftResult:
        if plan == "model":
            await code_drafts.refuse_protected(ORG, NS, URI)
            await code_drafts.refuse_held(ORG, NS, URI)
        return await _code_draft()

    if served:
        with pytest.raises(DocumentLockedError):
            await _sent(seam, drafted)
        assert names[NS][URI] == theirs
        assert not seam.tables["document_drafts"]
        return
    out, _ = await _sent(seam, drafted)
    assert (out.outcome, out.base_revision) == ("draft", 0)
    assert names[NS][URI].superseded_at is not None
    assert judged and all(prior is None for prior in judged)


_JUDGE = document_rules.judge  # the review itself, which `_world` replaces


def _code_route_judged(monkeypatch: pytest.MonkeyPatch) -> list[DocumentRow | None]:
    """The review as it judges an agent's code draft (`document_rules.judge` on the code
    drafter's route, which refuses an agent over any row that carries a protection, live
    or deleted), in a namespace with no protected prefix. Returns the row each judgement
    is given."""
    judged: list[DocumentRow | None] = []

    async def judge(route: str, **k: Any) -> document_review.Verdict:
        judged.append(k["prior"])
        return await _JUDGE(route, **(k | {"rules": document_review.NO_RULES}))

    monkeypatch.setattr(document_rules, "judge", judge)
    monkeypatch.setattr(document_rules, "review_actor", lambda: "agent:claude")
    return judged


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects would run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("plan", ["model", "no-model"])
async def test_the_code_drafter_judges_a_moved_protected_documents_tombstone_as_none(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, plan: str
) -> None:
    """A person's labelled write moved a document they protected into the derived shadow,
    under a set the agent does not read; the tombstone it left under the target carries the
    protection and no label. An agent's code draft there, with a model (the checks before
    the text, then the write) or with none (the write alone). Fails when the check before
    the model judges that tombstone as the address's document: the code drafter's route
    refuses an agent over any row that carries a protection, so the check refuses 423
    `document_protected`, naming the person who protected a document the agent is not
    served, where the write reads the tombstone as none and holds the draft as at an
    address that never held a document (`writes.decided_head`). Both plans hold the draft,
    judged over no row, and answer, count their statements and log as at such an address;
    no answer, log line or row they store names the protector. The tombstone and the moved
    document stay as they are: the draft records the moved document's version for its
    publish to remove (`beside_version`), where at an empty address it records none."""
    from tests.unit.test_hidden_removals_private import _org_labelled
    from tests.unit.test_moved_address_writes import _label_rows, _moved_rows

    docs, seam, names, _ = await _world(monkeypatch, _code_draft)
    _org_labelled(monkeypatch, True)
    _label_rows(seam, names)
    judged = _code_route_judged(monkeypatch)
    tombstone, moved = _moved_rows(names)
    protection = {"protected_by": "human:bob", "protected_at": AT}
    tombstone = names[NS][URI] = tombstone.model_copy(update=protection)
    moved = names[HIDDEN[0]][URI] = moved.model_copy(update=protection)

    async def drafted() -> code_drafts.CodeDraftResult:
        if plan == "model":
            await code_drafts.refuse_protected(ORG, NS, URI)
            await code_drafts.refuse_held(ORG, NS, URI)
        return await _code_draft()

    caplog.set_level(logging.DEBUG)
    out, over_moved = await _sent(seam, drafted)
    assert out.outcome == "draft"
    assert judged and all(prior is None for prior in judged)
    assert (names[NS][URI], names[HIDDEN[0]][URI]) == (tombstone, moved)
    assert _mine(seam)["beside_version"] == moved.version
    logged, stored = (
        caplog.text,
        [row for table, rows in seam.tables.items() if table != "documents" for row in rows],
    )
    assert "bob" not in f"{out} {logged} {stored}"
    _emptied(docs, seam, names)
    judged.clear()
    caplog.clear()
    first, at_empty = await _sent(seam, drafted)
    assert judged and all(prior is None for prior in judged)
    assert _mine(seam)["beside_version"] == 0
    assert _unnamed(out) == _unnamed(first)
    assert _counted(over_moved) == _counted(at_empty)
    # The code drafter's route refuses an agent over the tombstone itself.
    with pytest.raises(DocumentLockedError) as refused:
        await _JUDGE(
            code_drafts.ROUTE,
            org=ORG,
            namespace=NS,
            uri=URI,
            actor="agent:claude",
            prior=tombstone,
            rules=document_review.NO_RULES,
        )
    assert refused.value.extra["protected_by"] == "human:bob"


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects would run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("plan", ["model", "no-model"])
@UNJUDGED
async def test_a_scope_that_cannot_judge_a_protected_document_refuses_the_code_drafter(
    monkeypatch: pytest.MonkeyPatch,
    plan: str,
    unjudged: dict[str, Any],
    refusal: type[namespace_labels.LabelStateUnavailable],
) -> None:
    """An agent's code draft over a live document a person protected that carries a
    removal entry, under a label scope that cannot tell whether its caller holds that
    entry, with a model (every check before the text, then the write) or with none (the
    write alone). Fails when the drafter decides over that document as one its caller is
    not served, so that its protection refuses nothing and the draft removes it, or when
    the refusal judges or reads anything first, names the document or its protector, or
    differs from the one at an address that holds nothing: it is decided on the scope
    alone, the document left live and no draft stored."""
    docs, seam, names, _ = await _world(monkeypatch, _code_draft)
    judged = _protection_judged(monkeypatch)
    _unjudged(monkeypatch, unjudged)
    theirs = _theirs(removed=True, protected_by="human:bob", protected_at=AT)
    names[NS][URI] = theirs

    async def drafted() -> code_drafts.CodeDraftResult:
        if plan == "model":
            await code_drafts.refuse_unjudged(ORG, NS)
            await code_drafts.refuse_protected(ORG, NS, URI)
            await code_drafts.refuse_held(ORG, NS, URI)
        return await _code_draft()

    refused, over_document = await _refused(seam, drafted, refusal)
    assert names[NS][URI] == theirs
    assert not seam.tables["document_drafts"]
    assert (judged, over_document) == ([], [])
    assert "bob" not in str(refused) and URI not in str(refused)
    _emptied(docs, seam, names)
    at_empty, sent = await _refused(seam, drafted, refusal)
    assert (str(at_empty), at_empty.extra, sent) == (str(refused), refused.extra, [])
