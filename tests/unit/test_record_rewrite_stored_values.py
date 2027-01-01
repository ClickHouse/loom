"""A record rewritten in place (`records.restamp_records`) or copied
(`records.copy_records`) whose stored record holds a value its field refuses, over
recording stores and the decision schema's fields.

A rewrite judges the values its change brings and writes a value the record already
stores as the record stores it: the field row that holds it again as stored, and no value
where no field row holds it. The text it stores is one ClickHouse's JSON functions read.

A defect these fail on: a rewrite that refuses a key's records for one stored value its
field refuses, in the erasure form, in a rewrite that is no erasure or in a copy; one that
drops a value a field row holds or keeps one no field row holds; one that stores a text
holding a number JSON has no token for; one that takes a refused value its change
brings; one that writes a field its record stores `unknown` or `rejected` as a
`value`, or without the evidence its row holds; one that drops the evidence an `absent`
row holds while its field is empty; one that keeps an `absent` row beside a value in
the record's text, which a rewrite whose field rows are not written leaves; and one that
keeps a `value` row's evidence id over a ref it writes in another text.

Beside a field row that holds a value, a rewrite that is no erasure judges a required
field it leaves empty by the record's stored text: it is refused while that text holds a
value of the field, and writes the field `absent` while the text holds none, the pair a
rewrite that empties the field leaves when its field rows are not written, and a record
write sent an empty text stores. It is refused too while the text reads as no object with
a member (cut short, empty, or a value that is no object): the field rows are then the
only copy of the record's values.

A defect these fail on: a rewrite refused for a required field its record's text already
holds empty, one that empties a required field whose value the text holds, and one that
writes `absent` over the field rows of a record whose text reads as no object.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import pg
from server.memory.api.models_records import MemoryRecordWriteInput, RecordFieldInput
from server.memory.app import records as record_app
from server.memory.app import speaker_decisions as sd
from server.memory.domain import decision_schema
from server.memory.store import decision_purge as purge_store
from server.memory.store import pg_records, record_rewrites
from server.memory.store.record_rewrites import StoredField
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view

ORG, NS, MIRROR = "acme", "team", "acl-0123456789abcdef0123abcd"
KEY = "decision:" + "a" * 32
DECISION = (NS, "planner", "-", "-", KEY)
GOOD = "00000000-0000-0000-0000-0000000000a1"
OTHER = "00000000-0000-0000-0000-0000000000a2"
EVIDENCE = "00000000-0000-0000-0000-0000000000e1"
# The schema's id in every record row here, which a record write stores in its own.
_SCHEMA_ID = "00000000-0000-0000-0000-000000000007"
PKEYS = ["pk-ana"]
# Another person's key, which no erasure here removes.
BO = "pk-bo"
NAN, INF = float("nan"), float("inf")
FIELDS: list[dict[str, Any]] = [
    {
        "field_name": f["name"],
        "field_type": f["type"],
        "required": bool(f.get("required")),
        "enum_values": list(f.get("enum_values") or []),
    }
    for f in decision_schema.SCHEMA_FIELDS
]


def _ref(keys: list[str]) -> str:
    """An owner ref as `decision_people.to_record` writes it."""
    return json.dumps({"keys": keys, "name": "Ana Ruiz"}, separators=(",", ":"), sort_keys=True)


# What both records of the key say, the person's key in the owner ref.
SAID: dict[str, Any] = {
    "category": "deploy",
    "scenario": "rollout",
    "reasoning": "safer",
    "outcome": "ship",
    "owner_ref": _ref(PKEYS),
}


def _field_rows(record: dict[str, Any]) -> dict[str, StoredField]:
    """The field rows a stored write of `record` holds, by field: each value's text."""
    return {
        name: StoredField(str(value), "value", None, "string", 0.0, False)
        for name, value in record.items()
    }


@dataclass
class _Stores:
    """A key's stored records (each record's text as the store holds it, and its field
    rows), and what a rewrite sent: the values of each record written again, the field
    rows inserted, the erasure form's deletes and the Postgres step's rows."""

    texts: dict[str, str]
    fields: dict[str, dict[str, StoredField]]
    restamped: dict[str, record_rewrites.Restamp] = field(default_factory=dict)
    field_rows: list[dict[str, Any]] = field(default_factory=list)
    deleted: list[tuple[list[str], Any]] = field(default_factory=list)
    heads: list[tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]] = field(
        default_factory=list
    )
    copied: list[dict[str, Any]] = field(default_factory=list)

    def record(self, rid: str) -> dict[str, Any]:
        """The JSON a rewrite stored for `rid`, read as a parser that takes no token
        outside JSON reads it."""
        return _strict(self.restamped[rid].record_json)

    def rows(self, rid: str) -> dict[str, tuple[str, str, float, bool]]:
        """field -> (state, text, number, boolean) of the field rows written for `rid`."""
        return {
            r["field_name"]: (
                r["value_state"],
                r["value_string"],
                r["value_number"],
                r["value_bool"],
            )
            for r in self.field_rows
            if r["record_id"] == rid
        }


def _strict(text: str) -> dict[str, Any]:
    def refuse(token: str) -> Any:
        raise AssertionError(f"the text holds {token}, which JSON has no token for")

    read = json.loads(text, parse_constant=refuse)
    assert isinstance(read, dict)
    return read


def _text(record: dict[str, Any]) -> str:
    """A record's text as a store holds one written before a rewrite: a NaN or an
    infinity as the token Python writes for it."""
    return json.dumps(record, sort_keys=True)


def _row(rid: str, text: str, status: str, namespace: str = NS) -> dict[str, Any]:
    return {
        "record_id": rid,
        "org": ORG,
        "namespace": namespace,
        "schema_id": _SCHEMA_ID,
        "schema_name": "decision",
        "memory_key": KEY,
        "memory_id": None,
        "identity_agent": "planner",
        "user_id": "-",
        "session_id": "-",
        "record_json": text,
        "status": status,
        "valid_at": None,
        "valid_to": None,
        "version": 2,
        "tombstoned_at": None,
        "source_class": "asserted",
    }


def _install(
    monkeypatch: pytest.MonkeyPatch,
    other: dict[str, Any],
    other_fields: dict[str, StoredField] | None = None,
    *,
    postgres: bool = False,
) -> _Stores:
    """The key's two records: the good one, an earlier version with a field row for each
    value, and `other`, the active one, with the field rows `other_fields` (none when
    None: a record row a refused write left)."""
    good = {**SAID, "confidence": 0.5}
    held = _Stores(
        {GOOD: _text(good), OTHER: _text(other)},
        {GOOD: _field_rows(good), OTHER: other_fields or {}},
    )
    status = {GOOD: "superseded", OTHER: "active"}

    async def schema(*_a: Any) -> tuple[str, list[dict[str, Any]], dict[str, Any], str]:
        return "sid", FIELDS, {str(f["field_name"]): f for f in FIELDS}, ""

    async def stored(org: str, ns: str, _schema: str, key: str, ids: Any, _names: Any) -> Any:
        rows = {
            rid: record_rewrites.StoredRecord(
                status[rid], 2, _row(rid, held.texts[rid], status[rid])
            )
            for rid in ids
        }
        return rows, {OTHER}, {rid: held.fields[rid] for rid in ids}

    async def restamp(*args: Any, **_k: Any) -> set[str]:
        held.restamped |= args[4]
        return set(args[4])

    async def delete_below(*args: Any, conflict_keys: Any = None, **_k: Any) -> None:
        held.deleted.append((sorted(args[4]), conflict_keys))

    async def records_holding(*_a: Any, **_k: Any) -> list[purge_store.HeldRecord]:
        return [purge_store.HeldRecord(rid, 2, text) for rid, text in sorted(held.texts.items())]

    async def restamp_heads(*args: Any, **_k: Any) -> pg_records.HeadRestamp:
        held.heads.append((list(args[4]), {rid: list(rows) for rid, rows in args[5].items()}))
        return pg_records.HeadRestamp(frozenset(), [])

    async def no_wait(_leases: Any) -> None:
        return None

    class _Client:
        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            assert table == "loom.memory_record_fields"
            held.field_rows += rows

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(pg, "wait_out", no_wait)
    monkeypatch.setattr(pg_records, "restamp_heads", restamp_heads)
    monkeypatch.setattr(record_app, "_active_schema", schema)
    monkeypatch.setattr(record_app, "get_client", _Client)
    monkeypatch.setattr(record_rewrites, "stored", stored)
    monkeypatch.setattr(record_rewrites, "restamp", restamp)
    monkeypatch.setattr(record_rewrites, "delete_below", delete_below)
    monkeypatch.setattr(purge_store, "records_holding", records_holding)
    return held


# A value a refused write left in a record's text: the field, the value, and why its
# field refuses it.
LEFT = [
    pytest.param("confidence", "abc", id="text-in-a-number-field"),
    pytest.param("revision", NAN, id="nan-in-an-integer-field"),
    pytest.param("revision", INF, id="infinity-in-an-integer-field"),
    pytest.param("revision", -INF, id="negative-infinity-in-an-integer-field"),
    pytest.param("owner_basis", "guess", id="text-outside-the-enumeration"),
    pytest.param("success", "maybe", id="text-in-a-boolean-field"),
]


def _keys_of(ref: Any) -> list[str]:
    return list(json.loads(ref)["keys"])


def _holds_no_key(held: _Stores) -> None:
    """No text a rewrite stored, a record's or a field row's, holds the person's key."""
    for values in held.restamped.values():
        assert PKEYS[0] not in values.record_json
    for row in held.field_rows:
        assert PKEYS[0] not in row["value_string"]


@pytest.mark.parametrize(("name", "value"), LEFT)
async def test_the_erasure_form_completes_over_a_value_a_refused_write_left(
    monkeypatch: pytest.MonkeyPatch, name: str, value: Any
) -> None:
    """A key holds a good record and a record row a refused write left: a value its field
    refuses in the text and no field row. The erasure form rewrites both: the person's
    keys leave each record's owner ref, the refused value is written with no value (null
    in the text, an `absent` field row), every other value stays, and the lower rows of
    both go. Fails when the one refused value refuses the rewrite of every record of the
    key, or when the rewritten text keeps the value or a token JSON does not have."""
    held = _install(monkeypatch, {**SAID, name: value})
    assert await sd.restamp_kept(ORG, DECISION, [], person_keys=PKEYS) == 0
    assert sorted(held.restamped) == [GOOD, OTHER]
    _holds_no_key(held)
    other, good = held.record(OTHER), held.record(GOOD)
    assert other == {**SAID, name: None, "owner_ref": _ref([])}
    assert good == {**SAID, "confidence": 0.5, "owner_ref": _ref([])}
    rows = held.rows(OTHER)
    assert rows[name] == ("absent", "", 0.0, False)
    assert rows["outcome"] == ("value", "ship", 0.0, False)
    assert rows["owner_ref"] == ("value", _ref([]), 0.0, False)
    assert sorted(rows) == sorted({*SAID, name})
    assert held.rows(GOOD)["confidence"] == ("value", "0.5", 0.5, True)
    assert held.deleted == [([GOOD, OTHER], PKEYS)]


async def test_the_erasure_form_completes_over_a_text_python_cannot_parse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key holds a good record and one whose stored text Python cannot parse, with a
    field row for each value. The erasure form rewrites both: the unparsed record is
    written again with no value, its text an empty JSON object and each field row it held
    `absent`, the good one loses the person's keys alone, and the lower rows of both go.
    Fails when the unparsed text refuses the rewrite of the key's records, or when the
    record is stored again with the text or a field row it held."""
    held = _install(monkeypatch, SAID, _field_rows(SAID))
    held.texts[OTHER] = _text(SAID)[:-1]
    with pytest.raises(json.JSONDecodeError):
        json.loads(held.texts[OTHER])
    assert await sd.restamp_kept(ORG, DECISION, [], person_keys=PKEYS) == 0
    assert sorted(held.restamped) == [GOOD, OTHER]
    _holds_no_key(held)
    assert held.record(OTHER) == {}
    assert held.rows(OTHER) == {name: ("absent", "", 0.0, False) for name in SAID}
    assert held.record(GOOD) == {**SAID, "confidence": 0.5, "owner_ref": _ref([])}
    assert held.deleted == [([GOOD, OTHER], PKEYS)]


@pytest.mark.parametrize("number", [NAN, INF, -INF], ids=["nan", "infinity", "negative-infinity"])
async def test_the_erasure_form_writes_a_value_a_field_row_holds_again_as_stored(
    monkeypatch: pytest.MonkeyPatch, number: float
) -> None:
    """A record stored whole with a number JSON has no token for: its field row holds the
    number. The erasure form removes the person's keys and writes that field row again as
    stored, with its evidence, and the text holds the number as its text, so ClickHouse
    reads the text. Fails when the stored number refuses the rewrite, is dropped, or is
    written into the text as a token JSON does not have."""
    whole = {**SAID, "confidence": number}
    stored = _field_rows(whole) | {
        "confidence": StoredField(str(number), "value", EVIDENCE, "number", number, True)
    }
    held = _install(monkeypatch, whole, stored)
    assert await sd.restamp_kept(ORG, DECISION, [], person_keys=PKEYS) == 0
    _holds_no_key(held)
    assert held.record(OTHER) == {**SAID, "confidence": str(number), "owner_ref": _ref([])}
    (row,) = [
        r for r in held.field_rows if r["record_id"] == OTHER and r["field_name"] == "confidence"
    ]
    assert (row["field_type"], row["value_state"], row["value_string"]) == (
        "number",
        "value",
        str(number),
    )
    assert math.isnan(number) == math.isnan(row["value_number"])
    assert math.isnan(number) or row["value_number"] == number
    assert (row["value_bool"], row["evidence_id"]) == (True, EVIDENCE)
    assert held.rows(OTHER)["owner_ref"] == ("value", _ref([]), 0.0, False)


async def test_a_readable_record_is_rewritten_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """A key whose records hold only values their fields take: the erasure form writes
    each record's text as `json.dumps` sorts it, the person's keys out of the owner ref,
    and a field row for each value."""
    held = _install(
        monkeypatch, {**SAID, "confidence": 0.9}, _field_rows({**SAID, "confidence": 0.9})
    )
    assert await sd.restamp_kept(ORG, DECISION, [], person_keys=PKEYS) == 0
    cleared = {**SAID, "owner_ref": _ref([])}
    assert held.restamped[GOOD].record_json == json.dumps(
        {**cleared, "confidence": 0.5}, sort_keys=True
    )
    assert held.restamped[OTHER].record_json == json.dumps(
        {**cleared, "confidence": 0.9}, sort_keys=True
    )
    assert held.rows(OTHER)["confidence"] == ("value", "0.9", 0.9, True)
    assert sorted(held.rows(OTHER)) == sorted({*SAID, "confidence"})


def _reviewed(held: _Stores, rid: str) -> record_app.RecordChange:
    """A change of `rid` as a rewrite that is no erasure builds one: the stored record
    with one field set."""
    stored = json.loads(held.texts[rid])
    return record_app.RecordChange({**stored, "decision_maker_basis": "reviewed"}, read_version=2)


@pytest.mark.parametrize(("name", "value"), LEFT)
async def test_a_rewrite_that_is_no_erasure_completes_over_a_value_a_refused_write_left(
    monkeypatch: pytest.MonkeyPatch, name: str, value: Any
) -> None:
    """A rewrite that is no erasure (a review, a backfill) of the record row a refused
    write left sets one field: the field it sets is written, the refused value is written
    with no value, and no lower row is deleted. Fails when the stored value refuses the
    rewrite, as it would a write."""
    held = _install(monkeypatch, {**SAID, name: value})
    changes = {OTHER: _reviewed(held, OTHER)}
    assert await record_app.restamp_records(ORG, NS, "decision", KEY, changes) == 1
    assert held.record(OTHER) == {**SAID, name: None, "decision_maker_basis": "reviewed"}
    rows = held.rows(OTHER)
    assert rows[name] == ("absent", "", 0.0, False)
    assert rows["decision_maker_basis"] == ("value", "reviewed", 0.0, False)
    assert rows["owner_ref"] == ("value", _ref(PKEYS), 0.0, False)
    assert held.deleted == []


async def test_a_rewrite_that_is_no_erasure_keeps_a_value_a_field_row_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rewrite that is no erasure of a record stored whole with a NaN: the field row
    that holds the number is written again as stored and the text holds its text. Fails
    when the rewrite refuses the record or drops the number its writer stored."""
    whole = {**SAID, "confidence": NAN}
    stored = _field_rows(whole) | {
        "confidence": StoredField("nan", "value", EVIDENCE, "number", NAN, True)
    }
    held = _install(monkeypatch, whole, stored)
    changes = {OTHER: _reviewed(held, OTHER)}
    assert await record_app.restamp_records(ORG, NS, "decision", KEY, changes) == 1
    assert held.record(OTHER) == {**SAID, "confidence": "nan", "decision_maker_basis": "reviewed"}
    state, text, number, flag = held.rows(OTHER)["confidence"]
    assert (state, text, flag) == ("value", "nan", True) and math.isnan(number)
    # The next rewrite reads the text this one stored and keeps the row again.
    held.texts[OTHER] = held.restamped[OTHER].record_json
    held.field_rows.clear()
    assert await record_app.restamp_records(
        ORG, NS, "decision", KEY, {OTHER: _reviewed(held, OTHER)}
    )
    state, text, number, flag = held.rows(OTHER)["confidence"]
    assert (state, text, flag) == ("value", "nan", True) and math.isnan(number)


@pytest.mark.parametrize("scrub", [False, True], ids=["no-erasure", "erasure-form"])
async def test_a_refused_value_the_change_brings_is_refused_as_a_writes(
    monkeypatch: pytest.MonkeyPatch, scrub: bool
) -> None:
    """A change that sets a value its field refuses, over a stored value the field takes,
    is refused as a write of it is, in either form, with nothing written. Fails when a
    rewrite stores a refused value because the record holds a field row for the field."""
    held = _install(
        monkeypatch, {**SAID, "confidence": 0.9}, _field_rows({**SAID, "confidence": 0.9})
    )
    brought = record_app.RecordChange({**SAID, "confidence": "abc"}, read_version=2)
    with pytest.raises(HTTPException) as refused:
        await record_app.restamp_records(ORG, NS, "decision", KEY, {OTHER: brought}, scrub=scrub)
    assert refused.value.status_code == 400
    assert refused.value.detail == {
        "code": "BAD_FIELD_VALUE",
        "message": "field 'confidence': expected number, got 'abc'",
        "field": "confidence",
    }
    assert held.restamped == {} and held.field_rows == [] and held.deleted == []


# The outcome, a required field, with no value: as a change's JSON names it, and as a
# stored record's text holds it.
NO_VALUE = [
    pytest.param({"outcome": ""}, id="empty-text"),
    pytest.param({"outcome": None}, id="null"),
    pytest.param({}, id="no-key"),
]


@pytest.mark.parametrize("emptied", NO_VALUE)
async def test_a_rewrite_that_is_no_erasure_is_refused_a_required_value_it_empties(
    monkeypatch: pytest.MonkeyPatch, emptied: dict[str, Any]
) -> None:
    """A rewrite that is no erasure of both records of a key, one change of which leaves
    the outcome with no value (an empty text, null or no key) while its record's text
    holds one, is refused 400 naming the field, and nothing of the call is written, the
    other record's change included. Fails when a rewrite that is no erasure writes a
    required field `absent` over a value its record's text holds."""
    held = _install(monkeypatch, SAID, _field_rows(SAID))
    left = {k: v for k, v in SAID.items() if k != "outcome"} | emptied
    changes = {
        GOOD: _reviewed(held, GOOD),
        OTHER: record_app.RecordChange(left | {"decision_maker_basis": "reviewed"}, read_version=2),
    }
    with pytest.raises(HTTPException) as refused:
        await record_app.restamp_records(ORG, NS, "decision", KEY, changes)
    assert refused.value.status_code == 400
    assert refused.value.detail == {
        "code": "MISSING_REQUIRED_FIELD",
        "message": "required field 'outcome' emptied",
        "fields": ["outcome"],
    }
    assert held.restamped == {} and held.field_rows == [] and held.deleted == []


@pytest.mark.parametrize("stored", NO_VALUE)
async def test_a_rewrite_that_is_no_erasure_writes_a_required_field_its_text_holds_empty_absent(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, Any]
) -> None:
    """A record's text holds no value of the outcome (an empty text, null or no key)
    beside a field row that holds one with an evidence id: what a rewrite that empties
    the field leaves when its record row is written and its field rows are not. A
    rewrite that is no erasure sets another field. It writes the record: the outcome's
    row `absent` with no evidence id, the text as it held the field, the field it sets,
    and no lower row is deleted. Fails when the value the field row holds refuses the
    rewrite, which refuses every later rewrite of the key that is no erasure, or when
    the row written keeps the value or its evidence id."""
    whole = {k: v for k, v in SAID.items() if k != "outcome"} | stored
    rows = _field_rows(SAID) | {
        "outcome": StoredField("ship", "value", EVIDENCE, "string", 0.0, False)
    }
    held = _install(monkeypatch, whole, rows)
    changes = {OTHER: _reviewed(held, OTHER)}
    assert await record_app.restamp_records(ORG, NS, "decision", KEY, changes) == 1
    assert held.record(OTHER) == {**whole, "decision_maker_basis": "reviewed"}
    written = held.rows(OTHER)
    assert written["outcome"] == ("absent", "", 0.0, False)
    assert _evidence(held, OTHER, "outcome") is None
    assert written["reasoning"] == ("value", "safer", 0.0, False)
    assert written["decision_maker_basis"] == ("value", "reviewed", 0.0, False)
    assert sorted(written) == sorted({*SAID, "decision_maker_basis"})
    assert held.deleted == []


# A stored record's text that reads as no object with a member: one cut short, an empty
# object, and a value that is no object.
UNREAD = [
    pytest.param('{"category": "deploy", "outcome": "sh', id="cut-short"),
    pytest.param("{}", id="empty-object"),
    pytest.param('["ship"]', id="a-list"),
]


@pytest.mark.parametrize("text", UNREAD)
async def test_a_rewrite_that_is_no_erasure_is_refused_over_a_text_that_reads_as_no_object(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """A record's text reads as no object with a member (cut short, an empty object, a
    list) beside a `value` row for each field the key's records hold. A rewrite that is
    no erasure of both records of the key, that record's change built from what its text
    reads as, no member, with the revision set, is refused 400 naming the first required
    field a row holds, and nothing of the call is written, the other record's change
    included. Fails when a rewrite that is no erasure writes `absent` over the values the
    field rows of such a record hold: its text says nothing of what the record holds, so
    the rows are the only copy of its values."""
    held = _install(monkeypatch, SAID, _field_rows(SAID))
    held.texts[OTHER] = text
    changes = {
        GOOD: _reviewed(held, GOOD),
        OTHER: record_app.RecordChange({"revision": 2}, read_version=2),
    }
    with pytest.raises(HTTPException) as refused:
        await record_app.restamp_records(ORG, NS, "decision", KEY, changes)
    assert refused.value.status_code == 400
    assert refused.value.detail == {
        "code": "MISSING_REQUIRED_FIELD",
        "message": "required field 'category' emptied",
        "fields": ["category"],
    }
    assert held.restamped == {} and held.field_rows == [] and held.deleted == []


async def test_the_postgres_step_is_given_the_rows_of_a_rewrite_over_stored_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the head rewrite is given the same rows: a record row
    whose text holds no token JSON does not have, the field row of a stored NaN as stored,
    and `absent` for a value a refused write left. The head's field values and a publish
    job's payload take the NaN. Fails when the rewrite refuses before the Postgres step,
    or hands it a text a later read of ClickHouse's copy cannot parse."""
    whole = {**SAID, "confidence": NAN, "revision": INF}
    stored = _field_rows({**SAID, "confidence": NAN}) | {
        "confidence": StoredField("nan", "value", None, "number", NAN, True)
    }
    held = _install(monkeypatch, whole, stored, postgres=True)
    assert await sd.restamp_kept(ORG, DECISION, [], person_keys=PKEYS) == 0
    ((rows, fields),) = held.heads
    by_id = {str(r["record_id"]): r for r in rows}
    assert _strict(by_id[OTHER]["record_json"]) == {
        **SAID,
        "confidence": "nan",
        "revision": None,
        "owner_ref": _ref([]),
    }
    by_name = {f["field_name"]: f for f in fields[OTHER]}
    assert by_name["revision"]["value_state"] == "absent"
    bound = dict(
        zip(pg_records._FIELD, pg_records._field_values(by_name["confidence"]), strict=True)
    )
    assert bound["value_string"] == '"nan"' and math.isnan(bound["value_number"])
    payload = pg_records.encode_payload([by_id[OTHER]], fields[OTHER])
    json.dumps(payload, allow_nan=False)
    _records, sent, _conflicts = pg_records.decode_payload(payload)
    (number,) = [f["value_number"] for f in sent if f["field_name"] == "confidence"]
    assert math.isnan(number)


def _copy(monkeypatch: pytest.MonkeyPatch, held: _Stores) -> None:
    """The reads and the insert of a copy of the key's records from `MIRROR` into `NS`,
    which holds none of them."""

    async def ids(*_a: Any) -> list[str]:
        return sorted(held.texts)

    async def versions(*_a: Any) -> tuple[dict[str, int], set[str]]:
        return {}, set()

    async def insert(records: list[dict[str, Any]], fields: list[dict[str, Any]]) -> None:
        held.copied += records
        held.field_rows += fields

    monkeypatch.setattr(record_app.record_store, "writer_record_ids", ids)
    monkeypatch.setattr(record_rewrites, "versions", versions)
    monkeypatch.setattr(record_app.record_store, "insert_copies", insert)


async def test_a_copy_completes_over_the_stored_values_a_field_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy of a key's records into another namespace, one of them holding a NaN a field
    row holds and an infinity a refused write left: both records are copied, the first
    value with its field row as stored and its text in the record's, the second with no
    value. Fails when one stored value refuses the copy of every record of the key."""
    whole = {**SAID, "confidence": NAN, "revision": INF}
    stored = _field_rows({**SAID, "confidence": NAN}) | {
        "confidence": StoredField("nan", "value", None, "number", NAN, True)
    }
    held = _install(monkeypatch, whole, stored)
    _copy(monkeypatch, held)
    copied = await record_app.copy_records(
        ORG, KEY, from_namespace=MIRROR, to_namespace=NS, to_key=KEY, set_keys={"scope": ""}
    )
    assert copied == 2
    by_id = {str(r["record_id"]): _strict(r["record_json"]) for r in held.copied}
    assert by_id[OTHER] == {**SAID, "confidence": "nan", "revision": None, "scope": ""}
    assert by_id[GOOD] == {**SAID, "confidence": 0.5, "scope": ""}
    rows = held.rows(OTHER)
    assert rows["revision"] == ("absent", "", 0.0, False)
    state, text, number, flag = rows["confidence"]
    assert (state, text, flag) == ("value", "nan", True) and math.isnan(number)


def _stated(
    state: str, name: str = "run_id", value: Any = "r-7", evidence: str | None = EVIDENCE
) -> tuple[dict[str, Any], dict[str, StoredField]]:
    """A record stored with its field `name` in `state` beside `value` and the evidence id
    `evidence`, and its field rows: the record's text holds the value, and the field's row
    the state, the evidence and no value."""
    whole = {**SAID, name: value}
    (kind,) = [str(f["field_type"]) for f in FIELDS if f["field_name"] == name]
    row = StoredField("", state, evidence, kind, 0.0, False)
    return whole, _field_rows(SAID) | {name: row}


def _evidence(held: _Stores, rid: str, name: str) -> str | None:
    """The evidence id of the field row written for the field `name` of `rid`."""
    (row,) = [r for r in held.field_rows if r["record_id"] == rid and r["field_name"] == name]
    evidence: str | None = row["evidence_id"]
    return evidence


@pytest.mark.parametrize("state", ["unknown", "rejected"])
async def test_the_erasure_form_keeps_the_state_a_field_is_stored_in(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """A record stores a field `unknown` or `rejected` with a value in its text. The
    erasure form removes the person's keys and writes that field again as its writer
    stored it: the row in that state with its evidence and no value, the value in the
    text. Fails when the rewrite turns the field into a `value`, which its writer did
    not state, or drops the row's evidence."""
    whole, stored = _stated(state)
    held = _install(monkeypatch, whole, stored)
    assert await sd.restamp_kept(ORG, DECISION, [], person_keys=PKEYS) == 0
    _holds_no_key(held)
    assert held.record(OTHER) == {**whole, "owner_ref": _ref([])}
    rows = held.rows(OTHER)
    assert rows["run_id"] == (state, "", 0.0, False)
    assert _evidence(held, OTHER, "run_id") == EVIDENCE
    assert rows["outcome"] == ("value", "ship", 0.0, False)
    assert rows["owner_ref"] == ("value", _ref([]), 0.0, False)


@pytest.mark.parametrize("state", ["unknown", "rejected"])
async def test_a_rewrite_that_is_no_erasure_keeps_the_state_a_field_is_stored_in(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """A rewrite that is no erasure (a review, a backfill) sets one field of a record
    that stores another `unknown` or `rejected` with a value in its text: that field is
    written again in its state with its evidence and no value in the row, and the text
    keeps the value. Fails when the rewrite turns the field into a `value` or drops the
    row's evidence."""
    whole, stored = _stated(state)
    held = _install(monkeypatch, whole, stored)
    changes = {OTHER: _reviewed(held, OTHER)}
    assert await record_app.restamp_records(ORG, NS, "decision", KEY, changes) == 1
    assert held.record(OTHER) == {**whole, "decision_maker_basis": "reviewed"}
    rows = held.rows(OTHER)
    assert rows["run_id"] == (state, "", 0.0, False)
    assert _evidence(held, OTHER, "run_id") == EVIDENCE
    assert rows["decision_maker_basis"] == ("value", "reviewed", 0.0, False)
    assert held.deleted == []


@pytest.mark.parametrize("state", ["unknown", "rejected", "absent"])
async def test_a_field_stored_in_another_state_takes_a_value_brought_and_keeps_its_state_emptied(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """A change that brings another value to a field stored `unknown`, `rejected` or
    `absent` states that value: the row is a `value` and holds it, with no evidence, which
    the stored row held for its state. One that empties the field leaves it in its stored
    state with its evidence and no value. Fails when a rewrite keeps the stored state or
    its evidence over a value its change brings, or writes an emptied field in another
    state or without its evidence id."""
    whole, stored = _stated(state)
    held = _install(monkeypatch, whole, stored)
    brought = record_app.RecordChange({**whole, "run_id": "r-8"}, read_version=2)
    assert await record_app.restamp_records(ORG, NS, "decision", KEY, {OTHER: brought}) == 1
    assert held.record(OTHER)["run_id"] == "r-8"
    assert held.rows(OTHER)["run_id"] == ("value", "r-8", 0.0, False)
    assert _evidence(held, OTHER, "run_id") is None
    held.field_rows.clear()
    emptied = record_app.RecordChange({**whole, "run_id": None}, read_version=2)
    assert await record_app.restamp_records(ORG, NS, "decision", KEY, {OTHER: emptied}) == 1
    assert held.record(OTHER)["run_id"] is None
    assert held.rows(OTHER)["run_id"] == (state, "", 0.0, False)
    assert _evidence(held, OTHER, "run_id") == EVIDENCE


@pytest.mark.parametrize("state", ["unknown", "rejected"])
async def test_the_postgres_step_is_given_the_state_a_field_is_stored_in(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Under the Postgres authority the head rewrite is given the same rows: the field a
    record stores `unknown` or `rejected` in that state with its evidence and no value,
    and the record's text with the value. Fails when the head's field row is a `value`
    or holds no evidence."""
    whole, stored = _stated(state)
    held = _install(monkeypatch, whole, stored, postgres=True)
    assert await sd.restamp_kept(ORG, DECISION, [], person_keys=PKEYS) == 0
    ((rows, fields),) = held.heads
    by_id = {str(r["record_id"]): r for r in rows}
    assert _strict(by_id[OTHER]["record_json"]) == {**whole, "owner_ref": _ref([])}
    by_name = {f["field_name"]: f for f in fields[OTHER]}
    assert (by_name["run_id"]["value_state"], by_name["run_id"]["value_string"]) == (state, "")
    assert by_name["run_id"]["evidence_id"] == EVIDENCE
    assert (by_name["outcome"]["value_state"], by_name["outcome"]["value_string"]) == (
        "value",
        "ship",
    )


@pytest.mark.parametrize("state", ["unknown", "rejected"])
async def test_a_copy_keeps_the_state_a_field_is_stored_in(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """A copy of a key's records into another namespace, one of them storing a field
    `unknown` or `rejected` with a value in its text: the copy holds the field in that
    state with its evidence and no value in the row, and the value in the text. Fails
    when the copy turns the field into a `value` or drops the row's evidence."""
    whole, stored = _stated(state)
    held = _install(monkeypatch, whole, stored)
    _copy(monkeypatch, held)
    copied = await record_app.copy_records(
        ORG, KEY, from_namespace=MIRROR, to_namespace=NS, to_key=KEY, set_keys={"scope": ""}
    )
    assert copied == 2
    by_id = {str(r["record_id"]): _strict(r["record_json"]) for r in held.copied}
    assert by_id[OTHER] == {**whole, "scope": ""}
    assert held.rows(OTHER)["run_id"] == (state, "", 0.0, False)
    assert _evidence(held, OTHER, "run_id") == EVIDENCE
    assert held.rows(OTHER)["outcome"] == ("value", "ship", 0.0, False)


async def _rewrite(held: _Stores, *, scrub: bool) -> dict[str, Any]:
    """The key's records rewritten in one form: with `scrub` the erasure form, which
    removes the person's keys, and without it a rewrite that is no erasure, which sets one
    field of `OTHER`. Answers the keys of `OTHER`'s record the rewrite changes, each with
    the value it writes."""
    if scrub:
        assert await sd.restamp_kept(ORG, DECISION, [], person_keys=PKEYS) == 0
        return {"owner_ref": _ref([])}
    changes = {OTHER: _reviewed(held, OTHER)}
    assert await record_app.restamp_records(ORG, NS, "decision", KEY, changes) == 1
    return {"decision_maker_basis": "reviewed"}


@pytest.mark.parametrize("evidence", [None, EVIDENCE], ids=["no-evidence", "an-evidence-id"])
@pytest.mark.parametrize("scrub", [False, True], ids=["no-erasure", "erasure-form"])
async def test_a_field_stored_absent_beside_a_value_is_written_as_that_value(
    monkeypatch: pytest.MonkeyPatch, scrub: bool, evidence: str | None
) -> None:
    """A record's text holds a value beside an `absent` field row: the row a decision
    write stores for an empty field, with no evidence, or one a record write stores with
    an evidence id. It is what a rewrite leaves when its record row is written and its
    field rows are not. The next rewrite, in either form, writes the field as a `value`
    row that holds the text's value, with no evidence id, and the text keeps it. Fails
    when a rewrite keeps the `absent` row, which leaves the value in no field row, or
    gives the value the evidence id the row held for the absence."""
    whole, stored = _stated("absent", evidence=evidence)
    held = _install(monkeypatch, whole, stored)
    changed = await _rewrite(held, scrub=scrub)
    assert held.record(OTHER) == {**whole, **changed}
    rows = held.rows(OTHER)
    assert rows["run_id"] == ("value", "r-7", 0.0, False)
    assert _evidence(held, OTHER, "run_id") is None
    assert rows["outcome"] == ("value", "ship", 0.0, False)


@pytest.mark.parametrize("named", [True, False], ids=["null-in-the-text", "no-key-in-the-text"])
@pytest.mark.parametrize("scrub", [False, True], ids=["no-erasure", "erasure-form"])
async def test_a_field_stored_absent_keeps_its_evidence_id_while_it_stays_empty(
    monkeypatch: pytest.MonkeyPatch, scrub: bool, named: bool
) -> None:
    """A record stores a field `absent` with an evidence id, as a record write that states
    an absence with its evidence stores it, and its text holds no value of the field: null,
    or no key. A rewrite, in either form, writes the row `absent` again with that evidence
    id and leaves the text as it holds the field. Fails when a rewrite drops the evidence
    id of a row stored `absent`, which it keeps for one stored `unknown` or `rejected`."""
    whole, stored = _stated("absent", value=None)
    if not named:
        del whole["run_id"]
    held = _install(monkeypatch, whole, stored)
    changed = await _rewrite(held, scrub=scrub)
    assert held.record(OTHER) == {**whole, **changed}
    rows = held.rows(OTHER)
    assert rows["run_id"] == ("absent", "", 0.0, False)
    assert _evidence(held, OTHER, "run_id") == EVIDENCE
    assert rows["outcome"] == ("value", "ship", 0.0, False)


# A field stored `absent`: the evidence id of its row and the value the record's text
# holds beside it, then the state, the text and the evidence id of the row a rewrite or
# a copy writes for it.
ABSENT = [
    pytest.param(EVIDENCE, None, ("absent", "", EVIDENCE), id="empty-with-an-evidence-id"),
    pytest.param(None, "r-7", ("value", "r-7", None), id="beside-a-value"),
    pytest.param(EVIDENCE, "r-7", ("value", "r-7", None), id="beside-a-value-with-an-evidence-id"),
]


@pytest.mark.parametrize(("evidence", "value", "written"), ABSENT)
async def test_the_postgres_step_is_given_a_field_stored_absent_as_a_rewrite_writes_it(
    monkeypatch: pytest.MonkeyPatch,
    evidence: str | None,
    value: str | None,
    written: tuple[str, str, str | None],
) -> None:
    """Under the Postgres authority the head rewrite is given the same rows for a field a
    record stores `absent`: the row `absent` again with its evidence id while the text
    holds no value of the field, and beside a value in the text a `value` row that holds
    it, with no evidence id. Fails when the head's field row drops the evidence id of a
    row that stays empty, keeps the `absent` row beside a value, or gives the value the
    row's evidence id."""
    whole, stored = _stated("absent", value=value, evidence=evidence)
    held = _install(monkeypatch, whole, stored, postgres=True)
    assert await sd.restamp_kept(ORG, DECISION, [], person_keys=PKEYS) == 0
    ((rows, fields),) = held.heads
    by_id = {str(r["record_id"]): r for r in rows}
    assert _strict(by_id[OTHER]["record_json"]) == {**whole, "owner_ref": _ref([])}
    by_name = {f["field_name"]: f for f in fields[OTHER]}
    row = by_name["run_id"]
    assert (row["value_state"], row["value_string"], row["evidence_id"]) == written
    assert (by_name["outcome"]["value_state"], by_name["outcome"]["value_string"]) == (
        "value",
        "ship",
    )


@pytest.mark.parametrize(("evidence", "value", "written"), ABSENT)
async def test_a_copy_writes_a_field_stored_absent_as_a_rewrite_writes_it(
    monkeypatch: pytest.MonkeyPatch,
    evidence: str | None,
    value: str | None,
    written: tuple[str, str, str | None],
) -> None:
    """A copy of a key's records into another namespace, one of them storing a field
    `absent`: the copy holds the row `absent` with its evidence id while the text holds no
    value of the field, and beside a value in the text a `value` row that holds it, with
    no evidence id. Fails when the copy drops the evidence id of a row that stays empty,
    keeps the `absent` row beside a value, or gives the value the row's evidence id."""
    whole, stored = _stated("absent", value=value, evidence=evidence)
    held = _install(monkeypatch, whole, stored)
    _copy(monkeypatch, held)
    copied = await record_app.copy_records(
        ORG, KEY, from_namespace=MIRROR, to_namespace=NS, to_key=KEY, set_keys={"scope": ""}
    )
    assert copied == 2
    by_id = {str(r["record_id"]): _strict(r["record_json"]) for r in held.copied}
    assert by_id[OTHER] == {**whole, "scope": ""}
    state, text, evidence_id = written
    assert held.rows(OTHER)["run_id"] == (state, text, 0.0, False)
    assert _evidence(held, OTHER, "run_id") == evidence_id
    assert held.rows(OTHER)["outcome"] == ("value", "ship", 0.0, False)


@pytest.mark.parametrize("state", ["unknown", "rejected"])
@pytest.mark.parametrize("name", decision_schema.REF_FIELDS)
@pytest.mark.parametrize(
    ("keys", "left"),
    [
        pytest.param([*PKEYS, BO], [BO], id="a-key-left"),
        pytest.param(PKEYS, [], id="no-key-left"),
        pytest.param([BO], [BO], id="no-key-removed"),
    ],
)
async def test_the_erasure_form_writes_a_ref_stored_in_another_state_as_its_scrub_leaves_it(
    monkeypatch: pytest.MonkeyPatch, state: str, name: str, keys: list[str], left: list[str]
) -> None:
    """A record stores an owner or decision maker ref `unknown` or `rejected` with the
    ref in its text. The erasure form removes the person's key from the ref. A ref that
    held it is a value the change brings, with a key left or with none: the row is a
    `value` that holds the ref as the scrub leaves it, with no evidence, which the stored
    row held for its state. A ref that held none of the person's keys is left as stored:
    the row keeps its state and its evidence with no value, and the text keeps the ref.
    Fails when a rewrite keeps the person's key, keeps the stored state or its evidence
    over a ref its scrub changed, or turns a ref it left into a `value`."""
    whole, stored = _stated(state, name, _ref(keys))
    held = _install(monkeypatch, whole, stored)
    assert await sd.restamp_kept(ORG, DECISION, [], person_keys=PKEYS) == 0
    _holds_no_key(held)
    assert held.record(OTHER) == {**whole, "owner_ref": _ref([]), name: _ref(left)}
    if keys != left:
        assert held.rows(OTHER)[name] == ("value", _ref(left), 0.0, False)
        assert _evidence(held, OTHER, name) is None
    else:
        assert held.rows(OTHER)[name] == (state, "", 0.0, False)
        assert _evidence(held, OTHER, name) == EVIDENCE
    assert held.rows(OTHER)["outcome"] == ("value", "ship", 0.0, False)


@pytest.mark.parametrize("state", ["value", "unknown", "rejected"])
@pytest.mark.parametrize("name", decision_schema.REF_FIELDS)
async def test_the_erasure_form_leaves_a_ref_that_holds_none_of_the_persons_keys_as_stored(
    monkeypatch: pytest.MonkeyPatch, state: str, name: str
) -> None:
    """A record stores an owner or decision maker ref in another text than
    `decision_people.to_record` writes, a space after each separator and `name` before
    `keys`, as a record write can store one, and the ref holds none of the person's keys.
    The erasure form leaves it: the record's text keeps the ref as stored, and its row is
    written again as stored, a `value` that holds that text or the `unknown` or `rejected`
    state with no value, each with its evidence. Fails when a rewrite writes a ref it
    removes no key from in another text, which turns a row stored `unknown` or `rejected`
    into a `value` and drops the row's evidence id."""
    ref = json.dumps({"name": "Ana Ruiz", "keys": [BO]})
    assert ref != _ref([BO]) and json.loads(ref) == json.loads(_ref([BO]))
    whole, stored = _stated(state, name, ref)
    if state == "value":
        stored[name] = stored[name]._replace(value_string=ref)
    held = _install(monkeypatch, whole, stored)
    assert await sd.restamp_kept(ORG, DECISION, [], person_keys=PKEYS) == 0
    _holds_no_key(held)
    assert held.record(OTHER) == {**whole, "owner_ref": _ref([]), name: ref}
    assert held.rows(OTHER)[name] == (state, ref if state == "value" else "", 0.0, False)
    assert _evidence(held, OTHER, name) == EVIDENCE
    assert held.rows(OTHER)["outcome"] == ("value", "ship", 0.0, False)


@pytest.mark.parametrize("state", ["unknown", "rejected", "absent"])
async def test_the_erasure_form_empties_a_text_stored_in_another_state_in_that_state(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """A record stores its reasoning `unknown`, `rejected` or `absent` with a text in the
    record's text, and a scrub empties the record's texts. The reasoning is written again
    in its state with its evidence and no value, and empty in the text; a text stored as
    a `value` is written `absent` with no evidence, and the scrub's mark as a `value`.
    Fails when the scrub keeps the text, or writes the field in another state or without
    its evidence id."""
    whole, stored = _stated(state, "reasoning", "it holds the load")
    held = _install(monkeypatch, whole, stored)
    assert await sd.restamp_kept(ORG, DECISION, [OTHER], person_keys=PKEYS) == 0
    _holds_no_key(held)
    emptied = {"scenario": "", "reasoning": "", "outcome": ""}
    assert held.record(OTHER) == {**SAID, **emptied, "owner_ref": _ref([]), "scrubbed": True}
    rows = held.rows(OTHER)
    assert rows["reasoning"] == (state, "", 0.0, False)
    assert _evidence(held, OTHER, "reasoning") == EVIDENCE
    assert rows["outcome"] == ("absent", "", 0.0, False)
    assert _evidence(held, OTHER, "outcome") is None
    assert rows["scrubbed"] == ("value", "true", 1.0, True)
    assert held.deleted == [([OTHER], None), ([GOOD], PKEYS)]


@pytest.mark.parametrize("state", ["unknown", "rejected", "absent"])
@pytest.mark.parametrize("scrub", [False, True], ids=["no-erasure", "erasure-form"])
@pytest.mark.parametrize(("name", "value"), LEFT)
async def test_a_refused_value_beside_a_stored_state_is_written_null_in_that_state(
    monkeypatch: pytest.MonkeyPatch, state: str, scrub: bool, name: str, value: Any
) -> None:
    """A record stores a field `unknown`, `rejected` or `absent` with its evidence, and its
    text holds a value the field refuses. A rewrite, in either form, writes the value null
    in the text and the field's row again in its state, with its evidence and no value.
    Fails when the stored value refuses the rewrite or stays in the text, or when the row
    is written in another state or without its evidence id."""
    whole, stored = _stated(state, name, value)
    held = _install(monkeypatch, whole, stored)
    changed = await _rewrite(held, scrub=scrub)
    assert held.record(OTHER) == {**SAID, name: None, **changed}
    rows = held.rows(OTHER)
    assert rows[name] == (state, "", 0.0, False)
    assert _evidence(held, OTHER, name) == EVIDENCE
    assert rows["outcome"] == ("value", "ship", 0.0, False)


# The record tables a rewrite in the erasure form reads and writes.
_TABLES = (
    "memory_records",
    "memory_record_versions",
    "memory_record_fields",
    "memory_record_conflicts",
)
# A field stored in each state a rewrite keeps, with the value the record's text holds.
_IN_STATE = {
    "run_id": ("unknown", "r-7"),
    "question_id": ("rejected", "q-3"),
}
# A field stored `absent` with an evidence id, of which the record's text holds no value.
_EMPTY = "answered_via"
_READ_BACK = """
SELECT org, namespace, schema_name, field_name, field_type, toString(value_state) AS state,
       value_string, value_number, value_bool, toString(evidence_id) AS evidence, version,
       tombstoned_at, label_set_id, reach_removed
FROM loom.memory_record_fields FINAL
WHERE record_id = {rid:UUID}"""


def _columns(read: list[dict[str, Any]]) -> dict[str, tuple[Any, ...]]:
    """Every column of the field rows `read` but the evidence id and the version, by field
    name."""
    return {
        r["field_name"]: (
            r["org"],
            r["namespace"],
            r["schema_name"],
            r["field_type"],
            r["state"],
            r["value_string"],
            r["value_number"],
            r["value_bool"],
            r["tombstoned_at"],
            int(r["label_set_id"]),
            r["reach_removed"],
        )
        for r in read
    }


def _text_rows(written: dict[str, tuple[str, str]]) -> dict[str, tuple[Any, ...]]:
    """The columns `_columns` reads of text fields written in the state and with the text
    `written` gives, under no label set."""
    return {
        name: (ORG, NS, "decision", "string", *row, 0.0, False, None, 0, [])
        for name, row in written.items()
    }


def _on_tables(path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """The record tables as the schema declares them, kept under `path`, which a record
    write and a rewrite of the decision schema's fields read and write."""
    ch = KeptCH(path, *(ddl(t) for t in _TABLES), view("memory_record_versions_mv"))

    async def schema(*_a: Any) -> tuple[str, list[dict[str, Any]], dict[str, Any], str]:
        return _SCHEMA_ID, FIELDS, {str(f["field_name"]): f for f in FIELDS}, ""

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(record_app, "_active_schema", schema)
    monkeypatch.setattr(record_app, "get_client", lambda: ch)
    monkeypatch.setattr(record_rewrites, "_default_client", lambda: ch)
    monkeypatch.setattr(purge_store, "_default_client", lambda: ch)
    return ch


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_field_rows_of_a_rewritten_record_are_read_back_as_the_rewrite_writes_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the tables as the schema declares them: a record with one field row stored
    `unknown` and one `rejected`, each with an evidence id and no value, one `absent` with
    no evidence beside a value in the record's text, one `absent` with an evidence id and
    no value there, and an owner ref that holds the person's key. The erasure form
    rewrites the record. The rows read back are one for each field of the record, all at
    the one version the rewrite writes, which is the record row's and above the seeded
    one. Each is compared on its org, namespace, schema, type, state, three values,
    evidence id, tombstone time and label columns (no label set and no removal entry, as
    the seeded record holds none), not on its creation time: the first two fields in
    their states with their evidence and no value, the `absent` one beside a value and
    the owner ref without the key as a `value`, the empty `absent` one `absent` with its
    evidence, and every other field as the `value` its row held, with no evidence. The
    text holds every value but the key. Fails when a row stored `unknown` or `rejected`
    is read back as a `value` or holds no evidence, when the `absent` row is kept beside
    its value, when the empty `absent` row is read back without its evidence id, when a
    field is read back in no row, in two, or in a row of another org, namespace, schema
    or version, or when a row is read back with another type, value, evidence id, label
    set or removal entry."""
    ch = _on_tables(tmp_path, monkeypatch)
    whole = {**SAID, "addressed_to": "human:bo", _EMPTY: None}
    whole |= {name: value for name, (_state, value) in _IN_STATE.items()}
    record = {k: v for k, v in _row(OTHER, _text(whole), "active").items() if v is not None}
    await ch.insert("loom.memory_records", [record])
    of = {"org": ORG, "namespace": NS, "schema_name": "decision", "record_id": OTHER}
    of |= {"field_type": "string", "version": 2}
    await ch.insert(
        "loom.memory_record_fields",
        [of | {"field_name": name, "value_string": str(value)} for name, value in SAID.items()]
        + [of | {"field_name": "addressed_to", "value_state": "absent"}]
        + [of | {"field_name": _EMPTY, "value_state": "absent", "evidence_id": EVIDENCE}]
        + [
            of | {"field_name": name, "value_state": state, "evidence_id": EVIDENCE}
            for name, (state, _value) in _IN_STATE.items()
        ],
    )
    assert await sd.restamp_kept(ORG, DECISION, [], person_keys=PKEYS) == 0
    read = await ch.query_all(_READ_BACK, {"rid": OTHER})
    # The read filters by record id alone: a second row of a field, under another org,
    # namespace or schema, is counted before the rows are folded by field name.
    assert len(read) == len(whole)
    # Every field of the record is a text field: a row holds no number and no boolean.
    written = {name: ("value", str(value)) for name, value in whole.items()}
    written |= {"owner_ref": ("value", _ref([])), _EMPTY: ("absent", "")}
    written |= {name: (state, "") for name, (state, _value) in _IN_STATE.items()}
    assert _columns(read) == _text_rows(written)
    assert {r["field_name"]: r["evidence"] for r in read} == {
        name: EVIDENCE if name in (*_IN_STATE, _EMPTY) else None for name in whole
    }
    (stored,) = await ch.query_all(
        "SELECT record_json, version FROM loom.memory_records FINAL WHERE record_id = {rid:UUID}",
        {"rid": OTHER},
    )
    assert {int(r["version"]) for r in read} == {int(stored["version"])}
    assert int(stored["version"]) > 2
    assert _strict(stored["record_json"]) == {**whole, "owner_ref": _ref([])}


# An owner ref that names `keys` twice with the person's key in the first member, which
# the stored match reads, and the keys the rewrite leaves of the last member, which it
# reads.
_TWICE = [
    pytest.param('{"keys":["pk-ana"],"name":"Ana Ruiz","keys":[]}', [], id="no-key-left"),
    pytest.param(
        '{"keys":["pk-ana"],"name":"Ana Ruiz","keys":["pk-ana","pk-bo"]}', [BO], id="a-key-left"
    ),
]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(("ref", "left"), _TWICE)
async def test_a_ref_row_that_names_keys_twice_is_read_back_as_a_value_the_rewrite_brings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref: str, left: list[str]
) -> None:
    """On the tables as the schema declares them: a record whose owner ref names `keys`
    twice, and the ref's field row, a `value` that holds that text with an evidence id.
    The erasure form rewrites the record, which the stored match selects by the first
    `keys` member. The ref is written as `decision_people.to_record` writes one, with the
    keys of its last member but the person's, in the record's text and in its field row:
    the row read back is a `value` that holds that text with no evidence id, as a value
    the change brings, and every other row is read back as stored. Fails when the row
    read back holds the stored text or the person's key, is in another state, keeps the
    evidence id stated for the stored text, or differs in another column or the version."""
    ch = _on_tables(tmp_path, monkeypatch)
    whole = {**SAID, "owner_ref": ref}
    record = {k: v for k, v in _row(OTHER, _text(whole), "active").items() if v is not None}
    await ch.insert("loom.memory_records", [record])
    of = {"org": ORG, "namespace": NS, "schema_name": "decision", "record_id": OTHER}
    of |= {"field_type": "string", "version": 2, "evidence_id": EVIDENCE}
    await ch.insert(
        "loom.memory_record_fields",
        [of | {"field_name": name, "value_string": str(value)} for name, value in whole.items()],
    )
    assert await sd.restamp_kept(ORG, DECISION, [], person_keys=PKEYS) == 0
    read = await ch.query_all(_READ_BACK, {"rid": OTHER})
    assert len(read) == len(whole)
    written = {name: ("value", str(value)) for name, value in SAID.items()}
    assert _columns(read) == _text_rows(written | {"owner_ref": ("value", _ref(left))})
    assert {r["field_name"]: r["evidence"] for r in read} == {
        name: None if name == "owner_ref" else EVIDENCE for name in whole
    }
    (stored,) = await ch.query_all(
        "SELECT record_json, version FROM loom.memory_records FINAL WHERE record_id = {rid:UUID}",
        {"rid": OTHER},
    )
    assert {int(r["version"]) for r in read} == {int(stored["version"])}
    assert _strict(stored["record_json"]) == {**whole, "owner_ref": _ref(left)}


_RECORD_BACK = (
    "SELECT record_json, version FROM loom.memory_records FINAL WHERE record_id = {rid:UUID}"
)


class _NoFieldRows:
    """A client whose insert of field rows fails, which a rewrite sends after its record
    rows are written."""

    async def insert(self, table: str, _rows: list[dict[str, Any]]) -> None:
        assert table == "loom.memory_record_fields"
        raise ConnectionError("the field rows are not written")


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_rewrite_that_is_no_erasure_completes_over_a_rewrite_that_wrote_no_field_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the tables as the schema declares them: a record with a `value` row for each of
    its fields, the outcome's with an evidence id, and an owner ref that holds the
    person's key. A rewrite that empties the record's texts writes its record row and not
    its field rows: the record row holds the texts empty, and FINAL still serves each
    field row as stored. A rewrite that is no erasure then sets the record's revision, as
    a settle of the key's versions does. It writes the record. The rows read back are one
    for each field the text names, all at the one version the rewrite writes, which is
    the record row's and above the first rewrite's. Each is compared on its org,
    namespace, schema, type, state, three values, evidence id, tombstone time and label
    columns: each emptied text, required or not, `absent` with no value and no evidence
    id, the category as the `value` its row held, and the owner ref without the key, the
    first rewrite's mark and the revision as the values the text holds. Fails when the
    rewrite is refused for a required text its record's text already holds empty, which
    refuses every later rewrite of the key that is no erasure, when an emptied text is
    read back as a `value` or with the evidence id its value held, or when a field is
    read back in no row, in two, or at another version."""
    ch = _on_tables(tmp_path, monkeypatch)
    whole = {**SAID, "alternatives": "wait a week"}
    record = {k: v for k, v in _row(OTHER, _text(whole), "active").items() if v is not None}
    await ch.insert("loom.memory_records", [record])
    of = {"org": ORG, "namespace": NS, "schema_name": "decision", "record_id": OTHER}
    of |= {"field_type": "string", "version": 2}
    proof = {"outcome": {"evidence_id": EVIDENCE}}
    await ch.insert(
        "loom.memory_record_fields",
        [
            of | {"field_name": name, "value_string": str(value)} | proof.get(name, {})
            for name, value in whole.items()
        ],
    )
    monkeypatch.setattr(record_app, "get_client", _NoFieldRows)
    with pytest.raises(ConnectionError):
        await sd.restamp_kept(ORG, DECISION, [OTHER], person_keys=PKEYS)
    monkeypatch.setattr(record_app, "get_client", lambda: ch)
    emptied = ("scenario", "reasoning", "outcome", "alternatives")
    scrubbed = {**whole, **dict.fromkeys(emptied, ""), "owner_ref": _ref([]), "scrubbed": True}
    (stored,) = await ch.query_all(_RECORD_BACK, {"rid": OTHER})
    text, scrub = _strict(stored["record_json"]), int(stored["version"])
    assert text == scrubbed and scrub > 2
    read = await ch.query_all(_READ_BACK, {"rid": OTHER})
    assert len(read) == len(whole)
    assert _columns(read) == _text_rows({k: ("value", str(v)) for k, v in whole.items()})
    assert {r["field_name"]: r["evidence"] for r in read} == {
        name: proof.get(name, {}).get("evidence_id") for name in whole
    }
    assert {int(r["version"]) for r in read} == {2}
    change = record_app.RecordChange({**text, "revision": 2}, read_version=scrub)
    assert await record_app.restamp_records(ORG, NS, "decision", KEY, {OTHER: change}) == 1
    (stored,) = await ch.query_all(_RECORD_BACK, {"rid": OTHER})
    version = int(stored["version"])
    assert _strict(stored["record_json"]) == {**scrubbed, "revision": 2} and version > scrub
    read = await ch.query_all(_READ_BACK, {"rid": OTHER})
    assert len(read) == len(scrubbed) + 1
    texts = {"category": ("value", "deploy"), "owner_ref": ("value", _ref([]))}
    texts |= dict.fromkeys(emptied, ("absent", ""))
    # The mark and the revision are no text fields: each row holds its type and its values.
    assert _columns(read) == _text_rows(texts) | {
        "scrubbed": (ORG, NS, "decision", "boolean", "value", "true", 1.0, True, None, 0, []),
        "revision": (ORG, NS, "decision", "integer", "value", "2", 2.0, True, None, 0, []),
    }
    assert {r["field_name"]: r["evidence"] for r in read} == dict.fromkeys((*scrubbed, "revision"))
    assert {int(r["version"]) for r in read} == {version}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_required_text_a_record_write_stored_empty_is_rewritten_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the tables as the schema declares them: a record write sends the outcome, a
    required field, as a value with an empty text. The write takes it, as its check
    counts a required field present in any state: the record's text holds the empty text
    and the field's row is a `value` with no text. A rewrite that is no erasure then
    sets another field. It writes the record: the outcome's row is read back `absent`,
    the text holds the empty text as stored, the field set is read back as its value and
    every other field as the `value` its row held, all at the one version the rewrite
    writes, above the write's. Fails when a record write refuses a required field sent
    empty or stores it otherwise, which this case then no longer reaches, when the
    rewrite is refused for the field, or when a row is read back in another state, with
    another value or at another version."""
    ch = _on_tables(tmp_path, monkeypatch)
    said = {"category": "deploy", "scenario": "rollout", "reasoning": "safer", "outcome": ""}
    rid = await record_app.write_closed_record(
        MemoryRecordWriteInput(
            org=ORG,
            namespace=NS,
            schema_name="decision",
            memory_key=KEY,
            agent="planner",
            fields={name: RecordFieldInput(value=value) for name, value in said.items()},
        )
    )
    (stored,) = await ch.query_all(_RECORD_BACK, {"rid": rid})
    text, wrote = _strict(stored["record_json"]), int(stored["version"])
    assert text == said
    read = await ch.query_all(_READ_BACK, {"rid": rid})
    assert len(read) == len(said)
    written = {name: ("value", value) for name, value in said.items()}
    assert _columns(read) == _text_rows(written)
    assert {r["field_name"]: r["evidence"] for r in read} == dict.fromkeys(said)
    assert {int(r["version"]) for r in read} == {wrote}
    change = record_app.RecordChange(
        {**text, "decision_maker_basis": "reviewed"}, read_version=wrote
    )
    assert await record_app.restamp_records(ORG, NS, "decision", KEY, {rid: change}) == 1
    (stored,) = await ch.query_all(_RECORD_BACK, {"rid": rid})
    version = int(stored["version"])
    assert _strict(stored["record_json"]) == {**said, "decision_maker_basis": "reviewed"}
    assert version > wrote
    read = await ch.query_all(_READ_BACK, {"rid": rid})
    assert len(read) == len(said) + 1
    written |= {"outcome": ("absent", ""), "decision_maker_basis": ("value", "reviewed")}
    assert _columns(read) == _text_rows(written)
    assert {r["field_name"]: r["evidence"] for r in read} == dict.fromkeys(written)
    assert {int(r["version"]) for r in read} == {version}


def test_a_record_text_holds_a_number_json_has_no_token_for_as_its_text() -> None:
    """Fails when a record's text holds `NaN` or `Infinity` at any depth, which
    ClickHouse's JSON functions read no field of, or writes another value otherwise than
    `json.dumps`."""
    record = {"a": NAN, "b": INF, "c": -INF, "d": 1.5, "e": "x", "f": None, "g": True, "h": 3}
    assert record_app.stored_record_json(record) == (
        '{"a": "nan", "b": "inf", "c": "-inf", "d": 1.5, "e": "x", "f": null, "g": true, "h": 3}'
    )
    nested = {"a": [NAN, {"b": -INF, "c": 2}], "d": {"e": [INF]}}
    assert record_app.stored_record_json(nested) == (
        '{"a": ["nan", {"b": "-inf", "c": 2}], "d": {"e": ["inf"]}}'
    )
