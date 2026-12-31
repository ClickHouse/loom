"""decision.review's people fields and proposed revisions (`server.memory.app.decision_review`):
a correction sets the owner, due date and decision maker as confirmed by the reviewer; a
person's confirm records the people fields no person confirmed, then turns their basis
alone `reviewed`, over the record version it read, and leaves a `stated` field as it is;
its repeat finishes a restamp it left, where a new confirm would be offered; a writer
accepts a pending proposed revision (its version written as the current one, then a
`correct` record, then the proposal `accepted`) or declines it (the proposal `declined`,
no record), an accept whose note per-item reads attribute is refused with nothing written,
a revision proposed over another version only declines, and a caller below writer is
refused both in every state, a decision marked wrong included. No proposal stores who
decided it."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest

from server.core.errors import (
    AuthInsufficientError,
    DerivedFromMirrorError,
    LabelTooWideError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.core.naming import is_shadow, shadow_of, target_of
from server.memory.api.models_decision import CorrectFields, DecisionReviewInput
from server.memory.app import decision_review as dr
from server.memory.app import decisions as svc
from server.memory.app import labels, person_identity
from server.memory.app.decision import WrittenDecision
from server.memory.domain.decision_people import FIELD_KEYS, people_tags, read_people
from server.memory.domain.lineage import EXTRACTOR_AGENT, Quote
from server.memory.domain.person_identity import PersonIdentity
from server.memory.store.decision_proposals import Proposal
from server.memory.store.records import DecisionRecord, WriterRecord
from tests.unit.test_decision_review import MID, SHA, T0, _decision
from tests.unit.test_decision_review_marks import RECORD, _mark, _Marks
from tests.unit.test_decision_review_op import (
    ANA,
    BEN,
    CARL,
    GOVERNING,
    OTHER,
    _facts,
    _Op,
    _PerItem,
    _review,
)
from tests.unit.test_decision_review_op import op as op  # the fixture
from tests.unit.test_decision_review_op import per_item as per_item  # the fixture

SAID = T0 - timedelta(hours=3)
LEAD = {**RECORD, "owner": "Priya", "owner_basis": "field", "due": "2026-12-01"}
PROPOSED = {**LEAD, "outcome": "Keep the session cache for a month", "made_at": "x"}


class _People:
    """The writes and reads the people fields and the proposals take, over `_Marks`: the
    active record, its in-place rewrites, the proposals by id and their state changes, and
    the fleet's people and versions marks."""

    def __init__(self, m: _Marks, monkeypatch: pytest.MonkeyPatch) -> None:
        self.m = m
        self.record: dict[str, Any] = dict(LEAD)
        self.record_id = "rec-1"
        # The class the record stores; '' for none.
        self.record_class = ""
        self.version = 10
        # Another rewrite of the record lands after each read of it, as a scrub may.
        self.moves = False
        self.restamps: list[dict[str, Any]] = []
        self.rewrites: list[dict[str, Any]] = []
        self.proposal: Proposal | None = None
        self.states: list[str] = []
        self.ready = True
        self.pinned: list[str] = []
        people = self

        async def ready() -> bool:
            return people.ready

        async def active_decision_records(org: str, ns: str, keys: list[str], **kw: Any):
            head = m.op.head
            # A decision's records are kept under the namespace it is stored for alone.
            assert ns == target_of(head.namespace), ns
            read = DecisionRecord(
                head.memory_key,
                json.dumps(people.record),
                T0,
                False,
                people.record_id,
                (head.agent, head.user_id, head.session_id),
                source_class=people.record_class,
                version=people.version,
            )
            people.version += int(people.moves)
            return [read]

        async def live_writer_record(org: str, ns: str, key: str, **kw: Any) -> Any:
            head = m.op.head
            assert ns == head.namespace, ns  # where the reviewer's version is written
            if is_shadow(ns):
                return None  # no record is kept beside a row of the derived shadow
            return WriterRecord(
                head.agent,
                head.user_id,
                head.session_id,
                json.dumps(people.record),
                T0,
                people.record_class,
                people.record_id,
                people.version,
            )

        async def restamp_records(org, ns, schema, key, changes, **kw):
            assert ns == target_of(m.op.head.namespace), ns  # where the record is kept
            ((rid, change),) = changes.items()
            if change.read_version != people.version:
                return 0  # the record moved since the read: left as it stands
            people.restamps.append({"record_id": rid, "record": dict(change.record_json)})
            people.record = dict(change.record_json)
            people.version += 1
            return 1

        async def rewrite_decision(row, writer, payload, *, tags, if_match_sha256, **kw):
            head = m.op.head
            if served_content_sha256(head.value) != if_match_sha256:
                raise dr.HTTPException(409, detail={"code": "PRECONDITION_FAILED"})
            people.rewrites.append({"payload": payload, "tags": tags, **kw})
            people.record, people.record_id = dict(payload), "rec-2"
            m.op.world.heads[MID] = head.model_copy(
                update={
                    "value": f"Decided {payload['outcome']}.",
                    "actor": dr.trust.fold_principal(dr.deciding_actor()),
                    "version": int(head.version) + 1,
                    "updated_at": m.op.clock,
                }
            )
            return WrittenDecision("rec-2", m.op.world.heads[MID].model_dump(), payload)

        async def by_id(org: str, key: Any, proposal_id: str, **kw: Any) -> Proposal | None:
            # The store reads under the key it is given, as its statement filters on it.
            p = people.proposal
            if p is None or p.proposal_id != proposal_id or p.key != tuple(key):
                return None
            return p

        async def set_state(org: str, p: Proposal, state: str, *, decided: bool, **kw: Any):
            assert decided
            people.states.append(state)
            assert people.proposal is not None
            people.proposal = replace(people.proposal, state=state)
            return True

        async def pin_edges(org: str, edges: Any, record_id: str, **kw: Any) -> int:
            people.pinned.append(record_id)
            return 0

        monkeypatch.setattr(dr.decision_gates, "people_ready", ready)
        monkeypatch.setattr(dr.decision_gates, "versions_ready", ready)
        monkeypatch.setattr(dr, "active_decision_records", active_decision_records)
        monkeypatch.setattr(dr, "live_writer_record", live_writer_record)
        monkeypatch.setattr(dr, "rewrite_decision", rewrite_decision)
        monkeypatch.setattr(dr, "restamp_records", restamp_records)
        monkeypatch.setattr(dr.decision_proposals, "by_id", by_id)
        monkeypatch.setattr(dr.decision_proposals, "set_state", set_state)
        monkeypatch.setattr(dr.decision_sources, "pin_edges", pin_edges)

    def propose(self, base: str = "rec-1", **over: Any) -> Proposal:
        head = self.m.op.head
        fields: dict[str, Any] = {
            "key": (head.namespace, head.agent, head.user_id, head.session_id, head.memory_key),
            "proposal_id": "p1",
            "base_record_id": base,
            "record_json": json.dumps(PROPOSED),
            # No class: a build without the column stored it.
            "source_class": "",
            "said_at": SAID,
            "doc_namespace": "ns",
            "source_uri": "mail://thread-9",
            "doc_user_id": "u1",
            "quotes": (Quote("keep it for a month", None, "", None, None, None, ""),),
            "state": "pending",
            "decided_by": "",
            "decided_at": None,
            "created_at": SAID,
            "version": 4,
        }
        self.proposal = Proposal(**(fields | over))
        return self.proposal


@pytest.fixture
def people(op: _Op, monkeypatch: pytest.MonkeyPatch) -> _People:
    return _People(_Marks(op, monkeypatch), monkeypatch)


async def _decide(actor: str, action: str, pid: str = "p1", *, sha: str = SHA, **kw: Any) -> Any:
    hashed = {"if_match_sha256": sha} if action == "accept" else {}
    return await _review(actor, action, proposed_revision_id=pid, **hashed, **kw)


# correct: the people fields


async def test_a_correction_sets_the_people_fields_as_reviewed(people: _People) -> None:
    out = await _review(
        BEN,
        "correct",
        if_match_sha256=SHA,
        fields=CorrectFields(owner="Dana", due=date(2027, 1, 15)),
    )
    (write,) = people.rewrites
    payload = write["payload"]
    assert (payload["owner"], payload["owner_basis"]) == ("Dana", "reviewed")
    assert (payload["due"], payload["due_basis"]) == ("2027-01-15", "reviewed")
    assert payload["outcome"] == RECORD["outcome"]
    (record,) = people.m.op.world.records
    assert (record.action, record.fields) == ("correct", ("owner", "due"))
    assert out.stored_people is not None and out.stored_people.owner == "Dana"
    assert out.stored_people.unlinked == ["owner"]


@pytest.mark.parametrize("action", ["correct", "preview", "confirm"])
@pytest.mark.parametrize("replacement", [9, 10, 11])
async def test_a_record_change_without_a_new_statement_stops_a_review(
    people: _People, action: str, replacement: int
) -> None:
    """A record write can replace an owner, and retirement can restore an earlier
    owner with the same statement. Access to another record can also change
    which record is visible when their versions tie."""
    from server.memory.app import decision, write

    op = people.m.op
    op.world.heads[MID] = _decision(
        agent="alice",
        source_resource_id="",
        version=100,
        value=decision.memory_value(people.record),
    )
    people.m.edges.clear()
    stamp = dr.review_record_stamp(await dr._active_record(op.head))
    assert stamp != "absent"
    sha = write.served_sha256(op.head)
    people.record["owner"] = "Bob"
    people.version = replacement
    people.record_id = f"rec-{replacement}"
    assert decision.memory_value(people.record) == op.head.value
    with pytest.raises(PreconditionFailedError):
        if action == "confirm":
            await _review(BEN, sha=sha, if_version="100", if_record_version=stamp)
        else:
            await _review(
                BEN,
                "correct",
                if_match_sha256=sha,
                if_version="100",
                if_record_version=stamp,
                fields=CorrectFields(owner="Carol"),
                dry_run=action == "preview",
            )
    assert people.record["owner"] == "Bob" and not people.rewrites and not people.restamps
    assert not op.world.records
    assert write.served_sha256(op.head) == sha


@pytest.mark.parametrize("action", ["correct", "preview", "accept"])
@pytest.mark.parametrize("visible", ["older", "other_id", "absent"])
@pytest.mark.parametrize("guarded", [True, False])
async def test_a_review_never_rewrites_a_record_the_reviewer_cannot_read(
    people: _People,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    visible: str,
    guarded: bool,
) -> None:
    """A change to the due date alone would copy the hidden reasoning. The
    proposal must also be checked against the record it would replace."""
    head = people.m.op.head
    # An absent base already makes a proposal stale.
    shown = DecisionRecord(
        head.memory_key,
        json.dumps(people.record),
        T0,
        False,
        people.record_id if visible != "other_id" else "rec-visible",
        (head.agent, head.user_id, head.session_id),
        version=people.version - int(visible == "older"),
    )
    people.record["reasoning"] = "private reason"
    people.record["owner"] = "Hidden owner"

    async def readable(*a: Any, **kw: Any) -> list[DecisionRecord]:
        return [] if visible == "absent" else [shown]

    monkeypatch.setattr(dr, "active_decision_records", readable)
    stamp = dr.review_record_stamp(await dr._active_record(head))
    versions = {"if_version": str(head.version), "if_record_version": stamp} if guarded else {}
    people.propose(base=shown.record_id)
    error = PreconditionFailedError if action == "accept" and visible == "absent" else NotFoundError
    with pytest.raises(error) as refused:
        if action == "accept":
            await _decide(BEN, action, **versions)
        else:
            await _review(
                BEN,
                "correct",
                if_match_sha256=SHA,
                fields=CorrectFields(due=date(2027, 1, 15)),
                dry_run=action == "preview",
                **versions,
            )
    assert "private reason" not in str(refused.value)
    assert "Hidden owner" not in str(refused.value)
    assert not people.rewrites and not people.restamps and not people.m.op.world.records
    assert not people.pinned and not people.states


async def test_a_record_version_alone_checks_under_the_record_lease(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.store.key_write_lock import record_lock_name
    from tests.unit.claims_fake import held_leases

    op = people.m.op
    taken = held_leases(monkeypatch)
    key = record_lock_name(op.head.org, op.head.namespace, "decision", op.head.memory_key)
    read = dr._active_record
    checked: list[bool] = []

    async def capture(*args: Any, **kwargs: Any) -> Any:
        checked.append(any(lock.name == key and not lock.released for lock in taken))
        return await read(*args, **kwargs)

    stamp = dr.review_record_stamp(await read(op.head))
    monkeypatch.setattr(dr, "_active_record", capture)
    await _review(BEN, if_record_version=stamp)
    assert checked and all(checked)
    assert all(lock.released for lock in taken)


async def test_a_record_version_of_a_decision_stored_in_the_shadow_is_its_namespace_s(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision stored in its namespace's derived shadow, whose record is kept in the
    namespace: the trust read stamps its `review_record_version` from that record
    (`decision_trust._records_round` under `_stored_key`), and decision.review checks the
    stamp against the same record under the record lease of the namespace's key, which a
    record write takes (`record_lock_name` names a shadow's target). Fails when the review
    reads the record under the shadow's name, where the stamp memory.get_by_id served
    answers 409, or when the lease it takes is the shadow's own, which keeps no record
    write out."""
    from server.memory.app import decision_trust
    from server.memory.store.key_write_lock import record_lock_name
    from tests.unit.claims_fake import held_leases

    op = people.m.op
    shadow = shadow_of("ns")
    op.held[MID] = shadow
    op.world.heads[MID] = op.head.model_copy(update={"namespace": shadow})
    monkeypatch.setattr(decision_trust, "active_decision_records", dr.active_decision_records)
    read = await decision_trust._records_round("o", [op.head], with_addresses=False, timeout_s=None)
    stamp = decision_trust.review_record_stamp(read.held[MID])
    taken = held_leases(monkeypatch)
    assert (await _review(BEN, if_record_version=stamp)).changed
    key = record_lock_name("o", "ns", "decision", op.head.memory_key)
    assert any(lock.name == key for lock in taken)


async def test_a_new_owner_after_the_review_read_stops_the_correction(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer can record the same statement with a new owner outside the review lease."""
    from server.memory.app import decision, write

    op = people.m.op
    op.world.heads[MID] = _decision(
        agent="alice",
        source_resource_id="",
        version=100,
        value=decision.memory_value(people.record),
    )
    people.m.edges.clear()
    sha = write.served_sha256(op.head)
    read = dr.live_writer_record

    async def moved(*args: Any, **kw: Any) -> WriterRecord | None:
        op.world.heads[MID] = op.head.model_copy(update={"version": 101})
        people.record["owner"] = "Bob"
        return await read(*args, **kw)

    async def save(row: Any) -> None:
        state = write._SetWrite(
            input=row, existing=op.head, version=102, retyped_from="", expires_at=None
        )
        await write._set_check_if_match(state)
        pytest.fail("a correction reached the insert over a newer owner")

    async def checked(*args: Any, **kw: Any) -> tuple[str, list[str]]:
        return "low", []

    async def no(*args: Any, **kw: Any) -> bool:
        return False

    monkeypatch.setattr(dr, "live_writer_record", moved)
    monkeypatch.setattr(dr, "rewrite_decision", decision.rewrite_decision)
    monkeypatch.setattr(decision, "live_writer_record", read)
    monkeypatch.setattr(decision, "set_kind_row", save)
    monkeypatch.setattr(decision, "checked_text", checked)
    monkeypatch.setattr(decision, "ensure_kind_schema", no)
    monkeypatch.setattr(decision.decision_gates, "revision_ready", no)
    with pytest.raises(PreconditionFailedError):
        await _review(
            BEN,
            "correct",
            if_match_sha256=sha,
            if_version="100",
            fields=CorrectFields(owner="Carol"),
        )
    assert people.record["owner"] == "Bob" and not op.world.records
    assert write.served_sha256(op.head) == sha


# A value a record stores that its field refuses, in another form than a review builds
# when it keeps it: a blank either side, or after a line.
_OTHER_FORM = [
    pytest.param("due_text", " next\ud800 week ", id="due-text"),
    pytest.param("owner", " Pri\ud800ya ", id="owner"),
    pytest.param("alternatives", "hot\ud800fix \nwait", id="alternatives"),
]


@pytest.mark.parametrize("action", ["correct", "accept"])
@pytest.mark.parametrize(("name", "stored"), _OTHER_FORM)
async def test_a_reviewed_version_leaves_out_a_refused_value_it_keeps_in_another_form(
    people: _People, action: str, name: str, stored: str
) -> None:
    """Fails when a correction or an accept keeps a stored value its field refuses in the
    form it builds (a name or a due text stripped, the alternatives cleaned) and the
    version takes it for one its caller set: the write then refuses for a field the
    reviewer did not send. The value is the record's, so the version leaves it out and
    every value it writes is one its field takes."""
    if action == "correct":
        people.record |= {name: stored}
        await _review(
            BEN, "correct", if_match_sha256=SHA, fields=CorrectFields(outcome="Keep it a week")
        )
    else:
        people.propose(record_json=json.dumps(PROPOSED | {name: stored}))
        await _decide(BEN, "accept")
    (write,) = people.rewrites
    assert write["payload"][name] is None
    svc.check_values(write["payload"])


def _person_ref(name: str) -> str:
    """A person's ref as `decision_people.to_record` writes it, with one person key."""
    ref = {"group": "", "keys": ["pk-1"], "name": name}
    return json.dumps(ref, separators=(",", ":"), sort_keys=True)


@pytest.mark.parametrize("action", ["correct", "accept"])
@pytest.mark.parametrize("field", ["owner", "decision_maker"])
async def test_a_reviewed_version_that_leaves_out_a_persons_name_names_no_person(
    people: _People, action: str, field: str
) -> None:
    """Fails when a correction or an accept that leaves out a person's name its field
    refuses keeps the person's ref or basis: the ref holds the name too and a read takes
    the person from it first, so the version stores the name `absent`, still serves the
    person and tags the row with their key. The name takes its ref and basis with it:
    the version names no such person and gives the row no people tag."""
    name, ref, basis = FIELD_KEYS[field]
    held = {name: "Pri\ud800ya", ref: _person_ref("Pri\ud800ya"), basis: "stated"}
    if action == "correct":
        people.record |= held
        await _review(
            BEN, "correct", if_match_sha256=SHA, fields=CorrectFields(outcome="Keep it a week")
        )
    else:
        people.propose(record_json=json.dumps(PROPOSED | held))
        await _decide(BEN, "accept")
    (write,) = people.rewrites
    payload = write["payload"]
    assert [payload[k] for k in FIELD_KEYS[field]] == [None, None, None]
    served = read_people(payload, writer_agent=people.m.op.head.agent)
    assert getattr(served, field) is None and getattr(served, basis) is None
    assert people_tags(served) == []
    svc.check_values(payload)


async def test_a_correction_that_sends_the_stored_value_its_field_refuses_is_judged(
    people: _People,
) -> None:
    """Fails when a correction that changes one field and sends another as the record
    stores it leaves that value out as one the version keeps: a value its field refuses
    is then dropped with no refusal. A field the reviewer gave is the reviewer's, which
    the decision write judges and refuses."""
    people.record |= {"alternatives": "hot\ud800fix\nwait"}
    await _review(
        BEN,
        "correct",
        if_match_sha256=SHA,
        fields=CorrectFields(outcome="Keep it a week", alternatives=["hot\ud800fix", "wait"]),
    )
    (write,) = people.rewrites
    assert write["payload"]["alternatives"] == ["hot\ud800fix", "wait"]
    with pytest.raises(dr.HTTPException) as refused:
        svc.check_values(write["payload"])
    detail = refused.value.detail
    assert (refused.value.status_code, detail["code"]) == (400, "BAD_FIELD_VALUE")
    assert detail["field"] == "alternatives"


# The tags of a decision row with an outcome: the server's decision tags, a caller's own
# and a label the write works out again.
_ROW_TAGS = [
    "decision",
    "decision:category:cache",
    "decision:outcome-known",
    "decision:success",
    "team:core",
]


@pytest.mark.parametrize("action", ["correct", "accept"])
@pytest.mark.parametrize(
    ("name", "stored"),
    [
        pytest.param("success", "maybe", id="success"),
        pytest.param("category", "ca\ud800che", id="category"),
    ],
)
async def test_a_reviewed_version_over_a_refused_success_or_category_keeps_the_rows_tags(
    people: _People, action: str, name: str, stored: str
) -> None:
    """A correction and an accept write the version with the tags of the row they read,
    without the labels the write works out again: over a record whose `success` or
    `category` its field refuses, the version stores the field `absent` and the row
    keeps its success and category tags. Fails when either drops or adds a tag."""
    op = people.m.op
    label = f"{dr._SERVER_LABELS[0]}low"
    op.world.heads[MID] = op.head.model_copy(update={"tags": [*_ROW_TAGS, label]})
    if action == "correct":
        people.record |= {name: stored}
        await _review(
            BEN, "correct", if_match_sha256=SHA, fields=CorrectFields(outcome="Keep it a week")
        )
    else:
        people.propose(record_json=json.dumps(PROPOSED | {name: stored}))
        await _decide(BEN, "accept")
    (write,) = people.rewrites
    assert write["payload"][name] is None
    assert write["tags"] == _ROW_TAGS


def _through_the_write(
    people: _People, monkeypatch: pytest.MonkeyPatch, stored: dict[str, Any]
) -> tuple[list[Any], Any, str]:
    """A decision whose record also stores `stored`, reviewed through the decision write
    itself (`rewrite_decision`, its row write stood in for) down to the record write,
    over a recording client: the row writes made, that client, and the hash of the row a
    review of version 100 names."""
    from server.memory.app import decision, write
    from server.memory.app import records as records_app
    from server.memory.domain.decision_schema import SCHEMA_FIELDS
    from tests.unit.ch_fake import RecordingCH

    op = people.m.op
    people.record |= stored
    op.world.heads[MID] = _decision(
        agent="alice",
        source_resource_id="",
        version=100,
        value=decision.memory_value(people.record),
    )
    people.m.edges.clear()
    sha = write.served_sha256(op.head)
    declared = [
        {
            "field_name": f["name"],
            "field_type": f["type"],
            "required": bool(f.get("required")),
            "enum_values": list(f.get("enum_values") or []),
        }
        for f in SCHEMA_FIELDS
    ]
    ch = RecordingCH(strict=False)
    rows: list[Any] = []

    async def active_schema(org: str, namespace: str, name: str) -> tuple[Any, ...]:
        return "s1", declared, {str(f["field_name"]): f for f in declared}, ""

    async def save(row: Any) -> Any:
        rows.append(row)
        op.world.heads[MID] = op.head.model_copy(update={"value": row.value, "version": 101})
        return SimpleNamespace(_row=op.world.heads[MID].model_dump())

    async def checked(*args: Any, **kw: Any) -> tuple[str, list[str]]:
        return "low", []

    async def no(*args: Any, **kw: Any) -> bool:
        return False

    monkeypatch.setattr(dr, "rewrite_decision", decision.rewrite_decision)
    monkeypatch.setattr(decision, "live_writer_record", dr.live_writer_record)
    monkeypatch.setattr(decision, "set_kind_row", save)
    monkeypatch.setattr(decision, "checked_text", checked)
    monkeypatch.setattr(decision, "ensure_kind_schema", no)
    monkeypatch.setattr(decision, "tombstone_kind_records", no)
    monkeypatch.setattr(decision.decision_gates, "revision_ready", no)
    monkeypatch.setattr(records_app, "_active_schema", active_schema)
    monkeypatch.setattr(records_app, "get_client", lambda: ch)
    return rows, ch, sha


async def test_a_correction_over_a_stored_value_its_field_refuses_reaches_the_record_write(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision's record stores values its fields refuse, which the reviewer does not
    correct. The correction runs through the decision write itself down to the record
    write (`_through_the_write`): one row write, then a record with the corrected owner,
    those fields `absent` and every other value as stored. Fails when the correction is
    refused for a stored value its caller did not send, or stores one."""
    rows, ch, sha = _through_the_write(
        people, monkeypatch, {"confidence": "inf", "scope": "drive/a\ud800b"}
    )
    await _review(
        BEN,
        "correct",
        if_match_sha256=sha,
        if_version="100",
        fields=CorrectFields(owner="Carol"),
    )
    assert len(rows) == 1
    (record,) = ch.inserted("loom.memory_records")
    stored = json.loads(record["record_json"])
    assert (stored["confidence"], stored["scope"], stored["owner"]) == (None, None, "Carol")
    kept = ("category", "scenario", "outcome", "reasoning")
    assert [stored[k] for k in kept] == [RECORD[k] for k in kept]
    states = {f["field_name"]: f["value_state"] for f in ch.inserted("loom.memory_record_fields")}
    assert (states["confidence"], states["scope"]) == ("absent", "absent")
    assert (states["owner"], states["outcome"]) == ("value", "value")


async def test_a_correction_that_gives_a_value_its_field_refuses_answers_400_and_stores_nothing(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A correction changes one field and gives another the value the record stores for
    it, which the field refuses. Through the decision write itself (`_through_the_write`)
    the review answers 400 for that field, the reviewer's own value, before the row
    write: no row, no record and no review record. Fails when the op stores the version
    with the field `absent`, or refuses once the row is written."""
    rows, ch, sha = _through_the_write(people, monkeypatch, {"alternatives": "hot\ud800fix\nwait"})
    with pytest.raises(dr.HTTPException) as refused:
        await _review(
            BEN,
            "correct",
            if_match_sha256=sha,
            if_version="100",
            fields=CorrectFields(outcome="Keep it a week", alternatives=["hot\ud800fix", "wait"]),
        )
    detail = refused.value.detail
    assert (refused.value.status_code, detail["code"]) == (400, "BAD_FIELD_VALUE")
    assert detail["field"] == "alternatives"
    assert rows == []
    assert ch.inserted("loom.memory_records") == []
    assert ch.inserted("loom.memory_record_fields") == []
    assert not people.m.op.world.records


async def test_a_correction_links_a_person_named_verifiably(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a correction stores an owner sent as an email an account holds verified
    as a name alone, which no owner filter, owner-left count or `participant_mine` would
    find, or links a decision maker sent as a name."""

    async def identify_principal(org: str, subject: str, **kw: Any) -> PersonIdentity:
        return PersonIdentity(("k-dana",) if subject == "dana@example.com" else ())

    async def addresses(org: str, identities: Any, **kw: Any) -> list[str | None]:
        return [f"entity:person/{i.keys[0]}" for i in identities]

    monkeypatch.setattr(person_identity, "identify_principal", identify_principal)
    monkeypatch.setattr(person_identity, "addresses", addresses)
    fields = CorrectFields(owner="dana@example.com", decision_maker="Ben Ito")
    out = await _review(BEN, "correct", if_match_sha256=SHA, fields=fields)
    payload = people.rewrites[0]["payload"]
    assert json.loads(payload["owner_ref"])["keys"] == ["k-dana"]
    assert json.loads(payload["decision_maker_ref"])["keys"] == []
    assert people_tags(read_people(payload, writer_agent="")) == ["decision:owner:k-dana"]
    assert out.stored_people is not None
    assert (out.stored_people.owner_address, out.stored_people.unlinked) == (
        "entity:person/k-dana",
        ["decision_maker"],
    )


async def test_a_blank_person_clears_the_field(people: _People) -> None:
    await _review(BEN, "correct", if_match_sha256=SHA, fields=CorrectFields(owner="", due=""))
    payload = people.rewrites[0]["payload"]
    assert payload["owner"] is None and payload["due"] is None
    assert people.m.op.world.records[0].fields == ("owner", "due")


async def test_the_people_fields_wait_for_every_server_to_keep_them(people: _People) -> None:
    people.ready = False
    with pytest.raises(OverloadedError) as e:
        await _review(BEN, "correct", if_match_sha256=SHA, fields=CorrectFields(owner="Dana"))
    assert e.value.to_detail()["reason"] == "rollout_incomplete"
    assert people.rewrites == [] and people.m.op.world.records == []


async def test_a_text_correction_confirms_only_the_unconfirmed_people(people: _People) -> None:
    people.record = {**LEAD, "owner_basis": "stated", "due_basis": "field"}
    await _review(
        BEN, "correct", if_match_sha256=SHA, fields=CorrectFields(outcome="Keep the cache")
    )
    payload = people.rewrites[0]["payload"]
    assert (payload["owner_basis"], payload["due_basis"]) == ("stated", "reviewed")
    assert people.m.op.world.records[0].fields == ("outcome",)


async def test_a_correction_preserves_the_stored_alternatives(people: _People) -> None:
    options = ["Keep both plans", "Delay the export"]
    people.record["alternatives"] = "\n".join(options)
    with pytest.raises(ValidationError) as e:
        await _review(
            BEN, "correct", if_match_sha256=SHA, fields=CorrectFields(alternatives=options)
        )
    assert e.value.to_detail()["reason"] == "no_change"
    await _review(BEN, "correct", if_match_sha256=SHA, fields=CorrectFields(owner="Dana"))
    assert people.rewrites[0]["payload"]["alternatives"] == options
    assert people.m.op.world.records[0].fields == ("owner",)


async def test_the_same_owner_changes_nothing(people: _People) -> None:
    with pytest.raises(ValidationError) as e:
        await _review(BEN, "correct", if_match_sha256=SHA, fields=CorrectFields(owner="Priya"))
    assert e.value.to_detail()["reason"] == "no_change"


# confirm: the people fields no person confirmed


@pytest.mark.parametrize("repeat", [False, True])
async def test_a_versioned_confirm_holds_the_record_until_it_restamps_the_owner(
    people: _People, monkeypatch: pytest.MonkeyPatch, repeat: bool
) -> None:
    from server.memory.store.key_write_lock import record_lock_name

    op = people.m.op
    if repeat:
        people.moves = True
        await _review(BEN)
        people.moves = False
        assert not people.restamps
    active, stamp = dr.active_decision_records, dr.restamp_records
    name = record_lock_name(op.head.org, op.head.namespace, "decision", op.head.memory_key)
    held: list[str] = []

    async def read(*args: Any, **kw: Any) -> Any:
        held.append(op.world.leases[-1])
        return await active(*args, **kw)

    async def restamp(*args: Any, **kw: Any) -> Any:
        held.append(op.world.leases[-1])
        return await stamp(*args, **kw)

    monkeypatch.setattr(dr, "active_decision_records", read)
    monkeypatch.setattr(dr, "restamp_records", restamp)
    await _review(BEN, if_version=str(op.head.version))
    assert len(held) >= 2 and set(held) == {f"take {name}"}
    assert f"release {name}" in op.world.leases
    assert len(people.restamps) == len(op.world.records) == 1


async def test_a_persons_confirm_turns_the_people_leads_reviewed(people: _People) -> None:
    out = await _review(BEN)
    (stamp,) = people.restamps
    assert stamp["record_id"] == "rec-1"
    assert stamp["record"]["owner_basis"] == "reviewed"
    (record,) = people.m.op.world.records
    assert (record.action, record.fields) == ("confirm", ("owner",))
    assert out.stored_people is not None and out.stored_people.owner_basis == "reviewed"
    # A repeat rewrites nothing.
    await _review(BEN)
    assert len(people.restamps) == 1


async def test_a_confirm_with_no_lead_rewrites_no_record(people: _People) -> None:
    people.record = {**RECORD, "owner": "Priya", "owner_basis": "reviewed"}
    await _review(BEN)
    assert people.restamps == [] and people.m.op.world.records[0].fields == ()


async def test_a_confirm_leaves_a_quoted_owner_as_quoted(people: _People) -> None:
    people.record = {
        **RECORD,
        "owner": "Priya",
        "owner_basis": "stated",
        "decision_maker": "Dana",
        "decision_maker_basis": "asserted",
    }
    out = await _review(BEN)
    (stamp,) = people.restamps
    bases = (stamp["record"]["owner_basis"], stamp["record"]["decision_maker_basis"])
    assert bases == ("stated", "reviewed")
    assert people.m.op.world.records[0].fields == ("decision_maker",)
    assert out.stored_people is not None and out.stored_people.owner_basis == "stated"


async def test_a_confirm_changes_only_the_basis_keys(people: _People) -> None:
    """Fails when a confirm rewrites a people key it does not confirm: a decision maker
    naming the extractor, a due date in no ISO form, a ref, or a basis left unset."""
    people.record = {
        **RECORD,
        "owner": "Priya",
        "owner_basis": "asserted",
        "owner_ref": '{"name": "Priya", "keys": ["k1"]}',
        "decision_maker": EXTRACTOR_AGENT,
        "due": "next Friday",
    }
    held = dict(people.record)
    await _review(BEN)
    (stamp,) = people.restamps
    assert stamp["record"] == {**held, "owner_basis": "reviewed"}


async def test_a_confirm_names_its_leads_and_leaves_a_record_that_moved(people: _People) -> None:
    """The record names the fields the person confirmed; a rewrite that landed since the
    read stands."""
    people.moves = True
    out = await _review(BEN)
    assert people.restamps == [] and people.record["owner_basis"] == "field"
    (record,) = people.m.op.world.records
    assert (record.action, record.fields) == ("confirm", ("owner",))
    assert out.stored_people is not None and out.stored_people.owner_basis == "field"


async def test_a_confirm_restamps_only_once_its_record_stands(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the people turn `reviewed` before the record that names them: a record
    write that fails would leave them confirmed with no record, and the retry's record
    would name none."""
    inserted = dr.store.insert_records

    async def failing(rows: Any, **kw: Any) -> None:
        raise RuntimeError("records unreachable")

    monkeypatch.setattr(dr.store, "insert_records", failing)
    with pytest.raises(RuntimeError):
        await _review(BEN)
    assert people.restamps == [] and people.m.op.world.records == []
    monkeypatch.setattr(dr.store, "insert_records", inserted)
    await _review(BEN)
    (record,) = people.m.op.world.records
    assert record.fields == ("owner",) and len(people.restamps) == 1


async def test_a_repeated_confirm_finishes_the_restamp_its_record_names(people: _People) -> None:
    people.moves = True
    first = await _review(BEN)
    assert first.changed and people.restamps == []
    people.moves = False
    again = await _review(BEN)
    (stamp,) = people.restamps
    assert stamp["record"]["owner_basis"] == "reviewed"
    (record,) = people.m.op.world.records  # the repeat writes no record of its own
    assert again.changed and again.review_id == record.review_id
    assert again.stored_people is not None and again.stored_people.owner_basis == "reviewed"
    assert not (await _review(BEN)).changed


async def test_a_repeated_confirm_restamps_no_field_its_record_leaves_out(
    people: _People,
) -> None:
    """A confirm made before every server kept the people fields names none, so its
    repeat restamps none."""
    people.ready = False
    await _review(BEN)
    people.ready = True
    assert not (await _review(BEN)).changed
    assert people.restamps == [] and people.m.op.world.records[0].fields == ()


async def test_a_repeated_confirm_restamps_nothing_where_a_confirm_is_closed(
    people: _People,
) -> None:
    """Fails when a repeat restamps the people of a decision a confirm is refused on: one
    marked wrong since."""
    people.moves = True
    await _review(BEN)
    people.moves = False
    await _mark(CARL)  # a namespace admin marks it wrong
    assert people.m.op.head.status == "rejected"
    assert not (await _review(BEN)).changed
    assert people.restamps == [] and people.record["owner_basis"] == "field"


# accept and decline


def test_a_revision_id_goes_only_with_accept_or_decline() -> None:
    DecisionReviewInput(
        org="o", namespace="ns", memory_id=MID, action="decline", proposed_revision_id="p1"
    )
    with pytest.raises(pydantic.ValidationError):
        DecisionReviewInput(
            org="o", namespace="ns", memory_id=MID, action="accept", proposed_revision_id="p" * 65
        )


@pytest.mark.parametrize(("action", "pid"), [("accept", ""), ("confirm", "p1")])
async def test_a_revision_id_with_the_wrong_action_is_refused(
    people: _People, action: str, pid: str
) -> None:
    people.propose()
    hashed = {} if action == "confirm" else {"if_match_sha256": SHA}
    with pytest.raises(ValidationError) as e:
        await _review(BEN, action, proposed_revision_id=pid, **hashed)
    assert e.value.to_detail()["reason"] == "proposed_revision_id"


async def test_a_writer_accepts_the_revision_as_the_current_version(people: _People) -> None:
    people.propose()
    out = await _decide(BEN, "accept")
    (write,) = people.rewrites
    assert write["valid_at"] == SAID
    assert write["payload"]["outcome"] == PROPOSED["outcome"]
    assert people.pinned == ["rec-1"]
    (record,) = people.m.op.world.records
    assert (record.action, record.fields, record.sha256_before) == ("correct", ("outcome",), SHA)
    assert people.states == ["accepted"]
    assert out.changed and out.confirmation.state == "corrected"
    assert out.review_id == record.review_id
    # A repeat writes nothing and answers the caller's own record.
    again = await _decide(BEN, "accept", sha=served_content_sha256(people.m.op.head.value))
    assert not again.changed and again.review_id == record.review_id
    assert len(people.rewrites) == 1


@pytest.mark.parametrize("state", ["pending", "accepted", "declined"])
async def test_a_revision_of_a_decision_stored_in_the_shadow_is_declined_and_never_accepted(
    people: _People, state: str
) -> None:
    """A decision's row stored in the namespace's derived shadow while its proposed revision
    waits under the namespace (`decision_proposals.stored_key`), the key the review queue
    serves it by, beside the decision's active record, which is kept there alone. Fails when
    an accept, of a revision in any state, one already accepted included, answers anything
    but 422 `label_too_wide` with `cause: record`, naming no namespace, as
    memory.update_by_id and memory.restore refuse a revision of such a row: answered as a
    repeat, it could name a standing review of the caller's on a version they do not read.
    Fails too when the accept writes anything or takes the review lease, since a version
    written from the shadow's row would be stored apart from the record its namespace keeps;
    or when decision.review looks a pending revision up under the name the row is stored in,
    so a decline answers that the decision holds no such revision."""
    head = people.m.op.head
    shadow = shadow_of("ns")
    people.m.op.held[MID] = shadow
    people.m.op.world.heads[MID] = head.model_copy(update={"namespace": shadow, "label_set_id": 21})
    named = ("ns", head.agent, head.user_id, head.session_id, head.memory_key)
    people.propose(key=named, state=state)
    with pytest.raises(LabelTooWideError) as e:
        await _decide(BEN, "accept")
    _assert_stored_apart(e.value)
    assert (people.rewrites, people.states, people.m.op.world.records) == ([], [], [])
    assert people.m.op.world.leases == []
    if state == "pending":
        out = await _decide(BEN, "decline")
        assert people.states == ["declined"] and out.changed


@pytest.mark.parametrize("action", ["correct", "accept"])
async def test_a_rewrite_of_a_decision_stored_in_the_shadow_writes_nothing_and_shows_nothing(
    people: _People, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """A decision's row stored in the namespace's derived shadow, of which the review queue
    and memory.get offer no correction or accept. Fails when either sent anyway writes
    anything, a correction's dry run included, or answers a caller who reads the row
    anything but 422 `label_too_wide` with `cause: record`, naming no namespace, refused
    before the review lease and before the version and hash preconditions, so a stale
    `if_version` or `if_match_sha256` gets the 422 too, not a 409; or when the answer
    tells a caller the label leaves the row out more than it tells of an id nobody holds."""
    head = people.m.op.head
    shadow = shadow_of("ns")
    people.m.op.held[MID] = shadow
    people.m.op.world.heads[MID] = head.model_copy(update={"namespace": shadow, "label_set_id": 21})
    people.propose(key=("ns", head.agent, head.user_id, head.session_id, head.memory_key))
    fixed = CorrectFields(owner="Dana")

    async def send(sha: str = SHA, **kw: Any) -> Any:
        if action == "accept":
            return await _decide(BEN, "accept", sha=sha, **kw)
        return await _review(BEN, "correct", if_match_sha256=sha, fields=fixed, **kw)

    def nothing_written() -> bool:
        return (people.rewrites, people.states, people.restamps) == ([], [], []) and (
            people.m.op.world.records == [] and people.m.op.world.leases == []
        )

    stale_version = str(int(head.version) + 1)
    # A stale hash, then a stale version, then neither.
    tries: list[dict[str, Any]] = [{"sha": OTHER}, {"if_version": stale_version}, {}]
    tries += [{"dry_run": True}] if action == "correct" else []
    for kw in tries:
        with pytest.raises(LabelTooWideError) as e:
            await send(**kw)
        _assert_stored_apart(e.value)
        assert nothing_written()

    async def unread(org: str, ns: str, mid: str, **_: Any) -> None:
        return None  # the caller's label scope holds none of the row's label sets

    monkeypatch.setattr(dr, "live_head_by_id", unread)
    with pytest.raises(NotFoundError) as hidden:
        await send()
    people.m.op.held.clear()
    with pytest.raises(NotFoundError) as missing:
        await send()
    assert hidden.value.to_detail() == missing.value.to_detail() and nothing_written()


@pytest.mark.parametrize("action", ["correct", "accept"])
async def test_a_reader_served_a_shadow_decision_is_refused_its_rewrite_422_not_403(
    people: _People, action: str
) -> None:
    """A caller below writer who is served the decision's row stored in the namespace's
    derived shadow. Fails when a correction or an accept is answered 403 `writer_required`
    rather than 422 `label_too_wide` with `cause: record`: the row is refused before the
    review's rights are judged. Fails too when anything is written or the review lease is
    taken."""
    head = people.m.op.head
    people.m.op.held[MID] = shadow_of("ns")
    people.m.op.world.heads[MID] = head.model_copy(
        update={"namespace": shadow_of("ns"), "label_set_id": 21}
    )
    people.propose(key=("ns", head.agent, head.user_id, head.session_id, head.memory_key))
    people.m.op.writers.clear()
    with pytest.raises(LabelTooWideError) as e:
        if action == "accept":
            await _decide(BEN, "accept")
        else:
            await _review(BEN, "correct", if_match_sha256=SHA, fields=CorrectFields(owner="Dana"))
    _assert_stored_apart(e.value)
    assert (people.rewrites, people.states, people.restamps) == ([], [], [])
    assert people.m.op.world.records == [] and people.m.op.world.leases == []


@pytest.mark.parametrize("holder", ["none", "namespace"])
@pytest.mark.parametrize("action", ["correct", "accept"])
async def test_a_shadow_decision_is_refused_to_a_caller_it_serves_and_missing_to_others(
    people: _People, monkeypatch: pytest.MonkeyPatch, action: str, holder: str
) -> None:
    """Two worlds, one caller sending a correction or an accept. In the first the
    decision's row is stored in the namespace's derived shadow; in the second no decision
    holds the id, the row deleted since. A caller the first world serves the row to is
    answered 422 `label_too_wide`, `cause: record`, on the row read before the review
    lease, with no lease taken and no read past it. A caller whose label scope leaves the
    row out finds it in no namespace (`none`), or in the namespace, as a revision that
    moved the id leaves it under both names, with no head the caller reads there
    (`namespace`). Fails when that caller's answer differs from the second world's under
    the same holder: in its detail, in its `Server-Timing` store parts, which a missing
    row's answer leaves out, or in the reads made before the refusal; or when anything
    is written or audited in either world."""
    from server.core import request_work

    head = people.m.op.head
    people.m.op.held[MID] = shadow_of("ns")
    people.m.op.world.heads[MID] = head.model_copy(
        update={"namespace": shadow_of("ns"), "label_set_id": 21}
    )
    people.propose(key=("ns", head.agent, head.user_id, head.session_id, head.memory_key))
    calls: list[str] = []
    for name in ("namespace_for_id", "live_head_by_id", "live_writer_record"):
        held = getattr(dr, name)

        async def noted(*a: Any, _held: Any = held, _name: str = name, **kw: Any) -> Any:
            calls.append(_name)
            return await _held(*a, **kw)

        monkeypatch.setattr(dr, name, noted)

    async def unread(org: str, ns: str, mid: str, **_: Any) -> None:
        calls.append("live_head_by_id")
        return None  # the caller's label scope holds none of the row's label sets

    async def send(refused: type[LoomServerError]) -> tuple[dict[str, Any], bool, list[str]]:
        calls.clear()
        with request_work.bind(request_work.RequestWork()):
            with pytest.raises(refused) as e:
                if action == "accept":
                    await _decide(BEN, "accept")
                else:
                    fixed = CorrectFields(owner="Dana")
                    await _review(BEN, "correct", if_match_sha256=SHA, fields=fixed)
            withheld = request_work.store_parts_withheld()
        return e.value.to_detail(), withheld, list(calls)

    served, _, served_reads = await send(LabelTooWideError)
    assert (served["reason"], served["cause"], served["namespaces"]) == (
        "label_too_wide",
        "record",
        [],
    )
    assert served_reads == ["namespace_for_id", "live_head_by_id"]
    assert people.m.op.world.leases == []
    read_by_id = dr.live_head_by_id
    if holder == "none":
        people.m.op.held.clear()
    else:
        people.m.op.held[MID] = "ns"
        monkeypatch.setattr(dr, "live_head_by_id", unread)
    hidden = await send(NotFoundError)
    monkeypatch.setattr(dr, "live_head_by_id", read_by_id)
    del people.m.op.world.heads[MID]  # the second world: nothing to serve at the id
    missing = await send(NotFoundError)
    assert hidden == missing and hidden[1]
    assert hidden[2] == (
        ["namespace_for_id"] if holder == "none" else ["namespace_for_id", "live_head_by_id"]
    )
    assert (people.rewrites, people.states, people.restamps) == ([], [], [])
    assert people.m.op.world.records == [] and people.m.op.world.audits == []


def _assert_stored_apart(refused: LabelTooWideError) -> None:
    """The refusal of a revision of a decision's row stored in a derived shadow, as
    memory.update_by_id and memory.restore answer one (`labels.refuse_kind_row_in_shadow`):
    422 `label_too_wide`, `cause: record`, `limit` 0, naming no namespace."""
    detail = refused.to_detail()
    assert refused.status_code == 422
    assert (detail["reason"], detail["cause"], detail["limit"]) == ("label_too_wide", "record", 0)
    assert detail["namespaces"] == []
    assert str(refused) == labels.KIND_ROW_SHADOW_TEXT.replace("{op}", "decision.review")


async def test_a_persons_confirm_of_a_decision_stored_in_the_shadow_turns_its_leads_reviewed(
    people: _People,
) -> None:
    """Fails when a person's confirm of a decision a labelled write stored in the derived
    shadow reads its active record, or rewrites it, under the name the row is stored in:
    the record is kept under the namespace alone, so the confirm would leave its people
    fields unconfirmed."""
    head = people.m.op.head
    shadow = shadow_of("ns")
    people.m.op.held[MID] = shadow
    people.m.op.world.heads[MID] = head.model_copy(update={"namespace": shadow, "label_set_id": 21})
    out = await _review(BEN)
    (stamp,) = people.restamps
    assert (stamp["record_id"], stamp["record"]["owner_basis"]) == ("rec-1", "reviewed")
    (record,) = people.m.op.world.records
    assert (record.action, record.fields) == ("confirm", ("owner",))
    assert out.stored_people is not None and out.stored_people.owner_basis == "reviewed"


async def test_an_accept_with_a_note_drawn_from_items_is_refused(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an accept keeps a note per-item reads attribute on the review record it
    writes, served to the namespace's writers, or when a bare accept, which writes only
    the proposed revision, is refused."""
    asked: list[str] = []

    async def drawn(ctx: Any) -> None:
        asked.append(ctx.op.name)
        raise DerivedFromMirrorError(labels.DECISION_FROM_ITEMS_TEXT, namespaces=())

    monkeypatch.setattr(dr.labels, "refuse_drawn_from_items", drawn)
    people.propose()
    with pytest.raises(DerivedFromMirrorError):
        await _decide(BEN, "accept", note="Matches the thread")
    assert asked == ["decision.review"]
    assert people.m.op.world.records == [] and people.rewrites == [] and people.states == []
    await _decide(BEN, "accept")
    assert asked == ["decision.review"] and people.states == ["accepted"]
    assert [r.action for r in people.m.op.world.records] == ["correct"]


async def test_an_accept_sends_the_decisions_lineage_links(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an accept, which writes the decision a new version, leaves the version's
    `supersedes` link to the decision's next lineage event, sends the set before it
    releases the review lease the send takes, or sends one for a review that wrote no
    version: a repeated accept or a decline."""
    sent: list[tuple[str, str, str, str]] = []

    async def assert_set(org: str, ns: str, key: str, **kw: Any) -> bool:
        sent.append((org, ns, key, people.m.op.world.leases[-1]))
        return True

    monkeypatch.setattr(dr.decision_lineage_links, "assert_set", assert_set)
    people.propose()
    await _decide(BEN, "accept")
    assert sent == [("o", "ns", "decision:redis", f"release decision_review:o:{MID}")]
    await _decide(BEN, "accept", sha=served_content_sha256(people.m.op.head.value))
    people.propose(proposal_id="p2", base="rec-2")
    await _decide(BEN, "decline", "p2")
    assert people.states == ["accepted", "declined"] and len(sent) == 1


async def test_a_revision_of_an_earlier_version_is_only_declined(people: _People) -> None:
    people.propose(base="rec-0")
    with pytest.raises(PreconditionFailedError) as e:
        await _decide(BEN, "accept")
    assert e.value.to_detail()["reason"] == "proposed_revision_stale"
    assert people.rewrites == [] and people.states == []
    out = await _decide(BEN, "decline")
    assert people.states == ["declined"]
    assert (out.changed, out.review_id) == (True, "")
    assert people.m.op.world.records == []


@pytest.mark.parametrize("state", ["pending", "accepted", "declined"])
async def test_a_reader_neither_accepts_nor_declines(people: _People, state: str) -> None:
    """Fails when a caller below writer is answered a decided revision's repeat rather
    than refused."""
    people.propose(state=state)
    people.m.op.writers.clear()
    for action in ("accept", "decline"):
        with pytest.raises(AuthInsufficientError) as e:
            await _decide(ANA, action)
        assert e.value.to_detail()["reason"] == "writer_required"
    assert people.states == [] and people.rewrites == []


@pytest.mark.parametrize("state", ["pending", "accepted", "declined"])
async def test_a_reader_is_refused_both_on_a_decision_marked_wrong(
    people: _People, state: str
) -> None:
    """Fails when a caller below writer is answered by the decision's state, marked wrong
    or a decided revision's repeat, rather than refused writer_required."""
    people.propose(state=state)
    await _mark(BEN)
    assert people.m.op.head.status == "rejected"
    for action in ("accept", "decline"):
        with pytest.raises(AuthInsufficientError) as e:
            await _decide(ANA, action)
        assert e.value.to_detail()["reason"] == "writer_required"
    assert people.states == [] and people.rewrites == []


async def test_a_decided_revision_is_settled_only_as_it_was_decided(people: _People) -> None:
    people.propose(state="declined")
    # A decline of a declined revision, a retry or another person's, writes nothing.
    assert not (await _decide(BEN, "decline")).changed
    assert people.states == []
    with pytest.raises(PreconditionFailedError) as e:
        await _decide(BEN, "accept")
    assert e.value.to_detail()["reason"] == "no_pending_revision"
    with pytest.raises(PreconditionFailedError):
        await _decide(BEN, "decline", pid="p9")


async def test_an_accepted_revision_keeps_its_quoted_owner(people: _People) -> None:
    people.propose(record_json=json.dumps({**PROPOSED, "owner_basis": "stated"}))
    await _decide(BEN, "accept")
    assert people.rewrites[0]["payload"]["owner_basis"] == "stated"


async def test_accept_and_decline_wait_for_every_server_to_keep_versions(
    people: _People,
) -> None:
    people.propose()
    people.ready = False
    with pytest.raises(OverloadedError) as e:
        await _decide(BEN, "decline")
    assert e.value.to_detail()["reason"] == "rollout_incomplete"
    assert people.states == []


async def test_the_audit_row_names_the_revision(people: _People) -> None:
    people.propose()
    inp = DecisionReviewInput(
        org="o", namespace="ns", memory_id=MID, action="decline", proposed_revision_id="p1"
    )
    out = (await _decide(BEN, "decline")).model_dump()
    assert dr.review_audit_subject(inp, out)["proposed_revision_id"] == "p1"


async def test_a_participant_decides_a_per_item_revision_under_the_collection_and_says_why(
    people: _People, per_item: _PerItem
) -> None:
    """Fails when an accept or a decline of a per-item decision's revision by a reader who
    took part in its governing item is not answered under the collection with
    `review_rule: participant`, or when the audit row does not record the rule that let a
    reader take a writer's action."""
    people.m.op.writers.clear()
    people.m.op.facts = _facts()  # the quoted item records nobody: only the governing item counts
    people.record_id, people.version = "r1", 1  # the governing item's active record
    per_item.participants = {GOVERNING: (frozenset({"ana@acme.com"}), frozenset())}
    for pid, action in (("p1", "accept"), ("p2", "decline")):
        people.propose(proposal_id=pid, base="r1")  # over the active record `per_item` holds
        out = await _decide(ANA, action, pid)
        assert (out.namespace, out.review_rule, out.changed) == ("ns", "participant", True)
        inp = DecisionReviewInput(
            org="o", namespace="ns", memory_id=MID, action=action, proposed_revision_id=pid
        )
        subject = dr.review_audit_subject(inp, out.model_dump(mode="json"))
        assert subject["review_rule"] == "participant"
    assert people.states == ["accepted", "declined"]


# The class a reviewer's version stores, and the class the answer names


def _classed(people: _People, *, row: str, record: str) -> None:
    """The decision's row stores the class `row` and its record the class `record`."""
    heads = people.m.op.world.heads
    heads[MID] = heads[MID].model_copy(update={"source_class": row})
    people.record_class = record


def _declared(people: _People, monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The class each version a review writes declares: the review's write goes through
    `decision.rewrite_decision`, whose row and record write is the fixture's."""
    from server.memory.app import decision

    declared: list[str | None] = []
    move_head = dr.rewrite_decision

    async def rewrite(row: Any, writer: Any, payload: Any, **kw: Any) -> WrittenDecision:
        async def write(**fields: Any) -> WrittenDecision:
            declared.append(fields["source_class"])
            written: WrittenDecision = await move_head(row, writer, payload, **kw)
            return written

        monkeypatch.setattr(decision, "_write_decision", write)
        return await decision.rewrite_decision(row, writer, payload, **kw)

    monkeypatch.setattr(dr, "rewrite_decision", rewrite)
    return declared


@pytest.mark.parametrize("action", ["correct", "accept"])
@pytest.mark.parametrize(
    ("record", "written"),
    [("imported", "imported"), ("external", "external"), ("asserted", None), ("", None)],
    ids=["imported", "external", "asserted", "unclassed"],
)
async def test_a_reviewers_version_keeps_the_class_its_record_is_read_by(
    people: _People,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    record: str,
    written: str | None,
) -> None:
    """Fails when a reviewer's correction or an accepted revision over a record that
    stores a copied class, under a row a write in Loom replaced, declares none for the
    version it writes: the version keeps the record's text and would store it as written
    in Loom. A record written in Loom, and one that stores no class, declare none under
    such a row. The revision accepted here stores no class of its own."""
    _classed(people, row="asserted", record=record)
    declared = _declared(people, monkeypatch)
    if action == "accept":
        people.propose()
        await _decide(BEN, "accept")
    else:
        fields = CorrectFields(outcome="Keep the cache")
        await _review(BEN, "correct", if_match_sha256=SHA, fields=fields)
    assert declared == [written]


@pytest.mark.parametrize(
    ("stated", "held", "written"),
    [
        ("external", "asserted", "external"),
        ("derived", "asserted", "derived"),
        ("external", "derived", "external"),
        ("derived", "derived", "derived"),
        ("external", "imported", "imported"),
        ("derived", "imported", "imported"),
        ("external", "external", "external"),
        ("derived", "external", "external"),
        ("imported", "external", "imported"),
        ("", "asserted", None),
        ("", "derived", "derived"),
        ("", "imported", "imported"),
        ("", "external", "external"),
        ("observed", "asserted", None),
    ],
)
async def test_an_accepted_revision_stores_the_strictest_class_of_its_statement_and_its_decision(
    people: _People,
    monkeypatch: pytest.MonkeyPatch,
    stated: str,
    held: str,
    written: str | None,
) -> None:
    """An accepted revision declares, for the version it writes, the strictest of the
    class its proposal stores and the decision's, as the same statement written as a
    version does (`decision.kept_class`). `stated` is the class the proposal stores,
    `held` the class of the decision's row and record. A document's proposal that stores
    no class, or a class of Loom's own text that no write may declare, adds none: the
    version declares the decision's class alone. Fails when the version declares another
    class."""
    from server.memory.app import decision
    from server.memory.domain.provenance import is_declarable

    _classed(people, row=held, record=held)
    declared = _declared(people, monkeypatch)
    people.propose(source_class=stated)
    await _decide(BEN, "accept")
    assert declared == [written]
    decided = SimpleNamespace(source_class=held)
    own = stated if is_declarable(stated) else None
    assert written == decision.kept_class(own, decided, decided)


async def test_an_accepted_revision_of_a_class_loom_does_not_know_is_stored_imported(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A class the proposal stores that Loom does not know is read as `imported`, as
    such a class on the row or the record is (`provenance.strictest_of`). Fails when the
    accept declares the decision's class alone."""
    _classed(people, row="asserted", record="asserted")
    declared = _declared(people, monkeypatch)
    people.propose(source_class="mirrored")
    await _decide(BEN, "accept")
    assert declared == ["imported"]


async def test_an_accepted_revision_of_a_pull_request_that_stores_no_class_is_stored_external(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A proposal that stores no class names its statement's class by its source: a pull
    request's statement declares `external` at most, so its accept adds `external`.
    Fails when such an accept declares the decision's class alone."""
    _classed(people, row="asserted", record="asserted")
    declared = _declared(people, monkeypatch)
    people.propose(source_class="", source_uri="pr:github.com/acme/shop#7")
    await _decide(BEN, "accept")
    assert declared == ["external"]


async def test_an_accepted_revision_of_a_pull_request_keeps_the_class_it_stores(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pull request's proposal that stores a class is accepted with that class: a
    trusted author's statement declares `derived`. Fails when the accept reads the
    address before the stored class and adds `external`."""
    _classed(people, row="asserted", record="asserted")
    declared = _declared(people, monkeypatch)
    people.propose(source_class="derived", source_uri="pr:github.com/acme/shop#7")
    await _decide(BEN, "accept")
    assert declared == ["derived"]


async def test_a_correction_declares_no_class_of_a_pending_revision(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reviewer's correction, which writes no source's text, declares for
    its version the class of the pending revision it does not accept."""
    _classed(people, row="asserted", record="asserted")
    declared = _declared(people, monkeypatch)
    people.propose(source_class="external")
    fields = CorrectFields(outcome="Keep the cache")
    await _review(BEN, "correct", if_match_sha256=SHA, fields=fields)
    assert declared == [None]


@pytest.mark.parametrize(
    ("row", "record", "named"),
    [
        ("asserted", "imported", "imported"),
        ("asserted", "external", "external"),
        ("external", "imported", "imported"),
        ("asserted", "asserted", ""),
        ("asserted", "", ""),
        ("external", "asserted", "external"),
        ("", "asserted", "imported"),
    ],
    ids=[
        "imported record",
        "external record",
        "imported record, external row",
        "written in loom",
        "unclassed record",
        "external row",
        "unclassed row",
    ],
)
async def test_a_review_answer_names_the_class_its_stored_people_are_read_by(
    people: _People, row: str, record: str, named: str
) -> None:
    """Fails when the answer that serves the people a decision's record stores names the
    class of the decision's row alone: a person the writer of a copied record sent would
    be read as written in Loom after a write in Loom replaced that row. A record that
    stores no class is read by its row."""
    _classed(people, row=row, record=record)
    out = await _review(BEN, "confirm")
    assert out.stored_people is not None and out.stored_people.owner == "Priya"
    assert out.source_class == named


async def test_a_review_answer_with_no_stored_people_names_its_rows_class(
    people: _People,
) -> None:
    """Fails when an answer that serves none of the record's people (a mark, which reads
    no record) names anything but the copied class of the decision's row."""
    _classed(people, row="external", record="imported")
    out = await _mark()
    assert out.stored_people is None and out.source_class == "external"
