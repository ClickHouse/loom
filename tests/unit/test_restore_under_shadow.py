"""knowledge.restore judges an address under the target and its derived shadow, as a read
of a document's address does (`documents.label_split`): the live rows under either name,
else the newest deleted one, then the request's label scope of the target. A document a
labelled write stored in the shadow is restored there when the caller may read it. A
deleted row is never written back while a live document stands under the other name, and
a judged row the caller may not read answers as an empty address does."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from server.core import label_scope
from server.core.errors import PreconditionFailedError
from server.core.label_scope import LabelScope
from server.knowledge.app import restore
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.sources import MIRRORED_ACCESS, NAMESPACE_ACCESS
from server.knowledge.store.documents import DocumentRow
from tests.unit.test_knowledge_restore import (
    _AT,
    _COPY,
    _NOW,
    _WRITTEN,
    _copy,
    _doc,
    _registered,
    _restore,
    _World,
)

SHADOW = "team~derived"
SET = 5
# A scope that reads the shadow's label set, and the plain filter of the target, which
# reads none of it.
READS_SET = LabelScope(targets=("team",), shadows={SHADOW: (SET,)})
LEAVES_SET_OUT = LabelScope(targets=("team",))
# A privacy record of an earlier document at the address: an empty address answers
# `purged` with its doc_id.
EARLIER_PURGE = Removal(
    removal_id="r0",
    kind="privacy",
    cause="retention",
    state="purged",
    source_name="",
    item_type="",
    item_time=None,
    hold_ids=(),
    pass_id="p0",
    source_uri="doc://a",
    doc_id="00000000-0000-0000-0000-00000000000a",
    changed_at=_NOW - timedelta(days=30),
)


def _labelled(**over: Any) -> DocumentRow:
    """The document a labelled write stored in the shadow, deleted at `_AT` unless `over`
    says otherwise: newer than the tombstone that write left under the target."""
    fields: dict[str, Any] = {
        "namespace": SHADOW,
        "doc_id": "d9",
        "version": 9,
        "revision": 4,
        "label_set_id": SET,
        **over,
    }
    return _doc(**fields)


def _left_behind() -> DocumentRow:
    """The tombstone a labelled write over the target's document left there: unlabelled,
    deleted when the write landed, and older than the shadow's row."""
    return _doc(version=8, superseded_at=_WRITTEN + timedelta(hours=1))


def _scope(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> list[tuple[str, ...]]:
    asked: list[tuple[str, ...]] = []

    async def scope_of(_org: str, names: Any) -> LabelScope:
        asked.append(tuple(names))
        return scope

    monkeypatch.setattr(label_scope, "scope", scope_of)
    return asked


def _watch_writes(monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], list[bool]]:
    """The namespaces the erasure ledger is read for, and whether the admission each live
    insert takes names its row (`DocumentAdmission.admits`), as the store requires."""
    ledger, admitted = [], []
    reaching, insert = restore.ledger_reads.unfinished_reaching, restore.documents_repo.insert_one

    async def unfinished_reaching(org: str, namespace: str, *a: Any) -> Any:
        ledger.append(namespace)
        return await reaching(org, namespace, *a)

    async def insert_one(row: dict[str, Any], *, admission: Any, over: int) -> None:
        admitted.append(admission.admits(row))
        await insert(row, admission=admission, over=over)

    monkeypatch.setattr(restore.ledger_reads, "unfinished_reaching", unfinished_reaching)
    monkeypatch.setattr(restore.documents_repo, "insert_one", insert_one)
    return ledger, admitted


@pytest.mark.parametrize("target", ["nothing", "the tombstone its write left"])
def test_a_document_deleted_under_its_shadow_comes_back_there(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """Fails when restore reads the target alone: a document deleted in the shadow answers
    `not_found`, or the older tombstone the labelled write left under the target is
    restored in its place. Restored, the row goes back under the shadow with its label,
    the record is filed there with the label, the target's required suites admit it, and
    the erasure ledger is read for the target, whose erasure reaches the shadow too."""
    w = _World(monkeypatch, None if target == "nothing" else _left_behind())
    w.shadow_reads = [_labelled()]
    asked = _scope(monkeypatch, READS_SET)
    ledger, admitted = _watch_writes(monkeypatch)
    out = _restore()
    assert asked == [("team",)]
    assert (out.restored, out.doc_id, out.revision) == (True, "d9", 4)
    (row,) = w.inserted
    assert (row["namespace"], row["doc_id"], row["superseded_at"]) == (SHADOW, "d9", None)
    assert (row["label_set_id"], row["version"] > 9, w.over) == (SET, True, [9])
    assert admitted == [True]
    assert ledger and set(ledger) == {"team"}
    (record,) = w.records
    assert (record["namespace"], record["revision"]) == (SHADOW, 4)
    assert [(e["namespace"], e["label_set_id"]) for e in record["row_labels"]] == [(SHADOW, SET)]
    assert w.unretired == [([41], _AT)] and w.notes == []


@pytest.mark.parametrize("records", ["no record", "another document's record"])
@pytest.mark.parametrize("scope", [READS_SET, LEAVES_SET_OUT], ids=["reads", "hidden"])
def test_a_tombstone_beside_a_live_shadow_document_is_never_restored(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope, records: str
) -> None:
    """Fails when restore writes back the unlabelled tombstone a labelled write left under
    the target while that write's document is live in the shadow: the address would hold
    two live documents. A caller who reads the shadow's document is answered `live` with
    it; one who does not is answered as an empty address, with the same audit row, the
    address's privacy record answering `purged` alike."""
    _scope(monkeypatch, scope)
    empty = _World(monkeypatch, None)
    empty.removal_reads = [[EARLIER_PURGE] if records != "no record" else []]
    nothing = _restore()
    w = _World(monkeypatch, _left_behind())
    w.shadow_reads = [_labelled(superseded_at=None)]
    w.removal_reads = empty.removal_reads
    out = _restore()
    assert (w.inserted, w.unretired, w.records) == ([], [], [])
    if scope is READS_SET:
        assert (out.restored, out.reason, out.doc_id, out.revision) == (False, "live", "d9", 4)
    else:
        assert out == nothing and w.notes == empty.notes
        assert out.reason == ("not_found" if records == "no record" else "purged")


def test_a_newer_tombstone_the_caller_cannot_read_hides_an_older_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when restore judges the address by the rows its caller reads rather than by
    its newest row: the tombstone the labelled write left under the target is older than
    the shadow's deleted document, which the caller may not read, so the address answers as
    an empty one and the older version is not brought back over that document's delete."""
    _scope(monkeypatch, LEAVES_SET_OUT)
    empty = _World(monkeypatch, None)
    nothing = _restore()
    w = _World(monkeypatch, _left_behind())
    w.shadow_reads = [_labelled()]
    out = _restore()
    assert (out, w.notes, out.reason) == (nothing, empty.notes, "not_found")
    assert (w.inserted, w.unretired, w.records) == ([], [], [])


def test_a_document_stored_under_the_other_name_since_the_first_read_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the re-read under the claim reads the target alone: a document a
    labelled write stored in the shadow after the first read, which the caller may not
    read, would have the target's tombstone written back beside it. It answers as a row
    gone since the first read: refused, nothing recorded or written."""
    _scope(monkeypatch, LEAVES_SET_OUT)
    w = _World(monkeypatch, _doc())
    w.shadow_reads = [None, _labelled(superseded_at=None)]
    with pytest.raises(PreconditionFailedError):
        _restore()
    assert (w.inserted, w.unretired, w.records) == ([], [], [])


@pytest.mark.parametrize(
    ("access", "restored"), [(MIRRORED_ACCESS, False), (NAMESPACE_ACCESS, True)]
)
def test_a_shadow_copy_of_a_source_that_keeps_its_copies_in_the_mirror_is_not_restored(
    monkeypatch: pytest.MonkeyPatch, access: str, restored: bool
) -> None:
    """Fails when a copy the sync stored in the shadow is judged against the sources and
    the records of the shadow's own name, which register and file none: the copy of a
    source of the target that now keeps its copies in the namespace's mirror would be
    restored. The target's registration decides, as for a copy stored there."""
    _scope(monkeypatch, READS_SET)
    w = _World(monkeypatch, None)
    w.shadow_reads = [_copy(namespace=SHADOW, label_set_id=SET)]
    _registered(monkeypatch, access)
    out = _restore(source_uri=_COPY)
    assert (out.restored, out.reason) == (restored, "" if restored else "not_restorable")
    if not restored:
        assert (w.unretired, w.inserted, w.records) == ([], [], [])
