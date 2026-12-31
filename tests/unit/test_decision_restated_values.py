"""A decision version written over a stored record whose record holds a value its field
refuses: the rule (`decisions.restated`), and on clickhouse-local an outcome and the copy
of a version over such a record.

A record write refuses a value for what its caller sends. A value a version keeps from the
stored record it is written over is the record's: the version leaves it out and stores
the field `absent`, and the record it supersedes keeps what it stored.

A defect these fail on: a version refused for a field its caller did not send, once its
memory row is written; one that stores a text holding a number JSON has no token for; a
restated record that drops a value its field takes or one the version sets itself; a
value its caller sent, equal to the stored one its field refuses, left out with no
refusal, or refused once the memory row is written; a value the version keeps in another
form than the stored one refused as its caller's; a row tagged from a value the version
leaves out, or with a verdict from a stored `success` that is no boolean; a person whose
name the version leaves out still named by the ref beside it; and a refused value that
costs a call of the people extractor, or is answered after a refusal of the people step.
"""

from __future__ import annotations

import json
import math
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.errors import OverloadedError
from server.memory.app import decisions as svc
from server.memory.app.kind_records import ensure_kind_schema
from server.memory.domain.decision_people import FIELD_KEYS, people_tags, read_people
from server.memory.domain.decision_schema import (
    DECISION_TAG,
    FAILURE_TAG,
    OUTCOME_KNOWN_TAG,
    PEOPLE_FAMILY,
    SUCCESS_TAG,
)
from server.memory.domain.record_kinds import KINDS
from tests.unit.clickhouse_local import KeptCH
from tests.unit.decision_inputs import person_ref, record_input
from tests.unit.test_decision_retirement import (
    _KEY,
    _RECORD_ID,
    _SCHEMA_ID,
    _SEEDED,
    _memory_row,
    _set_into,
)
from tests.unit.test_decision_retirement import local as local  # the fixture

# A value a decision record stores that its field refuses: the field and the value.
_NUMBERS = [
    pytest.param("confidence", "nan", id="text-nan"),
    pytest.param("confidence", "inf", id="text-inf"),
    pytest.param("confidence", "Infinity", id="text-infinity"),
    pytest.param("confidence", "1e999", id="text-past-a-float"),
    pytest.param("confidence", float("nan"), id="nan"),
    pytest.param("confidence", float("inf"), id="infinity"),
]
_ENUM = pytest.param("owner_basis", "guess", id="enum")


def _same(value: Any, other: Any) -> bool:
    """Whether a value read back is the value stored, a NaN equal to a NaN."""
    if isinstance(value, float) and math.isnan(value):
        return isinstance(other, float) and math.isnan(other)
    return type(value) is type(other) and value == other


@pytest.mark.parametrize(
    ("name", "stored"),
    [
        *_NUMBERS,
        _ENUM,
        pytest.param("confidence", float("-inf"), id="negative-infinity"),
        pytest.param("confidence", 10**400, id="integer-past-a-float"),
        pytest.param("confidence", True, id="boolean-in-a-number"),
        pytest.param("revision", float("nan"), id="integer-nan"),
        pytest.param("success", "maybe", id="boolean"),
        pytest.param("scope", "a\ud800b", id="text-utf8-cannot-encode"),
    ],
)
def test_a_version_restates_a_stored_value_its_field_refuses_as_none(
    name: str, stored: Any
) -> None:
    """Fails when the record of a version written over a stored record keeps a value of
    that record its field refuses: the record write would refuse the version for a field
    its caller did not send. The value is left out, so the field is stored `absent`, and
    every other value stays."""
    held = {**_SEEDED, name: stored}
    restated = svc.restated({**held, "realized_outcome": "ok"}, sent=["realized_outcome"])
    assert restated == {**_SEEDED, name: None, "realized_outcome": "ok"}
    assert svc.record_fields(restated)[name] == {"state": "absent"}


def test_a_version_keeps_what_its_fields_take_and_what_it_sets_itself() -> None:
    """Fails when a restated record drops a value its field takes, or leaves out a value
    under a name its caller set, as every name of a first version is: that one is its
    caller's, which the record write judges and refuses."""
    held = {
        **_SEEDED,
        "confidence": 0.5,
        "success": "yes",
        "owner_basis": "stated",
        "alternatives": "hotfix\nwait",
        "run_id": "",
        "due": None,
    }
    assert svc.restated(held, sent=()) == held
    for sent in ("nan", float("inf")):
        sets = {**held, "confidence": sent}
        assert svc.restated(sets, sent=["confidence"]) == sets
    first = {**_SEEDED, "confidence": float("inf"), "owner_basis": "guess"}
    assert svc.restated(first, sent=first) == first


def test_a_version_keeps_a_value_its_caller_sent_that_equals_the_stored_one() -> None:
    """Fails when a restated record leaves out a value its caller sent because it equals
    the stored value its field refuses: the version then stores the field `absent` and
    the op answers no refusal for a value its caller sent. A name the caller set stays,
    for the write to judge; the same value under a name it did not set is left out."""
    held = {**_SEEDED, "run_id": "r\ud800", "scope": "a\ud800b", "success": "maybe"}
    assert svc.restated(held, sent=["run_id", "success"]) == {**held, "scope": None}
    assert svc.restated(held, sent=held) == held


def test_a_version_restates_the_alternatives_it_keeps_as_the_text_the_record_stores() -> None:
    """Fails when the alternatives a version keeps, a list read from the stored text, are
    not judged as that text: a correction of another field is then refused for an
    alternative its caller did not send. The list is judged as the text the record
    stores."""
    kept = {**_SEEDED, "alternatives": ["hot\ud800fix", "wait"]}
    assert svc.restated(kept, sent=()) == {**_SEEDED, "alternatives": None}
    assert svc.restated(kept, sent=["alternatives"]) == kept
    taken = {**_SEEDED, "alternatives": ["hotfix", "wait"]}
    assert svc.restated(taken, sent=()) == taken


def test_a_version_leaves_out_a_refused_value_in_whatever_form_it_keeps_it() -> None:
    """Fails when a value a version keeps is told from one its caller set by its equality
    with the stored value: a composer that strips or rebuilds what it keeps then has a
    stored value its field refuses judged as its caller's, and the write refuses for a
    field its caller did not send. Every value outside the names the caller set is the
    record's, and is left out when its field refuses it."""
    composed = {
        **_SEEDED,
        "category": "deploy\ud800",  # stored with a blank either side
        "due_text": "next\ud800 week",
        "owner": "Pri\ud800ya",
        "outcome": "hotfix",
    }
    restated = svc.restated(composed, sent=["outcome"])
    assert restated == {**composed, "category": None, "due_text": None, "owner": None}
    svc.check_values(restated)


@pytest.mark.parametrize("field", ["owner", "decision_maker"])
def test_a_version_that_leaves_out_a_persons_name_leaves_out_its_ref_and_basis(
    field: str,
) -> None:
    """Fails when a restated record leaves out a person's name its field refuses and
    keeps the ref or the basis beside it: the ref holds the name too and a read takes
    the person from it first, so the version would store the name `absent` and still
    serve the person and tag the row with their key. A name its caller set stays with
    its ref and basis, for the write to judge. A basis or a ref its field refuses leaves
    the name, and a record that holds a ref with no name keeps the ref: only a name left
    out takes the keys beside it."""
    name, ref, basis = FIELD_KEYS[field]
    held = {**_SEEDED, name: "Pri\ud800ya", ref: person_ref("Pri\ud800ya"), basis: "stated"}
    restated = svc.restated(held, sent=())
    assert restated == {**held, name: None, ref: None, basis: None}
    served = read_people(restated, writer_agent="claude")
    assert getattr(served, field) is None and people_tags(served) == []
    svc.check_values(restated)
    assert svc.restated(held, sent=[name]) == held
    taken = {**_SEEDED, name: "Priya", ref: person_ref("Priya"), basis: "guess"}
    assert svc.restated(taken, sent=()) == {**taken, basis: None}
    torn = {**_SEEDED, name: "Priya", ref: "Pri\ud800ya", basis: "stated"}
    assert svc.restated(torn, sent=()) == {**torn, ref: None}
    unnamed = {**_SEEDED, name: None, ref: person_ref("Pri\ud800ya"), basis: "stated"}
    assert svc.restated(unnamed, sent=()) == unnamed


def test_a_decision_write_answers_the_first_refused_value_in_the_order_of_its_fields() -> None:
    """Fails when the refusal of a record that holds two values their fields refuse stops
    naming the first in the order the decision's fields are declared: a caller that fixes
    the field it was told would be told another field for the same call."""
    two = {**_SEEDED, "run_id": "r\ud800", "alternatives": ["hot\ud800fix"], "due_basis": "guess"}
    for left_out, field, code in [
        ((), "alternatives", "BAD_FIELD_VALUE"),
        (("alternatives",), "run_id", "BAD_FIELD_VALUE"),
        (("alternatives", "run_id"), "due_basis", "ENUM_VIOLATION"),
    ]:
        with pytest.raises(HTTPException) as refused:
            svc.check_values({k: v for k, v in two.items() if k not in left_out})
        assert _refused(refused) == (400, code, field)


def test_a_decision_write_refuses_a_value_a_field_refuses_before_anything_is_written() -> None:
    """Fails when the check a decision write runs before its row write takes a value a
    field refuses, or refuses a record whose fields take every value: the first would
    store the row and then answer the record write's refusal."""
    svc.check_values({**_SEEDED, "confidence": 0.5, "alternatives": ["hotfix", "wait"]})
    svc.check_values({**_SEEDED, "confidence": None, "run_id": "", "made_at": "x"})
    for name, value, code in [
        ("confidence", float("nan"), "BAD_FIELD_VALUE"),
        ("alternatives", ["hot\ud800fix"], "BAD_FIELD_VALUE"),
        ("owner_basis", "guess", "ENUM_VIOLATION"),
    ]:
        with pytest.raises(HTTPException) as refused:
            svc.check_values({**_SEEDED, name: value})
        assert (refused.value.status_code, refused.value.detail["code"]) == (400, code)
        assert refused.value.detail["field"] == name


async def _held_decision(ch: KeptCH, record: dict[str, Any]) -> None:
    """An active decision record under _KEY that stores `record`, written by `claude`, and
    its writer's live memory row."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    version = time.time_ns() - 10_000_000_000
    await ch.insert(
        "loom.memory_records",
        [
            {
                "record_id": _RECORD_ID,
                "org": "o",
                "namespace": "n",
                "schema_id": _SCHEMA_ID,
                "schema_name": "decision",
                "memory_key": _KEY,
                "identity_agent": "claude",
                "record_json": json.dumps(record),
                "status": "active",
                "version": version,
                "created_at": now,
                "updated_at": now,
            }
        ],
    )
    await ch.insert("loom.memory", [_memory_row("claude", "decision", version)])


async def _records(ch: KeptCH) -> dict[str, dict[str, Any]]:
    """The records under _KEY by status: the text each stores, whether ClickHouse's JSON
    functions read it, and the state of each of its field rows."""
    rows = await ch.query_all(
        "SELECT toString(record_id) AS rid, status, record_json,"
        " isValidJSON(record_json) AS readable FROM loom.memory_records FINAL"
        " WHERE memory_key = {key:String}",
        {"key": _KEY},
    )
    fields = await ch.query_all(
        "SELECT toString(record_id) AS rid, field_name, value_state"
        " FROM loom.memory_record_fields FINAL WHERE org = 'o' AND namespace = 'n'"
    )
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        assert row["status"] not in out, "two records of one status"
        out[row["status"]] = {
            "text": row["record_json"],
            "readable": int(row["readable"]) == 1,
            "states": {f["field_name"]: f["value_state"] for f in fields if f["rid"] == row["rid"]},
        }
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "stored"), [*_NUMBERS, _ENUM])
async def test_an_outcome_over_a_stored_value_its_field_refuses_stores_the_next_version(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch, name: str, stored: Any
) -> None:
    """Fails when `decision.outcome` over a decision whose record stores a value its
    field refuses is refused for that field, which its caller did not send, once the
    memory row is written. The next version is stored with the outcome and the field
    `absent`, in a text ClickHouse's JSON functions read, by one row write, and the record
    it supersedes keeps what it stored."""
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.app import decision as h

    await ensure_kind_schema("o", "n", KINDS["decision"])
    await _held_decision(local, {**_SEEDED, name: stored})
    seen = _set_into(local, monkeypatch)
    try:
        await h.handle_decision_outcome(
            DecisionOutcomeInput(org="o", namespace="n", memory_key=_KEY, realized_outcome="ok")
        )
    except HTTPException as refused:
        pytest.fail(f"refused after {len(seen)} row write(s): {refused.detail}")
    assert len(seen) == 1
    records = await _records(local)
    assert set(records) == {"active", "superseded"}
    active = json.loads(records["active"]["text"])
    assert (active["realized_outcome"], active["outcome"]) == ("ok", "rollback")
    assert active[name] is None and records["active"]["readable"]
    assert records["active"]["states"][name] == "absent"
    assert records["active"]["states"]["realized_outcome"] == "value"
    assert _same(json.loads(records["superseded"]["text"])[name], stored)


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "stored"), [_NUMBERS[0], _NUMBERS[4], _NUMBERS[5], _ENUM])
async def test_a_copied_version_leaves_out_a_stored_value_its_field_refuses(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch, name: str, stored: Any
) -> None:
    """Fails when the write that copies a version of a decision under another key
    (`copy_version`, a narrowing's) is refused for a value the copied record stores, once
    the copy's memory row is written: the decision is then never copied. The copy is
    stored with the record's other fields and that field `absent`, in a text ClickHouse's
    JSON functions read, by one row write."""
    from server.memory.app import decision as h

    seen = _set_into(local, monkeypatch)
    try:
        await h.copy_version(
            "o",
            "n",
            _KEY,
            {**_SEEDED, name: stored, "revision": 4},
            sent=(),
            tags=["decision"],
            said_at=None,
            source_class=None,
            source_resource_id="",
            if_match_sha256="absent",
            label=None,
            carried_pin=None,
        )
    except HTTPException as refused:
        pytest.fail(f"refused after {len(seen)} row write(s): {refused.detail}")
    assert len(seen) == 1
    records = await _records(local)
    assert set(records) == {"active"}
    copy = json.loads(records["active"]["text"])
    assert {k: copy[k] for k in _SEEDED} == _SEEDED
    assert copy[name] is None and records["active"]["readable"]
    assert records["active"]["states"][name] == "absent"


def _refused(refused: pytest.ExceptionInfo[HTTPException]) -> tuple[int, str, str]:
    detail = refused.value.detail
    assert isinstance(detail, dict)
    return refused.value.status_code, detail["code"], detail["field"]


@pytest.mark.asyncio
async def test_a_record_that_sends_the_stored_value_its_field_refuses_is_refused(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `decision.record` over a decision whose record stores a value its field
    refuses, sent again by the caller, leaves the value out as one the version keeps and
    answers no refusal, or refuses once the memory row is written. The value is the
    caller's: the op answers 400 for the field and writes neither row nor record."""
    from server.memory.app import decision as h

    await ensure_kind_schema("o", "n", KINDS["decision"])
    await _held_decision(local, {**_SEEDED, "run_id": "r\ud800"})
    seen = _set_into(local, monkeypatch)
    again = record_input(**_SEEDED, run_id="r\ud800", caused_by=[], influenced_by=[])
    with pytest.raises(HTTPException) as refused:
        await h.handle_decision_record(again)
    assert _refused(refused) == (400, "BAD_FIELD_VALUE", "run_id")
    assert seen == []
    assert set(await _records(local)) == {"active"}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["scope", "origin_item"])
async def test_a_record_over_a_stored_scope_or_item_its_field_refuses_stores_it_absent(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Fails when `decision.record` over a decision whose record stores a `scope` or an
    `origin_item` its field refuses is refused for that field: a decision keeps both from
    its active record and no call sends them, so the value is the record's. The version
    is stored by one row write with the field `absent`, in a text ClickHouse's JSON
    functions read, and the record it supersedes keeps what it stored."""
    from server.memory.app import decision as h

    await ensure_kind_schema("o", "n", KINDS["decision"])
    await _held_decision(local, {**_SEEDED, name: "drive/a\ud800b"})
    seen = _set_into(local, monkeypatch)
    try:
        out = await h.handle_decision_record(
            record_input(**_SEEDED, caused_by=[], influenced_by=[])
        )
    except HTTPException as refused:
        pytest.fail(f"refused after {len(seen)} row write(s): {refused.detail}")
    assert out.memory_key == _KEY and out.superseded_prior is True
    assert len(seen) == 1
    records = await _records(local)
    assert set(records) == {"active", "superseded"}
    active = json.loads(records["active"]["text"])
    assert active[name] is None and records["active"]["readable"]
    assert {k: active[k] for k in _SEEDED} == _SEEDED
    assert records["active"]["states"][name] == "absent"
    assert json.loads(records["superseded"]["text"])[name] == "drive/a\ud800b"


@pytest.mark.asyncio
async def test_an_outcome_that_sends_the_stored_value_its_field_refuses_is_refused(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `decision.outcome` over a decision whose record stores a realized
    outcome its field refuses, sent again by the caller, leaves the value out as one the
    version keeps and answers no refusal, or refuses once the memory row is written. The
    op answers 400 for the field and writes neither row nor record. The wire model
    refuses such a text, so the input is built as a caller in process builds it."""
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.app import decision as h

    await ensure_kind_schema("o", "n", KINDS["decision"])
    await _held_decision(local, {**_SEEDED, "realized_outcome": "ok\ud800"})
    seen = _set_into(local, monkeypatch)
    sent = DecisionOutcomeInput.model_construct(
        org="o", namespace="n", memory_key=_KEY, realized_outcome="ok\ud800", success=None
    )
    with pytest.raises(HTTPException) as refused:
        await h.handle_decision_outcome(sent)
    assert _refused(refused) == (400, "BAD_FIELD_VALUE", "realized_outcome")
    assert seen == []
    assert set(await _records(local)) == {"active"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sent", "tag"),
    [(None, None), (True, SUCCESS_TAG), (False, FAILURE_TAG)],
    ids=["none-sent", "success-sent", "failure-sent"],
)
async def test_an_outcome_over_a_stored_success_its_field_refuses_tags_what_the_record_stores(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch, sent: bool | None, tag: str | None
) -> None:
    """Fails when `decision.outcome` builds the row's tags from the stored record before
    the version is restated: over a stored `success` its field refuses and an outcome
    that sends none, the row is tagged a success while the record stores `success`
    `absent`. The row carries the success or failure tag of the verdict the record
    stores, and none when it stores none."""
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.app import decision as h

    await ensure_kind_schema("o", "n", KINDS["decision"])
    await _held_decision(local, {**_SEEDED, "success": "maybe"})
    seen = _set_into(local, monkeypatch)
    await h.handle_decision_outcome(
        DecisionOutcomeInput(
            org="o", namespace="n", memory_key=_KEY, realized_outcome="ok", success=sent
        )
    )
    (row,) = seen
    assert OUTCOME_KNOWN_TAG in row.tags
    assert {SUCCESS_TAG, FAILURE_TAG} & set(row.tags) == ({tag} if tag else set())
    records = await _records(local)
    assert json.loads(records["active"]["text"])["success"] is sent
    assert records["active"]["states"]["success"] == ("absent" if sent is None else "value")


@pytest.mark.asyncio
async def test_an_outcome_over_a_stored_category_its_field_refuses_tags_no_category(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `decision.outcome` tags the row with a category the version leaves out:
    the tags are built from the restated record, so the row carries the decision tags and
    no category tag, and the record stores `category` `absent`."""
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.app import decision as h

    await ensure_kind_schema("o", "n", KINDS["decision"])
    await _held_decision(local, {**_SEEDED, "category": "deploy\ud800"})
    seen = _set_into(local, monkeypatch)
    await h.handle_decision_outcome(
        DecisionOutcomeInput(org="o", namespace="n", memory_key=_KEY, realized_outcome="ok")
    )
    (row,) = seen
    assert [t for t in row.tags if t.startswith(DECISION_TAG)] == [DECISION_TAG, OUTCOME_KNOWN_TAG]
    records = await _records(local)
    assert json.loads(records["active"]["text"])["category"] is None
    assert records["active"]["readable"]
    assert records["active"]["states"]["category"] == "absent"


@pytest.mark.asyncio
async def test_an_outcome_over_a_stored_owner_its_field_refuses_names_and_tags_no_owner(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `decision.outcome` over a decision whose stored owner is a name its
    field refuses keeps the owner's ref: the record stores the name `absent`, while a
    read serves the owner from the ref and the row carries the tag of their person key.
    The version stores the name, the ref and the basis `absent` and the row no owner
    tag, and the record it supersedes keeps what it stored."""
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.app import decision as h

    await ensure_kind_schema("o", "n", KINDS["decision"])
    name, ref, basis = FIELD_KEYS["owner"]
    held = {**_SEEDED, name: "Pri\ud800ya", ref: person_ref("Pri\ud800ya"), basis: "stated"}
    await _held_decision(local, held)
    seen = _set_into(local, monkeypatch)
    await h.handle_decision_outcome(
        DecisionOutcomeInput(org="o", namespace="n", memory_key=_KEY, realized_outcome="ok")
    )
    (row,) = seen
    assert not [t for t in row.tags if t.startswith(PEOPLE_FAMILY)]
    records = await _records(local)
    active = json.loads(records["active"]["text"])
    assert [active[k] for k in (name, ref, basis)] == [None, None, None]
    assert [records["active"]["states"][k] for k in (name, ref, basis)] == ["absent"] * 3
    assert read_people(active, writer_agent="claude").owner is None
    assert records["active"]["readable"] and active["realized_outcome"] == "ok"
    assert json.loads(records["superseded"]["text"])[ref] == held[ref]


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["no", "yes"])
async def test_an_outcome_tags_no_verdict_for_a_stored_success_that_is_no_boolean(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """Fails when `decision.outcome` that sends no verdict tags the row from a stored
    `success` by whether the value is empty: a stored text the field takes, such as
    `no`, tags the row a success. Every read of a decision takes its verdict from a
    boolean alone, so the row carries neither tag, and the record keeps the value."""
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.app import decision as h

    await ensure_kind_schema("o", "n", KINDS["decision"])
    await _held_decision(local, {**_SEEDED, "success": stored})
    seen = _set_into(local, monkeypatch)
    await h.handle_decision_outcome(
        DecisionOutcomeInput(org="o", namespace="n", memory_key=_KEY, realized_outcome="ok")
    )
    (row,) = seen
    assert OUTCOME_KNOWN_TAG in row.tags
    assert not {SUCCESS_TAG, FAILURE_TAG} & set(row.tags)
    records = await _records(local)
    assert json.loads(records["active"]["text"])["success"] == stored
    assert records["active"]["states"]["success"] == "value"


def _counted_people(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The people step of `decision.record` with every server keeping the people fields:
    its evidence check, which calls the model, and its lookup of the people sent, each
    named in the list returned when it runs."""
    from server.memory.app import decision as h
    from server.memory.domain.decision_people import PersonRef

    calls: list[str] = []

    async def ready() -> bool:
        return True

    async def passes(*_a: Any, **_kw: Any) -> None:
        return None

    async def check(*_a: Any, **_kw: Any) -> Any:
        calls.append("evidence")
        return h.decision_evidence.EvidenceVerdicts()

    async def identify_sent(_org: str, named: list[str]) -> dict[str, PersonRef]:
        calls.append("people")
        return {name: PersonRef(name) for name in named if name}

    monkeypatch.setattr(h.decision_gates, "people_ready", ready)
    monkeypatch.setattr(h, "is_primary_session", lambda _auth: False)
    monkeypatch.setattr(h, "check_blacklist", passes)
    monkeypatch.setattr(h.decision_evidence, "check", check)
    monkeypatch.setattr(h.decision_people_resolve, "identify_sent", identify_sent)
    return calls


@pytest.mark.asyncio
async def test_a_record_refused_for_a_value_calls_no_people_extractor(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `decision.record` checks its evidence, a model call, before it judges a
    value of a field the people step does not read: the call is refused all the same,
    and has paid for the model. It answers the refusal with no call of the people step,
    and writes neither row nor record."""
    from server.memory.api.models_decision import EvidenceRef
    from server.memory.app import decision as h

    await ensure_kind_schema("o", "n", KINDS["decision"])
    seen = _set_into(local, monkeypatch)
    calls = _counted_people(monkeypatch)
    sent = record_input(
        **_SEEDED,
        run_id="r\ud800",
        owner="Dana",
        evidence=[EvidenceRef(source_uri="zoom://weekly", turn=3)],
        caused_by=[],
        influenced_by=[],
    )
    with pytest.raises(HTTPException) as refused:
        await h.handle_decision_record(sent)
    assert _refused(refused) == (400, "BAD_FIELD_VALUE", "run_id")
    assert calls == []
    assert seen == [] and await _records(local) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("values", "field"),
    [
        pytest.param(
            {"alternatives": ["hot\ud800fix"], "run_id": "r\ud800"}, "alternatives", id="two"
        ),
        pytest.param({"decision_maker": "m\ud800", "run_id": "r\ud800"}, "run_id", id="a-person"),
    ],
)
async def test_a_record_with_two_refused_values_answers_one_and_stores_nothing(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch, values: dict[str, Any], field: str
) -> None:
    """Fails when the refusal `decision.record` answers for two values their fields
    refuse changes: the first in the order of the decision's fields, and a field the
    people step does not read before a person's, since those are judged before that
    step runs. The wire model refuses such a decision maker, so the input is changed as
    a caller in process builds it."""
    from server.memory.app import decision as h

    await ensure_kind_schema("o", "n", KINDS["decision"])
    seen = _set_into(local, monkeypatch)
    calls = _counted_people(monkeypatch)
    sent = record_input(**_SEEDED, caused_by=[], influenced_by=[]).model_copy(update=values)
    with pytest.raises(HTTPException) as refused:
        await h.handle_decision_record(sent)
    assert _refused(refused) == (400, "BAD_FIELD_VALUE", field)
    assert calls == []
    assert seen == [] and await _records(local) == {}


@pytest.mark.asyncio
async def test_a_refused_value_is_answered_before_the_rollout_refusal_of_the_people_step(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `decision.record` that sends a value its field refuses and an owner,
    while a live server would drop the people fields, answers the people step's 503
    (`rollout_incomplete`): the values that step does not set are judged before it, so
    the call answers 400 for the field. The same call without the refused value answers
    the 503. Neither writes a row or a record."""
    from server.memory.app import decision as h

    async def not_ready() -> bool:
        return False

    await ensure_kind_schema("o", "n", KINDS["decision"])
    seen = _set_into(local, monkeypatch)
    monkeypatch.setattr(h.decision_gates, "people_ready", not_ready)
    sent = record_input(**_SEEDED, owner="Dana", caused_by=[], influenced_by=[])
    with pytest.raises(HTTPException) as refused:
        await h.handle_decision_record(sent.model_copy(update={"run_id": "r\ud800"}))
    assert _refused(refused) == (400, "BAD_FIELD_VALUE", "run_id")
    with pytest.raises(OverloadedError) as waits:
        await h.handle_decision_record(sent)
    assert waits.value.to_detail()["reason"] == "rollout_incomplete"
    assert seen == [] and await _records(local) == {}


@pytest.mark.asyncio
async def test_a_refused_value_is_answered_before_the_blacklist_refusal_of_the_people_step(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `decision.record` that sends a value its field refuses, an owner and
    evidence answers the 422 of the blacklist check the people step runs before it reads
    the evidence: the values that step does not set are judged before it, so the call
    answers 400 for the field and that check does not run. The same call without the
    refused value answers the 422. Neither writes a row or a record."""
    from server.memory.api.models_decision import EvidenceRef
    from server.memory.app import decision as h

    checked: list[str] = []

    async def blacklisted(_org: str, _namespace: str, text: str) -> None:
        checked.append(text)
        raise HTTPException(status_code=422, detail={"code": "BLACKLISTED"})

    await ensure_kind_schema("o", "n", KINDS["decision"])
    seen = _set_into(local, monkeypatch)
    calls = _counted_people(monkeypatch)
    monkeypatch.setattr(h, "check_blacklist", blacklisted)
    sent = record_input(
        **_SEEDED,
        owner="Dana",
        evidence=[EvidenceRef(source_uri="zoom://weekly", turn=3)],
        caused_by=[],
        influenced_by=[],
    )
    with pytest.raises(HTTPException) as refused:
        await h.handle_decision_record(sent.model_copy(update={"run_id": "r\ud800"}))
    assert _refused(refused) == (400, "BAD_FIELD_VALUE", "run_id")
    assert checked == []
    with pytest.raises(HTTPException) as listed:
        await h.handle_decision_record(sent)
    assert (listed.value.status_code, listed.value.detail) == (422, {"code": "BLACKLISTED"})
    assert len(checked) == 1 and calls == []
    assert seen == [] and await _records(local) == {}


@pytest.mark.asyncio
async def test_a_copy_judges_the_fields_it_sets_itself(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the write that copies a version leaves out a value the copy set itself
    as one the copied record stores: the copy is then stored without its scope. A value
    under a name the copy set is the copy's, refused before anything is written."""
    from server.memory.app import decision as h

    seen = _set_into(local, monkeypatch)
    with pytest.raises(HTTPException) as refused:
        await h.copy_version(
            "o",
            "n",
            _KEY,
            {**_SEEDED, "scope": "drive/a\ud800b", "origin_item": "drive/a\ud800b"},
            sent=("scope", "origin_item"),
            tags=["decision"],
            said_at=None,
            source_class=None,
            source_resource_id="",
            if_match_sha256="absent",
            label=None,
            carried_pin=None,
        )
    assert _refused(refused) == (400, "BAD_FIELD_VALUE", "scope")
    assert seen == [] and await _records(local) == {}


@pytest.mark.asyncio
async def test_a_record_over_stored_text_utf8_cannot_encode_stores_the_next_version(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`decision.record` at the key of a decision whose stored reasoning holds half of a
    surrogate pair, with its own reasoning sent: the write compares the claims of the
    stored record with its own and stores the next version by one row write, and the
    record it supersedes keeps what it stored. Fails when the write raises over the
    stored text."""
    from server.memory.app import decision as h

    await ensure_kind_schema("o", "n", KINDS["decision"])
    await _held_decision(local, {**_SEEDED, "reasoning": "it takes two minutes\ud800"})
    seen = _set_into(local, monkeypatch)
    out = await h.handle_decision_record(record_input(**_SEEDED, caused_by=[], influenced_by=[]))
    assert out.memory_key == _KEY and out.superseded_prior is True
    assert len(seen) == 1
    records = await _records(local)
    assert set(records) == {"active", "superseded"}
    active = json.loads(records["active"]["text"])
    assert {k: active[k] for k in _SEEDED} == _SEEDED and records["active"]["readable"]
    assert json.loads(records["superseded"]["text"])["reasoning"] == "it takes two minutes\ud800"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["realized_outcome", "reasoning"])
async def test_an_outcome_over_stored_text_utf8_cannot_encode_stores_the_next_version(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """`decision.outcome` over a decision whose stored realized outcome or reasoning
    holds half of a surrogate pair: the write compares the outcome of the stored record
    with its own and stores the next version by one row write, with the outcome it
    sends and the reasoning, which it keeps and its field refuses, `absent`; the record
    it supersedes keeps what it stored. Fails when the write raises over the stored
    text."""
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.app import decision as h

    await ensure_kind_schema("o", "n", KINDS["decision"])
    await _held_decision(local, {**_SEEDED, name: "done\ud800"})
    seen = _set_into(local, monkeypatch)
    out = await h.handle_decision_outcome(
        DecisionOutcomeInput(org="o", namespace="n", memory_key=_KEY, realized_outcome="ok")
    )
    assert out.updated is True and len(seen) == 1
    records = await _records(local)
    assert set(records) == {"active", "superseded"}
    active = json.loads(records["active"]["text"])
    assert active["realized_outcome"] == "ok" and records["active"]["readable"]
    assert active["reasoning"] == (None if name == "reasoning" else _SEEDED["reasoning"])
    assert records["active"]["states"]["reasoning"] == (
        "absent" if name == "reasoning" else "value"
    )
    assert json.loads(records["superseded"]["text"])[name] == "done\ud800"
