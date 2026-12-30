"""A record field's value against its schema: the field-name rule, coercion to
the field's type, and the constraints a value must meet."""

from __future__ import annotations

import math
import re
from typing import Any, Final

from fastapi import HTTPException

from server.core.hashing import valid_unicode
from server.core.listed_names import names_fit, quoted_name, quoted_names
from server.memory.domain import record_constraints
from server.memory.domain.record_constraints import quoted_value

# Matched with `fullmatch`: a pattern ending in `$` passes a name with a final newline.
FIELD_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]{0,63}")
# The texts a boolean field takes as true, lowercased; the record-time read matches the same.
TRUE_TOKENS: Final = frozenset({"true", "yes", "1", "t", "y"})
_FALSE_TOKENS = {"false", "no", "0", "f", "n"}


def _bad_value(field_name: str, message: str) -> None:
    raise HTTPException(
        status_code=400,
        detail={
            "code": "BAD_FIELD_VALUE",
            "message": f"field {field_name!r}: {message}",
            "field": field_name,
        },
    )


def _coerce_bool(value: Any, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value in (0, 1):
            return bool(value)
        _bad_value(field_name, f"expected boolean, got number {quoted_value(value)}")
    s = str(value).strip().lower()
    if s in TRUE_TOKENS:
        return True
    if s in _FALSE_TOKENS:
        return False
    _bad_value(field_name, f"expected boolean, got {quoted_value(value)}")
    return False  # unreachable: _bad_value raises


def _coerce_number(value: Any, field_name: str, *, integer: bool) -> float:
    """`value` as the float a number or integer field stores. A number no float holds is
    refused: an integer past a float's range, an infinity or a NaN, sent as a number or as
    its text. JSON has no token for the last two, so a record that stored one would hold a
    text ClickHouse reads no field of."""
    if isinstance(value, bool):
        _bad_value(field_name, "expected number, got boolean")
    kind = "integer" if integer else "number"
    try:
        n = float(value if isinstance(value, (int, float)) else str(value).strip())
    except OverflowError:  # an integer past a float's range
        n = math.inf
    except (TypeError, ValueError):
        _bad_value(field_name, f"expected {kind}, got {quoted_value(value)}")
        return 0.0  # unreachable
    if not math.isfinite(n):
        _bad_value(field_name, f"expected a finite {kind}, got {quoted_value(value)}")
    if integer and n != int(n):
        _bad_value(field_name, f"expected integer, got {quoted_value(value)}")
    return n


def same_value(value: Any, other: Any) -> bool:
    """Whether two values of a record's JSON are one value: of one type and equal, a NaN
    equal to a NaN."""
    if type(value) is not type(other):
        return False
    if isinstance(value, float) and math.isnan(value):
        return math.isnan(other)
    return bool(value == other)


def coerce_record_value(
    value: Any,
    field_type: str,
    *,
    field_name: str,
    enum_values: list[str] | None = None,
    state: str = "value",
    constraints: dict[str, Any] | None = None,
) -> tuple[str, float, bool]:
    """Validate + coerce one field into the three physical columns.

    Non-'value' states (unknown/absent/rejected) carry no concrete value, so
    they store type-neutral zeros — an explicitly-unknown field is never
    recorded as a real 0 / '' / false. Constraints are checked on the coerced surfaces,
    after type and enum, so the value the check saw is the value the row stores. A text
    UTF-8 cannot encode (half of a surrogate pair, which JSON can carry) is refused: no
    field row stores it, and ClickHouse reads no field of a record text that holds it.
    """
    if state != "value":
        return ("", 0.0, False)
    if field_type == "boolean":
        b = _coerce_bool(value, field_name)
        return ("true" if b else "false", 1.0 if b else 0.0, b)
    if field_type in {"number", "integer"}:
        n = _coerce_number(value, field_name, integer=(field_type == "integer"))
        out_n = (str(int(n)) if field_type == "integer" else str(n), n, bool(n))
        _check_constraints(field_name, field_type, constraints, out_n[0], n)
        return out_n
    s = "" if value is None else str(value)
    if not valid_unicode(s):
        _bad_value(field_name, f"expected text UTF-8 can encode, got {quoted_value(s)}")
    if enum_values and s not in set(enum_values):
        # The enumeration is a schema's, of any length: listed together as an answer lists
        # names, or counted.
        listed = quoted_names(enum_values)
        among = f"the field's {len(enum_values)} enum values" if listed is None else f"[{listed}]"
        raise HTTPException(
            status_code=400,
            detail={
                "code": "ENUM_VIOLATION",
                "message": f"field {field_name!r}: {quoted_value(s)} not in {among}",
                "field": field_name,
            },
        )
    _check_constraints(field_name, field_type, constraints, s, 0.0)
    return (s, 0.0, False)


def _check_constraints(
    field_name: str,
    field_type: str,
    constraints: dict[str, Any] | None,
    value_string: str,
    value_number: float,
) -> None:
    if not constraints:
        return
    reason = record_constraints.violation(
        field_name,
        field_type,
        constraints,
        value_string=value_string,
        value_number=value_number,
    )
    if reason:
        raise HTTPException(
            status_code=400,
            detail={"code": "CONSTRAINT_VIOLATION", "message": reason, "field": field_name},
        )


def _check_record_fields(
    input: Any,
    field_defs: list[dict[str, Any]],
    field_map: dict[str, dict[str, Any]],
) -> None:
    """400 on a field the schema does not declare or a required field left out. The
    undeclared names are the caller's: the message lists them together or counts them
    (`quoted_names`), and `fields` holds them as sent while they can be listed
    (`names_fit`). A required field's name is the schema's."""
    # Schema is enforced at write: reject undeclared fields; require declared-
    # required fields to be present (any state — an explicit 'unknown' counts).
    unknown_fields = [f for f in input.fields if f not in field_map]
    if unknown_fields:
        listed = quoted_names(unknown_fields)
        named = f"[{listed}]" if listed is not None else f"{len(unknown_fields)} of the fields sent"
        detail: dict[str, Any] = {
            "code": "UNKNOWN_FIELD",
            "message": f"fields not in schema {quoted_name(input.schema_name)}: {named}",
        }
        if names_fit(unknown_fields):
            detail["fields"] = unknown_fields
        raise HTTPException(status_code=400, detail=detail)
    missing_required = [
        str(f["field_name"])
        for f in field_defs
        if bool(f.get("required")) and str(f["field_name"]) not in input.fields
    ]
    if missing_required:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "MISSING_REQUIRED_FIELD",
                "message": (
                    f"required fields missing for {quoted_name(input.schema_name)}: "
                    f"{missing_required}"
                ),
                "fields": missing_required,
            },
        )
