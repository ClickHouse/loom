"""Build a new SELECT from a checked report. Only catalog names, fixed
operations, fixed expressions and generated slots appear in SQL. Bind all request
values."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.insights.domain import doc_sets
from server.insights.domain.report import Field, Filter, Report, Value
from server.memory.domain.decision_schema import TAGS_WITHOUT_VALUE_SQL

# The catalog columns a report reads through an expression, by table, wherever it names
# them: in a field, in a filter and in its `ARRAY JOIN`. A report reads no memory value,
# so it reads a `high` memory's tags without the people tags of a decision, which name
# its owner and decision maker as its value does.
_READ_AS: Final[Mapping[str, Mapping[str, str]]] = {"memory": {"tags": TAGS_WITHOUT_VALUE_SQL}}


def _bind(params: dict[str, Any], value: Value) -> str:
    name = f"p{len(params)}"
    params[name] = value
    kind = "String" if isinstance(value, str) else "Int64" if isinstance(value, int) else "Float64"
    return f"{{{name}:{kind}}}"


def _filter(params: dict[str, Any], read_as: Mapping[str, str], condition: Filter) -> str:
    test = f"{read_as.get(condition.column, condition.column)} {condition.op}"
    if not condition.values:
        return test
    args = ", ".join(_bind(params, v) for v in condition.values)
    return f"{test} ({args})" if condition.op == "IN" else f"{test} {args}"


def _field(
    params: dict[str, Any], slots: dict[str, str], read_as: Mapping[str, str], field: Field
) -> str:
    if field.cases:
        # A set has six columns: its subquery selects the one a member is matched by.
        tests = [
            f"source_uri IN (SELECT source_uri FROM {doc_sets.table(slots[name])}), "
            f"{_bind(params, label)}"
            for name, label in field.cases
        ]
        return f"multiIf({', '.join(tests)}, {_bind(params, field.other)})"
    expression = read_as.get(field.column, field.column)
    for function in reversed(field.functions):
        expression = f"{function}({expression})"
    return expression


def statement(
    report: Report, db: str, org: str, namespace: str, label: LabelScope | None = None
) -> tuple[str, dict[str, Any]]:
    """Each catalog read carries its own tenant and liveness filters. Only
    document sets resolved for this request can be read without those filters. A
    table whose own rows carry the label columns is read only under `label`, the
    caller's scope over the namespace's own rows, as its whole namespace condition
    (`label_scope.namespaces_sql`), which the forced `FINAL` applies to each key's
    newest version."""
    params: dict[str, Any] = {}
    slots = doc_sets.slots(report.sets)
    if report.compare:
        counts = [
            f"(SELECT count() FROM {doc_sets.table(slots[name])}) AS _r{i}"
            for i, name in enumerate(report.sets)
        ]
        return "SELECT " + ", ".join(counts), params
    where = []
    read_as = _READ_AS.get(report.table.name, {}) if report.table else {}
    if table := report.table:
        source = f"{db}.{table.name}"
        where.append("org = {tenant:String}")
        params["tenant"] = org
        if table.labels == "head":
            if label is None:
                raise ValueError(f"{table.name} is read only under the caller's label scope")
            where.append(label_scope.namespaces_sql(label, params))
        else:
            where.append("namespace = {scope:String}")
            params["scope"] = namespace
        if table.removed_at:
            source += " FINAL"
            where.append(table.live)
    elif report.sets:
        source = doc_sets.table(slots[report.sets[0]])
    else:
        return "SELECT 1", params
    columns = ", ".join(
        f"{_field(params, slots, read_as, field)} AS _r{i}" for i, field in enumerate(report.fields)
    )
    prefix = "SELECT DISTINCT" if report.distinct else "SELECT"
    sql = f"{prefix} {columns} FROM {source}"
    if report.by_tag:
        sql += f" ARRAY JOIN {read_as.get('tags', 'tags')} AS tag"
    where.extend(_filter(params, read_as, condition) for condition in report.filters)
    if where:
        sql += " WHERE " + " AND ".join(where)
    if report.groups:
        sql += " GROUP BY " + ", ".join(f"_r{i}" for i in report.groups)
    if report.order:
        sql += " ORDER BY " + ", ".join(
            f"_r{i} DESC" if desc else f"_r{i} ASC" for i, desc in report.order
        )
    if report.limit is not None:
        sql += " LIMIT " + _bind(params, report.limit)
    return sql, params
