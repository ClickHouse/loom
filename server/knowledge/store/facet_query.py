"""A resolved facets-dataset plan as one read-only statement over `loom.document_facets`.

The innermost query holds the dataset's rows: one per item of the count set holding a
named field, with an array per field of its distinct live values under the field's
declared type (`f0`, `f1`, ... in `fields` order), read after FINAL so an item's
revisions count once. A mirrored copy counts under its home's item (`item_key_sql`), so
a value both copies hold counts once. A plan with no group joins every other item of the
count set with empty arrays. The outer query groups by `arrayJoin` over a group field's
array, so an item with two values counts once under each and one without a value under
no group, and aggregates each array with an `-OrNullArray` combinator, so a group with no
value of the field answers null. A datetime is measured in epoch milliseconds and
returned as a UTC instant. A hidden column's array is [MASKED] for an item holding a
value of the field and [] otherwise, so a group by it is the one group MASKED, a `count`
of it counts the items holding one, and every other aggregate of it answers null. Every
value is a typed parameter named `fq0`, `fq1`, ..., beside the count set's own.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from server.core.ch import decision_settings
from server.core.field_classes import MASKED
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.facet_counts import item_key_sql
from server.knowledge.domain.facet_query import FacetColumn, FacetOutput, FacetPlan, Pivot
from server.knowledge.domain.item_links import FACET_TABLE
from server.knowledge.store.dataset_query import BUCKET, Params

# The stored column a field's values are read from, by its pivot.
_PIVOT_SQL: Final[Mapping[Pivot, str]] = {
    "text": "value",
    "number": "value_number",
    "time": "toUnixTimestamp64Milli(value_time)",
}
# The interpolated exact quantile (as `statistics.quantiles(method="inclusive")`): the
# same rows give the same value on every run.
_QUANTILES: Final = {"p50": "0.5", "p95": "0.95"}
# What every aggregate of a hidden column but `count` answers.
_HIDDEN_MEASURE: Final = "CAST(NULL AS Nullable(Float64))"


def _group(o: FacetOutput) -> str:
    """A group's value: one of its field's values per row, or the start of its period."""
    assert o.column is not None  # groups are built with one
    value = f"arrayJoin(f{o.column.index})"
    if o.column.hidden or o.column.pivot != "time":
        return value
    instant = f"fromUnixTimestamp64Milli({value}, 'UTC')"
    return BUCKET[o.bucket].format(instant) if o.bucket else instant


def _aggregate(o: FacetOutput) -> str:
    """An aggregate over the group's rows."""
    if o.column is None:  # count, the one aggregate that takes no column
        return "count()"
    values = f"f{o.column.index}"
    if o.fn == "count":
        return f"countIf(notEmpty({values}))"
    if o.column.hidden:
        return _HIDDEN_MEASURE
    if o.fn == "count_distinct":
        return f"uniqExactArray({values})"
    if o.fn in _QUANTILES:
        measured = f"quantileExactInclusiveOrNullArray({_QUANTILES[o.fn]})({values})"
    else:  # sum, avg, min, max
        measured = f"{o.fn}OrNullArray({values})"
    if o.column.pivot == "time":
        return f"fromUnixTimestamp64Milli(toInt64(round({measured})), 'UTC')"
    return measured


def _array(c: FacetColumn, p: Params) -> str:
    """An item's values of column `c` under its declared type: [MASKED] or [] for a hidden
    column."""
    # An Enum8 compared by its name, as a search's facet predicates compare it.
    field, value_type = p.add(c.field, "String"), p.add(c.type, "String")
    held = f"field = {field} AND toString(value_type) = {value_type}"
    if c.hidden:
        return f"if(countIf({held}) > 0, ['{MASKED}'], [])"
    return f"groupUniqArrayIf({_PIVOT_SQL[c.pivot]}, {held})"


def document_count(where: Sequence[str], *, mirrors: bool, has_prefix: bool = False) -> str:
    """Count once across passages and across a readable mirror and its home."""
    key = item_key_sql(mirrors=mirrors)
    if mirrors and has_prefix:
        # Keep the index range from documents.prefix_term. The single prefix it binds
        # must also fit the public URI, which ends before the mirror's storage suffix.
        where = [*where, f"startsWith(tupleElement({key}, 2), {{pfx0:String}})"]
    return f"SELECT uniqExact({key}) AS n FROM loom.chunks WHERE {' AND '.join(where)}"


def compile_facet_plan(
    plan: FacetPlan, where: Sequence[str], params: Mapping[str, Any], *, mirrors: bool
) -> tuple[str, dict[str, Any]]:
    """The statement and its parameters over the count set the chunk terms `where` keep
    (bound by `params`, whose `{org:String}` and `{nss:Array(String)}` it reads, and with
    `mirrors` the home map `item_key_sql` names)."""
    p = Params("fq")
    key = item_key_sql(mirrors=mirrors)
    count_set = f"FROM loom.chunks WHERE {' AND '.join(where)}"
    arrays = [f"{_array(c, p)} AS f{c.index}" for c in plan.columns]
    fields = p.add([c.field for c in plan.columns], "Array(String)")
    rows = (
        f"SELECT {key} AS item, {', '.join(arrays)} FROM {FACET_TABLE} FINAL "
        "WHERE org = {org:String} AND namespace IN {nss:Array(String)} "
        f"AND field IN {fields} AND removed = 0 "
        f"AND (namespace, source_uri) IN (SELECT DISTINCT namespace, source_uri {count_set}) "
        "GROUP BY item"
    )
    if not plan.groups:
        # The rows are then every item of the count set: one holding none of the named
        # fields has no row above, and joins with empty arrays. A group's rows are only
        # items holding a value of its field.
        rows = (
            f"SELECT * FROM (SELECT DISTINCT {key} AS item {count_set}) "
            f"LEFT JOIN ({rows}) USING (item)"
        )
    exprs = [_group(o) for o in plan.groups]
    exprs += [_aggregate(o) for o in plan.aggregates]
    sql = f"SELECT {', '.join(f'{e} AS c{i}' for i, e in enumerate(exprs))} FROM ({rows})"
    if plan.groups:
        sql += " GROUP BY " + ", ".join(f"c{i}" for i in range(len(plan.groups)))
    # The caller's order, then the groups in their order, so groups that tie come back
    # the same way each time a limit cuts them.
    order = [f"c{i}{' DESC' if desc else ''}" for i, desc in plan.order]
    ordered = {i for i, _ in plan.order}
    order += [f"c{i}" for i in range(len(plan.groups)) if i not in ordered]
    if order:
        sql += " ORDER BY " + ", ".join(order)
    # One row past the limit says whether more matched.
    sql += f" LIMIT {p.add(plan.limit + 1, 'UInt32')}"
    if any(o.bucket for o in plan.groups):
        sql += " SETTINGS enable_extended_results_for_datetime_functions = 1"
    return sql, {**params, **p.values}


async def run(
    sql: str, params: dict[str, Any], *, mirrors: bool, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The statement's rows. With `mirrors`, the count set's admission term decides which
    mirrored copies count, so the statement is a decision read."""
    return await (ch or _default_client()).query_all(
        sql, params=params, settings=decision_settings() if mirrors else None
    )
