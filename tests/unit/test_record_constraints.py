"""A schema field carries its constraints.

CH-free: the pure service, the register-time shape check through the
handler's validator, and write-time enforcement through the coercer that
produces the stored columns.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException

from server.core.caller_regex import compile_caller_regex
from server.core.errors import ValidationError
from server.memory.api.models_records import MemorySchemaRegisterInput, SchemaFieldInput
from server.memory.app.records import _validate_schema_fields, handle_memory_schema_register
from server.memory.domain import record_constraints as rc
from server.memory.domain.record_values import coerce_record_value

# ----------------------------------------------------------------------
# Declaration
# ----------------------------------------------------------------------


def test_from_field_keeps_only_declared_constraints() -> None:
    assert rc.from_field(SchemaFieldInput(name="a")) == {}
    f = SchemaFieldInput(name="pr", pattern=r"^PR-\d+$", max_length=12)
    assert rc.from_field(f) == {"pattern": r"^PR-\d+$", "max_length": 12}
    assert rc.loads(rc.dumps(rc.from_field(f))) == rc.from_field(f)
    assert rc.dumps({}) == "{}" and rc.loads("") == {} and rc.loads("not json") == {}


@pytest.mark.parametrize(
    ("field_type", "constraints", "fragment"),
    [
        ("number", {"pattern": "x"}, "string fields only"),
        ("string", {"min_value": 1}, "number/integer fields only"),
        ("string", {"pattern": "("}, "does not compile"),
        ("string", {"pattern": ""}, "non-empty"),
        ("string", {"min_length": 5, "max_length": 2}, "exceeds max_length"),
        ("integer", {"min_value": 10, "max_value": 1}, "exceeds min_value".replace("min", "max")),
        ("string", {"bogus": 1}, "unknown constraint"),
        ("string", {"min_length": -1}, "non-negative"),
    ],
)
def test_validate_shape_rejects_bad_declarations(
    field_type: str, constraints: dict, fragment: str
) -> None:
    reason = rc.validate_shape("f", field_type, constraints)
    assert reason and fragment in reason, reason


def test_validate_shape_accepts_well_formed_declarations() -> None:
    assert (
        rc.validate_shape("f", "string", {"pattern": r"^[a-z]+$", "min_length": 1, "max_length": 8})
        is None
    )
    assert rc.validate_shape("f", "number", {"min_value": 0, "max_value": 1.0}) is None
    assert rc.validate_shape("f", "integer", {"min_value": -5}) is None
    assert rc.validate_shape("f", "boolean", {}) is None


def test_register_validator_surfaces_bad_constraint_as_400() -> None:
    with pytest.raises(HTTPException) as exc:
        _validate_schema_fields([SchemaFieldInput(name="score", type="number", pattern="x")])
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "BAD_CONSTRAINT" and exc.value.detail["field"] == "score"
    # A clean declaration passes the same gate.
    _validate_schema_fields(
        [SchemaFieldInput(name="score", type="number", min_value=0, max_value=1)]
    )


def test_a_field_name_with_a_final_newline_is_refused_at_register() -> None:
    # `$` alone matches before a final newline; the name would be stored with it.
    with pytest.raises(HTTPException) as exc:
        _validate_schema_fields([SchemaFieldInput(name="amount\n", type="number")])
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "BAD_FIELD_NAME"


@pytest.mark.parametrize(
    ("name", "written"),
    [
        pytest.param("bad-name!", "'bad-name!'", id="ordinary"),
        pytest.param("amount\n", r"'amount\n'", id="final-newline"),
        pytest.param("on-call's", r"'on-call\x27s'", id="quote"),
        pytest.param("amount\ufe0f", r"'amount\ufe0f'", id="variation-selector"),
        pytest.param("", "(name not shown)", id="empty"),
        pytest.param("f" * 2_047, "(name not shown)", id="past-the-bound"),
    ],
)
def test_a_refused_field_name_is_written_as_one_quoted_name(name: str, written: str) -> None:
    """Fails when `memory_schema.register` writes a field name it refuses outside
    `quoted_name`: the message holds it whole between single quotes with a quote mark and
    a character that renders as nothing written as its escape, or says the name is not
    shown, so its length does not follow the name's."""
    schema = MemorySchemaRegisterInput(
        org="o", namespace="n", name="deploy", fields=[SchemaFieldInput(name=name)]
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(handle_memory_schema_register(schema))
    assert exc.value.status_code == 400
    assert exc.value.detail == {
        "code": "BAD_FIELD_NAME",
        "message": f"invalid field name {written}",
    }


def test_a_declared_pattern_is_compiled_and_not_kept() -> None:
    """`_compiled` holds the patterns records are checked against. A declaration, which a
    writer's proposal is, is compiled to be judged and leaves no entry there."""
    rc._compiled.cache_clear()
    declared = [rf"^PR-\d{{{n}}}$" for n in range(1, 9)]
    for pattern in declared:
        assert rc.validate_shape("pr", "string", {"pattern": pattern}) is None
    _validate_schema_fields(
        [SchemaFieldInput(name=f"pr{i}", pattern=p) for i, p in enumerate(declared)]
    )
    assert rc._compiled.cache_info().currsize == 0


def test_a_refused_pattern_is_refused_in_the_compilers_words_and_not_kept() -> None:
    rc._compiled.cache_clear()
    with pytest.raises(ValidationError) as refusal:
        compile_caller_regex("(")
    assert "missing )" in refusal.value.message
    assert rc.validate_shape("pr", "string", {"pattern": "("}) == (
        f"field 'pr': pattern does not compile ({refusal.value.message})"
    )
    with pytest.raises(HTTPException) as exc:
        _validate_schema_fields([SchemaFieldInput(name="pr", pattern="(")])
    assert exc.value.detail == {
        "code": "BAD_CONSTRAINT",
        "message": f"field 'pr': pattern does not compile ({refusal.value.message})",
        "field": "pr",
    }
    assert rc._compiled.cache_info().currsize == 0


# RE2 compiles it under its own bound and not within the bound of a declaration.
_PAST_THE_DECLARED_BOUND = r"\pL{100}"


def test_a_declared_pattern_past_the_declaration_bound_is_refused_and_a_stored_one_holds() -> None:
    """Fails when a declaration compiles a pattern under RE2's own bound: a schema of 64
    such fields then costs the process that checks it the whole program of each. A
    schema already stored keeps the bound it was accepted under, where it is read back
    and where a record is written against it."""
    rc._compiled.cache_clear()
    declared = {"pattern": _PAST_THE_DECLARED_BOUND}
    refusal = (
        "field 'name': pattern compiles past RE2's memory bound of 1 MiB; shorten it or a "
        "counted repeat in it"
    )
    assert rc.validate_shape("name", "string", declared) == refusal
    with pytest.raises(HTTPException) as exc:
        _validate_schema_fields([SchemaFieldInput(name="name", pattern=_PAST_THE_DECLARED_BOUND)])
    assert exc.value.detail == {"code": "BAD_CONSTRAINT", "message": refusal, "field": "name"}
    assert rc._compiled.cache_info().currsize == 0

    assert rc.validate_shape("name", "string", declared, stored=True) is None
    held = rc.violation("name", "string", declared, value_string="é" * 100, value_number=0.0)
    assert held is None
    short = rc.violation("name", "string", declared, value_string="é", value_number=0.0)
    assert short is not None and "does not match" in short


def test_a_stored_pattern_past_re2s_own_bound_is_refused_in_the_compilers_words() -> None:
    past_every_bound = {"pattern": r"\pL{1000}"}
    assert "memory bound of 1 MiB" in (rc.validate_shape("f", "string", past_every_bound) or "")
    stored = rc.validate_shape("f", "string", past_every_bound, stored=True)
    assert stored is not None and stored.startswith("field 'f': pattern does not compile (")
    assert "pattern too large" in stored


def test_a_long_counted_repeat_is_past_the_declaration_bound_and_its_length_form_is_not() -> None:
    """The feature page's example and its remedy: `^\\pL{1,64}$` is refused at a
    declaration, and `^\\pL+$` with the length constraints checks the same values."""
    assert "memory bound of 1 MiB" in (
        rc.validate_shape("name", "string", {"pattern": r"^\pL{1,64}$"}) or ""
    )
    remedy = {"pattern": r"^\pL+$", "min_length": 1, "max_length": 64}
    assert rc.validate_shape("name", "string", remedy) is None
    assert rc.violation("name", "string", remedy, value_string="é" * 64, value_number=0.0) is None
    long = rc.violation("name", "string", remedy, value_string="é" * 65, value_number=0.0)
    assert long == "field 'name': length 65 above max_length 64"


def test_a_records_check_compiles_its_pattern_once_and_keeps_it() -> None:
    rc._compiled.cache_clear()
    constraints = {"pattern": r"^PR-\d+$"}
    assert rc.validate_shape("pr", "string", constraints) is None
    for value, fits in (("PR-1", True), ("PR-22", True), ("nope", False)):
        got = rc.violation("pr", "string", constraints, value_string=value, value_number=0.0)
        assert (got is None) is fits
    info = rc._compiled.cache_info()
    assert (info.currsize, info.misses, info.hits) == (1, 1, 2)


# ----------------------------------------------------------------------
# Enforcement at write, on the coerced surfaces
# ----------------------------------------------------------------------


def test_violation_checks_the_right_surface_per_type() -> None:
    c = {"pattern": r"^PR-\d+$", "max_length": 8}
    assert rc.violation("pr", "string", c, value_string="PR-42", value_number=0.0) is None
    assert "does not match" in (
        rc.violation("pr", "string", c, value_string="issue-42", value_number=0.0) or ""
    )
    assert "above max_length" in (
        rc.violation("pr", "string", c, value_string="PR-123456789", value_number=0.0) or ""
    )
    n = {"min_value": 0, "max_value": 1}
    assert rc.violation("p", "number", n, value_string="0.5", value_number=0.5) is None
    assert "above max_value" in (
        rc.violation("p", "number", n, value_string="1.5", value_number=1.5) or ""
    )
    assert "below min_value" in (
        rc.violation("p", "integer", n, value_string="-1", value_number=-1) or ""
    )
    # Booleans carry no constraints; nothing to violate.
    assert (
        rc.violation("b", "boolean", {"min_value": 1}, value_string="true", value_number=1.0)
        is None
    )


def test_coerce_enforces_constraints_after_type_and_enum() -> None:
    ok = coerce_record_value(
        "PR-7", "string", field_name="pr", constraints={"pattern": r"^PR-\d+$"}
    )
    assert ok == ("PR-7", 0.0, False)
    with pytest.raises(HTTPException) as exc:
        coerce_record_value("7", "string", field_name="pr", constraints={"pattern": r"^PR-\d+$"})
    assert exc.value.detail["code"] == "CONSTRAINT_VIOLATION" and exc.value.detail["field"] == "pr"
    # Numbers are range-checked on the coerced number, so "0.75" as text works.
    assert (
        coerce_record_value("0.75", "number", field_name="p", constraints={"max_value": 1})[1]
        == 0.75
    )
    with pytest.raises(HTTPException) as exc:
        coerce_record_value("3", "integer", field_name="p", constraints={"max_value": 1})
    assert exc.value.detail["code"] == "CONSTRAINT_VIOLATION"
    # Enum still wins first with its own code.
    with pytest.raises(HTTPException) as exc:
        coerce_record_value(
            "z", "string", field_name="e", enum_values=["a"], constraints={"max_length": 1}
        )
    assert exc.value.detail["code"] == "ENUM_VIOLATION"


def test_non_value_states_skip_constraints() -> None:
    """An explicitly unknown field stores no concrete value and cannot fail a
    rule about the value it does not have."""
    assert coerce_record_value(
        None,
        "string",
        field_name="pr",
        state="unknown",
        constraints={"pattern": "^x$", "min_length": 3},
    ) == ("", 0.0, False)


def test_field_constraints_pass_through_the_schema_field() -> None:
    f = {"name": "pr", "type": "string", "pattern": r"^PR-\d+$", "max_length": 12}
    assert SchemaFieldInput(**f).pattern == r"^PR-\d+$"
    assert rc.from_field(SchemaFieldInput(**f)) == {"pattern": r"^PR-\d+$", "max_length": 12}


def test_a_record_pattern_runs_in_linear_time() -> None:
    import time

    started = time.monotonic()
    got = rc.violation(
        "f", "string", {"pattern": r"^(a+)+$"}, value_string="a" * 50_000 + "!", value_number=0.0
    )
    assert got is not None and "does not match" in got
    assert time.monotonic() - started < 1.0


def test_a_record_pattern_re2_cannot_run_is_refused() -> None:
    assert "does not compile" in (rc.validate_shape("f", "string", {"pattern": r"(a)\1"}) or "")
    got = rc.violation("f", "string", {"pattern": r"(a)\1"}, value_string="aa", value_number=0.0)
    assert got is not None and "not RE2" in got
