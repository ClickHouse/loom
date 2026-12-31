"""A document write judged a draft at an address whose head its writer is not served (a
target document under a removal its caller does not hold) holds the draft as at an
address that holds nothing: a live such head goes first, unserved and as private work, so
the draft reads open and its publish can land; no draft another author wrote there is
stored outdated by the write's counted work; and its stored dry run plans the publish as
over no parse record and no open mark, reading neither. The answer and the statements the
request counts are those of the same write at an empty address. A bulk entry judged a
draft over such a head has it removed with the batch's other such heads, and holds the
same draft.

The seam, the documents in memory and the counting are `test_hidden_head_write_work`'s.

A defect these fail on: a draft stored while the hidden head stays live, which reads
outdated against it everywhere; a write that stores another author's open draft there
outdated, or reads its text to do so, as counted work; and a dry run that reads the hidden
document's anchor rows, or keeps its open marks in the draft's `keeps_open`."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from server.core import label_scope
from server.core.datetimes import naive_utc_now_ms
from server.knowledge.api.models_knowledge import (
    KnowledgeBulkAddInput,
    KnowledgeBulkAddOutput,
    KnowledgeUpsertInput,
    KnowledgeUpsertOutput,
)
from server.knowledge.app import document_rules, mark_writes, writes
from server.knowledge.app.drafts import live_of
from server.knowledge.app.mark_writes import WavePlan
from server.knowledge.domain import document_review, drafts, marks
from server.knowledge.domain.marks import Mark, PartChange
from server.knowledge.store import document_drafts
from server.knowledge.store.document_marks import DocIdentity
from server.knowledge.store.documents import DocumentRow
from tests.unit.document_store_fake import DocumentWrites
from tests.unit.test_hidden_head_write_work import (
    AHEAD_NS,
    MINE,
    PLAIN,
    REMOVAL,
    THEIRS,
    _counted,
    _draft,
    _emptied,
    _op_world,
    _Seam,
    _sent,
)
from tests.unit.test_link_effects import HIDDEN, NS, ORG, _doc

URI = HIDDEN[1]  # the address, under the target
# The fields of a stored draft that differ between two writes of one text.
_OWN = {"draft_id", "created_at", "updated_at", "version", "token_creator"}


def _drafted(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """The review holds the code drafter's writes as drafts while the switch is on, and
    publishes every other write (the warm write in the shadow among them)."""
    switch = {"on": True}

    async def judge(*_a: Any, **k: Any) -> document_review.Verdict:
        held = switch["on"] and k["uri"] != "kb/warm.md"
        return document_review.Verdict("draft" if held else "publish")

    monkeypatch.setattr(document_rules, "judge", judge)
    return switch


async def _upsert(uri: str = URI) -> KnowledgeUpsertOutput:
    """The code drafter's write of its text at `uri` in the target: a draft at a new
    address (`drafts.creates`)."""
    return await writes.handle_knowledge_upsert_op(
        KnowledgeUpsertInput(
            org=ORG,
            namespace=NS,
            source_uri=uri,
            title="Mine",
            content=MINE,
            agent=drafts.CODE_DRAFT_AGENT,
        )
    )


async def _bulk(uri: str = URI) -> KnowledgeBulkAddOutput:
    """The code drafter's bulk add of one entry at `uri`, which the batch holds."""
    entry = {"source_uri": uri, "title": "Mine", "content": MINE}
    body = {"org": ORG, "namespace": NS, "entries": [entry], "agent": drafts.CODE_DRAFT_AGENT}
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
    assert _stored(mine) == _stored(fresh)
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
@pytest.mark.document_anchors  # the batch's removal runs its delete effects
@pytest.mark.document_drafts  # the drafts store runs, on the seam
async def test_a_bulk_draft_over_a_hidden_head_removes_it_and_holds_as_at_an_empty_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a bulk entry judged a draft over a live document its caller is not
    served is held while that document stays live (its draft reads outdated against it),
    or holds a draft whose dry run kept that document's open mark. The batch removes the
    document with its other such heads before any draft is stored, and the entry holds
    the draft an empty address holds, answered alike."""
    docs, seam, names, switch = await _world(monkeypatch, _bulk)
    live = await _their_state(seam, names, switch)
    names[NS][URI] = live.model_copy(update={"reach_removed": [REMOVAL]})
    out, _ = await _sent(seam, _bulk)
    head, mine = names[NS][URI], _mine(seam)
    _emptied(docs, seam, names)
    first, _ = await _sent(seam, _bulk)
    fresh = _mine(seam)
    assert head.superseded_at is not None
    assert _state(mine, head) == "open"
    assert _stored(mine) == _stored(fresh)
    assert [o.model_dump(exclude={"draft_id"}) for o in out.outcomes or ()] == [
        o.model_dump(exclude={"draft_id"}) for o in first.outcomes or ()
    ]
