"""decision.review's correct, reject and the withdraw that reopens
(`server.memory.app.decision_review`): a correction writes the reviewer's version and
confirms it; a mark records who made it, rejects the decision at the content it marked
and refuses its edges; the rejecter's or a namespace admin's withdraw reopens it. Each
write the records ask for is finished by a retry, and an edge carrying a privacy cause
is never rewritten."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import fail_closed
from server.core import label_scope, naming, request_work
from server.core.errors import (
    AuthInsufficientError,
    DerivedFromMirrorError,
    NotFoundError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.core.pg_lease import PublicationPending
from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.memory.api.models_decision import CorrectFields
from server.memory.app import decision, labels
from server.memory.app import decision_review as dr
from server.memory.app.decision import WrittenDecision
from server.memory.domain.lineage import LineageEdge
from server.memory.domain.review_copy import CHANGED, ERROR_COPY
from server.memory.domain.review_state import reject_reason_text, standing_reject
from server.memory.store import MemoryRow
from server.memory.store import decision_reviews as store
from server.memory.store.records import DecisionRecord, WriterRecord
from server.observability import degradations
from server.operations.base import Role
from tests.unit.test_decision_review import MID, SHA, T0, _decision
from tests.unit.test_decision_review_op import ANA, BEN, CARL, _as, _edge, _Op, _review
from tests.unit.test_decision_review_op import op as op  # the fixture

RECORD = {
    "category": "infra",
    "scenario": "Session cache",
    "outcome": "Drop the Redis session cache",
    "reasoning": "One cache is enough",
    "alternatives": ["Keep both"],
    "run_id": "-",
}


class _Marks:
    """The writes a correction, a mark and a reopen make, over `_Op`'s head: the version a
    correction writes, the status writes and the edge writes, each able to fail once."""

    def __init__(self, op: _Op, monkeypatch: pytest.MonkeyPatch) -> None:
        self.op = op
        self.admins: set[str] = {CARL}
        self.unread: set[Role] = set()  # the grants whose read fails
        self.edges: list[LineageEdge] = [_edge()]
        self.edge_writes: list[tuple[str, list[str]]] = []
        self.status_writes: list[str] = []
        self.rewrites: list[dict[str, Any]] = []
        self.fail_edges: list[Exception] = []
        self.fail_status: list[Exception] = []
        # Under Postgres, the PublicationPending of a correction's row, committed.
        self.pending: PublicationPending | None = None
        marks = self

        async def row_reach(org: str, ns: str, role: Any) -> bool | None:
            assert not naming.is_shadow(ns), ns  # a grant names no derived shadow
            actor = dr.trust.fold_principal(dr.deciding_actor())
            if role in marks.unread:
                return None
            if role is Role.ADMIN:
                return actor in marks.admins
            return actor in op.writers

        async def edges_of_decisions(org: str, keys: Any) -> dict[Any, list[LineageEdge]]:
            # Stored under the namespace's key, whichever name holds the decision's row.
            assert not any(naming.is_shadow(k[0]) for k in keys), keys
            return {keys[0]: list(marks.edges)}

        async def set_edge_state(edges: Any, *, state: str, **kw: Any) -> int:
            marks.edge_writes.append((state, [e.source_uri for e in edges]))
            if marks.fail_edges:
                raise marks.fail_edges.pop(0)
            moved = {e.source_uri for e in edges}
            marks.edges = [
                replace(e, state=state, cause="") if e.source_uri in moved else e
                for e in marks.edges
            ]
            return len(edges)

        def status(head: MemoryRow, value: str, reason: str) -> None:
            marks.status_writes.append(value)
            if marks.fail_status:
                raise marks.fail_status.pop(0)
            op.world.heads[MID] = head.model_copy(
                update={
                    "status": value,
                    "rejection_reason": reason,
                    "version": int(head.version) + 1,
                    "updated_at": op.clock,
                }
            )

        async def reject_by_identity(org, ns, agent, user_id, key, reason, *, skip=None, **kw):
            head = op.world.heads.get(MID)
            assert head is None or ns == head.namespace, ns  # where the row is stored
            if head is None or (skip is not None and skip(head)):
                return []
            dr.assert_unlocked(head, "delete", op="memory.reject")
            status(head, "rejected", reason)
            return [head]

        async def reopen_by_id(org: str, ns: str, mid: str, **kw: Any) -> bool:
            head = op.world.heads.get(mid)
            assert head is None or ns == head.namespace, ns  # where the row is stored
            if head is None or head.status != "rejected":
                return False
            status(head, "active", "")
            return True

        async def active_records(
            org: str, ns: str, keys: list[str], **kw: Any
        ) -> list[DecisionRecord]:
            head = op.head
            identity = (head.agent, head.user_id, head.session_id)
            return [
                DecisionRecord(
                    head.memory_key, json.dumps(RECORD), T0, False, "rec-1", identity, version=10
                )
            ]

        async def live_writer_record(org: str, ns: str, key: str, **kw: Any) -> WriterRecord:
            head = op.head
            return WriterRecord(
                head.agent,
                head.user_id,
                head.session_id,
                json.dumps(RECORD),
                T0 - timedelta(days=2),
                "derived",
                "rec-1",
                10,
            )

        async def rewrite_decision(
            row, writer, payload, *, tags, if_match_sha256, reviewed_head, valid_at, own_class
        ):
            head = op.head
            assert row.memory_id == head.memory_id
            assert reviewed_head is None  # this caller checked the statement alone
            assert valid_at is None  # a correction keeps when the decision took effect
            assert own_class is None  # and adds no source's text
            if served_content_sha256(head.value) != if_match_sha256:
                raise HTTPException(409, detail={"code": "PRECONDITION_FAILED"})
            marks.rewrites.append({"payload": payload, "tags": tags, "sha": if_match_sha256})
            op.world.heads[MID] = head.model_copy(
                update={
                    "value": f"Decided {payload['outcome']}.",
                    "actor": dr.trust.fold_principal(dr.deciding_actor()),
                    "version": int(head.version) + 1,
                    "updated_at": op.clock,
                }
            )
            return WrittenDecision(
                "rec-2", op.world.heads[MID].model_dump(), payload, marks.pending
            )

        monkeypatch.setattr(dr, "row_reach", row_reach)
        monkeypatch.setattr(dr.decision_sources, "edges_of_decisions", edges_of_decisions)
        monkeypatch.setattr(dr.decision_sources, "set_edge_state", set_edge_state)
        monkeypatch.setattr(dr, "reject_by_identity", reject_by_identity)
        monkeypatch.setattr(dr, "reopen_by_id", reopen_by_id)
        monkeypatch.setattr(dr, "live_writer_record", live_writer_record)
        monkeypatch.setattr(dr, "active_decision_records", active_records)
        monkeypatch.setattr(dr, "rewrite_decision", rewrite_decision)

    def states(self) -> dict[str, tuple[str, str]]:
        return {e.source_uri: (e.state, e.cause) for e in self.edges}


@pytest.fixture
def m(op: _Op, monkeypatch: pytest.MonkeyPatch) -> _Marks:
    return _Marks(op, monkeypatch)


def edge(state: str, uri: str, cause: str = "") -> LineageEdge:
    return replace(_edge(), state=state, source_uri=uri, cause=cause)


async def _mark(actor: str = BEN, *, sha: str = SHA, reason: str = "Not decided here") -> Any:
    return await _review(actor, "reject", if_match_sha256=sha, reason=reason)


async def _correct(actor: str = BEN, *, sha: str = SHA, **fields: Any) -> Any:
    return await _review(actor, "correct", if_match_sha256=sha, fields=CorrectFields(**fields))


# correct


async def test_a_correction_writes_the_reviewers_version_and_confirms_it(m: _Marks) -> None:
    out = await _correct(outcome="Keep the in-process cache at 80 MB")
    ((write,),) = [m.rewrites]
    assert write["sha"] == SHA
    assert write["payload"]["outcome"] == "Keep the in-process cache at 80 MB"
    assert write["payload"]["reasoning"] == RECORD["reasoning"]
    head = m.op.head
    assert (head.memory_id, head.memory_key, head.actor) == (
        _decision().memory_id,
        "decision:redis",
        BEN,
    )
    (record,) = m.op.world.records
    assert (record.action, record.fields, record.sha256_before) == ("correct", ("outcome",), SHA)
    assert record.sha256_after == served_content_sha256(head.value) != SHA
    assert out.confirmation.state == "corrected" and out.content_sha256 == record.sha256_after


async def test_a_correction_of_a_mined_decision_sends_its_lineage_links(
    m: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reviewer's correction of a mined decision leaves its new version's
    `supersedes` link to the decision's next lineage event, or sends the set before it
    releases the review lease the send takes."""
    sent: list[tuple[str, str, str, str]] = []

    async def assert_set(org: str, ns: str, key: str, **kw: Any) -> bool:
        sent.append((org, ns, key, m.op.world.leases[-1]))
        return True

    monkeypatch.setattr(dr.decision_lineage_links, "assert_set", assert_set)
    await _correct(outcome="Keep the in-process cache at 80 MB")
    assert sent == [("o", "ns", "decision:redis", f"release decision_review:o:{MID}")]


async def test_a_correction_whose_row_is_pending_converges_and_answers_pending(
    m: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a correction whose row's publication is pending answers before its
    `correct` record is in and its new head converged, or answers anything else."""
    converged: list[tuple[int, list[str]]] = []
    converge = dr.converge

    async def recorded(head: MemoryRow, records: Any, edges: Any, **kw: Any) -> Any:
        converged.append((int(head.version), [r.action for r in records]))
        return await converge(head, records, edges, **kw)

    monkeypatch.setattr(dr, "converge", recorded)
    m.pending = PublicationPending()
    with pytest.raises(PublicationPending):
        await _correct(outcome="Keep the in-process cache at 80 MB")
    assert len(m.rewrites) == 1
    (record,) = m.op.world.records
    assert record.action == "correct"
    assert record.sha256_after == served_content_sha256(m.op.head.value) != SHA
    assert converged == [(int(m.op.head.version), ["correct"])]


@pytest.mark.parametrize(
    "refusal",
    [
        # Its writer's record read, or the write's check before the row, finds none.
        lambda row: decision._no_active_decision(row.org, row.namespace, row.memory_key),
        # memory.set's fence, or a row found gone once its record was written.
        lambda row: HTTPException(409, detail={"code": "PRECONDITION_FAILED", "message": "gone"}),
        # The write's check finds another writer's record, written since the delete.
        lambda row: decision._decision_changed(),
    ],
    ids=["retired", "fenced", "changed"],
)
async def test_a_correction_whose_row_was_deleted_answers_as_a_missing_decision(
    m: _Marks, monkeypatch: pytest.MonkeyPatch, refusal: Any
) -> None:
    """Fails when a correction whose row was deleted, wherever the delete lands in its
    write, answers anything but the review's 404 for a decision that is not there, or
    writes its `correct` record: one cause, one answer."""

    async def deleted(row: Any, writer: Any, payload: Any, **kw: Any) -> Any:
        m.op.world.heads.pop(MID)
        raise refusal(row)

    monkeypatch.setattr(dr, "rewrite_decision", deleted)
    with pytest.raises(NotFoundError) as e:
        await _correct(outcome="Keep the in-process cache at 80 MB")
    assert e.value.to_detail() == {
        "code": "RESOURCE_NOT_FOUND",
        "message": "no decision with that id",
        "memory_id": MID,
    }
    assert m.op.world.records == []


async def test_a_correction_whose_record_read_finds_the_decision_gone_answers_as_missing(
    m: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a correction whose writer's record read finds none because the decision
    was deleted answers anything but the review's 404 for a decision that is not there,
    or writes anything."""

    async def deleted(org: str, ns: str, key: str, **kw: Any) -> None:
        m.op.world.heads.pop(MID)

    monkeypatch.setattr(dr, "live_writer_record", deleted)
    with pytest.raises(NotFoundError) as e:
        await _correct(outcome="Keep the in-process cache at 80 MB")
    assert e.value.to_detail() == {
        "code": "RESOURCE_NOT_FOUND",
        "message": "no decision with that id",
        "memory_id": MID,
    }
    assert m.rewrites == [] and m.op.world.records == []


@pytest.mark.parametrize(
    "found",
    [None, WriterRecord("another-agent", "-", "-", json.dumps(RECORD), T0, "derived", "rec-1", 10)],
    ids=["none", "other-writer"],
)
async def test_a_correction_whose_writer_has_no_live_record_answers_its_not_found(
    m: _Marks, monkeypatch: pytest.MonkeyPatch, found: WriterRecord | None
) -> None:
    """Fails when a correction whose record read finds no live record of the decision's
    writer, none or another writer's, with the decision still there, answers anything but
    the review's 404 naming the missing record and its memory_id, or writes anything."""

    async def live_writer_record(org: str, ns: str, key: str, **kw: Any) -> WriterRecord | None:
        return found

    monkeypatch.setattr(dr, "live_writer_record", live_writer_record)
    with pytest.raises(NotFoundError) as e:
        await _correct(outcome="Keep the in-process cache at 80 MB")
    assert e.value.to_detail() == {
        "code": "RESOURCE_NOT_FOUND",
        "message": "the decision has no live record to correct; read it again",
        "memory_id": MID,
    }
    assert m.rewrites == [] and m.op.world.records == []


async def test_a_correction_whose_record_was_retired_during_its_write_answers_its_not_found(
    m: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a correction whose writer's record was retired after its read, which the
    write's own check finds (`rewrite_decision`), answers the not-found of the record's key
    instead of the review's own for its memory_id, or writes its `correct` record."""

    async def retired(row: Any, writer: Any, payload: Any, **kw: Any) -> Any:
        raise decision._no_active_decision(row.org, row.namespace, row.memory_key)

    monkeypatch.setattr(dr, "rewrite_decision", retired)
    with pytest.raises(NotFoundError) as e:
        await _correct(outcome="Keep the in-process cache at 80 MB")
    assert e.value.to_detail() == {
        "code": "RESOURCE_NOT_FOUND",
        "message": "the decision has no live record to correct; read it again",
        "memory_id": MID,
    }
    assert m.op.world.records == []


async def test_a_correction_whose_record_changed_during_its_write_answers_changed(
    m: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a correction whose writer's record was replaced after its read, which the
    write's own check finds, answers decision.outcome's refusal instead of the review's 409
    with the current hash, or writes its `correct` record."""

    async def replaced(row: Any, writer: Any, payload: Any, **kw: Any) -> Any:
        raise decision._decision_changed()

    monkeypatch.setattr(dr, "rewrite_decision", replaced)
    with pytest.raises(PreconditionFailedError) as e:
        await _correct(outcome="Keep the in-process cache at 80 MB")
    assert str(e.value) == CHANGED and e.value.to_detail()["current_sha256"] == SHA
    assert m.op.world.records == []


async def test_a_correction_keeps_the_key_and_changes_something(m: _Marks) -> None:
    with pytest.raises(ValidationError) as key:
        await _correct(outcome="Keep both", scenario="Another question")
    assert key.value.to_detail()["reason"] == "key_change"
    with pytest.raises(ValidationError) as same:
        await _correct(outcome=f"  {RECORD['outcome']} ", alternatives=["Keep  both"])
    assert same.value.to_detail()["reason"] == "no_change"
    leases = len(m.op.world.leases)
    with pytest.raises(ValidationError) as fields:
        await _review(BEN, "confirm", fields=CorrectFields(outcome="x"))
    assert fields.value.to_detail()["reason"] == "fields"
    with pytest.raises(ValidationError) as reason:
        await _review(BEN, "withdraw", reason="Not decided here")
    assert reason.value.to_detail()["reason"] == "reason"
    # `fields` and `reason` with another action are refused before the lease.
    assert len(m.op.world.leases) == leases
    assert m.op.world.records == [] and m.rewrites == []


async def test_a_participant_who_may_not_edit_is_told_to_send_the_link(m: _Marks) -> None:
    m.op.writers.clear()
    with pytest.raises(AuthInsufficientError) as e:
        await _correct(ANA, outcome="Keep both")
    assert e.value.to_detail()["reason"] == "writer_required"
    assert str(e.value).startswith("You attended this meeting, but fixing this decision")


async def test_a_review_writing_text_drawn_from_items_is_refused_after_its_checks(
    m: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a review writes text per-item reads attribute into the decision's
    namespace (a correction's fields, a confirm's note, a mark's reason), when a confirm
    that writes no text is refused, or when a caller the review refuses anyway is told to
    save the text elsewhere instead."""
    asked: list[str] = []

    async def drawn(ctx: Any) -> None:
        asked.append(ctx.op.name)
        raise DerivedFromMirrorError(labels.DECISION_FROM_ITEMS_TEXT, namespaces=())

    monkeypatch.setattr(dr.labels, "refuse_drawn_from_items", drawn)
    with pytest.raises(AuthInsufficientError):
        await _correct(ANA, outcome="Keep both")  # not a writer: refused before the text
    reviews = (
        lambda: _correct(outcome="Keep both"),
        lambda: _review(BEN, note="Checked against the runbook"),
        lambda: _mark(reason="Not decided here"),
    )
    for review in reviews:
        with pytest.raises(DerivedFromMirrorError):
            await review()
    assert asked == ["decision.review"] * 3
    assert m.op.world.records == [] and m.rewrites == [] and m.status_writes == []
    await _review(BEN)
    assert [r.action for r in m.op.world.records] == ["confirm"]


async def test_a_confirm_of_the_text_a_correction_replaced_is_refused(m: _Marks) -> None:
    await _correct(outcome="Keep the in-process cache at 80 MB")
    with pytest.raises(PreconditionFailedError):
        await _review(CARL)  # read before the correction landed
    assert [r.action for r in m.op.world.records] == ["correct"]


# reject


async def test_a_mark_rejects_the_decision_once_and_refuses_its_edges(m: _Marks) -> None:
    m.edges = [
        edge("live", "zoom://a"),
        edge("kept", "zoom://b", "deleted"),
        edge("retired", "zoom://c"),
    ]
    out = await _mark()
    (record,) = m.op.world.records
    assert (record.action, record.reason, record.actor) == ("reject", "Not decided here", BEN)
    assert m.status_writes == ["rejected"]  # converge read the head it wrote: no second one
    head = m.op.head
    assert head.status == "rejected" and head.updated_at == m.op.clock
    assert head.rejection_reason == f"marked wrong in review {record.review_id}"
    assert "Not decided here" not in head.rejection_reason
    assert m.states() == {
        "zoom://a": ("refused", ""),
        "zoom://b": ("refused", ""),
        "zoom://c": ("retired", ""),
    }
    assert (out.status, out.changed, out.confirmation.marked_wrong is not None) == (
        "rejected",
        True,
        True,
    )


async def test_a_mark_of_a_decision_stored_in_the_shadow_rejects_it_where_it_is_stored(
    m: _Marks,
) -> None:
    """A labelled write stores the decision's row in the namespace's derived shadow, and
    its edges stay under the namespace's key. Fails when decision.review asks a writer's
    role of the shadow's name, which no grant names, or reads the edges under the shadow's
    key; or when the status is written, or reopened, anywhere but where the row is
    stored."""
    shadow = naming.shadow_of("ns")
    m.op.held[MID] = shadow
    m.op.world.heads[MID] = m.op.head.model_copy(update={"namespace": shadow, "label_set_id": 21})
    out = await _mark()
    assert (out.status, out.changed, m.status_writes) == ("rejected", True, ["rejected"])
    assert m.op.head.namespace == shadow and m.states() == {"zoom://m": ("refused", "")}
    await _review(BEN, "withdraw")
    assert m.status_writes == ["rejected", "active"]
    assert m.states() == {"zoom://m": ("live", "")}


async def test_a_review_of_a_persons_kept_version_leaves_the_shared_rows_edges_alone(
    m: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Carl marked the shared mined decision wrong, so its edge is refused. Ben's kept
    version of it keeps its id in the derived shadow, active, with no review record of
    its own, and the decision's edges stay under the namespace's key. Ben's confirm lands
    on the shared version, marked wrong, and is refused: no edge moves. Fails when a read
    of the head a review acts on answers the kept version, whose review would move the
    shared row's refused edge back to live for every reader and for the extractor."""
    from server.memory import store as memory_repo
    from server.memory.app import id_namespace

    world = m.op.world

    async def plain(org: str, ns: str, ids: Any, **kw: Any) -> dict[str, MemoryRow]:
        return {i: world.heads[i] for i in ids if i in world.heads}

    # Carl's mark reads the shared row however its head read is asked for.
    monkeypatch.setattr(dr, "heads_by_ids", plain)
    monkeypatch.setattr(dr, "heads_by_ids_for_write", plain)
    await _mark(CARL)
    assert m.states() == {"zoom://m": ("refused", "")}
    m.edge_writes.clear()
    shared = m.op.head
    kept = _decision(
        namespace=naming.shadow_of("ns"),
        user_id="ben@acme.com",
        version=shared.version + 1,
        input_namespaces=[label_scope.kept_entry("ben@acme.com")],
    )

    async def heads(org: str, ns: str, ids: Any, **kw: Any) -> dict[str, MemoryRow]:
        return {MID: m.op.head if kw.get("shared") else kept}

    async def by_id(memory_id: str, **_: Any) -> MemoryRow | None:
        return kept if memory_id == MID else None

    async def records_of(org: str, pairs: Any, **kw: Any) -> store.RecordsRead:
        # Kept by the name the row is stored under: the kept version holds none.
        held = any(ns == shared.namespace for ns, _mid in pairs)
        return store.RecordsRead({MID: list(world.records)} if held else {}, frozenset())

    monkeypatch.setattr(dr, "live_head_by_id", id_namespace.live_head_by_id)
    monkeypatch.setattr(memory_repo, "get_by_id", by_id)
    monkeypatch.setattr(memory_repo, "heads_by_ids", heads)
    monkeypatch.setattr(dr, "heads_by_ids", heads)
    monkeypatch.setattr(dr, "heads_by_ids_for_write", heads)
    monkeypatch.setattr(dr.store, "records_of", records_of)
    with pytest.raises(ValidationError) as e:
        await _review(BEN)
    assert e.value.to_detail()["reason"] == "marked_wrong"
    assert m.edge_writes == [] and m.states() == {"zoom://m": ("refused", "")}


@pytest.mark.parametrize("mode", ["no_delete", "read_only"])
async def test_a_lock_refusing_a_delete_refuses_the_mark_before_any_record(
    m: _Marks, mode: str
) -> None:
    m.op.world.heads[MID] = m.op.head.model_copy(update={"lock_mode": mode})
    with pytest.raises(HTTPException) as e:
        await _mark()
    assert e.value.status_code == 423 and m.op.world.records == [] and m.status_writes == []


async def test_a_lock_landing_after_the_record_withdraws_the_mark(m: _Marks) -> None:
    m.fail_status = [HTTPException(423, detail={"code": "LOCKED"})]
    with pytest.raises(HTTPException):
        await _mark()
    mark, undo = m.op.world.records
    assert (undo.action, undo.actor, undo.withdraws, undo.note) == (
        "withdraw",
        BEN,
        mark.review_id,
        "not applied: locked",
    )
    assert standing_reject(m.op.world.records) is None


async def test_marking_what_another_person_confirmed_needs_an_admin(m: _Marks) -> None:
    await _review(CARL)
    with pytest.raises(AuthInsufficientError) as e:
        await _mark(BEN)
    assert e.value.to_detail()["reason"] == "admin_required"
    out = await _mark(CARL)
    assert out.status == "rejected"


# withdraw on a rejected decision


async def test_the_rejecters_withdraw_reopens_the_decision_and_its_edges(m: _Marks) -> None:
    m.edges = [edge("live", "zoom://a")]
    await _mark()
    out = await _review(BEN, "withdraw")
    assert (out.status, out.reopened, out.as_admin) == ("active", True, False)
    assert m.op.head.rejection_reason == "" and m.states() == {"zoom://a": ("live", "")}


async def test_an_admin_reopens_another_persons_mark_and_a_writer_does_not(m: _Marks) -> None:
    m.op.writers.add(ANA)
    await _mark(BEN)
    with pytest.raises(ValidationError) as e:
        await _review(ANA, "withdraw")
    assert e.value.to_detail()["reason"] == "marked_wrong"
    out = await _review(CARL, "withdraw")
    (undo,) = [r for r in m.op.world.records if r.action == "withdraw"]
    assert undo.fields == ("as_admin",) and (out.reopened, out.as_admin) == (True, True)
    subject = dr.review_audit_subject(
        dr.DecisionReviewInput(org="o", namespace="ns", memory_id=MID, action="withdraw"),
        out.model_dump(),
    )
    assert subject["reopened"] is True and subject["as_admin"] is True


async def test_an_admin_reopens_a_rejection_no_record_explains(m: _Marks) -> None:
    m.op.world.heads[MID] = m.op.head.model_copy(
        update={"status": "rejected", "updated_at": (T0 - timedelta(days=1)).replace(tzinfo=None)}
    )
    out = await _review(CARL, "withdraw")
    (undo,) = m.op.world.records
    assert (undo.withdraws, undo.fields, out.reopened, out.as_admin) == (
        "",
        ("as_admin",),
        True,
        True,
    )


# A grant that could not be read

_CALLS = {
    "confirm": lambda actor: _review(actor),
    "correct": lambda actor: _correct(actor, outcome="Keep both"),
    "reject": lambda actor: _mark(actor),
    "withdraw": lambda actor: _review(actor, "withdraw"),
}


@pytest.mark.parametrize(
    ("before", "unread", "actor", "action", "reason", "marked"),
    [
        ("", Role.WRITER, BEN, "correct", "writer_required", True),
        ("", Role.WRITER, BEN, "reject", "writer_required", True),
        ("confirm", Role.ADMIN, BEN, "reject", "admin_required", True),
        ("reject", Role.ADMIN, ANA, "withdraw", "marked_wrong", True),
        # Only a withdraw reopens a decision marked wrong: no grant decided this one.
        ("reject", Role.WRITER, CARL, "confirm", "marked_wrong", False),
    ],
)
async def test_a_refusal_an_unread_grant_decided_is_the_servers(
    m: _Marks, before: str, unread: Role, actor: str, action: str, reason: str, marked: bool
) -> None:
    """Fails when a review refused because a grant could not be read counts as the
    caller's error, or when a refusal no grant decided counts as the server's."""
    if before:
        await _CALLS[before](CARL if before == "confirm" else BEN)
    m.unread.add(unread)
    request_work.begin()
    with pytest.raises((AuthInsufficientError, ValidationError)) as e:
        await _CALLS[action](actor)
    assert e.value.to_detail()["reason"] == reason
    assert fail_closed.answered_unverified() is marked


# A write that fails once is finished by a retry or the leg


async def test_a_mark_whose_edge_write_failed_is_finished_by_its_repeat(m: _Marks) -> None:
    m.edges = [edge("live", "zoom://a")]
    m.fail_edges = [RuntimeError("keeper unreachable")]
    with degradations.scoped() as noted:
        first = await _mark()
    assert first.status == "rejected" and any("followup_behind" in n for n in noted)
    again = await _mark()
    assert again.changed is False and m.states() == {"zoom://a": ("refused", "")}
    assert len(m.op.world.records) == 1 and m.status_writes == ["rejected"]


async def test_a_mark_whose_status_write_failed_is_finished_by_its_repeat(m: _Marks) -> None:
    m.edges = [edge("live", "zoom://a")]
    m.fail_status = [RuntimeError("timeout")]
    with pytest.raises(RuntimeError):
        await _mark()
    assert [r.action for r in m.op.world.records] == ["reject"]  # no definitive refusal: kept
    again = await _mark()
    assert (again.changed, again.status) == (False, "rejected")
    assert m.states() == {"zoom://a": ("refused", "")}


async def test_a_reopen_whose_status_write_failed_is_finished_by_its_repeat(m: _Marks) -> None:
    await _mark()
    m.fail_status = [RuntimeError("timeout")]
    with pytest.raises(RuntimeError):
        await _review(BEN, "withdraw")
    assert m.op.head.status == "rejected"  # the withdraw stands; its reopen did not land
    again = await _review(BEN, "withdraw")
    assert (again.changed, again.reopened, again.status) == (False, True, "active")
    assert [r.action for r in m.op.world.records] == ["reject", "withdraw"]


def _clock_stopped(m: _Marks, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every write in one wall-clock second: `loom.memory.updated_at` keeps whole seconds."""
    m.op.clock = m.op.clock.replace(microsecond=200_000)
    monkeypatch.setattr(dr, "_now", lambda: m.op.clock)


async def test_a_withdraw_in_the_marks_second_reopens_the_decision(
    m: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clock_stopped(m, monkeypatch)
    m.edges = [edge("live", "zoom://a")]
    await _mark()
    out = await _review(BEN, "withdraw")
    assert (out.status, out.reopened) == ("active", True)
    assert m.status_writes == ["rejected", "active"] and m.states() == {"zoom://a": ("live", "")}


async def test_a_reopen_failed_in_the_marks_second_is_finished_by_its_repeat_or_the_leg(
    m: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clock_stopped(m, monkeypatch)
    mark = await _mark()
    m.fail_status = [RuntimeError("timeout")]
    with pytest.raises(RuntimeError):
        await _review(BEN, "withdraw")
    # The head's rejection is the withdrawn mark's own, written in the withdraw's second.
    assert m.op.head.rejection_reason == reject_reason_text(mark.review_id)
    head, records = await dr._reread("o", "ns", MID)
    assert head is not None and dr._disagrees(head, dr._WriteFold(records, records, False), m.edges)
    assert await dr._repair("o", "ns", MID) == 1 and m.op.head.status == "active"
    again = await _review(BEN, "withdraw")
    assert (again.changed, again.reopened, again.status) == (False, True, "active")


async def test_an_admins_reopen_in_the_second_of_a_rejection_no_record_explains(
    m: _Marks, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clock_stopped(m, monkeypatch)
    m.op.world.heads[MID] = m.op.head.model_copy(
        update={"status": "rejected", "updated_at": m.op.clock.replace(tzinfo=None)}
    )
    out = await _review(CARL, "withdraw")
    assert (out.status, out.reopened, out.as_admin) == ("active", True, True)


async def test_an_admins_reopen_after_a_later_rejection_records_a_new_reopen(m: _Marks) -> None:
    rejected = {"status": "rejected", "updated_at": (T0 - timedelta(days=1)).replace(tzinfo=None)}
    m.op.world.heads[MID] = m.op.head.model_copy(update=rejected)
    await _review(CARL, "withdraw")
    # memory.reject rejects it again, stamped after the admin's reopen.
    m.op.clock += timedelta(seconds=30)
    m.op.world.heads[MID] = m.op.head.model_copy(
        update={"status": "rejected", "updated_at": m.op.clock.replace(tzinfo=None)}
    )
    out = await _review(CARL, "withdraw")
    assert (out.changed, out.reopened, out.status) == (True, True, "active")
    assert [(r.action, r.fields) for r in m.op.world.records] == [("withdraw", ("as_admin",))] * 2


async def test_another_paths_reject_after_the_withdraw_wins(m: _Marks) -> None:
    await _mark()
    await _review(BEN, "withdraw")
    # memory.reject by another path, stamped after the withdraw.
    m.op.clock += timedelta(seconds=30)
    m.op.world.heads[MID] = m.op.head.model_copy(
        update={"status": "rejected", "updated_at": m.op.clock.replace(tzinfo=None)}
    )
    out = await _review(BEN, "withdraw")
    assert (out.changed, out.status, out.reopened) == (False, "rejected", False)


# An edge carrying a privacy cause is the cascade's: never rewritten


async def test_a_mark_leaves_an_edge_with_a_privacy_cause_as_it_is(m: _Marks) -> None:
    m.edges = [
        edge("live", "zoom://clean"),
        edge("live", "zoom://erased", "erasure"),
        edge("kept", "zoom://kept", "retention"),
    ]
    await _mark()
    assert m.states()["zoom://clean"] == ("refused", "")
    assert m.states()["zoom://erased"] == ("live", "erasure")
    assert m.states()["zoom://kept"] == ("kept", "retention")
    assert all("zoom://erased" not in uris for _s, uris in m.edge_writes)


async def test_a_reopen_leaves_a_refused_edge_with_a_privacy_cause_refused(m: _Marks) -> None:
    await _mark()
    m.edges = [edge("refused", "zoom://erased", "erasure")]
    m.edge_writes.clear()
    out = await _review(BEN, "withdraw")
    assert (out.status, out.reopened) == ("active", True)
    assert m.states() == {"zoom://erased": ("refused", "erasure")} and m.edge_writes == []


async def test_the_leg_takes_no_lease_for_a_rejected_decision_whose_edges_all_carry_a_cause(
    m: _Marks,
) -> None:
    await _mark()
    m.edges = [edge("live", "zoom://erased", cause) for cause in sorted(PRIVACY_CAUSES)[:1]]
    m.op.world.leases.clear()
    m.op.world.audits.clear()
    m.edge_writes.clear()
    _as(BEN)
    head, records = await dr._reread("o", "ns", MID)
    fold = dr._WriteFold(records, records, False)
    assert head is not None and not dr._disagrees(head, fold, m.edges)
    assert m.op.world.leases == [] and m.edge_writes == []


def test_the_reject_text_names_the_review_and_never_the_reason() -> None:
    assert reject_reason_text("r1") == "marked wrong in review r1"
    assert ERROR_COPY["use_decision_review"].startswith("A decision mined from a source's")
