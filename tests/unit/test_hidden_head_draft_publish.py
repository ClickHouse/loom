"""The publish of a draft that its author's write held over an address whose documents the
author was not served (a target document under a removal the author does not hold, or
another label's document in the derived shadow) lands as the publish of the same draft at
an address that holds nothing. The publish reads no label scope: it decides over the
address from what the author's write recorded on the draft (`unserved_version`,
`beside_version`), so whoever publishes it does alike. A deleted row no newer than the one
the author's write left over the row its author was not served is decided over as none,
so the published row takes none of its label or sticky columns and anchors over none of
its parse record, and a newer row there as stored; the document under the other name that
the author's write would have removed with its row goes before the row lands, as private
work. The answer and the statements the publish counts are those of the same publish at an
empty address, the target's holds read alike whatever the address holds, and a retry of
the draft keeps what its first write recorded.

The seam, the documents in memory and the counting are `test_hidden_head_write_work`'s,
and the draft writes `test_hidden_head_draft_work`'s.

A defect these fail on: a published row that carries the hidden document's removal
entries, so its own author is not served it, or builds on that document's parse record;
a publish that leaves the hidden document under the other name live beside its row, or
removes a version stored there since the draft was written, or one its author was
served; a retry whose counted statements or stored draft tell that a hidden row changed;
and a publish whose counted statements, or whose refusal when the holds cannot be read,
tell that the address held a hidden document, or whose read of the document beside it
fills a memo of the request, notes a `degraded` note or logs a line with the request id."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import HoldsUnreadableError, ValidationError
from server.knowledge.api.models_drafts import KnowledgeDraftDecideInput
from server.knowledge.app import document_rules, field_masking, legal_holds, writes
from server.knowledge.app import drafts as drafts_app
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from server.memory.app import provenance
from server.observability import audit
from tests.unit.test_hidden_head_draft_work import (
    URI,
    _answer,
    _mine,
    _their_state,
    _upsert,
    _world,
)
from tests.unit.test_hidden_head_draft_work import _theirs as _hidden
from tests.unit.test_hidden_head_write_work import (
    HELD,
    REMOVAL,
    SHADOW,
    Sent,
    _counted,
    _counted_as,
    _emptied,
    _held_by_a_hold,
    _held_row,
    _in_request,
    _noting_in_private,
    _retirements,
    _Seam,
    _sent,
)
from tests.unit.test_hidden_head_write_work import _theirs as _beside
from tests.unit.test_link_effects import NS, ORG

# The fields of a published row that differ between two publishes of one text.
_OWN = {"doc_id", "version", "created_at", "updated_at", "ingested_at", "revision"}


def _deciding(monkeypatch: pytest.MonkeyPatch, seam: _Seam) -> None:
    """A person decides drafts, with no audit or masking store below; each read of a
    namespace's holds counts at the seam as the statement it sends."""
    held_set = legal_holds.held_set
    counted = _counted_as(seam, "legal_holds.held_set", lambda _a, _k: True, held_set)
    monkeypatch.setattr(legal_holds, "held_set", counted)
    monkeypatch.setattr(provenance, "deciding_actor", lambda: "human:publisher")
    monkeypatch.setattr(document_rules, "require_person", lambda *_a, **_k: None)

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(audit, "emit_strict", nothing)
    monkeypatch.setattr(field_masking, "mask_decision", nothing)


async def _served_everything(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
    """A label scope that holds `REMOVAL`: its person is served every document of the
    target."""
    return label_scope.LabelScope(targets=targets, shadows={}, unheld={})


def _decide(seam: _Seam) -> KnowledgeDraftDecideInput:
    """The publish of the draft the author's write just stored."""
    mine = _mine(seam)
    return KnowledgeDraftDecideInput(
        org=ORG,
        namespace=NS,
        source_uri=URI,
        draft_id=str(mine["draft_id"]),
        decision="publish",
        approved_sha256=mine["content_sha256"],
    )


async def _published(
    seam: _Seam, monkeypatch: pytest.MonkeyPatch, *, served: bool = False
) -> tuple[dict[str, Any], Sent]:
    """The person's publish of the draft the author's write just stored, under the
    author's label scope or, `served`, one that holds `REMOVAL`: its answer without the
    draft's id and times, and the statements it sent."""
    decide = _decide(seam)
    with monkeypatch.context() as person:
        if served:
            person.setattr(label_scope, "_loader", _served_everything)
        out, sent = await _sent(seam, lambda: drafts_app.handle_knowledge_draft_decide(decide))
    said = out.model_dump(exclude={"revision"})
    said["draft"] = {
        k: v
        for k, v in said["draft"].items()
        if k not in {"draft_id", "created_at", "updated_at", "decided_at", "published_revision"}
    }
    return said, sent


def _row(doc: DocumentRow) -> dict[str, Any]:
    """Every field of a published row but those two publishes of one text differ in."""
    return doc.model_dump(exclude=_OWN)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects and the publish's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
@pytest.mark.parametrize("served", [False, True], ids=["decider-not-served", "decider-served"])
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_draft_held_over_a_hidden_head_publishes_as_at_an_empty_address(
    monkeypatch: pytest.MonkeyPatch, removed: bool, served: bool, postgres: bool
) -> None:
    """Fails when the publish of a draft held over a document its author was not served,
    removed by the draft's write or deleted before, builds on that document's tombstone:
    the published row takes its removal entries, so the draft's own author is not served
    it, and the publish anchors over its parse record. The row and the answer equal those
    of the same publish at an empty address, whether or not the person who publishes is
    served the hidden document, its revision numbered past the hidden one's, and the
    publish counts the same statements."""
    docs, seam, names, switch = await _world(monkeypatch, _upsert, postgres=postgres)
    live = await _their_state(seam, names, switch)
    gone = {} if removed else {"version": live.version + 1, "superseded_at": naive_utc_now_ms()}
    names[NS][URI] = live.model_copy(update={"reach_removed": [REMOVAL], **gone})
    _deciding(monkeypatch, seam)
    await _upsert()
    tombstone = names[NS][URI]
    assert _mine(seam)["unserved_version"] == tombstone.version
    said, over_hidden = await _published(seam, monkeypatch, served=served)
    mine = names[NS][URI]
    (record,) = seam.newest("document_parses", lambda r: r["source_uri"] == URI)
    _emptied(docs, seam, names)
    await _upsert()
    first, at_empty = await _published(seam, monkeypatch, served=served)
    fresh = names[NS][URI]
    (theirs,) = seam.newest("document_parses", lambda r: r["source_uri"] == URI)
    assert tombstone.superseded_at is not None
    assert _row(mine) == _row(fresh)
    assert (mine.revision, fresh.revision) == (tombstone.revision + 1, 1)
    assert said == first
    assert _counted(over_hidden) == _counted(at_empty)
    assert (record["doc_version"], record["tombstoned_at"]) == (mine.version, None)
    assert [s.key for s in record["sections"]] == [s.key for s in theirs["sections"]]


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects and the publish's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_draft_held_over_a_hidden_head_retires_its_held_rows_once_published(
    monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when the publish of a draft held over a document its author was not served,
    whose text held a value the screen held, retires that document's held rows as counted
    work: the DELETE runs only because the hidden text held a placeholder, which the same
    publish at an empty address never sends. They go as private work once the row is in,
    and the publish counts what a publish at an empty address counts."""
    docs, seam, names, _ = await _world(monkeypatch, _upsert)
    retired = _retirements(monkeypatch)
    names[NS][URI] = _hidden(removed=removed, content=f"# Theirs\n\nThe key: {HELD}\n")
    seam.tables["knowledge_held_items"].append(_held_row(names[NS][URI]))
    _deciding(monkeypatch, seam)
    await _upsert()
    said, over_hidden = await _published(seam, monkeypatch)
    left = list(seam.tables["knowledge_held_items"])
    _emptied(docs, seam, names)
    await _upsert()
    first, at_empty = await _published(seam, monkeypatch)
    assert said == first
    assert _counted(over_hidden) == _counted(at_empty)
    assert retired == [({URI: []}, True)]
    assert left == []


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects and the publish's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("since", ["unchanged", "written since", "held since"])
async def test_a_draft_held_beside_a_hidden_document_publishes_over_its_removal(
    monkeypatch: pytest.MonkeyPatch, since: str
) -> None:
    """Fails when the publish of a draft held at an address whose derived shadow holds
    another label's live document, which its author was not served and its write would
    have removed with its row, leaves that document live beside the published row, or
    removes it as counted work. The draft records the version it saw; its publish removes
    that version as private work before the row lands, and answers and counts as the same
    publish at an empty address. A version written there since the draft stays, and one a
    hold covers refuses the publish 422 `row_key_held` with no row stored."""
    docs, seam, names, _ = await _world(monkeypatch, _upsert)
    theirs = names[SHADOW][URI] = _beside()
    _deciding(monkeypatch, seam)
    await _upsert()
    recorded = (0, theirs.version)  # the draft's record of the address
    if since == "written since":
        theirs = names[SHADOW][URI] = theirs.model_copy(update={"version": theirs.version + 1})
    if since == "held since":
        _held_by_a_hold(monkeypatch)
        with pytest.raises(ValidationError) as refused:
            await _published(seam, monkeypatch)
        assert refused.value.extra == {"reason": "row_key_held"}
        assert (names[SHADOW][URI], names[NS].get(URI)) == (theirs, None)
        assert _mine(seam)["state"] == "open"
        return
    draft = _mine(seam)
    said, beside = await _published(seam, monkeypatch)
    after, mine = names[SHADOW][URI], names[NS][URI]
    _emptied(docs, seam, names)
    await _upsert()
    first, at_empty = await _published(seam, monkeypatch)
    assert _row(mine) == _row(names[NS][URI])
    assert said == first
    assert _counted(beside) == _counted(at_empty)
    if since == "written since":
        assert after == theirs
    else:
        assert after.superseded_at is not None and after.version > theirs.version
        assert ("store documents.insert_one", True) in beside  # its tombstone
    assert (draft["unserved_version"], draft["beside_version"]) == recorded


@pytest.mark.asyncio
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("marked", [False, True], ids=["unmarked", "mirror-marked"])
async def test_a_publish_reads_a_hidden_document_beside_it_apart_from_the_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, marked: bool
) -> None:
    """Fails when what the publish of a draft held beside another label's live document in
    the derived shadow, which its author was not served, logs, notes or learns reading
    that document under the claim (`writes._publish_under_claim`) reaches the request: a
    line with the request id, a `degraded` note or a memo of the request, none of which
    the same publish at an empty address leaves. The read runs as private work apart from
    the request, its line logged for the operator from no request, or dropped in a
    request a mirror leg marked, whose diagnostics withhold lines."""
    docs, seam, names, _ = await _world(monkeypatch, _upsert)
    names[SHADOW][URI] = _beside()
    _deciding(monkeypatch, seam)
    _noting_in_private(
        monkeypatch, documents_repo, "get_one", "beside read", lambda k: bool(k.get("own_write"))
    )
    await _upsert()
    decide = _decide(seam)
    hidden, over_hidden, _ = await _in_request(
        seam, lambda: drafts_app.handle_knowledge_draft_decide(decide), caplog, marked=marked
    )
    _emptied(docs, seam, names)
    await _upsert()
    decide = _decide(seam)
    none, at_empty, _ = await _in_request(
        seam, lambda: drafts_app.handle_knowledge_draft_decide(decide), caplog, marked=marked
    )
    assert hidden.answer[1] == none.answer[1]  # the memos the request filled
    assert over_hidden == at_empty
    assert (hidden.logs, hidden.notes) == (none.logs, none.notes)
    assert hidden.notes == []
    assert ("beside read's line" in hidden.apart) is not marked


@pytest.mark.asyncio
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("over", ["nothing", "served"])
async def test_a_draft_held_over_a_served_address_records_nothing(
    monkeypatch: pytest.MonkeyPatch, over: str
) -> None:
    """Fails when a draft held at an address that holds nothing, or over a document its
    author is served, records an address its author was not served: its publish would
    decide over a row stored there since as over none, or remove a document there."""
    _, seam, names, _ = await _world(monkeypatch, _upsert)
    if over == "served":
        names[NS][URI] = _hidden(removed=True, reach_removed=[])
    await _upsert()
    assert (_mine(seam)["unserved_version"], _mine(seam)["beside_version"]) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects and the publish's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_draft_held_over_a_hidden_head_publishes_over_a_row_deleted_since_as_stored(
    monkeypatch: pytest.MonkeyPatch, removed: bool, postgres: bool
) -> None:
    """Fails when the publish of a draft held over a document its author was not served
    decides over any deleted row at the address as over none: a document written and
    deleted there since the draft, whose tombstone an outdating missed, would lose its
    sticky columns to the published row. Only the deleted row the author's write left is
    decided over as none; the publish builds on a later one as stored, numbering past it,
    and stores the label its author's write computed, which keeps no removal of a deleted
    row, as that author's direct write over it would."""
    _, seam, names, _ = await _world(monkeypatch, _upsert, postgres=postgres)
    names[NS][URI] = _hidden(removed=removed)
    _deciding(monkeypatch, seam)
    await _upsert()
    left = names[NS][URI]
    since = {"version": left.version + 1, "revision": left.revision + 1, "doc_id": "d-since"}
    later = names[NS][URI] = left.model_copy(update=since)
    await _published(seam, monkeypatch)
    mine = names[NS][URI]
    assert _mine(seam)["unserved_version"] == left.version
    assert (mine.reach_removed, mine.revision) == ([], later.revision + 1)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects and the publish's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_draft_held_over_a_hidden_head_publishes_as_at_an_empty_address_once_its_writer_is_erased(
    monkeypatch: pytest.MonkeyPatch, removed: bool, postgres: bool
) -> None:
    """Fails when the publish of a draft held over a document its author was not served
    builds on an older version of that document, another writer's, which an erasure of
    the later writer left as the newest row at the address: the erasure took the rows the
    author's write met, the recorded one included, and the published row would take the
    older version's removal entries and sticky columns and build on its lineage. A deleted
    row no newer than the recorded one is decided over as none, and the publish equals
    the same publish at an empty address."""
    docs, seam, names, _ = await _world(monkeypatch, _upsert, postgres=postgres)
    hidden = names[NS][URI] = _hidden(removed=removed)
    _deciding(monkeypatch, seam)
    await _upsert()
    recorded = _mine(seam)["unserved_version"]
    # The later writer's versions erased: another writer's older version stays, superseded.
    earlier = {"version": 5, "revision": 1, "user_id": "earlier", "doc_id": "d-earlier"}
    older = names[NS][URI] = _hidden(removed=False, **earlier)
    said, over_hidden = await _published(seam, monkeypatch)
    mine = names[NS][URI]
    _emptied(docs, seam, names)
    await _upsert()
    first, at_empty = await _published(seam, monkeypatch)
    assert older.version < hidden.version == 10
    assert older.version < recorded
    assert _row(mine) == _row(names[NS][URI])
    assert mine.revision == older.revision + 1
    assert said == first
    assert _counted(over_hidden) == _counted(at_empty)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_retry_of_a_draft_keeps_its_record_whatever_the_hidden_rows_did_since(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when the author's retry of their open draft stores a new version of it because
    a row the author is not served changed since the draft's write: a new version of the
    document under the other name, or an erasure that took the deleted row the write left.
    The retry would send the dry run's reads and an insert, and move the draft's version
    and served `updated_at`, which the same retry at an address that holds nothing leaves
    as they are. Each retry stores nothing and answers and counts as at an empty address,
    and the draft keeps what its first write recorded."""
    docs, seam, names, _ = await _world(monkeypatch, _upsert, postgres=postgres)
    names[NS][URI] = _hidden(removed=True)
    theirs = names[SHADOW][URI] = _beside()
    await _upsert()
    draft, left = _mine(seam), names[NS][URI]
    names[SHADOW][URI] = theirs.model_copy(update={"version": theirs.version + 1})
    edited, after_edit = await _sent(seam, _upsert)
    del names[NS][URI]  # an erasure took the deleted row
    erased, after_erasure = await _sent(seam, _upsert)
    kept = _mine(seam)
    _emptied(docs, seam, names)
    await _upsert()
    fresh = _mine(seam)
    again, empty_again = await _sent(seam, _upsert)
    last, empty_last = await _sent(seam, _upsert)
    assert (draft["unserved_version"], draft["beside_version"]) == (left.version, theirs.version)
    assert kept == draft
    assert _mine(seam) == fresh
    assert [_answer(o, draft) for o in (edited, erased)] == [
        _answer(o, fresh) for o in (again, last)
    ]
    assert _counted(after_edit) == _counted(empty_again)
    assert _counted(after_erasure) == _counted(empty_last)


async def _theirs_served(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
    """The author's label scope, which also reads the shadow's documents of label set 7
    (`_beside`'s)."""
    return label_scope.LabelScope(targets=targets, shadows={SHADOW: (7,)}, unheld={NS: (REMOVAL,)})


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the publish's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_draft_beside_a_document_its_author_is_served_leaves_it(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a draft held at an address whose other name holds a live document its
    author is served records that document for its publish to remove: the publish would
    remove it unjudged, as private work. Only a race reaches this: the document reaches
    the write's read under its claim alone, since the read before it refuses a draft over
    such a document 403. The draft records none, and its publish leaves the document live
    beside its row."""
    _, seam, names, _ = await _world(monkeypatch, _upsert, postgres=postgres)
    monkeypatch.setattr(label_scope, "_loader", _theirs_served)
    theirs, prepare_text = _beside(), writes.prepare_text

    async def arrived(*a: Any, **k: Any) -> Any:
        names[SHADOW].setdefault(URI, theirs)
        return await prepare_text(*a, **k)

    _deciding(monkeypatch, seam)
    with monkeypatch.context() as racing:
        racing.setattr(writes, "prepare_text", arrived)
        out = await _upsert()
    assert out.outcome == "draft"
    assert (_mine(seam)["unserved_version"], _mine(seam)["beside_version"]) == (0, 0)
    await _published(seam, monkeypatch)
    assert names[SHADOW][URI] == theirs
    assert names[NS][URI].superseded_at is None


_HELD_NOTHING = SimpleNamespace(covers=lambda names, uri: False)
_HELD_ALL = SimpleNamespace(covers=lambda names, uri: True)


def _holds(monkeypatch: pytest.MonkeyPatch, seam: _Seam, *answers: Any) -> None:
    """Each read of the target's holds answers the next of `answers`, the last one every
    read after: a held set, or an error it raises. Each counts at the seam."""
    left = list(answers)

    async def held_set(org: str, namespace: str) -> Any:
        answer = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    counted = _counted_as(seam, "legal_holds.held_set", lambda _a, _k: True, held_set)
    monkeypatch.setattr(legal_holds, "held_set", counted)


async def _refused(seam: _Seam, monkeypatch: pytest.MonkeyPatch) -> tuple[Exception, Sent]:
    """The person's publish of the author's draft, which is refused: the refusal and the
    statements it sent."""
    start = len(seam.sent)
    with pytest.raises((ValidationError, HoldsUnreadableError)) as refused:
        await _published(seam, monkeypatch)
    return refused.value, seam.sent[start:]


# What a read of the target's holds answers at each read of a publish: the one before
# its claim (`writes.prepare_text`), then the one under it (`writes._holds_under_claim`).
_READS = {
    "before the claim": (_HELD_ALL,),
    "under the claim": (_HELD_NOTHING, _HELD_ALL),
}


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
@pytest.mark.parametrize("when", list(_READS))
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_hold_on_the_hidden_row_refuses_the_publish_with_no_row_stored(
    monkeypatch: pytest.MonkeyPatch, removed: bool, when: str, postgres: bool
) -> None:
    """Fails when a hold placed on a source tag of the deleted row the author's write left
    over a document its author was not served, which the published row drops, lets the
    publish land: the hold covers the document as stored, whoever reads it. The publish is
    refused 422 `row_key_held`, which names no hold, before its claim or under it, with
    no row stored and the draft left open."""
    _, seam, names, _ = await _world(monkeypatch, _upsert, postgres=postgres)
    names[NS][URI] = _hidden(removed=removed, tags=["source:audit"])
    _deciding(monkeypatch, seam)
    await _upsert()
    left = names[NS][URI]
    _holds(monkeypatch, seam, *_READS[when])
    refused, _ = await _refused(seam, monkeypatch)
    assert isinstance(refused, ValidationError)
    assert refused.extra == {"reason": "row_key_held"}
    assert (left.tags, names[NS][URI]) == (["source:audit"], left)
    assert _mine(seam)["state"] == "open"


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the removal's delete effects and the publish's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
@pytest.mark.parametrize("when", list(_READS))
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_holds_that_cannot_be_read_refuse_every_publish_alike(
    monkeypatch: pytest.MonkeyPatch, removed: bool, when: str, postgres: bool
) -> None:
    """Fails when only the publish of a draft held over a document its author was not
    served reads the target's holds, before its claim or under it: holds that cannot be
    read would refuse that publish 503 HOLDS_UNREADABLE while the same publish at an
    address that holds nothing lands, telling the hidden document apart. Every publish
    reads them, as a labelled write does, and is refused alike, with the same counted
    statements and no row stored."""
    docs, seam, names, _ = await _world(monkeypatch, _upsert, postgres=postgres)
    names[NS][URI] = _hidden(removed=removed)
    _deciding(monkeypatch, seam)
    await _upsert()
    left = names[NS][URI]
    unreadable = [
        HoldsUnreadable("the holds did not answer") if h is _HELD_ALL else h for h in _READS[when]
    ]
    _holds(monkeypatch, seam, *unreadable)
    over_hidden, sent = await _refused(seam, monkeypatch)
    after = names[NS][URI]
    _emptied(docs, seam, names)
    _holds(monkeypatch, seam, _HELD_NOTHING)
    await _upsert()
    _holds(monkeypatch, seam, *unreadable)
    at_empty, empty = await _refused(seam, monkeypatch)
    assert isinstance(over_hidden, HoldsUnreadableError)
    assert isinstance(at_empty, HoldsUnreadableError)
    assert (str(over_hidden), over_hidden.extra) == (str(at_empty), at_empty.extra)
    assert _counted(sent) == _counted(empty)
    assert (after, names[NS].get(URI)) == (left, None)
