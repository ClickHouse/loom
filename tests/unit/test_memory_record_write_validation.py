"""Unit tests for the write-side validation gate on memory.record.write.

Covers the type/enum coercion that RAISES on a mismatch instead of a
`float(value or 0)` silent zero, the explicit-unknown rule that a
non-'value' state never records a concrete value, and the refusals of an
undeclared field and of a missing required one, which name the schema as
one quoted name. Pure functions — no CH.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from server.memory.domain.record_values import (
    _check_record_fields,
    _coerce_bool,
    _coerce_number,
    coerce_record_value,
)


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
    record = SimpleNamespace(schema_name=schema, fields={"total": 1, "extra": 2})
    with pytest.raises(HTTPException) as refused:
        _check_record_fields(record, [], {"total": {}})
    assert refused.value.status_code == 400
    assert refused.value.detail == {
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
    total = {"field_name": "total", "required": True}
    note = {"field_name": "note", "required": False}
    record = SimpleNamespace(schema_name=schema, fields={})
    with pytest.raises(HTTPException) as refused:
        _check_record_fields(record, [total, note], {"total": total, "note": note})
    assert refused.value.status_code == 400
    assert refused.value.detail == {
        "code": "MISSING_REQUIRED_FIELD",
        "message": f"required fields missing for {written}: ['total']",
        "fields": ["total"],
    }
