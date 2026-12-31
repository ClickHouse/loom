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
refusal, or refused once the memory row is written; and a row tagged from a value the
version leaves out.
"""

from __future__ import annotations

import json
import math
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.memory.app import decisions as svc
from server.memory.app.kind_records import ensure_kind_schema
from server.memory.domain.decision_schema import (
    DECISION_TAG,
    FAILURE_TAG,
    OUTCOME_KNOWN_TAG,
    SUCCESS_TAG,
)
from server.memory.domain.record_kinds import KINDS
from tests.unit.clickhouse_local import KeptCH
from tests.unit.decision_inputs import record_input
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
    restated = svc.restated({**held, "realized_outcome": "ok"}, held)
    assert restated == {**_SEEDED, name: None, "realized_outcome": "ok"}
    assert svc.record_fields(restated)[name] == {"state": "absent"}


def test_a_version_keeps_what_its_fields_take_and_what_it_sets_itself() -> None:
    """Fails when a restated record drops a value its field takes, changes a record
    written over no stored one, or leaves out a value the version sets itself: that one
    is its caller's, which the record write judges and refuses."""
    held = {
        **_SEEDED,
        "confidence": 0.5,
        "success": "yes",
        "owner_basis": "stated",
        "alternatives": "hotfix\nwait",
        "run_id": "",
        "due": None,
    }
    assert svc.restated(held, held) == held
    # Another value than the stored one, and the stored text sent as a number.
    for sent in ("nan", float("inf")):
        sets = {**held, "confidence": sent}
        assert svc.restated(sets, {**held, "confidence": "inf"}) == sets
    first = {**_SEEDED, "confidence": float("inf"), "owner_basis": "guess"}
    assert svc.restated(first, None) == first
    assert svc.restated(first, {}) == first


def test_a_version_keeps_a_value_its_caller_sent_that_equals_the_stored_one() -> None:
    """Fails when a restated record leaves out a value its caller sent because it equals
    the stored value its field refuses: the version then stores the field `absent` and
    the op answers no refusal for a value its caller sent. A name the caller set stays,
    for the write to judge; the same value under a name it did not set is left out."""
    held = {**_SEEDED, "run_id": "r\ud800", "scope": "a\ud800b", "success": "maybe"}
    assert svc.restated(held, held, sent=["run_id", "success"]) == {**held, "scope": None}
    assert svc.restated(held, held, sent=held) == held


def test_a_version_restates_the_alternatives_it_keeps_as_the_text_the_record_stores() -> None:
    """Fails when the alternatives a version keeps, a list read from the stored text, are
    not told as kept: a correction of another field is then refused for an alternative
    its caller did not send. The list is compared as the text the record stores."""
    held = {**_SEEDED, "alternatives": "hot\ud800fix\nwait"}
    kept = {**held, "alternatives": ["hot\ud800fix", "wait"]}
    assert svc.restated(kept, held) == {**held, "alternatives": None}
    assert svc.restated(kept, held, sent=["alternatives"]) == kept
    taken = {**_SEEDED, "alternatives": ["hotfix", "wait"]}
    assert svc.restated(taken, {**_SEEDED, "alternatives": "hotfix\nwait"}) == taken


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
