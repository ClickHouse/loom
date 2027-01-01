"""The text a decision review writes, for a decision mined from a per-item document and
stored in its collection's mirror (`server.memory.app.decision_review`): a correction or a
note is checked against the reads of items other than the one the decision is read
through (`labels.refuse_drawn_from_other_items`) and written in place, for that item's
readers; a correction's `dry_run` checks the review, the text and what the correction
changes, writes nothing and is audited as a dry run, on a decision of a namespace too,
where any per-item read still refuses the text (`labels.refuse_drawn_from_items`). Each
action's audit row names the decision's key and the entry of the item it governs from."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from server.core.errors import DerivedFromMirrorError, ValidationError
from server.core.label_scope import ItemRef
from server.memory.api.models_decision import CorrectFields
from server.memory.app import decision_review as dr
from server.memory.app import labels
from server.memory.store.records import DecisionRecord, WriterRecord
from tests.unit.test_decision_review import MID, SHA, T0, _decision
from tests.unit.test_decision_review_marks import RECORD, _correct, _mark, _Marks
from tests.unit.test_decision_review_marks import m as m  # the fixture
from tests.unit.test_decision_review_op import BEN, _review
from tests.unit.test_decision_review_op import op as op  # the fixture
from tests.unit.test_decision_review_revisions import LEAD, PROPOSED, _decide, _People

COLLECTION = "eng"
MIRROR = "acl-" + "ab" * 12
ITEM = "https://docs.example.com/plan"
OWN = ItemRef(MIRROR, ITEM)
# The record of a decision read through ITEM.
ITEM_RECORD = {**RECORD, "scope": "item", "origin_item": ITEM}
VERIFIER = "human:dan@acme.com"


class _Text:
    """The text checks a review asks, each as (op, the item the decision is read through
    or None for a decision of a namespace, whether a dry run asked), with the refusal each
    answers (None: the text passes)."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, ItemRef | None, bool]] = []
        self.refusal: Exception | None = None


@pytest.fixture
def text(m: _Marks, monkeypatch: pytest.MonkeyPatch) -> _Text:
    t = _Text()

    async def other_items(
        ctx: labels.WriteContext, own: Callable[[], Awaitable[ItemRef | None]]
    ) -> None:
        t.asked.append((ctx.op.name, await own(), ctx.dry_run))
        if t.refusal is not None:
            raise t.refusal

    async def any_item(ctx: labels.WriteContext) -> None:
        t.asked.append((ctx.op.name, None, ctx.dry_run))
        if t.refusal is not None:
            raise t.refusal

    monkeypatch.setattr(dr.labels, "refuse_drawn_from_other_items", other_items)
    monkeypatch.setattr(dr.labels, "refuse_drawn_from_items", any_item)
    return t


@pytest.fixture
def mined(m: _Marks, text: _Text, monkeypatch: pytest.MonkeyPatch) -> _Marks:
    """The decision stored in the mirror of `COLLECTION`, which a grant on the collection
    reads through the item its record governs from, and whose list admits the caller."""
    m.op.held.clear()  # no namespace a grant reaches holds the id
    m.op.world.heads[MID] = _decision(namespace=MIRROR)

    async def collection_of_id(org: str, memory_id: str) -> tuple[str, str] | None:
        return (COLLECTION, MIRROR) if memory_id == MID else None

    async def admitted_item(org: str, collection: str, mirror: str, key: str) -> str:
        assert (collection, mirror) == (COLLECTION, MIRROR)
        return ITEM

    async def active_records(org: str, ns: str, keys: list[str], **kw: Any) -> list[Any]:
        assert ns == MIRROR
        head = m.op.head
        identity = (head.agent, head.user_id, head.session_id)
        record = json.dumps(ITEM_RECORD)
        return [DecisionRecord(head.memory_key, record, T0, False, "rec-1", identity, version=10)]

    async def live_writer_record(org: str, ns: str, key: str, **kw: Any) -> WriterRecord:
        head = m.op.head
        identity = (head.agent, head.user_id, head.session_id)
        return WriterRecord(*identity, json.dumps(ITEM_RECORD), T0, "derived", "rec-1", 10)

    monkeypatch.setattr(dr.decision_mirror, "collection_of_id", collection_of_id)
    monkeypatch.setattr(dr.decision_mirror, "admitted_item", admitted_item)
    monkeypatch.setattr(dr, "active_decision_records", active_records)
    monkeypatch.setattr(dr, "live_writer_record", live_writer_record)
    return m


async def _dry(actor: str = BEN, **fields: Any) -> Any:
    fixed = CorrectFields(**fields)
    return await _review(actor, "correct", if_match_sha256=SHA, fields=fixed, dry_run=True)


async def test_a_correction_drawn_from_the_decisions_own_item_is_written_in_place(
    mined: _Marks, text: _Text
) -> None:
    """Fails when a correction of a decision stored in a mirror is checked as a decision of
    a namespace, whose text any per-item read refuses, or against another item than the
    one the decision is read through, or when it is written anywhere but the decision's
    own row, for that item's readers."""
    out = await _correct(outcome="Keep the in-process cache at 80 MB")
    assert text.asked == [("decision.review", OWN, False)]
    ((write,),) = [mined.rewrites]
    assert write["payload"]["outcome"] == "Keep the in-process cache at 80 MB"
    assert write["payload"]["origin_item"] == ITEM  # still read through its own item
    (record,) = mined.op.world.records
    assert record.action == "correct" and mined.op.head.namespace == MIRROR
    assert (out.namespace, out.review_rule, out.changed) == (COLLECTION, "writer", True)


async def test_an_accepts_note_is_checked_against_the_decisions_own_item(
    mined: _Marks, text: _Text, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the note of an accept of a per-item decision's proposed revision is
    checked as a decision of a namespace's, whose text any per-item read refuses, or
    against another item than the one the decision is read through, or when the revision
    is not written."""
    people = _People(mined, monkeypatch)
    people.record = {**LEAD, "scope": "item", "origin_item": ITEM}
    people.propose(record_json=json.dumps({**PROPOSED, "scope": "item", "origin_item": ITEM}))
    out = await _decide(BEN, "accept", note="Matches the thread")
    assert text.asked == [("decision.review", OWN, False)]
    ((write,),) = [people.rewrites]
    assert write["payload"]["outcome"] == PROPOSED["outcome"]
    (record,) = mined.op.world.records
    assert (record.action, record.fields) == ("correct", ("outcome",))
    assert people.states == ["accepted"] and out.changed


async def test_text_drawn_from_another_item_is_refused_and_nothing_is_written(
    mined: _Marks, text: _Text
) -> None:
    """Fails when a correction or a confirm's note that the reads attribute to another
    item writes anything first."""
    text.refusal = DerivedFromMirrorError(labels.DECISION_FROM_OTHER_ITEMS_TEXT, namespaces=())
    with pytest.raises(DerivedFromMirrorError):
        await _correct(outcome="Keep the in-process cache at 80 MB")
    with pytest.raises(DerivedFromMirrorError):
        await _review(BEN, note="Checked against the runbook")
    assert [a[1] for a in text.asked] == [OWN, OWN]
    assert mined.op.world.records == [] and mined.rewrites == []
    text.refusal = None
    await _review(BEN)  # a confirm with no text is not checked
    assert len(text.asked) == 2 and [r.action for r in mined.op.world.records] == ["confirm"]


async def test_a_dry_run_runs_the_corrections_checks_and_writes_nothing(
    mined: _Marks, text: _Text
) -> None:
    """Fails when a correction's dry run takes the review lease, writes a version or a
    record, or answers otherwise than the decision as it stands; when it skips the text
    check or counts its refusal as a write's; or when it passes a correction the
    correction's own checks refuse."""
    head = mined.op.head
    out = await _dry(outcome="Keep the in-process cache at 80 MB")
    assert (out.dry_run, out.changed, out.review_id) == (True, False, "")
    assert (out.version, out.content_sha256, out.sha256_before) == (head.version, SHA, SHA)
    assert (out.namespace, out.review_rule, out.actor) == (COLLECTION, "writer", BEN)
    assert out.confirmation.state == "unconfirmed" and out.stored_people is None
    assert text.asked == [("decision.review", OWN, True)]
    assert mined.rewrites == [] and mined.op.world.records == []
    assert mined.op.world.leases == [] and mined.op.head == head

    text.refusal = DerivedFromMirrorError(labels.DECISION_FROM_OTHER_ITEMS_TEXT, namespaces=())
    with pytest.raises(DerivedFromMirrorError):
        await _dry(outcome="Keep the in-process cache at 80 MB")
    text.refusal = None
    with pytest.raises(ValidationError) as e:
        await _dry(outcome=RECORD["outcome"])
    assert e.value.to_detail()["reason"] == "no_change"
    assert mined.rewrites == [] and mined.op.world.records == []


async def test_a_dry_runs_audit_row_names_it_a_dry_run(mined: _Marks, text: _Text) -> None:
    """Fails when the audit row of a dry run reads as a correction that changed nothing, or
    a correction's names a dry run."""
    fixed = CorrectFields(outcome="Keep the in-process cache at 80 MB")
    sent = dr.DecisionReviewInput(
        org="o",
        namespace=COLLECTION,
        memory_id=MID,
        action="correct",
        if_match_sha256=SHA,
        fields=fixed,
        dry_run=True,
    )
    dry = dr.review_audit_subject(sent, (await _dry(outcome=fixed.outcome)).model_dump())
    assert (dry["action"], dry["changed"], dry["dry_run"]) == ("correct", False, True)
    saved = (await _correct(outcome=fixed.outcome)).model_dump()
    real = dr.review_audit_subject(sent.model_copy(update={"dry_run": False}), saved)
    assert real["changed"] is True and "dry_run" not in real


@pytest.mark.parametrize("action", ["dry_run", "correct", "reject"])
async def test_every_actions_audit_row_names_the_decisions_key_and_item(
    mined: _Marks, text: _Text, action: str
) -> None:
    """Fails when the audit row of a review of a per-item decision, other than a confirm,
    is stored without the decision's key or the entry of the item it governs from: the row
    names its `review_rule`, so with no entry the audit readers serve it to no caller, the
    reviewer included, and with the entry only to a reader the item's list admits."""
    from server.core import audit_label, request_work
    from server.observability.audit import audit_row

    outcome = "Keep the in-process cache at 80 MB"
    fields = CorrectFields(outcome=outcome) if action != "reject" else None
    sent = dr.DecisionReviewInput(
        org="o",
        namespace=COLLECTION,
        memory_id=MID,
        action="reject" if action == "reject" else "correct",
        if_match_sha256=SHA,
        fields=fields,
        reason="Not decided here" if action == "reject" else "",
        dry_run=action == "dry_run",
    )
    with request_work.bind(request_work.RequestWork()):
        if action == "dry_run":
            out = await _dry(outcome=outcome)
        elif action == "correct":
            out = await _correct(outcome=outcome)
        else:
            out = await _mark()
        subject = dr.review_audit_subject(sent, out.model_dump(mode="json"))
        row = audit_row("decision.review", "o", out.namespace, BEN, subject)
    stored = json.loads(str(row["subject"]))
    assert (stored["action"], stored.get("dry_run", False)) == (sent.action, sent.dry_run)
    assert (out.namespace, stored[audit_label.PER_ITEM_REVIEW]) == (COLLECTION, "writer")
    assert stored["memory_key"] == mined.op.head.memory_key
    digest = dr.decision_mirror.item_hmac(MIRROR, ITEM)
    assert stored[audit_label.FIELD] == [audit_label.item_entry(COLLECTION, MIRROR, digest)]
    assert ITEM not in str(row["subject"])


async def test_a_dry_run_stores_no_upgrade_record(m: _Marks, text: _Text) -> None:
    """Fails when a dry run over an attestation no record explains stores the upgrade
    record a review stores first: the dry run writes nothing."""
    m.op.world.heads[MID] = _decision(verified_by=VERIFIER, verified_sha256=SHA, verified_at=T0)
    out = await _dry(outcome="Keep the in-process cache at 80 MB")
    assert out.dry_run and out.confirmation.state == "confirmed" and m.op.world.records == []
    await _correct(outcome="Keep the in-process cache at 80 MB")
    assert [(r.via, r.action) for r in m.op.world.records] == [
        ("upgrade", "confirm"),
        ("decision.review", "correct"),
    ]


async def test_a_dry_run_of_a_namespace_decision_checks_any_per_item_read(
    m: _Marks, text: _Text
) -> None:
    """Fails when a dry run of a decision of a namespace is checked as one stored in a
    mirror, or does not refuse as its correction would."""
    out = await _dry(outcome="Keep the in-process cache at 80 MB")
    assert out.dry_run and (out.namespace, out.review_rule) == ("ns", "")
    assert text.asked == [("decision.review", None, True)]
    text.refusal = DerivedFromMirrorError(labels.DECISION_FROM_ITEMS_TEXT, namespaces=())
    with pytest.raises(DerivedFromMirrorError):
        await _dry(outcome="Keep the in-process cache at 80 MB")
    assert m.rewrites == [] and m.op.world.records == []


@pytest.mark.parametrize("action", ["confirm", "reject", "withdraw", "accept", "decline"])
async def test_a_dry_run_is_taken_with_correct_alone(m: _Marks, action: str) -> None:
    """Fails when `dry_run` is served with an action it does not preview, which would act
    for real."""
    with pytest.raises(ValidationError) as e:
        hashed = {"if_match_sha256": SHA} if action in ("accept", "reject") else {}
        await _review(BEN, action, dry_run=True, **hashed)
    detail = e.value.to_detail()
    assert (detail["reason"], detail["field"]) == ("dry_run", "dry_run")
    assert detail["message"] == "dry_run is taken only with action correct."
    assert m.op.world.records == [] and m.op.world.leases == []
