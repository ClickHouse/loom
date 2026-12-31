"""knowledge.restore judges an address under the target and its derived shadow, as a read
of a document's address does (`documents.label_split`): the live rows under either name,
else the newest deleted one, then the request's label scope of the target. A document a
labelled write stored in the shadow is restored there when the caller may read it, and its
record is filed under the target with the label. A deleted row is never written back while
a live document stands under the other name, except beside a person's kept version the
caller is not served, and a judged row the caller may not read answers as an empty address
does."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

import pytest

from server.core import audit_label, label_scope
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
    _retired,
    _World,
)

SHADOW = "team~derived"
SET = 5
# A scope that reads the shadow's label set, and the plain filter of the target, which
# reads none of it.
READS_SET = LabelScope(targets=("team",), shadows={SHADOW: (SET,)})
LEAVES_SET_OUT = LabelScope(targets=("team",))
# A person's kept entry: a row whose label holds it is that person's own version.
KEPT = "user:pat@acme.example#kept"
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


def _removal(doc_id: str) -> Removal:
    """The privacy record an erasure wrote of the document `doc_id`, its purge still to
    run."""
    return Removal(
        removal_id="r9",
        kind="privacy",
        cause="erasure",
        state="removed",
        source_name="",
        item_type="",
        item_time=None,
        hold_ids=(),
        pass_id="p9",
        source_uri="doc://a",
        doc_id=doc_id,
        changed_at=_NOW - timedelta(hours=2),
    )


def _records_by_name(monkeypatch: pytest.MonkeyPatch, filed: dict[str, list[Removal]]) -> list[str]:
    """The address's removed and purged records, by the name each is filed under. Answers
    the names read."""
    read: list[str] = []

    async def removed_records_of(_org: str, namespace: str, uris: list[str]) -> Any:
        read.append(namespace)
        records = filed.get(namespace, [])
        return {uris[0]: records} if records else {}

    monkeypatch.setattr(restore.document_removals, "removed_records_of", removed_records_of)
    return read


def _filed_under(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The namespace each restore record is filed under."""
    names: list[str] = []
    emit = restore.audit.emit_strict

    async def emit_strict(event_type: str, *a: Any, namespace: str, **k: Any) -> None:
        names.append(namespace)
        await emit(event_type, *a, namespace=namespace, **k)

    monkeypatch.setattr(restore.audit, "emit_strict", emit_strict)
    return names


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
    the record is filed under the target and names the shadow in its label alone, the
    target's required suites admit it, and the erasure ledger is read for the target,
    whose erasure reaches the shadow too."""
    w = _World(monkeypatch, None if target == "nothing" else _left_behind())
    w.shadow_reads = [_labelled()]
    asked = _scope(monkeypatch, READS_SET)
    ledger, admitted = _watch_writes(monkeypatch)
    filed = _filed_under(monkeypatch)
    out = _restore()
    assert asked == [("team",)]
    assert (out.restored, out.doc_id, out.revision) == (True, "d9", 4)
    (row,) = w.inserted
    assert (row["namespace"], row["doc_id"], row["superseded_at"]) == (SHADOW, "d9", None)
    assert (row["label_set_id"], row["version"] > 9, w.over) == (SET, True, [9])
    assert admitted == [True]
    assert ledger and set(ledger) == {"team"}
    (record,) = w.records
    assert (filed, record["namespace"], record["revision"]) == (["team"], "team", 4)
    assert [(e["namespace"], e["label_set_id"]) for e in record["row_labels"]] == [(SHADOW, SET)]
    assert SHADOW not in {v for k, v in record.items() if k != "row_labels"}
    assert w.unretired == [([41], _AT)] and w.notes == []


def test_a_shadow_restore_record_is_listed_to_the_readers_of_its_label_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the record of a document restored in the shadow is filed under the
    shadow, where no reader of the namespace's audit rows lists it, or under the target
    without the document's label, which would list it to every reader of the namespace:
    stored as the audit log stores it, a reader of the label is served it and a reader
    whose scope leaves the label out is not."""
    w = _World(monkeypatch, None)
    w.shadow_reads = [_labelled()]
    _scope(monkeypatch, READS_SET)
    filed = _filed_under(monkeypatch)
    assert _restore().restored
    (record,) = w.records
    stored = json.dumps(audit_label.stored_subject("acme", filed[0], record))
    shown = {}
    for name, reader in (("reads", READS_SET), ("leaves out", LEAVES_SET_OUT)):
        _scope(monkeypatch, reader)
        (shown[name],) = asyncio.run(audit_label.served("acme", [stored]))
    assert (filed, shown) == (["team"], {"reads": True, "leaves out": False})


@pytest.mark.parametrize("kept", ["none", "live beside it", "deleted after it"])
def test_a_shared_document_is_restored_beside_a_kept_version_its_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch, kept: str
) -> None:
    """Fails when another person's kept version in the shadow, live or deleted after the
    shared document, keeps a caller who is not on its kept side from undoing a delete of
    the shared document under the target, or changes what that caller is answered: the
    shared document comes back under the target, beside a live kept version, as it does
    at an address with no kept version."""
    _scope(monkeypatch, LEAVES_SET_OUT)
    w = _World(monkeypatch, _doc())
    if kept != "none":
        deleted = _AT + timedelta(hours=1) if kept == "deleted after it" else None
        w.shadow_reads = [_labelled(superseded_at=deleted, input_namespaces=[KEPT])]
    filed = _filed_under(monkeypatch)
    out = _restore()
    assert (out.restored, out.reason, out.doc_id, out.revision) == (True, "", "d1", 3)
    (row,) = w.inserted
    assert (row["namespace"], row["doc_id"], row["superseded_at"], w.over) == (
        "team",
        "d1",
        None,
        [7],
    )
    (record,) = w.records
    assert (filed, record["namespace"], record["row_labels"]) == (["team"], "team", [])
    assert w.unretired == [([41], _AT)] and w.notes == []


@pytest.mark.parametrize("kept_version", [5, 9], ids=["older than the shared", "newer"])
def test_the_kept_side_is_answered_live_with_its_kept_version(
    monkeypatch: pytest.MonkeyPatch, kept_version: int
) -> None:
    """Fails when a caller served the kept version, live in the shadow, has the shared
    document restored beside it, even one newer than the kept version that the caller
    deleted itself: once the shared document is deleted the caller is served its kept
    version, as `knowledge.get` serves it, so the address is live for it. It is answered
    `live` with that version, and nothing is written."""
    _scope(monkeypatch, READS_SET)
    w = _World(monkeypatch, _doc())
    w.shadow_reads = [_labelled(superseded_at=None, input_namespaces=[KEPT], version=kept_version)]
    out = _restore()
    assert (out.restored, out.reason, out.doc_id, out.revision) == (False, "live", "d9", 4)
    assert (w.inserted, w.unretired, w.records) == ([], [], [])


@pytest.mark.parametrize("scope", [READS_SET, LEAVES_SET_OUT], ids=["reads", "hidden"])
def test_after_a_rollback_one_delete_of_both_names_restores_only_the_newer_document(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope
) -> None:
    """Fails when, after a rollback left a live document under each name and one delete
    removed both, restore judges the address by the rows its caller reads: the shadow's
    tombstone is the newer row, so a reader of its label has the shadow's document
    restored there, and a caller whose scope leaves the label out is answered as an empty
    address, the target's older document not brought back."""
    _scope(monkeypatch, scope)
    empty = _World(monkeypatch, None)
    nothing = _restore()
    w = _World(monkeypatch, _doc(version=8))
    w.shadow_reads = [_labelled()]
    out = _restore()
    if scope is READS_SET:
        assert (out.restored, out.doc_id, out.revision) == (True, "d9", 4)
        (row,) = w.inserted
        assert (row["namespace"], row["doc_id"], w.over) == (SHADOW, "d9", [9])
    else:
        assert (out, w.notes, out.reason) == (nothing, empty.notes, "not_found")
        assert (w.inserted, w.unretired, w.records) == ([], [], [])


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


@pytest.mark.parametrize("stored", ["team", SHADOW])
def test_a_document_removed_for_privacy_answers_purged_under_either_name(
    monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """Fails when a document an erasure removed for privacy, its purge still to run, is
    restored because its record is read under the target alone: an erasure of a derived
    document stored in the shadow files the record there. Stored under either name, the
    document answers `purged` with the record's cause and doc_id, and nothing is recorded
    or written."""
    _scope(monkeypatch, READS_SET)
    doc = _labelled() if stored == SHADOW else _doc()
    w = _World(monkeypatch, None if stored == SHADOW else doc)
    if stored == SHADOW:
        w.shadow_reads = [doc]
    read = _records_by_name(monkeypatch, {stored: [_removal(doc.doc_id)]})
    out = _restore()
    assert (out.restored, out.reason, out.purge_cause, out.doc_id) == (
        False,
        "purged",
        "erasure",
        doc.doc_id,
    )
    assert (w.inserted, w.unretired, w.records) == ([], [], [])
    assert set(read) == {stored, "team"}


def test_a_hidden_shadow_document_s_privacy_record_is_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the privacy record filed under the shadow is read for a caller the
    shadow document's label leaves out, whose answer would then name that document: it
    answers as an empty address does, from the target's records alone."""
    _scope(monkeypatch, LEAVES_SET_OUT)
    empty = _World(monkeypatch, None)
    _records_by_name(monkeypatch, {})
    nothing = _restore()
    w = _World(monkeypatch, None)
    w.shadow_reads = [_labelled()]
    read = _records_by_name(monkeypatch, {SHADOW: [_removal("d9")]})
    out = _restore()
    assert (out, w.notes, out.reason, read) == (nothing, empty.notes, "not_found", ["team"])


@pytest.mark.parametrize("filed", ["team", SHADOW])
def test_a_shadow_copy_a_switch_retired_stays_retired_under_either_name(
    monkeypatch: pytest.MonkeyPatch, filed: str
) -> None:
    """Fails when the copy of a source no registration names any more, stored in the
    shadow, is restored although a switch to `mirrored` retired it, its retirement read
    under one name alone: a source files the retirement under its home, the target, and
    a record filed under the shadow counts too."""
    _scope(monkeypatch, READS_SET)
    w = _World(monkeypatch, None)
    w.shadow_reads = [_copy(namespace=SHADOW, label_set_id=SET)]
    _registered(monkeypatch, None)
    _records_by_name(monkeypatch, {filed: [_retired("scope_change")]})
    out = _restore(source_uri=_COPY)
    assert (out.restored, out.reason) == (False, "not_restorable")
    assert (w.unretired, w.inserted, w.records) == ([], [], [])
