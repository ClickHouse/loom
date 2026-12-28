"""A `knowledge.query` plan over a facets dataset, checked against the fields the sources in
scope declare and resolved to typed columns (docs/features/knowledge.md#facet-aggregates).

The dataset's rows are the live readable items of the addressed namespace, one per item,
and its columns are the facet fields the plan names, each holding the item's values of
that field under its one declared type. A text field (keyword, enum, version, boolean,
person or address) is grouped by its value; a number or duration is measured in
`value_number`; a datetime in epoch milliseconds, so that it averages and takes
quantiles. Filters become facet predicates over the count set, groups and aggregates
result columns the store compiles. A field whose class the caller's access does not
include is a hidden column: grouped by, it reads MASKED, and measured, only its `count`
answers.

Pure and I/O-free. A plan that does not hold raises ValidationError, with a `reason`
where the refusal is a facets dataset's own.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from server.core.errors import ValidationError
from server.knowledge.domain.docset import FacetPredicate
from server.knowledge.domain.facet_counts import (
    DeclaredField,
    canonical_values,
    one_type,
    range_bound,
    range_column,
    unknown_facet,
)
from server.knowledge.domain.query import result_order

# Where a column's values are read from: `value`, `value_number`, or `value_time` in
# epoch milliseconds.
type Pivot = Literal["text", "number", "time"]

_PIVOTS: Final[Mapping[str, Pivot]] = {"number": "number", "duration": "number", "datetime": "time"}
# A column's result type by its value type: every other type is read as its text.
_RESULT_TYPES: Final = {"number": "number", "duration": "duration", "datetime": "datetime"}
# The value types `sum` takes, and those avg, min, max, p50 and p95 take, each with its
# refusal's words for them; count and count_distinct take any.
_SUM_TYPES: Final = (frozenset({"number", "duration"}), "number and duration")
_MEASURE_TYPES: Final = (
    frozenset({"number", "duration", "datetime"}),
    "number, duration and datetime",
)
_RANGE_OPS: Final = {
    "lt": ("hi", True),
    "le": ("hi", False),
    "gt": ("lo", True),
    "ge": ("lo", False),
}


@dataclass(frozen=True)
class FacetColumn:
    """A facet field the plan names: `index` is its place in the dataset's `fields`."""

    index: int
    field: str
    # Its one declared value type.
    type: str
    # Its class is hidden from the caller: the store reads each item's values of it as
    # [MASKED], or [] for an item without one.
    hidden: bool = False

    @property
    def pivot(self) -> Pivot:
        return _PIVOTS.get(self.type, "text")


@dataclass(frozen=True)
class FacetOutput:
    """A result column: a group (with its bucket) or an aggregate."""

    name: str
    # string, number, duration, datetime or date
    type: str
    column: FacetColumn | None
    fn: str = ""  # an aggregate's
    bucket: str = ""  # a group's


@dataclass(frozen=True)
class FacetPlan:
    # The named fields, in `fields` order, each once.
    columns: tuple[FacetColumn, ...]
    # The `where` conditions, each a predicate the count set keeps items by.
    filters: tuple[FacetPredicate, ...]
    groups: tuple[FacetOutput, ...]
    aggregates: tuple[FacetOutput, ...]
    order: tuple[tuple[int, bool], ...]  # (result column, descending)
    limit: int

    @property
    def outputs(self) -> tuple[FacetOutput, ...]:
        return self.groups + self.aggregates


def document_filters(plan: Mapping[str, Any]) -> dict[str, str]:
    """Only a literal text match and a URI prefix can narrow a document count."""
    aggregates = plan["aggregates"]
    if (
        len(plan["datasets"]) != 1
        or plan["joins"]
        or plan["select"]
        or plan["group_by"]
        or plan["order_by"]
        or len(aggregates) != 1
        or aggregates[0]["fn"] != "count"
        or aggregates[0]["column"] is not None
    ):
        raise ValidationError(
            "Read a documents dataset alone with one count aggregate, no column, "
            "and no joins, select, group_by or order_by."
        )
    alias = plan["datasets"][0]["alias"]
    filters: dict[str, str] = {}
    for condition in plan["where"]:
        ref, value = condition["column"], condition["value"]
        column = ref["column"]
        if (
            ref["dataset"] not in ("", alias)
            or (column, condition["op"])
            not in (("text", "contains"), ("source_uri", "starts_with"))
            or column in filters
            or not isinstance(value, str)
            or not value
        ):
            raise ValidationError(
                "A document count takes one text contains and one source_uri starts_with "
                "at most, each with a nonempty string value."
            )
        if column == "text" and len(value) > 200:
            raise ValidationError("A document text filter takes at most 200 characters.")
        filters[column] = value
    return filters


def only_dataset(plan: Mapping[str, Any]) -> Mapping[str, Any]:
    """The one dataset of `plan` (a `knowledge.query` input's fields): a facets dataset is
    read alone, with no join and no `select`."""
    datasets: Sequence[Mapping[str, Any]] = plan["datasets"]
    if len(datasets) != 1 or plan.get("joins") or plan.get("select"):
        raise ValidationError(
            "a facets dataset is read alone, with group_by and aggregates",
            reason="facet_dataset_alone",
        )
    (dataset,) = datasets
    return dataset


def resolve_facets(
    plan: Mapping[str, Any],
    declared: Mapping[str, DeclaredField],
    *,
    hidden: Collection[str] = (),
) -> FacetPlan:
    """`plan` (a `knowledge.query` input's fields) over a facets dataset, against
    `declared`, {field: how the sources in scope declare it}, each field of `hidden` a
    hidden column. A filter that compares a hidden column's values is the caller's to
    refuse; `is_null` and `not_null` on one keep items as its `count` counts them."""
    dataset = only_dataset(plan)
    columns = tuple(
        FacetColumn(i, field, _one_type(field, declared), hidden=field in hidden)
        for i, field in enumerate(dict.fromkeys(dataset["fields"]))
    )
    by_field = {c.field: c for c in columns}

    def column(ref: Mapping[str, Any]) -> FacetColumn:
        alias = ref.get("dataset") or dataset["alias"]
        if alias != dataset["alias"]:
            raise ValidationError(
                f"column {ref['column']!r}: no dataset in the plan is called {alias!r}"
            )
        found = by_field.get(ref["column"])
        if found is None:
            raise ValidationError(
                f"column {ref['column']!r} is not a field of the facets dataset; name it in fields"
            )
        return found

    filters = tuple(_filter(column(f["column"]), f, declared) for f in plan.get("where") or ())
    groups = tuple(_group(column(g["column"]), g) for g in plan.get("group_by") or ())
    aggregates = tuple(
        _aggregate(column(a["column"]) if a.get("column") else None, a)
        for a in plan.get("aggregates") or ()
    )
    if not aggregates:
        raise ValidationError("a facets dataset is read with aggregates, per group or overall")
    order = result_order(plan, [o.name for o in groups + aggregates], error=ValidationError)
    return FacetPlan(columns, filters, groups, aggregates, order, int(plan["limit"]))


def _one_type(field: str, declared: Mapping[str, DeclaredField]) -> str:
    decl = declared.get(field)
    if decl is None:
        raise unknown_facet(field, declared)
    return one_type(field, decl.types, narrow="name the sources that agree in sources")


def _filter(
    c: FacetColumn, f: Mapping[str, Any], declared: Mapping[str, DeclaredField]
) -> FacetPredicate:
    """A `where` condition as a predicate over the field's values under its one declared
    type, the values its column reads, with an enum's values as `declared` lists them."""
    op, decl, typed = f["op"], declared[c.field], (c.type,)
    if op == "is_null":
        return FacetPredicate(c.field, types=typed, negate=True)
    if op == "not_null":
        return FacetPredicate(c.field, types=typed)
    if op == "in":
        if not f.get("values"):
            raise ValidationError(f"in on {c.field!r} needs values")
        values = canonical_values(c.field, decl, f["values"])
        return FacetPredicate(c.field, values=values, types=typed)
    if op != "eq" and op not in _RANGE_OPS:
        raise ValidationError(
            "a facets dataset filters with eq, in, lt, le, gt, ge, is_null or not_null",
            reason="facet_filter_op",
            field=c.field,
        )
    value = f.get("value")
    if value is None:
        raise ValidationError(f"{op} on {c.field!r} needs a value; is_null finds items without one")
    if op == "eq":
        return FacetPredicate(c.field, values=canonical_values(c.field, decl, [value]), types=typed)
    column, _ = range_column(c.field, decl.types)
    bound = range_bound(c.field, c.type, value)
    side, strict = _RANGE_OPS[op]
    if side == "lo":
        return FacetPredicate(c.field, column=column, types=typed, lo=bound, lo_strict=strict)
    return FacetPredicate(c.field, column=column, types=typed, hi=bound, hi_strict=strict)


def _group(c: FacetColumn, g: Mapping[str, Any]) -> FacetOutput:
    bucket = g.get("bucket") or ""
    if bucket and c.type != "datetime":
        raise ValidationError(
            f"bucket {bucket} applies to datetime facets; {c.field!r} is a {c.type} facet"
        )
    name = g.get("name") or c.field
    if c.hidden:  # one group, MASKED, whatever its type: no bucket places a value
        return FacetOutput(name, "string", c)
    kind = "date" if bucket else _RESULT_TYPES.get(c.type, "string")
    return FacetOutput(name, kind, c, bucket=bucket)


def _aggregate(c: FacetColumn | None, a: Mapping[str, Any]) -> FacetOutput:
    fn, name = a["fn"], a["name"]
    if c is None:
        if fn != "count":
            raise ValidationError(f"{fn} needs a column")
        return FacetOutput(name, "number", None, fn=fn)
    if fn in ("count", "count_distinct"):
        return FacetOutput(name, "number", c, fn=fn)
    takes, named = _SUM_TYPES if fn == "sum" else _MEASURE_TYPES
    if c.type not in takes:
        raise ValidationError(
            f"{fn} applies to {named} facets; {c.field!r} is a {c.type} facet",
            reason="aggregate_type",
            field=c.field,
            fn=fn,
        )
    return FacetOutput(name, _RESULT_TYPES[c.type], c, fn=fn)
