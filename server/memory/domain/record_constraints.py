"""Field constraints on typed records.

A schema field says its type, whether it is required, whether it is part
of the record's identity, and (for strings) an enumeration. Constraints add
"this string matches ^PR-\\d+$", "this number is between 0 and 1" and
"this string is at most 64 characters": carried on the field and enforced
at write, instead of living in the extractor's prompt or nowhere.

Constraints are stored as one JSON object per field
(`memory_schema_fields.constraints`) with the keys below.
Everything here is pure; the handler calls `validate_shape` at register
and `violation` at write.
"""

from __future__ import annotations

import functools
import json
import sys
from typing import Any

from server.core.caller_regex import PatternTooLargeError, compile_caller_regex
from server.core.errors import ERROR_TEXT_CHARS, ValidationError, cut_text

# Keys a constraints object may carry, by field type.
STRING_KEYS = ("pattern", "min_length", "max_length")
NUMBER_KEYS = ("min_value", "max_value")
KEYS = STRING_KEYS + NUMBER_KEYS

_MAX_PATTERN_LEN = 256
# The memory RE2 may keep for a pattern a schema declares, its DFA cache included. RE2
# stops building a program that passes it, so a declaration of many patterns costs the
# process that checks it this much work for each and no more.
# not a setting: a bound on the work one declaration costs
DECLARED_PATTERN_MAX_MEM = 1 << 20


def quoted_value(value: Any) -> str:
    """A value of a record write as a refusal quotes it: as `repr` writes it, cut as an
    error's text is (`cut_text`), so the refusal's length does not follow the value's. An
    integer of more digits than Python writes as text (`sys.get_int_max_str_digits`) is
    named by that count. A name is listed whole or not at all
    (`server.core.listed_names`)."""
    try:
        written = repr(value)
    except ValueError:  # an integer of more digits than Python writes as text
        return f"(an integer of more than {sys.get_int_max_str_digits()} digits)"
    return cut_text(written, ERROR_TEXT_CHARS)


def from_field(field: Any) -> dict[str, Any]:
    """The non-empty constraints a SchemaFieldInput declares, as the JSON
    object that is stored. Empty dict when the field declares none."""
    out: dict[str, Any] = {}
    pattern = str(getattr(field, "pattern", "") or "")
    if pattern:
        out["pattern"] = pattern
    for key in ("min_length", "max_length", "min_value", "max_value"):
        value = getattr(field, key, None)
        if value is not None:
            out[key] = value
    return out


@functools.lru_cache(maxsize=256)
def _compiled(pattern: str) -> Any:
    """The pattern a record's value is searched with, compiled once with RE2: it runs on
    every write of the field, so it must not backtrack. Only `violation` fills this, with
    the pattern of a schema in force: an active record schema, which a namespace admin
    registered or approved, or the profile schema an admin set. `validate_shape` compiles
    apart from it, so a schema that is only declared, a writer's proposal included, leaves
    no entry."""
    return compile_caller_regex(pattern)


def validate_shape(
    field_name: str, field_type: str, constraints: dict[str, Any], *, stored: bool = False
) -> str | None:
    """A reason the declaration is invalid, or None. Type-checks each key
    against the field type, compiles the pattern, and orders the bounds. The compiled
    pattern is dropped: `_compiled` says what is kept. A declared pattern compiles within
    `DECLARED_PATTERN_MAX_MEM`; `stored` is a schema read back from the store, whose
    patterns compile under RE2's own bound, as `_compiled` builds them for a write."""
    if not constraints:
        return None
    unknown = sorted(set(constraints) - set(KEYS))
    if unknown:
        return f"field {field_name!r}: unknown constraint(s) {unknown}"
    is_string = field_type == "string"
    is_number = field_type in {"number", "integer"}
    for key in STRING_KEYS:
        if key in constraints and not is_string:
            return f"field {field_name!r}: {key} applies to string fields only"
    for key in NUMBER_KEYS:
        if key in constraints and not is_number:
            return f"field {field_name!r}: {key} applies to number/integer fields only"
    pattern = constraints.get("pattern")
    if pattern is not None:
        if not isinstance(pattern, str) or not pattern:
            return f"field {field_name!r}: pattern must be a non-empty string"
        if len(pattern) > _MAX_PATTERN_LEN:
            return f"field {field_name!r}: pattern longer than {_MAX_PATTERN_LEN} chars"
        try:
            compile_caller_regex(pattern, max_mem=None if stored else DECLARED_PATTERN_MAX_MEM)
        except ValidationError as exc:
            if not stored and isinstance(exc, PatternTooLargeError):
                return (
                    f"field {field_name!r}: pattern compiles past RE2's memory bound of "
                    f"{DECLARED_PATTERN_MAX_MEM >> 20} MiB; shorten it or a counted repeat in it"
                )
            return f"field {field_name!r}: pattern does not compile ({exc.message})"
    for key in ("min_length", "max_length"):
        v = constraints.get(key)
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < 0):
            return f"field {field_name!r}: {key} must be a non-negative integer"
    lo, hi = constraints.get("min_length"), constraints.get("max_length")
    if lo is not None and hi is not None and lo > hi:
        return f"field {field_name!r}: min_length {lo} exceeds max_length {hi}"
    for key in NUMBER_KEYS:
        v = constraints.get(key)
        if v is not None and (isinstance(v, bool) or not isinstance(v, int | float)):
            return f"field {field_name!r}: {key} must be a number"
    lo, hi = constraints.get("min_value"), constraints.get("max_value")
    if lo is not None and hi is not None and lo > hi:
        return f"field {field_name!r}: min_value {lo} exceeds max_value {hi}"
    return None


def violation(
    field_name: str,
    field_type: str,
    constraints: dict[str, Any],
    *,
    value_string: str,
    value_number: float,
) -> str | None:
    """Why a concrete value breaks the field's constraints, or None.
    `value_string` is the coerced string surface, `value_number` the coerced
    numeric one — the same columns the row stores, so the check and the
    stored value can never disagree."""
    if not constraints:
        return None
    if field_type == "string":
        pattern = constraints.get("pattern")
        if pattern:
            try:
                rx = _compiled(str(pattern))
            except ValidationError:
                return f"field {field_name!r}: the schema's pattern {pattern!r} is not RE2"
            if rx.search(value_string) is None:
                shown = quoted_value(value_string)
                return f"field {field_name!r}: {shown} does not match pattern {pattern!r}"
        lo, hi = constraints.get("min_length"), constraints.get("max_length")
        n = len(value_string)
        if lo is not None and n < int(lo):
            return f"field {field_name!r}: length {n} below min_length {lo}"
        if hi is not None and n > int(hi):
            return f"field {field_name!r}: length {n} above max_length {hi}"
    elif field_type in {"number", "integer"}:
        lo, hi = constraints.get("min_value"), constraints.get("max_value")
        if lo is not None and value_number < float(lo):
            return f"field {field_name!r}: {value_number} below min_value {lo}"
        if hi is not None and value_number > float(hi):
            return f"field {field_name!r}: {value_number} above max_value {hi}"
    return None


def dumps(constraints: dict[str, Any]) -> str:
    return json.dumps(constraints, sort_keys=True, separators=(",", ":")) if constraints else "{}"


def loads(raw: Any) -> dict[str, Any]:
    """Tolerant read of the stored column: '' / '{}' / malformed → {}."""
    if isinstance(raw, dict):
        return dict(raw)
    text = str(raw or "").strip()
    if not text or text == "{}":
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}
