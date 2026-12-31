"""The key's revision a decision version is stamped with: read inside the write's own
consistency (`ch.sequential_reads_active`) by `decision_current.retire_versions`, by a
removal's version purge before it deletes a record, and by a history version's write,
which keeps the ordinal where it is."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from server.core import audit_label
from server.core.ch import sequential_reads_active
from server.core.errors import PreconditionFailedError
from server.memory.api.models_decision import DecisionRecordInput
from server.memory.app import decision, decision_current
from server.memory.app import records as records_app
from server.memory.domain.decision_people import (
    People,
    PersonRef,
    people_tags,
    read_people,
    to_record,
)
from server.memory.domain.decision_removal import VersionPlan, VersionStep
from server.memory.domain.decision_schema import SCHEMA_FIELDS
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import WriterRecord, records
from server.memory.store.records import KindRecord, RecordHistory
from tests.unit._audit_served import served_with_and_without
from tests.unit.ch_fake import RecordingCH

T0 = datetime(2026, 6, 1, 8, 0, tzinfo=UTC)
KEY = "decision:design_joins_hash_join_memory"
ME = (EXTRACTOR_AGENT, "-", "-")
MID = "00000000-0000-0000-0000-0000000000a1"
# The row move itself, which `_Reads` stands in for.
_MOVE_ROW = decision_current._move_row
# The row write itself, which `_row_writes` stands in for.
_SET_ROW = decision.set_decision_row
# The closed record write itself, which `_Reads` stands in for.
_WRITE_CLOSED = records_app.write_closed_record


def _at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def _held(
    rid: str,
    said: float,
    status: str = "superseded",
    to: float | None = None,
    source_class: str = "derived",
) -> KindRecord:
    return KindRecord(
        KEY,
        ME,
        rid,
        json.dumps({"outcome": rid, "category": "design:joins", "scenario": "Hash join memory"}),
        _at(said),
        status,
        _at(said),
        None if to is None else _at(to),
        100 + int(said),
        source_class,
    )


class _Reads:
    def __init__(self, mp: pytest.MonkeyPatch, held: list[KindRecord], ordinal: int) -> None:
        self.ordinal_scopes: list[bool] = []
        self.restamps: list[dict[str, Any]] = []
        self.closed: list[Any] = []
        # The removals each closed record was written with.
        self.closed_removals: list[tuple[str, ...]] = []
        # The (event type, subject) of each audit row, and each row move asked for.
        self.audits: list[tuple[str, Any]] = []
        self.moves: list[str] = []
        # Whether every record moved since its read: a restamp then lands none.
        self.moved = False
        # Words the blacklist refuses in a record's fields.
        self.blacklisted: set[str] = set()

        async def history(org: str, ns: str, schema: str, writers: Any, **kw: Any) -> Any:
            return list(held)

        async def ordinal_of(org: str, ns: str, keys: list[str], **kw: Any) -> Any:
            self.ordinal_scopes.append(sequential_reads_active())
            return {KEY: RecordHistory(ordinal, "{}", T0, "-", "-", 1, False)}

        async def restamp(org: str, ns: str, schema: str, key: str, changes: Any, **kw: Any) -> int:
            self.restamps.append(dict(changes))
            return 0 if self.moved else len(changes)

        async def closed(inp: Any, removals: Any = (), *, before: Any = None) -> str:
            # As the write: its caller's write runs before the version is stored.
            if before is not None:
                await before()
            self.closed.append(inp)
            self.closed_removals.append(tuple(removals))
            return "rid-closed"

        async def nothing(*a: Any, **kw: Any) -> None:
            return None

        async def unmoved(
            org: str, ns: str, key: str, current: Any, record: Any, before: Any, label: Any
        ) -> bool:
            self.moves.append(current.record_id)
            return False

        async def emit(event_type: str, *, subject: Any = None, **kw: Any) -> str:
            self.audits.append((event_type, subject))
            return "h"

        async def no_policy(org: str) -> dict[Any, int]:
            return {}

        async def enforce(*, org: str, namespace: str, value: str, policy: Any = None) -> None:
            if any(word in value for word in self.blacklisted):
                raise HTTPException(status_code=422, detail={"code": "BLACKLISTED"})

        from server.memory.app import blacklist_guard
        from server.observability import audit

        mp.setattr(records, "kind_record_history", history)
        mp.setattr(records, "held_decision_record_history", ordinal_of)
        mp.setattr(decision_current, "restamp_records", restamp)
        mp.setattr(decision_current, "_move_row", unmoved)
        mp.setattr(audit, "emit", emit)
        mp.setattr(records_app, "restamp_records", restamp)
        mp.setattr(records_app, "write_closed_record", closed)
        mp.setattr(decision, "ensure_kind_schema", nothing)
        mp.setattr(blacklist_guard, "capture_policy", no_policy)
        mp.setattr(blacklist_guard, "enforce_on_insert", enforce)


async def test_a_settle_reads_the_ordinal_inside_the_scope_and_stamps_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_held("v1", 1, to=2), _held("v2", 2, "active")], ordinal=2)
    assert await decision_current.retire_versions("o", "ns", KEY, ["v2"], row=None) == "v1"
    assert reads.ordinal_scopes == [True]
    (changes,) = reads.restamps
    assert changes["v1"].record_json["revision"] == 3 and changes["v1"].status == "active"
    assert changes["v2"].status == "tombstoned"
    ((event, subject),) = reads.audits
    assert event == decision_current.VERSION_AUDIT
    assert subject == {
        "memory_key": KEY,
        "action": "settled",
        "record_id": "v1",
        "retired_record_ids": ["v2"],
        "row_moved": False,
    }


async def test_a_settle_that_changes_nothing_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_held("v1", 1, to=2), _held("v2", 2, "active")], ordinal=2)
    assert await decision_current.retire_versions("o", "ns", KEY, [], row=None) == "v2"
    assert reads.restamps == [] and reads.ordinal_scopes == [True] and reads.audits == []
    assert reads.moves == ["v2"]


async def test_a_settle_under_a_row_a_person_stands_behind_leaves_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a settle told the row keeps its text (`move_row` False) writes the
    current version's text over it."""
    reads = _Reads(monkeypatch, [_held("v1", 1, to=2), _held("v2", 2, "active")], ordinal=2)
    assert (
        await decision_current.retire_versions("o", "ns", KEY, ["v2"], move_row=False, row=None)
        == "v1"
    )
    assert reads.moves == [] and len(reads.restamps) == 1


def _unsaid(r: KindRecord) -> KindRecord:
    """`r` as a version mined before versions were kept stores it: no said time."""
    return r._replace(valid_at=None)


async def test_a_version_with_no_said_time_takes_the_one_its_author_edge_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_unsaid(_held("v1", 9, "active"))], ordinal=2)
    assert await decision_current.stamp_said("o", "ns", KEY, "v1", _at(1), row=None) == _at(1)
    (changes,) = reads.restamps
    assert changes["v1"].valid_at == _at(1).replace(tzinfo=None)
    assert changes["v1"].read_version == 109
    assert [(e, s["action"]) for e, s in reads.audits] == [
        (decision_current.VERSION_AUDIT, "said_time")
    ]


async def test_a_said_time_never_orders_the_active_version_before_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the said time stored on the active version is before the start of a
    version it superseded: the next settle would make the older version current again.
    The intervals are re-tiled with it."""
    held = [_unsaid(_held("v1", 3, to=9)), _unsaid(_held("v2", 9, "active"))]
    reads = _Reads(monkeypatch, held, ordinal=2)
    assert await decision_current.stamp_said("o", "ns", KEY, "v2", _at(1), row=None) == _at(3)
    (changes,) = reads.restamps
    assert changes["v2"].valid_at == _at(3).replace(tzinfo=None)
    assert changes["v1"].valid_to == _at(3).replace(tzinfo=None)
    assert {c.status for c in changes.values()} == {records_app.UNSET}


# A decision's row that carries the removal entry of the document it was mined from.
REMOVAL = "docs#2:default_label"
DECISION_ROW = SimpleNamespace(
    org="o",
    namespace="ns",
    memory_key=KEY,
    input_namespaces=[],
    label_set_id=0,
    reach_removed=[REMOVAL],
)


async def _served(mp: pytest.MonkeyPatch, subject: dict[str, Any]) -> list[bool]:
    """Whether a reader that holds the removal entry, then one it hides, is served the
    `decision.version` row `subject` is stored as."""
    return await served_with_and_without(
        mp, decision_current.VERSION_AUDIT, "o", "ns", subject, REMOVAL
    )


@pytest.mark.parametrize("action", ["said_time", "settled"])
async def test_a_version_row_of_a_decision_with_a_removal_is_served_only_to_its_readers(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """A said time stored, or a settle, on a decision whose row carries its document's
    removal entry, as `loom decisions extract` writes them outside any request, where no
    note of the decision's row reaches the audit row. Fails when the row carries no label
    of the decision's row its caller gave: every reader of the namespace would be served
    it, a reader the removal hides included. A reader that holds the entry is."""
    if action == "said_time":
        reads = _Reads(monkeypatch, [_unsaid(_held("v1", 9, "active"))], ordinal=2)
        said = await decision_current.stamp_said("o", "ns", KEY, "v1", _at(1), row=DECISION_ROW)
        assert said == _at(1)
    else:
        reads = _Reads(monkeypatch, [_held("v1", 1, to=2), _held("v2", 2, "active")], ordinal=2)
        settled = await decision_current.retire_versions("o", "ns", KEY, ["v2"], row=DECISION_ROW)
        assert settled == "v1"
    ((event, subject),) = reads.audits
    assert (event, subject["action"]) == (decision_current.VERSION_AUDIT, action)
    assert subject[audit_label.FIELD] == [audit_label.label_of(DECISION_ROW)]
    assert await _served(monkeypatch, subject) == [True, False]


async def test_a_version_that_stores_a_said_time_is_not_stamped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_held("v1", 9, "active")], ordinal=2)
    assert await decision_current.stamp_said("o", "ns", KEY, "v1", _at(1), row=None) is None
    assert reads.restamps == [] and reads.audits == []


async def test_a_history_version_keeps_the_ordinal_and_is_stitched_by_said_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_held("v1", 1, to=3), _held("v3", 3, "active")], ordinal=2)
    row = _decision_row()
    writer = WriterRecord(*ME, reads_record("v3"), _at(3), "derived", "rec-3", 3)
    inp = DecisionRecordInput(
        org="o",
        namespace="ns",
        agent=EXTRACTOR_AGENT,
        category="design:joins",
        scenario="Hash join memory",
        outcome="Spill at half the limit",
        reasoning="It runs out of memory",
    )
    rid = await decision.write_version(row, writer, inp, _people(), said_at=_at(2), history=True)
    assert rid == "rid-closed" and reads.ordinal_scopes == [True]
    (closed,) = reads.closed
    assert closed.fields["revision"].value == 2
    # The people the extractor checked, as they were mined.
    assert closed.fields["owner"].value == "Ben Ode"
    assert closed.fields["decision_maker_basis"].value == "stated"
    assert closed.valid_at == _at(2) and closed.valid_to == _at(3)
    # Stored as the current version's record is, with no memory id.
    assert closed.memory_id is None
    (changes,) = reads.restamps
    assert changes["v1"].valid_to == _at(2).replace(tzinfo=None)
    assert changes["v1"].read_version == 101


async def test_a_history_version_over_a_moved_version_before_it_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a history version is written while the version said before it moved
    since its read and could not be closed at its said time: the two intervals would
    overlap, and a placement read again would write the history version twice."""
    reads = _Reads(monkeypatch, [_held("v1", 1, to=3), _held("v3", 3, "active")], ordinal=2)
    reads.moved = True
    row = _decision_row()
    writer = WriterRecord(*ME, reads_record("v3"), _at(3), "derived", "rec-3", 3)
    with pytest.raises(PreconditionFailedError):
        await decision.write_version(row, writer, _inp(), _people(), said_at=_at(2), history=True)
    assert len(reads.restamps) == 1 and reads.closed == []


def _closed_writes(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    """The closed record write itself, in place of the stand-in of `_Reads`, over the
    decision schema's fields: the client its inserts reach."""
    declared = [
        {
            "field_name": f["name"],
            "field_type": f["type"],
            "required": bool(f.get("required")),
            "enum_values": list(f.get("enum_values") or []),
        }
        for f in SCHEMA_FIELDS
    ]

    async def active_schema(org: str, namespace: str, name: str) -> tuple[Any, ...]:
        return "s1", declared, {str(f["field_name"]): f for f in declared}, ""

    ch = RecordingCH(strict=False)
    monkeypatch.setattr(records_app, "write_closed_record", _WRITE_CLOSED)
    monkeypatch.setattr(records_app, "_active_schema", active_schema)
    monkeypatch.setattr(records_app, "get_client", lambda: ch)
    return ch


async def test_a_history_version_a_field_refuses_closes_no_version_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a history version whose record a field refuses is refused after the
    version said before it is closed at its said time: that version would end there with
    no version after it. The record's fields are checked first, and nothing is written."""
    reads = _Reads(monkeypatch, [_held("v1", 1, to=3), _held("v3", 3, "active")], ordinal=2)
    ch = _closed_writes(monkeypatch)
    writer = WriterRecord(*ME, reads_record("v3"), _at(3), "derived", "rec-3", 3)
    target = json.loads(writer.record_json)
    payload = decision.version_payload(_inp(), _people(), target, said_at=_at(2))
    with pytest.raises(HTTPException) as refused:
        await decision._write_history(
            _decision_row(), writer, payload | {"success": "maybe"}, _at(2), "derived", target
        )
    assert refused.value.detail["code"] == "BAD_FIELD_VALUE"
    assert reads.restamps == [] and ch.inserted("loom.memory_records") == []


async def test_a_history_version_leaves_out_a_stored_value_its_field_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a history version is refused for a value it keeps from the decision's
    current record that its field refuses, which its source did not state: the version
    said before it is closed, and the version is stored with that field `absent`."""
    reads = _Reads(monkeypatch, [_held("v1", 1, to=3), _held("v3", 3, "active")], ordinal=2)
    ch = _closed_writes(monkeypatch)
    stored = json.loads(reads_record("v3")) | {"scope": "drive/a\ud800b"}
    writer = WriterRecord(*ME, json.dumps(stored), _at(3), "derived", "rec-3", 3)
    row = _decision_row()
    await decision.write_version(row, writer, _inp(), _people(), said_at=_at(2), history=True)
    (changes,) = reads.restamps
    assert changes["v1"].valid_to == _at(2).replace(tzinfo=None)
    (record,) = ch.inserted("loom.memory_records")
    held = json.loads(record["record_json"])
    assert held["scope"] is None and held["outcome"] == "Spill at half the limit"
    states = {f["field_name"]: f["value_state"] for f in ch.inserted("loom.memory_record_fields")}
    assert (states["scope"], states["outcome"]) == ("absent", "value")


def _decision_row(
    reach_removed: tuple[str, ...] = (), source_class: str = "derived"
) -> SimpleNamespace:
    return SimpleNamespace(
        org="o",
        namespace="ns",
        memory_key=KEY,
        memory_id=MID,
        tags=[],
        entities=[],
        reach_removed=list(reach_removed),
        source_class=source_class,
    )


async def test_a_history_version_carries_the_removals_of_the_decisions_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a version said before the current one is stored without the removals the
    decision's row carries: its record holds the decision's category and scenario, which a
    record read would then serve to a reader the removals leave out."""
    reads = _Reads(monkeypatch, [_held("v1", 1, to=3), _held("v3", 3, "active")], ordinal=2)
    writer = WriterRecord(*ME, reads_record("v3"), _at(3), "derived", "rec-3", 3)
    row = _decision_row(reach_removed=("h#1:hr",))
    await decision.write_version(row, writer, _inp(), _people(), said_at=_at(2), history=True)
    assert reads.closed_removals == [("h#1:hr",)]


async def test_a_history_version_in_a_mirror_keeps_an_owner_its_list_refuses_as_a_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a version said before the current one is stored in a mirror without the
    owner check a current version's write makes, so its record would link an owner the
    list of its item does not admit, or when a version outside a mirror is checked."""
    from server.memory.app import decision_review_rights

    reads = _Reads(monkeypatch, [_held("v1", 1, to=3), _held("v3", 3, "active")], ordinal=2)
    checked: list[str] = []
    priors: list[Any] = []

    async def owner_for_write(org: str, namespace: str, payload: Any, prior: Any) -> dict[str, Any]:
        checked.append(namespace)
        priors.append(prior)
        people = read_people(payload, writer_agent=EXTRACTOR_AGENT)
        named = dataclasses.replace(people, owner=PersonRef("Ben Ode", ()))
        return {**payload, **to_record(named)}

    monkeypatch.setattr(decision_review_rights, "owner_for_write", owner_for_write)
    writer = WriterRecord(*ME, reads_record("v3"), _at(3), "derived", "rec-3", 3)
    mirror = "acl-" + "ab" * 12
    row = _decision_row()
    row.namespace = mirror
    await decision.write_version(row, writer, _inp(), _people(), said_at=_at(2), history=True)
    (closed,) = reads.closed
    owner = json.loads(closed.fields["owner_ref"].value)
    assert (checked, owner["name"], owner["keys"]) == ([mirror], "Ben Ode", [])
    # Judged against the current record, whose owner the version may keep.
    assert priors == [json.loads(reads_record("v3"))]
    await decision.write_version(
        _decision_row(), writer, _inp(), _people(), said_at=_at(2), history=True
    )
    assert checked == [mirror]


def reads_record(rid: str) -> str:
    return json.dumps({"outcome": rid, "category": "design:joins", "scenario": "Hash join memory"})


def _people() -> People:
    return People(
        decision_maker=PersonRef("Ana Ruiz", ("pk-ana",)),
        decision_maker_basis="stated",
        owner=PersonRef("Ben Ode", ("pk-ben",)),
        owner_basis="stated",
    )


def _inp() -> DecisionRecordInput:
    return DecisionRecordInput(
        org="o",
        namespace="ns",
        agent=EXTRACTOR_AGENT,
        category="design:joins",
        scenario="Hash join memory",
        outcome="Spill at half the limit",
        reasoning="It runs out of memory",
        tags=["decision:owner:forged"],
    )


async def test_a_current_version_supersedes_at_its_said_time_with_its_people(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a current version is not a decision write over the row read, said at
    its said time and superseding the record read, or when the row would not carry
    exactly the people tags of the people the extractor checked (the row writer derives
    them from the record and drops every other)."""
    from server.memory.app import write as write_mod

    seen: list[dict[str, Any]] = []

    async def write_decision(**kw: Any) -> Any:
        seen.append(kw)
        return decision.WrittenDecision("rid-v2", {}, kw["payload"])

    monkeypatch.setattr(decision, "_write_decision", write_decision)
    monkeypatch.setattr(write_mod, "served_sha256", lambda row: "sha-read")
    row = SimpleNamespace(
        org="o",
        namespace="ns",
        memory_key=KEY,
        memory_id=MID,
        tags=["repo:r1"],
        entities=["hash join", "v1", "acme"],
        source_class="derived",
    )
    writer = WriterRecord(*ME, reads_record("v1"), _at(1), "derived", "rec-1", 1)
    rid = await decision.write_version(
        row, writer, _inp(), _people(), said_at=_at(2), history=False, names=["spill"]
    )
    assert rid == "rid-v2"
    (kw,) = seen
    assert (kw["valid_at"], kw["revises"], kw["if_match_sha256"]) == (_at(2), writer, "sha-read")
    assert "repo:r1" in kw["tags"]
    # The version's names first, then the row's the new text keeps: only v1 wrote "v1".
    assert kw["entities"] == ["spill", "hash join", "acme"]
    people = read_people(kw["payload"], writer_agent=EXTRACTOR_AGENT)
    assert people == _people()
    assert people_tags(people) == ["decision:owner:pk-ben", "decision:maker:pk-ana"]


async def test_a_current_version_over_a_stored_category_its_field_refuses_tags_no_category(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a current version builds its row's tags from a value it keeps from the
    decision's current record that its field refuses: the row is then tagged with a
    category the record stores `absent`. The record is restated before the tags are
    built, so the write gets that field left out and no category tag, and the fields its
    source states as stated."""
    from server.memory.app import write as write_mod

    seen: list[dict[str, Any]] = []

    async def write_decision(**kw: Any) -> Any:
        seen.append(kw)
        return decision.WrittenDecision("rid-v2", {}, kw["payload"])

    monkeypatch.setattr(decision, "_write_decision", write_decision)
    monkeypatch.setattr(write_mod, "served_sha256", lambda row: "sha-read")
    row = SimpleNamespace(
        org="o",
        namespace="ns",
        memory_key=KEY,
        memory_id=MID,
        tags=[],
        entities=[],
        source_class="derived",
    )
    stored = json.loads(reads_record("v1")) | {"category": "design\ud800", "scope": "a\ud800b"}
    writer = WriterRecord(*ME, json.dumps(stored), _at(1), "derived", "rec-1", 1)
    await decision.write_version(row, writer, _inp(), _people(), said_at=_at(2), history=False)
    (kw,) = seen
    assert (kw["payload"]["category"], kw["payload"]["scope"]) == (None, None)
    assert kw["payload"]["outcome"] == "Spill at half the limit"
    assert [t for t in kw["tags"] if t.startswith("decision:category")] == []
    assert kw["tags"][0] == "decision"


async def test_a_current_version_leaves_out_a_refused_category_it_keeps_stripped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a current version takes the category it keeps from the decision's
    current record for one its source stated because it strips it: a stored category its
    field refuses with a blank either side is then judged as sent, and the write refuses
    for a field its source did not state. The value is the record's, left out, and every
    value the version writes is one its field takes."""
    from server.memory.app import write as write_mod

    seen: list[dict[str, Any]] = []

    async def write_decision(**kw: Any) -> Any:
        seen.append(kw)
        return decision.WrittenDecision("rid-v2", {}, kw["payload"])

    monkeypatch.setattr(decision, "_write_decision", write_decision)
    monkeypatch.setattr(write_mod, "served_sha256", lambda row: "sha-read")
    row = SimpleNamespace(
        org="o",
        namespace="ns",
        memory_key=KEY,
        memory_id=MID,
        tags=[],
        entities=[],
        source_class="derived",
    )
    stored = json.loads(reads_record("v1")) | {"category": " design\ud800 "}
    writer = WriterRecord(*ME, json.dumps(stored), _at(1), "derived", "rec-1", 1)
    await decision.write_version(row, writer, _inp(), _people(), said_at=_at(2), history=False)
    (kw,) = seen
    assert kw["payload"]["category"] is None
    assert kw["payload"]["outcome"] == "Spill at half the limit"
    assert [t for t in kw["tags"] if t.startswith("decision:category")] == []
    decision.svc.check_values(kw["payload"])


async def _version_class(
    monkeypatch: pytest.MonkeyPatch,
    *,
    history: bool,
    declared: str | None,
    row: str,
    record: str,
) -> tuple[str | None, str]:
    """The class a version is stored with, and the scenario it keeps, when its source
    declares the class `declared` over a decision whose row stores the class `row` and
    whose live record stores the class `record`: a current version's row and record
    write, or a history version's closed record."""
    from server.memory.app import write as write_mod

    reads = _Reads(monkeypatch, [_held("v1", 1, to=3), _held("v3", 3, "active")], ordinal=2)
    seen: list[dict[str, Any]] = []

    async def write_decision(**kw: Any) -> Any:
        seen.append(kw)
        return decision.WrittenDecision("rid-v2", {}, kw["payload"])

    monkeypatch.setattr(decision, "_write_decision", write_decision)
    monkeypatch.setattr(write_mod, "served_sha256", lambda row: "sha-read")
    writer = SimpleNamespace(
        agent=ME[0],
        user_id=ME[1],
        session_id=ME[2],
        record_json=reads_record("v3"),
        created_at=_at(3),
        source_class=record,
    )
    inp = _inp().model_copy(update={"scenario": "Join memory", "source_class": declared})
    await decision.write_version(
        _decision_row(source_class=row), writer, inp, _people(), said_at=_at(2), history=history
    )
    if history:
        (closed,) = reads.closed
        return closed.source_class, closed.fields["scenario"].value
    (kw,) = seen
    return kw["source_class"], kw["payload"]["scenario"]


_BOTH = pytest.mark.parametrize("history", [False, True], ids=["current", "history"])


@_BOTH
@pytest.mark.parametrize(
    ("declared", "row", "record", "stored"),
    [
        ("derived", "derived", "external", "external"),
        ("derived", "asserted", "imported", "imported"),
        (None, "derived", "external", "external"),
        ("external", "derived", "imported", "imported"),
        ("imported", "derived", "external", "imported"),
        ("derived", "", "derived", "imported"),
    ],
    ids=[
        "external record",
        "imported record under a row written in loom",
        "external record, no class declared",
        "imported record, external source",
        "external record, imported source",
        "unclassed row",
    ],
)
async def test_a_version_of_a_copied_decision_keeps_its_copied_class(
    monkeypatch: pytest.MonkeyPatch,
    history: bool,
    declared: str | None,
    row: str,
    record: str,
    stored: str,
) -> None:
    """Fails when a version a source states of a decision read as copied is stored with
    its source's class alone: the version keeps the decision's category and scenario,
    which its copied record wrote, so a version stored as a model's inference would serve
    that text as written in Loom. Fails too when a source that declares `imported` over
    an `external` decision stores less than `imported`."""
    kept, scenario = await _version_class(
        monkeypatch, history=history, declared=declared, row=row, record=record
    )
    # The scenario is the target record's, not the one the source states.
    assert (kept, scenario) == (stored, "Hash join memory")


@_BOTH
@pytest.mark.parametrize(
    ("declared", "row", "record", "stored"),
    [
        ("derived", "derived", "derived", "derived"),
        ("derived", "derived", "", "derived"),
        (None, "asserted", "asserted", None),
        (None, "derived", "derived", "derived"),
        ("imported", "derived", "derived", "imported"),
        ("external", "derived", "derived", "external"),
    ],
    ids=[
        "an inference",
        "unclassed record",
        "no class declared",
        "no class declared over an inference",
        "imported source",
        "external source",
    ],
)
async def test_a_version_of_a_decision_written_in_loom_stores_the_strictest_class(
    monkeypatch: pytest.MonkeyPatch,
    history: bool,
    declared: str | None,
    row: str,
    record: str,
    stored: str | None,
) -> None:
    """Fails when a version of a decision read as written in Loom is stored with another
    class than the strictest of the one its source declares, its row's and its record's:
    a source that declares none over a model's inference stores `derived`. A record that
    stores no class is read by its row alone."""
    kept, _scenario = await _version_class(
        monkeypatch, history=history, declared=declared, row=row, record=record
    )
    assert kept == stored


def _row_writes(monkeypatch: pytest.MonkeyPatch, row: Any) -> list[dict[str, Any]]:
    """The real row move over `row`, read as the decision's row: each row write it asks."""
    from server.memory.app import write as write_mod

    monkeypatch.setattr(decision_current, "_move_row", _MOVE_ROW)
    writes: list[dict[str, Any]] = []

    async def get_by_key(*a: Any, **kw: Any) -> Any:
        return row

    async def no_edges(*a: Any, **kw: Any) -> list[Any]:
        return []

    async def set_row(**kw: Any) -> None:
        writes.append(kw)

    monkeypatch.setattr(decision_current, "get_by_key", get_by_key)
    monkeypatch.setattr(decision_current, "key_edges", no_edges)
    monkeypatch.setattr(decision, "set_decision_row", set_row)
    monkeypatch.setattr(write_mod, "served_sha256", lambda r: "sha-read")
    return writes


def _row(value: str, entities: list[str], source_class: str = "derived") -> SimpleNamespace:
    return SimpleNamespace(
        value=value,
        tags=["decision"],
        files=[],
        source_class=source_class,
        source_resource_id="knowledge:docs/a.md#",
        pinned=False,
        memory_id=MID,
        entities=entities,
    )


@pytest.mark.parametrize("stale", [True, False])
async def test_a_settle_moves_the_row_only_while_it_states_another_version(
    monkeypatch: pytest.MonkeyPatch, stale: bool
) -> None:
    """Fails when a settle that finds the active record unchanged leaves the row stating a
    version an earlier settle tombstoned (its row write failed after its restamp), or
    when it writes a row that states the active record already."""
    from server.memory.domain.decision_statement import memory_value

    _Reads(monkeypatch, [_held("v1", 1, "active")], ordinal=2)
    v1 = memory_value(json.loads(reads_record("v1")))
    writes = _row_writes(monkeypatch, _row("Hash join memory. v2" if stale else v1, ["acme"]))
    assert await decision_current.retire_versions("o", "ns", KEY, [], row=None) == "v1"
    assert [(w["payload"]["outcome"], w["entities"]) for w in writes] == (
        [("v1", ["acme"])] if stale else []
    )


async def test_a_moved_row_keeps_the_names_its_new_text_keeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a settle that makes another version current writes the row with no
    names, so entity search and graph links lose the decision, or keeps a name only the
    retired version's text wrote."""
    from server.memory.domain.decision_statement import memory_value

    _Reads(monkeypatch, [_held("v1", 1, to=2), _held("v2", 2, "active")], ordinal=2)
    v2 = memory_value(json.loads(reads_record("v2")))
    writes = _row_writes(monkeypatch, _row(v2, ["hash join memory", "v2", "acme"]))
    assert await decision_current.retire_versions("o", "ns", KEY, ["v2"], row=None) == "v1"
    (w,) = writes
    assert w["payload"]["outcome"] == "v1" and w["entities"] == ["hash join memory", "acme"]


@pytest.mark.parametrize(
    ("row", "record", "written"),
    [
        ("derived", "external", "external"),
        ("derived", "imported", "imported"),
        ("external", "imported", "imported"),
        ("external", "derived", "external"),
        ("derived", "derived", "derived"),
        ("derived", "", "derived"),
        ("asserted", "derived", "derived"),
        ("asserted", "asserted", None),
        ("asserted", "", None),
    ],
    ids=[
        "external version",
        "imported version",
        "imported version under an external row",
        "external row",
        "an inference",
        "unclassed version",
        "inferred version under a row written in loom",
        "written in loom",
        "unclassed version under a row written in loom",
    ],
)
async def test_a_moved_row_stores_the_copied_class_of_the_version_it_states(
    monkeypatch: pytest.MonkeyPatch, row: str, record: str, written: str | None
) -> None:
    """Fails when a settle that makes another version current writes the row with the
    row's class alone: the row takes the text of a version a copy wrote, and a read of
    the row would serve that text as a model's inference, or the text of a version a
    model inferred as a statement. A row and a version both written in Loom declare no
    class, and a version that stores none is read by the row alone."""
    from server.memory.domain.decision_statement import memory_value

    held = [_held("v1", 1, to=2, source_class=record), _held("v2", 2, "active")]
    _Reads(monkeypatch, held, ordinal=2)
    v2 = memory_value(json.loads(reads_record("v2")))
    writes = _row_writes(monkeypatch, _row(v2, ["acme"], source_class=row))
    assert await decision_current.retire_versions("o", "ns", KEY, ["v2"], row=None) == "v1"
    (w,) = writes
    assert (w["payload"]["outcome"], w["source_class"]) == ("v1", written)


async def test_a_row_a_failed_write_left_on_a_retired_version_loses_its_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the settle that finishes a move an earlier settle's row write left
    undone (v2 already tombstoned, v1 already active) takes the names to drop from the
    active record rather than from what the row states: the row keeps a name only the
    retired version's text wrote."""
    from server.memory.domain.decision_statement import memory_value

    _Reads(monkeypatch, [_held("v1", 1, "active")], ordinal=2)
    v2 = memory_value(json.loads(reads_record("v2")))
    writes = _row_writes(monkeypatch, _row(v2, ["hash join memory", "v2", "acme"]))
    assert await decision_current.retire_versions("o", "ns", KEY, [], row=None) == "v1"
    (w,) = writes
    assert w["payload"]["outcome"] == "v1" and w["entities"] == ["hash join memory", "acme"]


def _rows_stored(monkeypatch: pytest.MonkeyPatch, row: Any) -> list[Any]:
    """The real row move and the real row write over `row`, read as the decision's row:
    each memory row the write hands the store."""
    _row_writes(monkeypatch, row)
    stored: list[Any] = []

    async def checked(*a: Any, **kw: Any) -> tuple[str, list[str]]:
        return "low", []

    async def set_row(inp: Any) -> None:
        stored.append(inp)

    monkeypatch.setattr(decision, "set_decision_row", _SET_ROW)
    monkeypatch.setattr(decision, "checked_text", checked)
    monkeypatch.setattr(decision, "set_kind_row", set_row)
    return stored


@pytest.mark.parametrize(
    ("stored", "written"),
    [
        pytest.param(0.4, 0.4, id="number"),
        pytest.param(1, 1.0, id="integer"),
        pytest.param(0, 1.0, id="zero"),
        pytest.param(-0.5, 1.0, id="negative"),
        pytest.param(None, 1.0, id="none"),
        pytest.param("0.4", 1.0, id="text"),
        pytest.param(True, 1.0, id="boolean"),
        pytest.param(10**400, 1.0, id="integer-past-a-float"),
        pytest.param(float("inf"), 1.0, id="infinity"),
        pytest.param(float("-inf"), 1.0, id="negative-infinity"),
        pytest.param(float("nan"), 1.0, id="nan"),
    ],
)
async def test_a_moved_row_stores_the_confidence_a_read_serves_of_its_record(
    monkeypatch: pytest.MonkeyPatch, stored: Any, written: float
) -> None:
    """A settle that makes another version current writes the row through the row write,
    which reads the confidence of that version's stored record as a decision read serves
    it (`decision._confidence`): the row stores the number the read serves when it is
    above zero, and 1.0 otherwise, as for a record with no confidence. Fails when the row
    write reads the stored confidence by another rule than the read's."""
    from server.memory.domain.decision_statement import memory_value

    v1 = _held("v1", 1, to=2)
    record = {**json.loads(v1.record_json), "confidence": stored}
    held = [v1._replace(record_json=json.dumps(record)), _held("v2", 2, "active")]
    _Reads(monkeypatch, held, ordinal=2)
    v2 = memory_value(json.loads(reads_record("v2")))
    rows = _rows_stored(monkeypatch, _row(v2, ["acme"]))
    assert await decision_current.retire_versions("o", "ns", KEY, ["v2"]) == "v1"
    (row,) = rows
    assert row.memory_key == KEY and row.value == memory_value(json.loads(reads_record("v1")))
    assert row.confidence == written
    served = decision._confidence(json.loads(held[0].record_json)["confidence"])
    assert written == (served if served is not None and served > 0 else 1.0)


async def test_a_stripped_current_version_takes_an_empty_row_never_a_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a settle that makes current a version a removal stripped renders a
    statement over its empty texts ("Decided."), or keeps the row's text or the people
    tags the stripped fields gave it."""
    stripped = KindRecord(
        KEY,
        ME,
        "v1",
        json.dumps({"outcome": "", "category": "design:joins", "scenario": ""}),
        _at(1),
        "active",
        _at(1),
        None,
        101,
    )
    _Reads(monkeypatch, [stripped], ordinal=2)
    row = _row("Hash join memory. v1", ["acme"])
    row.tags = ["decision", "repo:r1", "decision:owner:pk-ben"]
    row.version = 5
    writes = _row_writes(monkeypatch, row)
    inserted: list[tuple[list[dict[str, Any]], list[Any]]] = []

    async def insert(rows: list[dict[str, Any]], read: list[Any], **kw: Any) -> int:
        inserted.append((rows, read))
        return len(rows)

    def revision(existing: Any, new: dict[str, Any], **kw: Any) -> dict[str, Any]:
        return dict(new)

    monkeypatch.setattr(decision_current, "insert_versions_over_heads", insert)
    monkeypatch.setattr(decision_current, "build_revision_row", revision)
    monkeypatch.setattr(decision_current, "_retire_emptied", AsyncMock())
    assert await decision_current.retire_versions("o", "ns", KEY, [], row=None) == "v1"
    assert writes == []
    ((empty,), read) = inserted[0]
    assert read == [row]
    assert (empty["value"], empty["entities"], empty["tags"]) == ('""', [], ["decision", "repo:r1"])
    # A row stating nothing already is left as it is.
    row.value = ""
    inserted.clear()
    assert await decision_current.retire_versions("o", "ns", KEY, [], row=None) == "v1"
    assert inserted == []


async def test_an_emptied_rows_vectors_are_retired_again_after_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a settle whose current version is stripped leaves the row's vectors live,
    retires them with their text, reads them without the write's consistency, loses its
    audit row when the retirement fails, or does not make a failed one again."""
    from server.core.ch import sequential_reads_active

    record = json.dumps({"outcome": "", "category": "design:joins", "scenario": ""})
    stripped = KindRecord(KEY, ME, "v1", record, _at(1), "active", _at(1), None, 101)
    held = [stripped, _held("v2", 2, "active")]
    reads = _Reads(monkeypatch, held, ordinal=2)
    row = _row("Hash join memory. v2", ["acme"])
    row.version = 5
    _row_writes(monkeypatch, row)
    audited: list[dict[str, Any]] = []
    retired: list[tuple[Any, bool, bool, int]] = []

    async def insert(rows: list[dict[str, Any]], read: list[Any], **kw: Any) -> int:
        row.value, row.version = "", 9
        return len(rows)

    async def audit(org: str, namespace: str, subject: dict[str, Any], *, row: Any = None) -> None:
        audited.append(subject)

    async def retire(items: list[tuple[Any, int]], *, bare: bool = False) -> int:
        retired.append((items, bare, sequential_reads_active(), len(audited)))
        if len(retired) == 1:
            raise RuntimeError("the store is down")
        return 1

    monkeypatch.setattr(decision_current, "insert_versions_over_heads", insert)
    monkeypatch.setattr(decision_current, "build_revision_row", lambda _row, new: dict(new))
    monkeypatch.setattr(decision_current, "identity_key", lambda _row: KEY)
    monkeypatch.setattr(decision_current, "audit_version", audit)
    monkeypatch.setattr(decision_current, "retire_vectors_for_keys", retire)
    with pytest.raises(RuntimeError):
        await decision_current.retire_versions("o", "ns", KEY, ["v2"], row=None)
    assert len(audited) == 1  # written before the retirement that failed
    # The next settle finds the records settled and the row empty: it changes nothing else.
    held[:] = [stripped]
    reads.restamps.clear()
    assert await decision_current.retire_versions("o", "ns", KEY, [], row=None) == "v1"
    assert reads.restamps == [] and len(audited) == 1
    assert retired == [([(KEY, 9)], True, True, 1)] * 2


async def test_a_history_version_the_blacklist_refuses_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a history version stores mined text the blacklist refuses on memory.set:
    `memory.record.query` about a time inside its interval would serve it."""
    reads = _Reads(monkeypatch, [_held("v1", 1, to=3), _held("v3", 3, "active")], ordinal=2)
    reads.blacklisted = {"half the limit"}
    row = _decision_row()
    writer = WriterRecord(*ME, reads_record("v3"), _at(3), "derived", "rec-3", 3)
    with pytest.raises(HTTPException) as refused:
        await decision.write_version(row, writer, _inp(), _people(), said_at=_at(2), history=True)
    assert refused.value.status_code == 422
    assert reads.restamps == [] and reads.closed == []


def _purge_plan(**kw: Any) -> VersionPlan:
    """A removal's plan that purges the active v2 and keeps v1 as the current version."""
    steps = (VersionStep("v1", "keep", True), VersionStep("v2", "purge", False))
    fields: dict[str, Any] = {
        "cause": "retention",
        "terms": False,
        "steps": steps,
        "current": "v1",
        "active": "v2",
        "move_row": True,
        "scrub": (7,),
        "stale_tags": (),
        "proposals": ("p1",),
        "kept": (),
        "dropped": (),
        "released": (),
    }
    return VersionPlan(**{**fields, **kw})


def _purge_steps(monkeypatch: pytest.MonkeyPatch, reads: _Reads) -> list[tuple[Any, ...]]:
    """The writes `purge_versions` makes, each with how many ordinal reads came before
    it."""
    from server.memory.app import decision_purge

    steps: list[tuple[Any, ...]] = []

    async def purge(org: str, ns: str, key: str, ids: Any, schemas: Any, **kw: Any) -> None:
        steps.append(("records", list(ids), len(reads.ordinal_scopes)))

    async def redact(org: str, key: Any, versions: Any, **kw: Any) -> int:
        steps.append(("redact", sorted(versions), len(reads.ordinal_scopes)))
        return 0

    async def proposals(org: str, key: Any, ids: Any, **kw: Any) -> None:
        steps.append(("proposals", list(ids), len(reads.ordinal_scopes)))

    async def bump(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(decision_purge, "purge_kind_records", purge)
    monkeypatch.setattr(decision_purge, "redact_decision_versions", redact)
    monkeypatch.setattr(decision_purge.store, "delete_proposals", proposals)
    monkeypatch.setattr(decision_purge.namespace_write_marks, "bump", bump)
    return steps


async def test_a_version_purge_reads_its_floor_inside_the_scope_before_the_purge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the purge of a removal's versions reads the key's ordinal outside the
    write's own consistency, or after it deleted the record holding the highest revision:
    the current version would then take a revision a confirmation already holds."""
    from server.memory.app import decision_purge

    reads = _Reads(monkeypatch, [_held("v1", 1, to=2), _held("v2", 2, "active")], ordinal=4)
    steps = _purge_steps(monkeypatch, reads)
    key = ("ns", *ME, KEY)
    await decision_purge.settle_versions("o", key, _purge_plan(), row=None)
    assert reads.ordinal_scopes == [True]
    (changes,) = reads.restamps
    assert (changes["v1"].status, changes["v1"].record_json["revision"]) == ("active", 5)
    assert changes["v2"].status == "superseded"
    # v2 is held for its purge with an empty interval, so no time selects it.
    assert changes["v2"].valid_to == _at(2).replace(tzinfo=None)
    assert changes["v1"].valid_to is None
    # The row moves to v1 before anything is deleted.
    assert reads.moves == ["v1"] and steps == []
    await decision_purge.purge_versions("o", key, _purge_plan())
    # The row's versions go before their records, and every write after the ordinal read.
    assert steps == [("redact", [7], 1), ("records", ["v2"], 1), ("proposals", ["p1"], 1)]
    ((_event, subject),) = reads.audits
    assert subject["purged_record_ids"] == ["v2"] and subject["retired_record_ids"] == []


async def test_a_version_to_purge_between_two_is_held_with_an_empty_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a superseded version left for its purge keeps its interval: while the
    purge waits for the mutation tables, `memory.record.query` about a time inside it
    would answer the removed document's text rather than the version before it. Once
    empty, a replay writes nothing more to it."""
    from server.memory.app import decision_purge

    held = [_held("v1", 1, to=2), _held("v2", 2, to=3), _held("v3", 3, "active")]
    reads = _Reads(monkeypatch, held, ordinal=4)
    plan = _purge_plan(
        steps=(
            VersionStep("v1", "keep", True),
            VersionStep("v2", "purge", False),
            VersionStep("v3", "keep", True),
        ),
        current="v3",
        active="v3",
    )
    await decision_purge.settle_versions("o", ("ns", *ME, KEY), plan, row=None)
    (changes,) = reads.restamps
    assert sorted(changes) == ["v1", "v2"]
    assert changes["v2"].valid_to == _at(2).replace(tzinfo=None)
    assert changes["v2"].status is records_app.UNSET
    assert changes["v1"].valid_to == _at(3).replace(tzinfo=None)

    settled = [_held("v1", 1, to=3), _held("v2", 2, to=2), held[2]]
    reads = _Reads(monkeypatch, settled, ordinal=4)
    await decision_purge.settle_versions("o", ("ns", *ME, KEY), plan, row=None)
    assert reads.restamps == []


async def test_a_version_purge_that_finds_the_row_s_head_left_purges_no_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the records of a version still served by the row's head are purged: the
    head was written since the plan's read, and the next pass plans again."""
    from server.memory.app import decision_purge

    reads = _Reads(monkeypatch, [_held("v1", 1, to=2), _held("v2", 2, "active")], ordinal=4)
    steps = _purge_steps(monkeypatch, reads)

    async def head_left(org: str, key: Any, versions: Any, **kw: Any) -> int:
        return 1

    monkeypatch.setattr(decision_purge, "redact_decision_versions", head_left)
    with pytest.raises(PreconditionFailedError):
        await decision_purge.purge_versions("o", ("ns", *ME, KEY), _purge_plan())
    assert steps == []


def _with(r: KindRecord, people: People | None = None, **extra: Any) -> KindRecord:
    """`r` holding `people` and the `extra` record keys in its record."""
    record = {**json.loads(r.record_json), **to_record(people or People()), **extra}
    return r._replace(record_json=json.dumps({k: v for k, v in record.items() if v is not None}))


def _kept_restamps(monkeypatch: pytest.MonkeyPatch) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """The kept versions' restamps `settle_versions` asks for: (changes, keywords)."""
    from server.memory.app import decision_purge

    calls: list[tuple[dict[str, Any], dict[str, Any]]] = []

    async def restamp(org: str, ns: str, schema: str, key: str, changes: Any, **kw: Any) -> int:
        calls.append((dict(changes), kw))
        return len(changes)

    monkeypatch.setattr(decision_purge, "restamp_records", restamp)
    return calls


# The owner a removed tracker issue gave (its assignee field) and a due date it stated.
_ISSUE_OWNER = People(owner=PersonRef("Dana", ("pk-dana",)), owner_basis="field")
_ISSUE_DUE = People(due=T0.date(), due_basis="stated", due_text="by Friday")


async def test_a_kept_version_loses_its_removed_author_s_people_in_the_erasure_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a version a person stood behind keeps the owner its removed author's
    issue gave it, when that strip is written as an insert (its lower rows would keep the
    name), when it deletes conflict rows that never held the owner, or when a version
    whose record only takes the `source_gone` mark loses its record-time history."""
    from server.memory.app import decision_purge

    held = [
        _held("v0", 1, to=2),
        _with(_held("v1", 2, to=3), _ISSUE_OWNER),
        _held("v2", 3, "active"),
    ]
    reads = _Reads(monkeypatch, held, ordinal=4)
    steps = _purge_steps(monkeypatch, reads)
    restamps = _kept_restamps(monkeypatch)
    cleared: list[list[str]] = []

    async def clear_tags(org: str, key: Any, tags: Any) -> int:
        cleared.append(sorted(tags))
        return 1

    monkeypatch.setattr(decision_purge, "clear_tags", clear_tags)
    plan = _purge_plan(
        steps=(
            VersionStep("v0", "keep_source_gone", False, source_gone=True, frozen="outcome"),
            VersionStep("v1", "keep_source_gone", False, ("owner",), True, "pinned"),
            VersionStep("v2", "keep", True),
        ),
        current="v2",
        move_row=False,
        scrub=(),
        stale_tags=("decision:owner:pk-dana",),
        proposals=(),
    )
    await decision_purge.settle_versions("o", ("ns", *ME, KEY), plan, row=None)
    (scrubbed, scrub_kw), (marked, mark_kw) = restamps
    assert list(scrubbed) == ["v1"] and scrub_kw == {"scrub": True, "conflict_keys": ["pk-dana"]}
    v1 = scrubbed["v1"]
    assert v1.read_version == 102 and v1.record_json["source_gone"] is True
    assert all(v1.record_json[k] is None for k in ("owner", "owner_ref", "owner_basis"))
    assert list(marked) == ["v0"] and mark_kw == {"scrub": False, "conflict_keys": None}
    assert marked["v0"].record_json == {**json.loads(held[0].record_json), "source_gone": True}
    # The owner's tag leaves the extractor's row, and nothing is deleted.
    assert cleared == [["decision:owner:pk-dana"]]
    assert steps == []


async def test_a_kept_version_with_a_live_source_loses_its_source_gone_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a plan that keeps a version a live source supports leaves its
    `source_gone` mark, or takes it off by a scrub, which loses its record-time history."""
    from server.memory.app import decision_purge

    held = [_with(_held("v1", 1, to=2), source_gone=True), _held("v2", 2, "active")]
    reads = _Reads(monkeypatch, held, ordinal=4)
    _purge_steps(monkeypatch, reads)
    restamps = _kept_restamps(monkeypatch)
    plan = _purge_plan(
        steps=(
            VersionStep("v1", "keep", True, frozen="pinned", source_back=True),
            VersionStep("v2", "keep", True),
        ),
        current="v2",
        move_row=False,
        scrub=(),
        proposals=(),
    )
    await decision_purge.settle_versions("o", ("ns", *ME, KEY), plan, row=None)
    ((changes, kw),) = restamps
    assert kw == {"scrub": False, "conflict_keys": None}
    unmarked = {k: v for k, v in json.loads(held[0].record_json).items() if k != "source_gone"}
    assert list(changes) == ["v1"] and changes["v1"].record_json == unmarked


async def test_an_emptied_due_date_takes_every_conflict_row_naming_its_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a kept version that loses the due date its removed author stated keeps
    a conflict row holding it: no person key reaches a due date's conflict."""
    from server.memory.app import decision_purge

    held = [_with(_held("v1", 1, to=2), _ISSUE_DUE), _held("v2", 2, "active")]
    reads = _Reads(monkeypatch, held, ordinal=4)
    _purge_steps(monkeypatch, reads)
    restamps = _kept_restamps(monkeypatch)
    plan = _purge_plan(
        steps=(
            VersionStep("v1", "keep_source_gone", True, ("due",), frozen="outcome"),
            VersionStep("v2", "keep", True),
        ),
        current="v2",
        move_row=False,
        scrub=(),
        proposals=(),
    )
    await decision_purge.settle_versions("o", ("ns", *ME, KEY), plan, row=None)
    ((changes, kw),) = restamps
    assert kw == {"scrub": True, "conflict_keys": None}
    assert all(changes["v1"].record_json[k] is None for k in ("due", "due_basis", "due_text"))
    assert "source_gone" not in changes["v1"].record_json


async def test_an_emptied_owner_named_without_keys_takes_every_conflict_row_naming_its_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a kept version that loses an owner its removed author named, with no
    person key, keeps a conflict row holding that name: no person key reaches it."""
    from server.memory.app import decision_purge

    named = People(owner=PersonRef("Ana"), owner_basis="stated")
    held = [_with(_held("v1", 1, to=2), named), _held("v2", 2, "active")]
    reads = _Reads(monkeypatch, held, ordinal=4)
    _purge_steps(monkeypatch, reads)
    restamps = _kept_restamps(monkeypatch)
    plan = _purge_plan(
        steps=(
            VersionStep("v1", "keep_source_gone", True, ("owner",), frozen="pinned"),
            VersionStep("v2", "keep", True),
        ),
        current="v2",
        move_row=False,
        scrub=(),
        proposals=(),
    )
    await decision_purge.settle_versions("o", ("ns", *ME, KEY), plan, row=None)
    ((changes, kw),) = restamps
    assert kw == {"scrub": True, "conflict_keys": None}
    assert all(changes["v1"].record_json[k] is None for k in ("owner", "owner_ref", "owner_basis"))


async def test_a_version_whose_source_is_back_loses_its_source_gone_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an edge turned live at a document that is back leaves the version it
    supports marked `source_gone`, or when the unmark scrubs its record-time history or
    touches a version the edge does not support."""
    from server.memory.domain.lineage import LineageEdge

    held = [
        _with(_held("v1", 1, to=2), source_gone=True),
        _with(_held("v2", 2, "active"), source_gone=True),
    ]
    reads = _Reads(monkeypatch, held, ordinal=2)
    back = LineageEdge(
        org="o",
        key=("ns", *ME, KEY),
        doc_namespace="docs",
        source_uri="a.md",
        memory_id=MID,
        section="",
        doc_revision=1,
        origin="doc",
        item_type="",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state="kept",
        cause="deleted",
        kept_by="pinned",
        pass_id="",
        record_ids=("v1",),
        stance="states",
    )
    assert await decision_current.unmark_source_gone("o", "ns", KEY, [back])
    (changes,) = reads.restamps
    assert list(changes) == ["v1"] and changes["v1"].read_version == 101
    assert "source_gone" not in changes["v1"].record_json
    assert await decision_current.unmark_source_gone("o", "ns", KEY, [])
    assert len(reads.restamps) == 1
