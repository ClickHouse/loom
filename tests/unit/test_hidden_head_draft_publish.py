"""The publish of a draft that its author's write held over an address whose documents the
author was not served (a target document under a removal the author does not hold, or
another label's document in the derived shadow) lands as the publish of the same draft at
an address that holds nothing. The publish reads no label scope: it decides over the
address from what the author's write recorded on the draft (`over_unserved`,
`beside_version`), so whoever publishes it does alike. The row at the address that the
author was not served is decided over as none, so the published row takes none of its
label or sticky columns and anchors over none of its parse record; the document under
the other name that the author's write would have removed with its row goes before the
row lands, as private work. The answer and the statements the publish counts are those of
the same publish at an empty address.

The seam, the documents in memory and the counting are `test_hidden_head_write_work`'s,
and the draft writes `test_hidden_head_draft_work`'s.

A defect these fail on: a published row that carries the hidden document's removal
entries, so its own author is not served it, or builds on that document's parse record;
a publish that leaves the hidden document under the other name live beside its row, or
removes a version stored there since the draft was written; and a publish whose counted
statements tell that the address held a hidden document."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import label_scope
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import ValidationError
from server.knowledge.api.models_drafts import KnowledgeDraftDecideInput
from server.knowledge.app import document_rules, field_masking, legal_holds
from server.knowledge.app import drafts as drafts_app
from server.knowledge.store.documents import DocumentRow
from server.memory.app import provenance
from server.observability import audit
from tests.unit.test_hidden_head_draft_work import (
    URI,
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


async def _published(
    seam: _Seam, monkeypatch: pytest.MonkeyPatch, *, served: bool = False
) -> tuple[dict[str, Any], Sent]:
    """The person's publish of the draft the author's write just stored, under the
    author's label scope or, `served`, one that holds `REMOVAL`: its answer without the
    draft's id and times, and the statements it sent."""
    mine = _mine(seam)
    decide = KnowledgeDraftDecideInput(
        org=ORG,
        namespace=NS,
        source_uri=URI,
        draft_id=str(mine["draft_id"]),
        decision="publish",
        approved_sha256=mine["content_sha256"],
    )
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
async def test_a_draft_held_over_a_hidden_head_publishes_as_at_an_empty_address(
    monkeypatch: pytest.MonkeyPatch, removed: bool, served: bool
) -> None:
    """Fails when the publish of a draft held over a document its author was not served,
    removed by the draft's write or deleted before, builds on that document's tombstone:
    the published row takes its removal entries, so the draft's own author is not served
    it, and the publish anchors over its parse record. The row and the answer equal those
    of the same publish at an empty address, whether or not the person who publishes is
    served the hidden document, its revision numbered past the hidden one's, and the
    publish counts the same statements."""
    docs, seam, names, switch = await _world(monkeypatch, _upsert)
    live = await _their_state(seam, names, switch)
    gone = {} if removed else {"version": live.version + 1, "superseded_at": naive_utc_now_ms()}
    names[NS][URI] = live.model_copy(update={"reach_removed": [REMOVAL], **gone})
    _deciding(monkeypatch, seam)
    await _upsert()
    tombstone = names[NS][URI]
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
    assert (draft["over_unserved"], draft["beside_version"]) == recorded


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
    assert (_mine(seam)["over_unserved"], _mine(seam)["beside_version"]) == (0, 0)
