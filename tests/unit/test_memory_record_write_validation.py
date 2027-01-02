"""Unit tests for the write-side validation gate on memory.record.write.

Covers the type/enum coercion that RAISES on a mismatch instead of a
`float(value or 0)` silent zero, the explicit-unknown rule that a
non-'value' state never records a concrete value, and the refusals of an
undeclared field and of a missing required one, which name the schema as
one quoted name. A refusal lists the undeclared fields together by the rule
for a listed name or counts them, and quotes a value it refuses cut as an
error's text is, or describes an integer Python writes no text of. A write
refused for a value sends no statement that changes a row, whatever state
the value is sent with, and neither does one whose read of the field rows
its fold keeps fails: those cases run through the record write handler, at
a key and with no key, and through the write of a closed version, over a
recording ClickHouse fake. A number or integer field refuses a number
outside a float's finite range. A text field stores an infinity or a NaN as
its text, in the record's text too, and refuses a text UTF-8 cannot encode.
The cases that call a coercion function directly need no ClickHouse; every
other case runs a write over the fake.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from server.memory.api.models_records import MemoryRecordWriteInput
from server.memory.app import records
from server.memory.domain.record_identity import canonical_record_key
from server.memory.domain.record_values import _coerce_bool, _coerce_number, coerce_record_value
from server.memory.store.records import ActiveRecord
from tests.unit.ch_fake import RecordingCH


def test_non_value_states_store_no_concrete_value() -> None:
    # An explicitly-unknown/absent/rejected field must not be recorded as a
    # real 0 / '' / false that a negative-query could not distinguish.
    for state in ("unknown", "absent", "rejected"):
        assert coerce_record_value(123, "number", field_name="x", state=state) == ("", 0.0, False)


def test_boolean_accepts_truthy_tokens() -> None:
    assert _coerce_bool(True, "f") is True
    assert _coerce_bool("yes", "f") is True
    assert _coerce_bool("FALSE", "f") is False
    assert _coerce_bool(1, "f") is True
    assert _coerce_bool(0, "f") is False


def test_boolean_rejects_garbage() -> None:
    with pytest.raises(HTTPException):
        _coerce_bool("maybe", "f")
    with pytest.raises(HTTPException):
        _coerce_bool(7, "f")


def test_integer_rejects_bool_and_fractional() -> None:
    assert _coerce_number(5, "f", integer=True) == 5.0
    assert _coerce_number("5", "f", integer=True) == 5.0
    with pytest.raises(HTTPException):
        _coerce_number(True, "f", integer=True)  # bool is not a number
    with pytest.raises(HTTPException):
        _coerce_number(5.5, "f", integer=True)  # not integral
    with pytest.raises(HTTPException):
        _coerce_number("nope", "f", integer=True)


def test_number_accepts_numeric_strings_rejects_bool() -> None:
    assert _coerce_number("3.5", "f", integer=False) == 3.5
    with pytest.raises(HTTPException):
        _coerce_number(False, "f", integer=False)


def test_record_value_coerces_each_type() -> None:
    assert coerce_record_value(True, "boolean", field_name="b") == ("true", 1.0, True)
    assert coerce_record_value("12", "integer", field_name="n") == ("12", 12.0, True)
    assert coerce_record_value("1.5", "number", field_name="n") == ("1.5", 1.5, True)
    assert coerce_record_value("hi", "string", field_name="s") == ("hi", 0.0, False)


def test_enum_violation_raises() -> None:
    assert coerce_record_value(
        "coffee", "string", field_name="cat", enum_values=["coffee", "lunch"]
    ) == ("coffee", 0.0, False)
    with pytest.raises(HTTPException):
        coerce_record_value("tea", "string", field_name="cat", enum_values=["coffee", "lunch"])


# The fields of the schema `_refused` writes to.
_DECLARED = [
    {"field_name": "total", "field_type": "number", "required": True},
    {"field_name": "note", "field_type": "string", "required": False},
]


_Write = Callable[[MemoryRecordWriteInput], Awaitable[Any]]


def _attempt(
    fields: dict[str, Any],
    *,
    schema: str = "invoice",
    declared: list[dict[str, Any]] | None = None,
    key: str = "",
    write: _Write = records.handle_memory_record_write,
    ch: RecordingCH | None = None,
) -> tuple[HTTPException | None, RecordingCH]:
    """A record write of `fields` at `key` to the active schema `schema`, which declares
    `declared` (`_DECLARED` when None), through `write`: its refusal, None when it was
    stored, and the client it ran over (`ch`, a new one when None)."""
    held = _DECLARED if declared is None else declared

    async def active_schema(org: str, namespace: str, name: str) -> tuple[Any, ...]:
        return "s1", held, {str(f["field_name"]): f for f in held}, ""

    ch = RecordingCH(strict=False) if ch is None else ch
    record = MemoryRecordWriteInput(
        org="o", namespace="n", schema_name=schema, memory_key=key, fields=fields
    )
    refusal = None
    with (
        patch.object(records, "_active_schema", new=active_schema),
        patch.object(records, "get_client", return_value=ch),
    ):
        try:
            asyncio.run(write(record))
        except HTTPException as refused:
            refusal = refused
    return refusal, ch


def _refused(
    fields: dict[str, Any], *, schema: str = "invoice", declared: list[dict[str, Any]] | None = None
) -> HTTPException:
    """The refusal of a record write of `fields` to the active schema `schema`, which
    declares `declared` (`_DECLARED` when None), through the record write handler."""
    refusal, _ch = _attempt(fields, schema=schema, declared=declared)
    assert refusal is not None, "the write was stored"
    return refusal


def _changes(ch: RecordingCH) -> list[tuple[str, str]]:
    """The statements `ch` was sent that change a row, in order: an insert with its table,
    an executed statement with its first three words."""
    return [
        (s.kind, s.table or " ".join(s.sql.split()[:3]))
        for s in ch.calls
        if s.kind in ("insert", "execute")
    ]


@pytest.mark.parametrize(
    ("names", "listed", "carried"),
    [
        pytest.param(["extra", "more"], "['extra', 'more']", True, id="ordinary"),
        pytest.param(["it's", 'a "b"'], r"['it\x27s', 'a \x22b\x22']", True, id="quote"),
        pytest.param(["plan\ufe0f"], r"['plan\ufe0f']", True, id="variation-selector"),
        # Each quote mark is four bytes as the text writes it and three as a listed name.
        pytest.param(["'" * 512], "1 of the fields sent", True, id="quoted-form-past-the-bound"),
        pytest.param(["extra", ""], "2 of the fields sent", False, id="empty"),
        pytest.param(
            ["e" * 1_100, "f" * 1_100], "2 of the fields sent", False, id="past-the-bound-together"
        ),
    ],
)
def test_an_undeclared_field_refusal_lists_the_fields_together_or_counts_them(
    names: list[str], listed: str, carried: bool
) -> None:
    """Fails when the refusal of fields the schema does not declare writes their names
    outside `quoted_names`: the message lists them together between brackets, each quoted
    with a quote mark and a character that renders as nothing written as its escape, or
    counts them when they cannot be listed together. `fields` holds the names as sent
    while they can be listed together (`names_fit`), and is left out otherwise."""
    refused = _refused({name: {"value": 1} for name in names})
    assert refused.status_code == 400
    assert refused.detail == {
        "code": "UNKNOWN_FIELD",
        "message": f"fields not in schema 'invoice': {listed}",
    } | ({"fields": names} if carried else {})


# What an enumeration's count ends with: the op a caller reads the values from.
_LISTED_BY = "(memory_schema.list lists the enumeration)"


@pytest.mark.parametrize(
    ("enumeration", "listed"),
    [
        pytest.param(["coffee", "lunch"], "['coffee', 'lunch']", id="ordinary"),
        pytest.param(["it's", 'a "b"'], r"['it\x27s', 'a \x22b\x22']", id="quote"),
        pytest.param(["plan\ufe0f"], r"['plan\ufe0f']", id="variation-selector"),
        pytest.param(
            ["e" * 1_100, "f" * 1_100],
            f"the field's 2 enum values {_LISTED_BY}",
            id="past-the-bound-together",
        ),
        pytest.param(
            [f"value-{n}" for n in range(500)],
            f"the field's 500 enum values {_LISTED_BY}",
            id="many",
        ),
        pytest.param(["coffee", ""], f"the field's 2 enum values {_LISTED_BY}", id="empty"),
        pytest.param(["e" * 2_047], f"the field's 1 enum value {_LISTED_BY}", id="one"),
    ],
)
def test_an_enumeration_refusal_lists_the_values_together_or_counts_them(
    enumeration: list[str], listed: str
) -> None:
    """Fails when the refusal of a value outside a field's enumeration writes the
    enumeration whole however long it is, or outside `quoted_names`: the message lists the
    enum values together between brackets, each quoted with a quote mark and a character
    that renders as nothing written as its escape, or counts them when they cannot be
    listed together, one of them an empty value or one past the bound included, and then
    names the op that lists the enumeration."""
    declared = [{"field_name": "f", "field_type": "string", "enum_values": enumeration}]
    refused = _refused({"f": {"value": "tea"}}, declared=declared)
    assert refused.status_code == 400
    assert refused.detail == {
        "code": "ENUM_VIOLATION",
        "message": f"field 'f': 'tea' not in {listed}",
        "field": "f",
    }


def test_an_enumeration_that_is_counted_is_not_quoted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the refusal of a value outside an enumeration that cannot be listed
    together quotes the enumeration before it counts it: the enumeration is a schema's, of
    any length, and each refused write would escape every value of it."""
    from server.core import listed_names

    quoted: list[Any] = []
    real = listed_names.quoted_name

    def quoted_name(name: Any) -> str:
        quoted.append(name)
        return real(name)

    monkeypatch.setattr(listed_names, "quoted_name", quoted_name)
    enumeration = [f"value-{n}" for n in range(500)]
    declared = [{"field_name": "f", "field_type": "string", "enum_values": enumeration}]
    refused = _refused({"f": {"value": "tea"}}, declared=declared)
    assert refused.detail["code"] == "ENUM_VIOLATION"
    assert set(quoted).isdisjoint(enumeration)
    # An enumeration that is listed is quoted through the same function.
    declared[0]["enum_values"] = enumeration[:2]
    listed = _refused({"f": {"value": "tea"}}, declared=declared)
    assert listed.detail["message"] == "field 'f': 'tea' not in ['value-0', 'value-1']"
    assert quoted == enumeration[:2]


# A caller's value past the bound on an error's text, and how a refusal quotes it: cut,
# with `…` as its last character (`cut_text`).
_LONG = "v" * 600
_LONG_CUT = "'" + "v" * 498 + "…"
_BOOLEAN, _NUMBER, _INTEGER = ({"field_type": t} for t in ("boolean", "number", "integer"))
_ENUM = {"field_type": "string", "enum_values": ["coffee", "lunch"]}
_PATTERN = {"field_type": "string", "constraints": {"pattern": r"^PR-\d+$"}}
_VALUE, _ENUMERATION, _CONSTRAINT = "BAD_FIELD_VALUE", "ENUM_VIOLATION", "CONSTRAINT_VIOLATION"


@pytest.mark.parametrize(
    ("declared", "value", "code", "told"),
    [
        pytest.param(_BOOLEAN, "maybe", _VALUE, "expected boolean, got 'maybe'", id="boolean"),
        pytest.param(
            _BOOLEAN, _LONG, _VALUE, f"expected boolean, got {_LONG_CUT}", id="boolean-long"
        ),
        pytest.param(_BOOLEAN, 7, _VALUE, "expected boolean, got number 7", id="boolean-number"),
        pytest.param(
            _BOOLEAN,
            10**600,
            _VALUE,
            f"expected boolean, got number 1{'0' * 498}…",
            id="boolean-number-long",
        ),
        pytest.param(_NUMBER, "abc", _VALUE, "expected number, got 'abc'", id="number"),
        pytest.param(_NUMBER, _LONG, _VALUE, f"expected number, got {_LONG_CUT}", id="number-long"),
        pytest.param(_INTEGER, "1.5", _VALUE, "expected integer, got '1.5'", id="integer"),
        pytest.param(
            _INTEGER,
            "0" * 600 + ".5",
            _VALUE,
            f"expected integer, got '{'0' * 498}…",
            id="integer-long",
        ),
        pytest.param(_ENUM, "tea", _ENUMERATION, "'tea' not in ['coffee', 'lunch']", id="enum"),
        pytest.param(
            _ENUM, _LONG, _ENUMERATION, f"{_LONG_CUT} not in ['coffee', 'lunch']", id="enum-long"
        ),
        pytest.param(
            _PATTERN, "7", _CONSTRAINT, r"'7' does not match pattern '^PR-\\d+$'", id="pattern"
        ),
        pytest.param(
            _PATTERN,
            _LONG,
            _CONSTRAINT,
            rf"{_LONG_CUT} does not match pattern '^PR-\\d+$'",
            id="pattern-long",
        ),
    ],
)
def test_a_refused_value_is_quoted_within_the_bound_on_an_errors_text(
    declared: dict[str, Any], value: Any, code: str, told: str
) -> None:
    """Fails when the refusal of a field's value quotes the value whole however long it
    is: the message quotes a value of at most 500 characters as written, and a longer one
    cut with `…` as its last character, so the text that follows it (an enumeration, a
    pattern) is still told."""
    refused = _refused({"f": {"value": value}}, declared=[{"field_name": "f"} | declared])
    assert refused.status_code == 400
    assert refused.detail == {"code": code, "message": f"field 'f': {told}", "field": "f"}


# What each record write sends that changes a row: the record write handler at a key, which
# supersedes the key's active record first; the handler with no key; and the write of a
# closed version, which a decision's history places beside the active record.
_SUPERSEDE = ("execute", "INSERT INTO loom.memory_records")
_RECORD, _FIELDS = ("insert", "loom.memory_records"), ("insert", "loom.memory_record_fields")
_WRITES: dict[str, tuple[_Write, str, list[tuple[str, str]]]] = {
    "key": (records.handle_memory_record_write, "k1", [_SUPERSEDE, _RECORD, _FIELDS]),
    "no-key": (records.handle_memory_record_write, "", [_RECORD, _FIELDS]),
    "closed-version": (records.write_closed_record, "k1", [_RECORD, _FIELDS]),
}


@pytest.mark.parametrize("through", list(_WRITES))
def test_a_stored_record_write_sends_its_statements_to_the_recorded_client(through: str) -> None:
    """Fails when the statements of a record write stop reaching the client the refusal
    cases below read, which would leave them holding nothing: a write at a key supersedes
    the key's active record, and each write inserts the record and its field rows."""
    write, key, sent = _WRITES[through]
    refusal, ch = _attempt(
        {"f": {"value": "yes"}}, declared=[{"field_name": "f"} | _BOOLEAN], key=key, write=write
    )
    assert refusal is None
    assert sorted(_changes(ch)) == sorted(sent)


@pytest.mark.parametrize("through", list(_WRITES))
@pytest.mark.parametrize(
    ("declared", "value", "code"),
    [
        pytest.param(_BOOLEAN, "maybe", _VALUE, id="type"),
        pytest.param(_ENUM, "tea", _ENUMERATION, id="enum"),
        pytest.param(_PATTERN, "7", _CONSTRAINT, id="constraint"),
    ],
)
def test_a_write_refused_for_a_value_sends_no_statement_that_changes_a_row(
    through: str, declared: dict[str, Any], value: Any, code: str
) -> None:
    """Fails when a record write checks its values after a statement that changes a row:
    the caller reads a refusal while the key's active record is superseded, or while a
    record row is stored that holds the refused value and has no field rows."""
    write, key, _sent = _WRITES[through]
    refusal, ch = _attempt(
        {"f": {"value": value}}, declared=[{"field_name": "f"} | declared], key=key, write=write
    )
    assert refusal is not None, "the write was stored"
    assert refusal.detail["code"] == code
    assert _changes(ch) == []


@pytest.mark.parametrize(
    ("value", "ran", "sent"),
    [
        pytest.param("yes", [0], [_RECORD, _FIELDS], id="stored"),
        pytest.param("maybe", [], [], id="refused"),
    ],
)
def test_a_closed_version_makes_its_callers_write_once_its_fields_are_checked(
    value: str, ran: list[int], sent: list[tuple[str, str]]
) -> None:
    """Fails when the write a closed version's caller makes before it (`before`, which
    closes the version said before it) runs for a version a field refuses, or after the
    version's own inserts: it runs once, with no statement of the version sent yet, and
    never for a refused version."""
    made: list[int] = []

    async def before() -> None:
        made.append(len(_changes(records.get_client())))

    async def closed(record: MemoryRecordWriteInput) -> str:
        return await records.write_closed_record(record, before=before)

    refusal, ch = _attempt(
        {"f": {"value": value}}, declared=[{"field_name": "f"} | _BOOLEAN], key="k1", write=closed
    )
    assert (refusal is None) == bool(sent)
    assert made == ran and _changes(ch) == sent


# A number outside a float's finite range, as a write sends it, and how its refusal quotes
# it.
_NOT_FINITE = [
    pytest.param(10**400, str(10**400), id="integer-past-a-float"),
    pytest.param(float("inf"), "inf", id="infinity"),
    pytest.param(float("-inf"), "-inf", id="negative-infinity"),
    pytest.param(float("nan"), "nan", id="nan"),
    pytest.param("1e999", "'1e999'", id="text-past-a-float"),
    pytest.param("Infinity", "'Infinity'", id="text-infinity"),
    pytest.param("nan", "'nan'", id="text-nan"),
]


@pytest.mark.parametrize(
    ("declared", "kind"),
    [pytest.param(_NUMBER, "number", id="number"), pytest.param(_INTEGER, "integer", id="integer")],
)
@pytest.mark.parametrize(("value", "shown"), _NOT_FINITE)
def test_a_number_no_float_holds_is_refused_and_stores_nothing(
    declared: dict[str, Any], kind: str, value: Any, shown: str
) -> None:
    """Fails when a number or integer field takes a number outside a float's finite range:
    an integer past a float's range, an infinity, a NaN, or a text that reads as one of
    them. One raises where the value is converted; a number field stores another, which
    the JSON of the record has no token for. Each is refused as a value of the field, and
    the write sends no statement that changes a row."""
    refusal, ch = _attempt({"f": {"value": value}}, declared=[{"field_name": "f"} | declared])
    assert refusal is not None, "the write was stored"
    assert refusal.status_code == 400
    assert refusal.detail == {
        "code": "BAD_FIELD_VALUE",
        "message": f"field 'f': expected a finite {kind}, got {shown}",
        "field": "f",
    }
    assert _changes(ch) == []


_TEXT = {"field_type": "string"}


def _no_constant(token: str) -> Any:
    raise AssertionError(f"the record's text holds {token}, which JSON has no token for")


@pytest.mark.parametrize(
    ("value", "text"),
    [
        pytest.param(float("nan"), "nan", id="nan"),
        pytest.param(float("inf"), "inf", id="infinity"),
        pytest.param(float("-inf"), "-inf", id="negative-infinity"),
    ],
)
def test_a_text_field_stores_a_number_json_has_no_token_for_as_its_text(
    value: float, text: str
) -> None:
    """Fails when the record text of a stored write holds `NaN` or `Infinity`: a text
    field takes a number as its text, which its field row stores, and the record's text
    holds that text too, so it stays one ClickHouse's JSON functions read."""
    declared = [{"field_name": name} | _TEXT for name in ("f", "g")]
    refusal, ch = _attempt({"f": {"value": value}, "g": {"value": "kept"}}, declared=declared)
    assert refusal is None
    (record,) = ch.inserted("loom.memory_records")
    stored = json.loads(record["record_json"], parse_constant=_no_constant)
    assert stored == {"f": text, "g": "kept"}
    rows = {r["field_name"]: r["value_string"] for r in ch.inserted("loom.memory_record_fields")}
    assert rows == {"f": text, "g": "kept"}


@pytest.mark.parametrize("through", list(_WRITES))
def test_a_text_utf8_cannot_encode_is_refused_and_stores_nothing(through: str) -> None:
    """Fails when a text field takes a text UTF-8 cannot encode, half of a surrogate pair,
    which no field row stores: it is refused as a value of the field, quoted as its
    escape, and the write sends no statement that changes a row."""
    write, key, _sent = _WRITES[through]
    refusal, ch = _attempt(
        {"f": {"value": "a\ud800b"}}, declared=[{"field_name": "f"} | _TEXT], key=key, write=write
    )
    assert refusal is not None, "the write was stored"
    assert refusal.status_code == 400
    assert refusal.detail == {
        "code": "BAD_FIELD_VALUE",
        "message": "field 'f': expected text UTF-8 can encode, got 'a\\ud800b'",
        "field": "f",
    }
    assert _changes(ch) == []


# How a refusal names an integer of more digits than Python writes as text.
_NO_TEXT = f"(an integer of more than {sys.get_int_max_str_digits()} digits)"
_PAST_DECIMAL_TEXT = 10 ** (sys.get_int_max_str_digits() + 700)


@pytest.mark.parametrize("through", list(_WRITES))
@pytest.mark.parametrize("sign", [1, -1], ids=["positive", "negative"])
@pytest.mark.parametrize(
    ("declared", "told"),
    [
        pytest.param(_BOOLEAN, f"expected boolean, got number {_NO_TEXT}", id="boolean"),
        pytest.param(_NUMBER, f"expected a finite number, got {_NO_TEXT}", id="number"),
        pytest.param(_INTEGER, f"expected a finite integer, got {_NO_TEXT}", id="integer"),
        pytest.param(_TEXT, f"expected text, got {_NO_TEXT}", id="text"),
    ],
)
def test_an_integer_python_writes_no_text_of_is_refused_and_stores_nothing(
    declared: dict[str, Any], told: str, sign: int, through: str
) -> None:
    """Fails when a field's refusal of an integer of more digits than Python converts to
    text (`sys.get_int_max_str_digits`) raises where it quotes the value, a text field
    raises where it converts it, or a write builds the record's text, which holds the
    integer, before it judges its fields: the write then answers an error that is no
    refusal. A field of each type refuses it as a value of the field, named by that count
    of digits, through each record write, which sends no statement that changes a row."""
    write, key, _sent = _WRITES[through]
    value = sign * _PAST_DECIMAL_TEXT
    refusal, ch = _attempt(
        {"f": {"value": value}}, declared=[{"field_name": "f"} | declared], key=key, write=write
    )
    assert refusal is not None, "the write was stored"
    assert refusal.status_code == 400
    assert refusal.detail == {
        "code": "BAD_FIELD_VALUE",
        "message": f"field 'f': {told}",
        "field": "f",
    }
    assert _changes(ch) == []


_PAST_A_FLOAT = 10**400


@pytest.mark.parametrize(
    ("declared", "value"),
    [
        pytest.param(_NUMBER, _PAST_A_FLOAT, id="number"),
        pytest.param(_INTEGER, _PAST_A_FLOAT, id="integer"),
        pytest.param(_BOOLEAN, _PAST_A_FLOAT, id="boolean"),
        pytest.param(_NUMBER, _PAST_DECIMAL_TEXT, id="number-past-decimal-text"),
        pytest.param(_INTEGER, _PAST_DECIMAL_TEXT, id="integer-past-decimal-text"),
        pytest.param(_BOOLEAN, _PAST_DECIMAL_TEXT, id="boolean-past-decimal-text"),
        pytest.param(_TEXT, _PAST_DECIMAL_TEXT, id="text-past-decimal-text"),
    ],
)
def test_an_identity_value_no_float_holds_is_refused_as_a_keyed_write_refuses_it(
    declared: dict[str, Any], value: int
) -> None:
    """Fails when a write with no key raises where it derives the key from an identity
    value past a float's range, before the value is judged: the write then answers an
    error that is no refusal. It answers the refusal the same write answers with a key,
    for the same field, and sends no statement that changes a row."""
    held = [{"field_name": "f", "identity": True} | declared]
    keyed, _ch = _attempt({"f": {"value": value}}, declared=held, key="k1")
    refusal, ch = _attempt({"f": {"value": value}}, declared=held)
    assert keyed is not None and refusal is not None, "the write was stored"
    assert (refusal.status_code, refusal.detail) == (keyed.status_code, keyed.detail)
    assert (refusal.status_code, refusal.detail["code"]) == (400, "BAD_FIELD_VALUE")
    assert refusal.detail["field"] == "f"
    assert _changes(ch) == []


def test_a_text_identity_field_keys_an_integer_past_a_float_by_its_digits() -> None:
    """Fails when a text identity field, which stores an integer past a float's range as
    its digits, has no key for it, or a key other than the one of those digits sent as
    text: the two writes are one record."""
    held = [{"field_name": "f", "identity": True} | _TEXT]
    digits = str(_PAST_A_FLOAT)
    keys = []
    for value in (_PAST_A_FLOAT, digits):
        refusal, ch = _attempt({"f": {"value": value}}, declared=held)
        assert refusal is None
        (record,) = ch.inserted("loom.memory_records")
        (row,) = ch.inserted("loom.memory_record_fields")
        assert row["value_string"] == digits
        keys.append(record["memory_key"])
    assert keys == [canonical_record_key("invoice", {"f": digits})] * 2


@pytest.mark.parametrize("through", list(_WRITES))
@pytest.mark.parametrize("state", ["unknown", "rejected", "absent"])
@pytest.mark.parametrize(
    ("declared", "value", "code"),
    [
        pytest.param(_TEXT, "a\ud800b", _VALUE, id="text-utf8-cannot-encode"),
        pytest.param(_NUMBER, "1e999", _VALUE, id="number"),
        pytest.param(_BOOLEAN, "maybe", _VALUE, id="type"),
        pytest.param(_ENUM, "tea", _ENUMERATION, id="enum"),
        pytest.param(_PATTERN, "7", _CONSTRAINT, id="constraint"),
    ],
)
def test_a_value_sent_with_another_state_is_judged_as_a_values_and_stores_nothing(
    through: str, state: str, declared: dict[str, Any], value: Any, code: str
) -> None:
    """Fails when a value sent with a state other than `value` reaches the record's text
    unjudged: the field row stores none, but the record's text holds it and every read of
    the record serves it. It is refused as a value sent with `value` is, and the write
    sends no statement that changes a row."""
    write, key, _sent = _WRITES[through]
    refusal, ch = _attempt(
        {"f": {"value": value, "state": state}},
        declared=[{"field_name": "f"} | declared],
        key=key,
        write=write,
    )
    assert refusal is not None, "the write was stored"
    assert (refusal.status_code, refusal.detail["code"]) == (400, code)
    assert _changes(ch) == []


@pytest.mark.parametrize("state", ["unknown", "rejected", "absent"])
@pytest.mark.parametrize("value", [None, "", "  ", 7, "7.5"], ids=repr)
def test_a_field_in_another_state_stores_no_value_and_a_value_its_field_takes(
    state: str, value: Any
) -> None:
    """Fails when a field sent with a state other than `value` is refused for holding no
    value or a blank text, which a field that states none sends, or stores a concrete
    value in its field row: the row holds the state alone, and the record's text the
    value as sent."""
    declared = [{"field_name": "f"} | _NUMBER | {"constraints": {"min_value": 1}}]
    refusal, ch = _attempt({"f": {"value": value, "state": state}}, declared=declared)
    assert refusal is None
    (record,) = ch.inserted("loom.memory_records")
    assert json.loads(record["record_json"]) == {"f": value}
    (row,) = ch.inserted("loom.memory_record_fields")
    stored = (row["value_state"], row["value_string"], row["value_number"], row["value_bool"])
    assert stored == (state, "", 0.0, False)


def test_a_write_whose_read_of_the_kept_field_rows_fails_changes_no_row() -> None:
    """Fails when a record write reads the field rows its fold keeps from the record it
    supersedes after a statement that changes a row: a read that fails then leaves the
    key's active record superseded and the new record stored with no field rows."""
    held = ActiveRecord(
        "11111111-1111-1111-1111-111111111111",
        None,
        json.dumps({"f": "kept"}),
        datetime(2026, 1, 1),
        namespace="n",
        version=1,
        # Filed under the write's own user: a fold keeps no other user's values.
        writer=("agent-a", "-", "-"),
    )

    async def pair(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(served=held, others=lambda _namespace: [])

    def unread(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        raise RuntimeError("the field rows were not read")

    ch = RecordingCH(strict=False).on("FROM loom.memory_record_fields FINAL", unread)
    declared = [{"field_name": name} | _TEXT for name in ("f", "g")]
    with (
        patch.object(records.labels, "record_pair", new=pair),
        pytest.raises(RuntimeError, match="the field rows were not read"),
    ):
        _attempt({"g": {"value": "new"}}, declared=declared, key="k1", ch=ch)
    assert _changes(ch) == []


# A schema's name and how a refusal writes it (`quoted_name`): an ordinary one, one that
# holds a quote mark, and one past the bound on a listed name.
_SCHEMA_NAMES = [
    pytest.param("invoice", "'invoice'", id="ordinary"),
    pytest.param("on-call's", r"'on-call\x27s'", id="quote"),
    pytest.param("i" * 2_047, "(name not shown)", id="past-the-bound"),
]


@pytest.mark.parametrize(("schema", "written"), _SCHEMA_NAMES)
def test_an_undeclared_field_refusal_names_the_schema_as_one_quoted_name(
    schema: str, written: str
) -> None:
    """Fails when the refusal of a field the schema does not declare writes the schema's
    name outside `quoted_name`: the message holds it whole between single quotes with a
    quote mark written as its escape, or says the name is not shown. The fields beside
    it read as the list the answer's `fields` holds."""
    refused = _refused({"total": {"value": 1}, "extra": {"value": 2}}, schema=schema)
    assert refused.status_code == 400
    assert refused.detail == {
        "code": "UNKNOWN_FIELD",
        "message": f"fields not in schema {written}: ['extra']",
        "fields": ["extra"],
    }


@pytest.mark.parametrize(("schema", "written"), _SCHEMA_NAMES)
def test_a_missing_required_field_refusal_names_the_schema_as_one_quoted_name(
    schema: str, written: str
) -> None:
    """Fails when the refusal of a record that leaves a required field out writes the
    schema's name outside `quoted_name`: the message holds it whole between single quotes
    with a quote mark written as its escape, or says the name is not shown. The fields
    beside it read as the list the answer's `fields` holds."""
    refused = _refused({}, schema=schema)
    assert refused.status_code == 400
    assert refused.detail == {
        "code": "MISSING_REQUIRED_FIELD",
        "message": f"required fields missing for {written}: ['total']",
        "fields": ["total"],
    }
