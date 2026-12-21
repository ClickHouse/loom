"""Typed reductions of a stored live result: a plan's group columns and aggregates,
checked against the result's (name, type) columns and resolved into the positions, kinds
and output types the grouped statement reads, or the one refusal that says what to fix.

A stored row is the JSON array of its values in column order (`jsonrows.row_text`), so a
reduction reads each column by its 1-based position. A group key is the value's raw JSON
text, which one encoder writes one way per type; an aggregate reads the value as its
column's kind allows. No name in a plan reaches a statement's text.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from server.live.domain import outcomes
from server.live.domain.jsonrows import normalise
from server.live.domain.model import JsonValue

# not a setting: the most groups a reduction answers, the wire bound on a plan's limit
REDUCE_GROUPS_MAX: Final = 10_000
# not a setting: the result's column names a refusal lists at most
AVAILABLE_MAX: Final = 64

ColumnKind = Literal["int", "uint", "float", "decimal", "string", "other"]

# Every function, in the order a refusal lists them.
_FUNCTIONS: Final = ("count", "sum", "min", "max", "avg", "uniq")
_ALL: Final = frozenset(_FUNCTIONS)
# The functions served over a column of each kind.
_SERVED: Final[Mapping[ColumnKind, frozenset[str]]] = {
    "int": _ALL,
    "uint": _ALL,
    "float": _ALL,
    "decimal": _ALL,
    "string": frozenset({"count", "min", "max", "uniq"}),
    "other": frozenset({"count", "uniq"}),
}
# Functions whose value never fits in the column's own type: counts, by output name.
_COUNTS: Final = frozenset({"count", "uniq"})
# not a setting: Decimal128's 38 digits, the widest decimal a 128-bit sum holds
_DECIMAL_DIGITS_MAX: Final = 38

_WRAPPED: Final = re.compile(r"(?:Nullable|LowCardinality)\((.*)\)", re.S)
_INTEGER: Final = re.compile(r"(U?)Int(?:8|16|32|64)")
_DECIMAL: Final = re.compile(r"Decimal\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)")
_DECIMAL_SIZED: Final = re.compile(r"Decimal(32|64|128)\(\s*(\d+)\s*\)")
_TEXT: Final = frozenset({"String", "UUID", "IPv4", "IPv6", "Date", "Date32", "DateTime"})
_TEXT_PREFIXES: Final = ("FixedString(", "Enum", "DateTime(", "DateTime64(")


@dataclass(frozen=True, slots=True)
class Aggregate:
    fn: str
    # None: count() counts rows.
    column: str | None


@dataclass(frozen=True, slots=True)
class Order:
    # A group column or an aggregate's output name.
    column: str
    desc: bool


@dataclass(frozen=True, slots=True)
class Plan:
    group_by: tuple[str, ...]
    aggregates: tuple[Aggregate, ...]
    order: tuple[Order, ...]
    # The most groups answered.
    limit: int


@dataclass(frozen=True, slots=True)
class ResolvedGroup:
    name: str
    type: str
    # 1-based, in the stored row.
    position: int
    kind: ColumnKind


@dataclass(frozen=True, slots=True)
class ResolvedAggregate:
    # The output column's name and type.
    out: str
    out_type: str
    fn: str
    # 1-based, in the stored row; None for count().
    position: int | None
    kind: ColumnKind
    # The scale of a decimal column.
    scale: int | None


@dataclass(frozen=True, slots=True)
class Resolved:
    groups: tuple[ResolvedGroup, ...]
    aggregates: tuple[ResolvedAggregate, ...]
    # (key, desc): `g<i>` names the i-th group, `a<i>` the i-th aggregate.
    order: tuple[tuple[str, bool], ...]
    limit: int
    # The reduced result's (name, type) columns: the groups, then the aggregates.
    columns: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class ReduceRefusal:
    # Where in the plan: `reduce`, `group_by`, `aggregates[2].column`, `order[0].column`.
    field: str
    value: str | None
    sentence: str
    # The names the field may take, the first `AVAILABLE_MAX`: the reduced result's for an
    # order item, else the result's own.
    available: tuple[str, ...]


def _bare(ch_type: str) -> str:
    """The type inside its Nullable and LowCardinality wrappers."""
    t = ch_type.strip()
    while (m := _WRAPPED.fullmatch(t)) is not None:
        t = m[1].strip()
    return t


def _decimal_scale(t: str) -> int | None:
    """The scale of a decimal type of at most 38 digits; None for any other type."""
    if (m := _DECIMAL.fullmatch(t)) is not None:
        digits, scale = int(m[1]), int(m[2] or 0)
        return scale if digits <= _DECIMAL_DIGITS_MAX else None
    if (m := _DECIMAL_SIZED.fullmatch(t)) is not None:
        return int(m[2])
    return None


def kind_of(ch_type: str) -> tuple[ColumnKind, int | None]:
    """A column type's kind, and its scale when it is a decimal: 8- to 64-bit integers,
    floats and decimals of at most 38 digits are numbers; strings, enums, UUIDs, addresses,
    dates and times are text; anything else (a boolean, a wider integer or decimal, an
    array, a map, a tuple, JSON) is `other`, whose values are only counted."""
    t = _bare(ch_type)
    if (m := _INTEGER.fullmatch(t)) is not None:
        return ("uint" if m[1] else "int"), None
    if t in ("Float32", "Float64"):
        return "float", None
    if (scale := _decimal_scale(t)) is not None:
        return "decimal", scale
    if t in _TEXT or t.startswith(_TEXT_PREFIXES):
        return "string", None
    return "other", None


def _out_type(fn: str, kind: ColumnKind, scale: int | None, bare: str) -> str:
    """The type of an aggregate's output: a count is UInt64, a sum widens to 128 bits, an
    average is a float, and a minimum or maximum keeps the type it is read as; all but a
    count are null over no value."""
    if fn in _COUNTS:
        return "UInt64"
    if fn == "avg" or kind == "float":
        return "Nullable(Float64)"
    if kind == "decimal":
        return f"Nullable(Decimal(38, {scale}))"
    if kind == "string":
        return f"Nullable({bare})"
    unsigned = "U" if kind == "uint" else ""
    return f"Nullable({unsigned}Int128)" if fn == "sum" else f"Nullable({unsigned}Int64)"


def output_name(a: Aggregate) -> str:
    """`count` for count(), else `<fn>_<column>`."""
    return "count" if a.column is None else f"{a.fn}_{a.column}"


def resolve(plan: Plan, columns: Sequence[tuple[str, str]]) -> Resolved | ReduceRefusal:
    """`plan` over a result of `columns`, or the refusal of the first rule it breaks:
    something to reduce by; every name a column of the result; a column for every function
    but count; a function served over its column's kind; no output name twice; and every
    order item an output column."""
    at: dict[str, tuple[int, str]] = {}
    for i, (name, ch_type) in enumerate(columns, 1):
        at.setdefault(name, (i, ch_type))
    available = tuple(name for name, _ in columns[:AVAILABLE_MAX])

    def refused(field: str, value: str | None, sentence: str) -> ReduceRefusal:
        return ReduceRefusal(field, value, sentence, available)

    def unknown(field: str, name: str) -> ReduceRefusal:
        return refused(field, name, outcomes.reduce_unknown_text(name, available))

    if not plan.group_by and not plan.aggregates:
        return refused("reduce", None, outcomes.REDUCE_NOTHING)
    for name in plan.group_by:
        if name not in at:
            return unknown("group_by", name)
    for i, a in enumerate(plan.aggregates):
        if a.column is not None and a.column not in at:
            return unknown(f"aggregates[{i}].column", a.column)
    for i, a in enumerate(plan.aggregates):
        if a.column is None and a.fn != "count":
            return refused(f"aggregates[{i}].column", None, outcomes.reduce_needs_column_text(a.fn))
    groups = []
    for name in plan.group_by:
        position, ch_type = at[name]
        groups.append(ResolvedGroup(name, ch_type, position, kind_of(ch_type)[0]))
    aggregates = []
    for i, a in enumerate(plan.aggregates):
        if a.column is None:
            aggregates.append(ResolvedAggregate("count", "UInt64", "count", None, "other", None))
            continue
        position, ch_type = at[a.column]
        kind, scale = kind_of(ch_type)
        if a.fn not in (served := _SERVED[kind]):
            return refused(
                f"aggregates[{i}].fn",
                a.fn,
                outcomes.reduce_not_served_text(
                    a.fn, a.column, ch_type, [f for f in _FUNCTIONS if f in served]
                ),
            )
        out_type = _out_type(a.fn, kind, scale, _bare(ch_type))
        aggregates.append(ResolvedAggregate(output_name(a), out_type, a.fn, position, kind, scale))
    # Each output name and the statement's key for it, groups first.
    keys: dict[str, str] = {}
    outputs = [("group_by", g.name, f"g{i}") for i, g in enumerate(groups)]
    outputs += [(f"aggregates[{i}]", r.out, f"a{i}") for i, r in enumerate(aggregates)]
    for field, name, key in outputs:
        if name in keys:
            return refused(field, name, outcomes.reduce_twice_text(name))
        keys[name] = key
    order = []
    for i, o in enumerate(plan.order):
        if o.column not in keys:
            return ReduceRefusal(
                f"order[{i}].column",
                o.column,
                outcomes.reduce_order_text(o.column),
                tuple(keys)[:AVAILABLE_MAX],
            )
        order.append((keys[o.column], o.desc))
    return Resolved(
        groups=tuple(groups),
        aggregates=tuple(aggregates),
        order=tuple(order),
        limit=plan.limit,
        columns=tuple((g.name, g.type) for g in groups)
        + tuple((r.out, r.out_type) for r in aggregates),
    )


def as_json(plan: Plan) -> dict[str, Any]:
    """The plan as the wire writes it with every default filled in: the same plan always
    gives the same digest."""
    return {
        "group_by": list(plan.group_by),
        "aggregates": [{"fn": a.fn, "column": a.column} for a in plan.aggregates],
        "order": [{"column": o.column, "desc": o.desc} for o in plan.order],
        "limit": plan.limit,
    }


def row_of(resolved: Resolved, raw: Sequence[Any]) -> tuple[JsonValue, ...]:
    """A reduced row as JSON values in column order, from the statement's values in the
    same order: each group key parsed from its raw JSON text, each aggregate normalised."""
    n = len(resolved.groups)
    keys = tuple(json.loads(text) if text else None for text in raw[:n])
    return keys + tuple(normalise(v) for v in raw[n:])


def of_nothing(resolved: Resolved) -> tuple[tuple[JsonValue, ...], ...]:
    """The reduction of a result with no row: no group, or, with no group column, one
    row whose counts are 0 and whose other aggregates are null."""
    if resolved.groups:
        return ()
    return (tuple(0 if r.out_type == "UInt64" else None for r in resolved.aggregates),)
