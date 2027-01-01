"""`knowledge.query` over a facets dataset: the plan resolved against the declared fields
(`facet_query.resolve_facets`), the statement it compiles to
(`facet_query.compile_facet_plan`) and the handler over faked reads (`facet_reads.query`).
The statement's answers on real SQL are `test_facet_query_sql.py`'s.

A defect these fail on: an aggregate served on a type it does not apply to, a field of two
types read as one of them, a facets dataset read beside another dataset, a join or a
select, a filter op the count set cannot apply, a null test that keeps the items holding
the field, a bucket on a field that is no datetime, a caller's text in the statement, a
receipt without the share of each field or the items read, a receipt whose plan a later
page of the reply changes, a count set that left items out reported complete, a source
name outside the namespace taken, and a read outside the caller-shaped ceilings."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core.ch import caller_shaped_var
from server.core.errors import AuthInsufficientError, ScopeTooLargeError, ValidationError
from server.core.field_classes import Declaration, Held
from server.core.listed_names import quoted_names
from server.identity.app import facet_grouping
from server.knowledge.api.models_query import KnowledgeQueryInput
from server.knowledge.app import coverage_sources, facet_reads, source_access
from server.knowledge.app import query as query_app
from server.knowledge.domain.docset import FacetPredicate
from server.knowledge.domain.facet_counts import DeclaredField
from server.knowledge.domain.facet_query import FacetPlan, resolve_facets
from server.knowledge.store import document_facets, source_rules
from server.knowledge.store import facet_query as store
from server.observability import audit
from tests.unit._field_class_world import classed_world

DECLARED = {
    "component": DeclaredField(frozenset({"keyword"})),
    "release": DeclaredField(frozenset({"version"})),
    "flaky": DeclaredField(frozenset({"boolean"})),
    "points": DeclaredField(frozenset({"number"})),
    "ttr": DeclaredField(frozenset({"duration"})),
    "opened": DeclaredField(frozenset({"datetime"})),
    "mixed": DeclaredField(frozenset({"keyword", "number"})),
    # Two sources list the enum's values, one of them in its own spelling.
    "severity": DeclaredField(frozenset({"enum"}), frozenset({"High", "HIGH", "Low"})),
}
FIELDS = ["component", "release", "flaky", "points", "ttr", "opened"]


def _col(name: str, dataset: str = "") -> dict[str, Any]:
    return {"column": {"dataset": dataset, "column": name}}


def _body(**kw: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "eng",
        "datasets": [{"kind": "facets", "fields": FIELDS}],
        "aggregates": [{"fn": "count", "name": "n"}],
        **kw,
    }


def _resolve(hidden: frozenset[str] = frozenset(), **kw: Any) -> FacetPlan:
    plan = KnowledgeQueryInput.model_validate(_body(**kw)).model_dump(exclude={"org", "namespace"})
    return resolve_facets(plan, DECLARED, hidden=hidden)


def _refused(**kw: Any) -> ValidationError:
    with pytest.raises(ValidationError) as refused:
        _resolve(**kw)
    return refused.value


# ---- the plan, against the declared fields -----------------------------------------


@pytest.mark.parametrize(
    ("fn", "field", "result"),
    [
        ("count", "component", "number"),
        ("count", "opened", "number"),
        ("count_distinct", "release", "number"),
        ("count_distinct", "flaky", "number"),
        ("sum", "points", "number"),
        ("sum", "ttr", "duration"),
        ("avg", "points", "number"),
        ("avg", "ttr", "duration"),
        ("avg", "opened", "datetime"),
        ("min", "ttr", "duration"),
        ("max", "opened", "datetime"),
        ("p50", "points", "number"),
        ("p95", "ttr", "duration"),
        ("p95", "opened", "datetime"),
    ],
)
def test_an_aggregate_takes_the_types_it_applies_to(fn: str, field: str, result: str) -> None:
    (agg,) = _resolve(aggregates=[{"fn": fn, **_col(field), "name": "x"}]).aggregates
    assert (agg.fn, agg.type, agg.column and agg.column.field) == (fn, result, field)


@pytest.mark.parametrize(
    ("fn", "field"),
    [
        ("sum", "opened"),
        ("sum", "component"),
        ("avg", "release"),
        ("min", "flaky"),
        ("max", "component"),
        ("p50", "release"),
        ("p95", "component"),
    ],
)
def test_an_aggregate_refuses_every_other_type(fn: str, field: str) -> None:
    refused = _refused(aggregates=[{"fn": fn, **_col(field), "name": "x"}])
    assert refused.extra == {"reason": "aggregate_type", "field": field, "fn": fn}
    assert refused.message.startswith(f"{fn} applies to number")


def test_a_count_with_no_column_counts_rows_and_no_other_aggregate_may() -> None:
    (agg,) = _resolve().aggregates
    assert (agg.fn, agg.type, agg.column) == ("count", "number", None)
    assert _refused(aggregates=[{"fn": "p95", "name": "x"}]).message == "p95 needs a column"


@pytest.mark.parametrize(
    "plan",
    [
        {"joins": [{"left": _col("component")["column"], "right": _col("ttr")["column"]}]},
        {"select": [{"column": "component"}], "aggregates": []},
        {
            "datasets": [
                {"kind": "facets", "fields": ["component"]},
                {"alias": "o", "source_uri": "repo://orders.csv", "dataset_id": "orders"},
            ]
        },
    ],
)
def test_a_facets_dataset_is_read_alone(plan: dict[str, Any]) -> None:
    refused = _refused(**plan)
    assert refused.extra == {"reason": "facet_dataset_alone"}


def test_a_field_is_declared_once_with_one_type() -> None:
    conflict = _refused(datasets=[{"kind": "facets", "fields": ["mixed"]}])
    assert conflict.extra == {
        "reason": "facet_type_conflict",
        "field": "mixed",
        "types": ["keyword", "number"],
    }
    # The fix a facets dataset's request can make: one namespace, so its sources.
    assert "name the sources that agree in sources" in conflict.message
    unknown = _refused(datasets=[{"kind": "facets", "fields": ["nope"]}])
    assert unknown.extra["reason"] == "unknown_facet"
    assert unknown.extra["declared"] == sorted(DECLARED)


def test_columns_are_the_named_fields_each_once_and_under_the_dataset_alias() -> None:
    plan = _resolve(datasets=[{"kind": "facets", "fields": ["ttr", "component", "ttr"]}])
    assert [(c.index, c.field, c.type, c.pivot) for c in plan.columns] == [
        (0, "ttr", "duration", "number"),
        (1, "component", "keyword", "text"),
    ]
    named = _refused(datasets=[{"kind": "facets", "fields": ["ttr"]}], group_by=[_col("points")])
    assert "name it in fields" in named.message
    assert "no dataset in the plan is called 'x'" in _refused(group_by=[_col("ttr", "x")]).message
    assert _resolve(group_by=[_col("ttr", "d")]).groups[0].name == "ttr"


def test_filters_become_count_set_predicates() -> None:
    plan = _resolve(
        where=[
            {**_col("component"), "op": "in", "values": ["A", "B"]},
            {**_col("points"), "op": "gt", "value": 3},
            {**_col("opened"), "op": "le", "value": "2026-03-01"},
            {**_col("release"), "op": "ge", "value": "26.10"},
            {**_col("ttr"), "op": "is_null"},
            {**_col("flaky"), "op": "not_null"},
            {**_col("flaky"), "op": "eq", "value": True},
        ]
    )
    component, points, opened, release, missing, held, flaky = plan.filters
    # Each reads the field's values under its one declared type, as its column does.
    assert component == FacetPredicate("component", values=("A", "B"), types=("keyword",))
    assert (points.column, points.lo, points.lo_strict, points.hi) == (
        "value_number",
        3.0,
        True,
        None,
    )
    assert (opened.column, opened.hi_strict, opened.lo) == ("value_time", False, None)
    assert (release.column, release.lo, release.lo_strict) == ("value_version", (26, 10), False)
    assert missing == FacetPredicate("ttr", types=("duration",), negate=True)
    assert held == FacetPredicate("flaky", types=("boolean",))
    assert (flaky.values, flaky.types) == (("true",), ("boolean",))
    assert [p.types for p in (points, opened, release)] == [
        ("number",),
        ("datetime",),
        ("version",),
    ]


def test_an_enum_filter_matches_each_spelling_the_sources_list() -> None:
    """Fails when an enum value is matched only as the request spells it, which no item
    stores, or one no source lists is matched against nothing instead of refused."""
    severity = [{"kind": "facets", "fields": ["severity"]}]
    (high,) = _resolve(
        datasets=severity, where=[{**_col("severity"), "op": "eq", "value": "high"}]
    ).filters
    assert high == FacetPredicate("severity", values=("HIGH", "High"), types=("enum",))
    unlisted = _refused(
        datasets=severity, where=[{**_col("severity"), "op": "in", "values": ["medium"]}]
    )
    assert unlisted.extra["reason"] == "facet_value_invalid"


@pytest.mark.parametrize("op", ["ne", "not_in", "contains", "starts_with"])
def test_a_filter_the_count_set_cannot_apply_is_refused(op: str) -> None:
    value: dict[str, Any] = {"values": ["A"]} if op == "not_in" else {"value": "A"}
    refused = _refused(where=[{**_col("component"), "op": op, **value}])
    assert refused.extra == {"reason": "facet_filter_op", "field": "component"}


def test_a_filter_value_its_field_does_not_take_is_refused() -> None:
    assert (
        _refused(where=[{**_col("points"), "op": "eq", "value": "lots"}]).extra["reason"]
        == "facet_value_invalid"
    )
    assert (
        _refused(where=[{**_col("component"), "op": "lt", "value": "B"}]).extra["reason"]
        == "facet_range_type"
    )
    assert "needs a value" in _refused(where=[{**_col("points"), "op": "gt"}]).message
    assert "needs values" in _refused(where=[{**_col("points"), "op": "in"}]).message


def test_groups_take_a_bucket_on_a_datetime_alone() -> None:
    plan = _resolve(
        group_by=[
            _col("component"),
            _col("flaky"),
            _col("points"),
            _col("ttr"),
            _col("opened"),
            {**_col("opened"), "bucket": "month", "name": "month"},
        ]
    )
    assert [(g.name, g.type, g.bucket) for g in plan.groups] == [
        ("component", "string", ""),
        ("flaky", "string", ""),
        ("points", "number", ""),
        ("ttr", "duration", ""),
        ("opened", "datetime", ""),
        ("month", "date", "month"),
    ]
    refused = _refused(group_by=[{**_col("ttr"), "bucket": "day"}])
    assert refused.message == "bucket day applies to datetime facets; 'ttr' is a duration facet"


def test_a_hidden_column_groups_as_one_string_whatever_its_type() -> None:
    plan = _resolve(
        hidden=frozenset({"points", "opened"}),
        group_by=[_col("points"), {**_col("opened"), "bucket": "month", "name": "month"}],
        aggregates=[{"fn": "count", "name": "n"}, {"fn": "p95", **_col("opened"), "name": "p"}],
    )
    assert [(c.field, c.hidden) for c in plan.columns][3:6] == [
        ("points", True),
        ("ttr", False),
        ("opened", True),
    ]
    assert [(g.name, g.type, g.bucket) for g in plan.groups] == [
        ("points", "string", ""),
        ("month", "string", ""),
    ]
    # The aggregate keeps its declared type; the store answers it null.
    assert [(a.name, a.type) for a in plan.aggregates] == [("n", "number"), ("p", "datetime")]


def test_a_plan_needs_aggregates_and_names_its_result_columns_once() -> None:
    assert "read with aggregates" in _refused(aggregates=[]).message
    assert "names of their own: n" in _refused(group_by=[{**_col("ttr"), "name": "n"}]).message
    assert "'nope' is not a result column" in _refused(order_by=[{"by": "nope"}]).message
    plan = _resolve(group_by=[_col("component")], order_by=[{"by": "n", "desc": True}])
    assert plan.order == ((1, True),)


# ---- the statement --------------------------------------------------------------


def test_the_statement_holds_no_caller_text_and_binds_beside_the_count_set() -> None:
    plan = _resolve(
        datasets=[{"kind": "facets", "fields": ["component", "opened", "ttr"]}],
        group_by=[_col("component"), {**_col("opened"), "bucket": "month", "name": "month"}],
        aggregates=[{"fn": "count", "name": "n"}, {"fn": "p95", **_col("ttr"), "name": "p95"}],
        order_by=[{"by": "p95", "desc": True}],
        limit=10,
    )
    where = ["org = {org:String}", "namespace IN {nss:Array(String)}"]
    sql, params = store.compile_facet_plan(
        plan, where, {"org": "acme", "nss": ["eng"]}, mirrors=False
    )
    csw = " AND ".join(where)
    assert sql == (
        "SELECT arrayJoin(f0) AS c0,"
        " toStartOfMonth(fromUnixTimestamp64Milli(arrayJoin(f1), 'UTC')) AS c1, count() AS c2,"
        " quantileExactInclusiveOrNullArray(0.95)(f2) AS c3"
        " FROM (SELECT (namespace, source_uri) AS item,"
        " groupUniqArrayIf(value, field = {fq0:String}"
        " AND toString(value_type) = {fq1:String}) AS f0,"
        " groupUniqArrayIf(toUnixTimestamp64Milli(value_time), field = {fq2:String}"
        " AND toString(value_type) = {fq3:String}) AS f1,"
        " groupUniqArrayIf(value_number, field = {fq4:String}"
        " AND toString(value_type) = {fq5:String}) AS f2"
        " FROM loom.document_facets FINAL WHERE org = {org:String}"
        " AND namespace IN {nss:Array(String)} AND field IN {fq6:Array(String)} AND removed = 0"
        f" AND (namespace, source_uri) IN (SELECT DISTINCT namespace, source_uri FROM loom.chunks"
        f" WHERE {csw}) GROUP BY item)"
        " GROUP BY c0, c1 ORDER BY c3 DESC, c0, c1 LIMIT {fq7:UInt32}"
        " SETTINGS enable_extended_results_for_datetime_functions = 1"
    )
    assert params == {
        "org": "acme", "nss": ["eng"],
        "fq0": "component", "fq1": "keyword", "fq2": "opened", "fq3": "datetime",
        "fq4": "ttr", "fq5": "duration", "fq6": ["component", "opened", "ttr"], "fq7": 11,
    }  # fmt: skip


def test_a_hidden_column_reads_masked_and_only_its_count_is_measured() -> None:
    plan = _resolve(
        hidden=frozenset({"component", "ttr", "opened"}),
        datasets=[{"kind": "facets", "fields": ["component", "opened", "ttr"]}],
        group_by=[_col("component"), {**_col("opened"), "bucket": "month", "name": "month"}],
        aggregates=[
            {"fn": "count", **_col("ttr"), "name": "n"},
            {"fn": "p95", **_col("ttr"), "name": "p95"},
            {"fn": "count_distinct", **_col("component"), "name": "d"},
        ],
    )
    sql, params = store.compile_facet_plan(plan, ["hidden = 0"], {}, mirrors=False)
    assert sql.startswith(
        "SELECT arrayJoin(f0) AS c0, arrayJoin(f1) AS c1, countIf(notEmpty(f2)) AS c2,"
        " CAST(NULL AS Nullable(Float64)) AS c3, CAST(NULL AS Nullable(Float64)) AS c4"
        " FROM (SELECT (namespace, source_uri) AS item,"
        " if(countIf(field = {fq0:String} AND toString(value_type) = {fq1:String}) > 0,"
        " ['masked'], []) AS f0,"
    )
    # No bucket places a hidden instant, and the statement binds no value.
    assert "SETTINGS" not in sql and "toStartOfMonth" not in sql
    assert params["fq2"] == "opened" and params["fq3"] == "datetime"


def test_an_overall_plan_joins_every_item_and_wraps_a_datetime() -> None:
    plan = _resolve(aggregates=[{"fn": "avg", **_col("opened"), "name": "at"}])
    sql, _ = store.compile_facet_plan(plan, ["hidden = 0"], {}, mirrors=True)
    assert sql.startswith(
        "SELECT fromUnixTimestamp64Milli(toInt64(round(avgOrNullArray(f5))), 'UTC') AS c0"
        " FROM (SELECT * FROM (SELECT DISTINCT if(has({mirrors:Array(String)}, namespace)"
    )
    assert "LEFT JOIN (SELECT if(has({mirrors:Array(String)}" in sql
    assert ") USING (item))" in sql
    assert "GROUP BY c" not in sql and "ORDER BY" not in sql and "SETTINGS" not in sql


# ---- the handler ----------------------------------------------------------------


class Reads:
    """The reads a facets query makes, faked: the namespace's live sources and their
    declared fields, the read plan, the count set, the statement and the presence."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sources = {("eng", "tickets"): "sid-t", ("eng", "crashes"): "sid-c"}
        self.kinds = {"tickets": "tracker", "crashes": "crash_reports"}
        self.partial: str | None = None
        self.queries: list[Any] = []
        self.lived: list[Any] = []
        self.declared_of: list[list[tuple[str, str, str]]] = []
        self.ran: list[tuple[str, dict[str, Any], bool]] = []
        self.rows: list[dict[str, Any]] = [{"c0": "A", "c1": 3}, {"c0": "B", "c1": 1}]
        self.present = {"": 5, "component": 4}

        async def live(org: str, namespaces: Any, *, kinds: Any = ()) -> dict[Any, str]:
            self.lived.append(namespaces)
            return {k: v for k, v in self.sources.items() if not kinds or self.kinds[k[1]] in kinds}

        async def declared(
            org: str, sources: Any, **_: Any
        ) -> tuple[dict[str, DeclaredField], bool]:
            self.declared_of.append(list(sources))
            return dict(DECLARED), False

        async def prepare(org: str, namespaces: Any, **_: Any) -> Any:
            return None

        async def count_set(q: Any, plan: Any) -> facet_reads.CountSet:
            self.queries.append(q)
            where = ["org = {org:String}", "namespace IN {nss:Array(String)}"]
            params = {"org": q.org, "nss": list(q.namespaces), "admitted": [("acl-x", "s", 7)]}
            return facet_reads.CountSet(where, params, (), self.partial)

        async def run(sql: str, params: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
            self.ran.append((sql, params, caller_shaped_var.get()))
            return self.rows

        async def presence(where: Any, params: Any, **_: Any) -> dict[str, int]:
            assert caller_shaped_var.get()
            return self.present

        monkeypatch.setattr(coverage_sources, "live_sources", live)
        monkeypatch.setattr(source_rules, "declared_facets", declared)
        monkeypatch.setattr(source_access, "prepare", prepare)
        monkeypatch.setattr(facet_reads, "count_set", count_set)
        monkeypatch.setattr(store, "run", run)
        monkeypatch.setattr(document_facets, "presence", presence)


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Reads:
    return Reads(monkeypatch)


class Grouping:
    """The person field `assignee` declared beside `DECLARED`, person grouping denied in
    `eng` (`denied`, which a test may change), and what the check read and wrote: the
    namespaces of each read of the setting (`asked`) and each audit row."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.denied: tuple[str, ...] = ("eng",)
        self.asked: list[Any] = []
        self.rows: list[tuple[str, str]] = []

        async def declared(
            org: str, sources: Any, **_: Any
        ) -> tuple[dict[str, DeclaredField], bool]:
            return {**DECLARED, "assignee": DeclaredField(frozenset({"person"}))}, False

        async def denied_in(org: str, namespaces: Any) -> tuple[str, ...]:
            self.asked.append(namespaces)
            return self.denied

        async def emit(event_type: str, **kw: Any) -> str:
            self.rows.append((event_type, kw["namespace"]))
            return ""

        monkeypatch.setattr(source_rules, "declared_facets", declared)
        monkeypatch.setattr(facet_grouping, "denied_in", denied_in)
        monkeypatch.setattr(audit, "emit", emit)


@pytest.fixture
def grouping(reads: Reads, monkeypatch: pytest.MonkeyPatch) -> Grouping:
    """Person grouping denied in `eng`, over the faked reads."""
    return Grouping(monkeypatch)


def _query(fields: tuple[str, ...] = ("component", "ttr"), **kw: Any) -> Any:
    body = {
        "datasets": [{"kind": "facets", "fields": list(fields)}],
        "group_by": [_col("component")],
        **kw,
    }
    return asyncio.run(
        query_app.handle_knowledge_query(KnowledgeQueryInput.model_validate(_body(**body)))
    )


def _documents(**options: Any) -> Any:
    return _query(**{"datasets": [{"kind": "documents"}], "group_by": [], **options})


def test_document_count_uses_the_readable_set_and_a_fixed_statement(reads: Reads) -> None:
    reads.rows = [{"n": 3}]
    out = _documents(
        where=[
            {**_col("text", "d"), "op": "contains", "value": "O'Reilly"},
            {**_col("source_uri"), "op": "starts_with", "value": "manual/"},
        ],
        aggregates=[{"fn": "count", "name": "matching_docs"}],
    )
    (q,) = reads.queries
    assert (q.org, q.namespaces) == ("acme", ("eng",))
    assert (q.docset.contains, q.uri_prefixes) == ("O'Reilly", ["manual/"])
    ((sql, params, shaped),) = reads.ran
    assert shaped and "matching_docs" not in sql and "O'Reilly" not in sql
    assert "org = {org:String}" in sql and params["nss"] == ["eng"]
    assert out.complete and out.rows == [[3]] and out.columns[0].name == "matching_docs"
    assert out.receipt.items == 3 and out.receipt.sql == sql
    assert out.receipt.plan["datasets"][0]["kind"] == "documents"


def test_document_count_reports_an_incomplete_read_even_at_zero(reads: Reads) -> None:
    reads.rows = [{"n": 0}]
    reads.partial = "deadline"
    out = _documents()
    assert out.rows == [[0]] and not out.complete and out.incomplete


@pytest.mark.parametrize(
    "options",
    [
        {"datasets": [{"kind": "documents"}, {"kind": "facets", "alias": "x", "fields": ["a"]}]},
        {"select": [_col("text")["column"]]},
        {"group_by": [_col("text")]},
        {"order_by": [{"by": "n"}]},
        {"aggregates": []},
        {"aggregates": [{"fn": "sum", "name": "n"}]},
        {"aggregates": [{"fn": "count", "name": "n", **_col("text")}]},
        {"where": [{**_col("text", "other"), "op": "contains", "value": "abc"}]},
        {"where": [{**_col("text"), "op": "eq", "value": "abc"}]},
        {"where": [{**_col("text"), "op": "contains", "value": 123}]},
        {"where": [{**_col("text"), "op": "contains", "value": ""}]},
        {"where": [{**_col("text"), "op": "contains", "value": "x" * 201}]},
        {"where": [{**_col("source_uri"), "op": "starts_with", "value": "a"}] * 2},
    ],
)
def test_document_counts_never_ignore_unsupported_plan_terms(
    reads: Reads, options: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        _documents(**options)
    assert not reads.queries and not reads.ran


def test_document_count_respects_field_grants(
    reads: Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    classed_world(
        monkeypatch, [Declaration("eng", "component", "customer_id", "facet:tickets/component")]
    )
    with pytest.raises(AuthInsufficientError) as refused:
        _documents(where=[{**_col("text"), "op": "contains", "value": "ACME-7"}])
    assert refused.value.extra["reason"] == "field_class_not_granted"
    assert not reads.queries and not reads.ran


def test_a_facets_query_answers_its_groups_with_a_receipt(reads: Reads) -> None:
    out = _query(limit=1)
    (sql, params, shaped) = reads.ran[0]
    assert shaped  # under the caller-shaped ceilings
    assert [(c.name, c.type) for c in out.columns] == [("component", "string"), ("n", "number")]
    assert (out.rows, out.truncated, out.complete, out.incomplete) == ([["A", 3]], True, True, [])
    receipt = out.receipt
    assert (receipt.sql, receipt.snapshots, receipt.items) == (sql, [], 5)
    assert receipt.coverage == {"component": 0.8, "ttr": 0.0}
    assert receipt.params["fq0"] == "component"
    # A tuple parameter as a JSON array, as every list is.
    assert receipt.params["admitted"] == '[["acl-x", "s", "7"]]'
    assert receipt.plan["datasets"] == [
        {
            "alias": "d",
            "kind": "facets",
            "sources": None,
            "kinds": None,
            "fields": ["component", "ttr"],
        }
    ]
    # A later page of the reply (`reply_offset`) names the plan the first page ran.
    paged = _query(limit=1, reply_chars=900, reply_offset=3, reply_set="0" * 32)
    assert paged.receipt.plan == receipt.plan
    # Every source's fields were read, and no source narrowed the count set.
    assert sorted(reads.declared_of[0]) == [
        ("eng", "crashes", "sid-c"),
        ("eng", "tickets", "sid-t"),
    ]
    q = reads.queries[0]
    assert (q.namespaces, q.tags, q.top_k, q.query_vec) == (("eng",), [], 1, [])


def test_sources_and_kinds_narrow_the_fields_and_the_count_set(reads: Reads) -> None:
    _query(datasets=[{"kind": "facets", "fields": ["component"], "kinds": ["tracker"]}])
    _query(datasets=[{"kind": "facets", "fields": ["component"], "sources": ["crashes"]}])
    assert reads.declared_of == [[("eng", "tickets", "sid-t")], [("eng", "crashes", "sid-c")]]
    assert [q.tags for q in reads.queries] == [
        ["source-id:sid-t", "source:tickets"],
        ["source-id:sid-c", "source:crashes"],
    ]


def test_a_source_name_no_live_source_of_the_namespace_has_is_refused(reads: Reads) -> None:
    # The refusal a search's `sources` answers: the name's place and the names close to it.
    with pytest.raises(ValidationError) as refused:
        _query(
            datasets=[{"kind": "facets", "fields": ["component"], "sources": ["tickets", "crash"]}]
        )
    assert refused.value.extra == {
        "reason": "unknown_source",
        "field": "sources",
        "index": 1,
        "nearest": ["crashes"],
    }
    assert "crashes" in refused.value.message
    with pytest.raises(ValidationError) as of_kind:
        _query(
            datasets=[
                {
                    "kind": "facets",
                    "fields": ["component"],
                    "sources": ["crashes"],
                    "kinds": ["tracker"],
                }
            ]
        )
    # Read among the sources of the kinds named, which the refusal names and ranks over.
    assert "not one of kind 'tracker' this caller can read" in of_kind.value.message
    assert of_kind.value.extra["nearest"] == []
    # A kind is a caller's text: quoted and escaped as the names beside it are.
    odd = ["tracker", "it's\u200b"]
    with pytest.raises(ValidationError) as escaped:
        _query(
            datasets=[
                {"kind": "facets", "fields": ["component"], "sources": ["crashes"], "kinds": odd}
            ]
        )
    assert f"of kinds {quoted_names(odd)} this caller" in escaped.value.message
    assert odd[1] not in escaped.value.message
    # A kind no source has selects none, so no field is declared.
    with pytest.raises(ValidationError) as none:
        _query(datasets=[{"kind": "facets", "fields": ["component"], "kinds": ["wiki"]}])
    assert none.value.extra["reason"] == "unknown_facet"
    assert reads.queries == [] and reads.ran == []


def test_a_namespace_past_the_source_read_bound_is_refused_whatever_it_names(
    reads: Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def over(*_: Any, **__: Any) -> dict[Any, str]:
        raise coverage_sources.SourcesOverBound()

    monkeypatch.setattr(coverage_sources, "live_sources", over)
    with pytest.raises(ScopeTooLargeError) as refused:
        _query(datasets=[{"kind": "facets", "fields": ["component"], "kinds": ["tracker"]}])
    assert refused.value.extra == {"field": "datasets"}
    # Naming sources or kinds does not move the read past its bound, so no hint says to.
    assert "narrow" not in refused.value.message
    assert reads.queries == [] and reads.ran == []


@pytest.mark.parametrize(
    ("partial", "words"),
    [
        ("access_lists", "too many access lists to check"),
        ("sources_unread", "source states could not be read"),
        ("deadline", "ran out of time"),
    ],
)
def test_a_count_set_that_left_items_out_is_not_complete(
    reads: Reads, partial: str, words: str
) -> None:
    reads.partial = partial
    out = _query()
    assert (out.complete, out.incomplete) == (False, [f"facets: some items are left out ({words})"])


def test_an_empty_count_set_has_no_share(reads: Reads) -> None:
    reads.rows, reads.present = [], {}
    out = _query()
    assert (out.rows, out.receipt.items, out.receipt.coverage) == (
        [],
        0,
        {"component": 0.0, "ttr": 0.0},
    )


def test_a_statement_that_fails_cancels_the_other_and_raises_its_own_error(
    reads: Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    cancelled: list[bool] = []

    async def run(sql: str, params: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        await asyncio.sleep(0)  # the presence read has started
        raise ValidationError("past a ceiling", reason="too_large")

    async def presence(where: Any, params: Any, **_: Any) -> dict[str, int]:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return {}

    monkeypatch.setattr(store, "run", run)
    monkeypatch.setattr(document_facets, "presence", presence)
    with pytest.raises(ValidationError) as refused:
        _query()
    assert refused.value.extra == {"reason": "too_large"}
    assert cancelled == [True]


def test_a_facets_query_reads_a_hidden_field_masked_and_refuses_a_filter_on_it(
    reads: Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a field hidden from the caller in the namespace is grouped by its values,
    when a `where` that compares its values reads the count set, which would confirm a
    value, when one that tests whether an item holds a value is refused, or when the
    masking goes uncounted."""
    world = classed_world(
        monkeypatch, [Declaration("eng", "component", "customer_id", "facet:tickets/component")]
    )
    reads.rows = [{"c0": "masked", "c1": 4}]
    out = _query()
    ((sql, _, _),) = reads.ran
    assert "['masked']" in sql and "groupUniqArrayIf(value," not in sql
    assert [(c.name, c.type) for c in out.columns] == [("component", "string"), ("n", "number")]
    assert out.rows == [["masked", 4]]
    assert world.counted == [("customer_id", "aggregate", 1)]
    with pytest.raises(AuthInsufficientError) as refused:
        _query(where=[{**_col("component"), "op": "eq", "value": "ACME-7"}])
    assert refused.value.extra == {"reason": "field_class_not_granted", "field": "component"}
    assert len(reads.queries) == 1  # the refused plan read no count set
    # Whether an item holds a value is served, as the column's count is.
    _query(where=[{**_col("component"), "op": "not_null"}])
    assert "['masked']" in reads.ran[-1][0] and len(reads.queries) == 2
    assert [f.negate for f in reads.queries[-1].docset.facets] == [False]
    _query(where=[{**_col("component"), "op": "is_null"}])
    assert "['masked']" in reads.ran[-1][0] and len(reads.queries) == 3
    assert [f.negate for f in reads.queries[-1].docset.facets] == [True]
    world.held["eng"] = Held(False, frozenset({"customer_id"}))
    _query(where=[{**_col("component"), "op": "eq", "value": "ACME-7"}])
    assert "groupUniqArrayIf(value," in reads.ran[-1][0]


@pytest.mark.parametrize("facets_first", [False, True])
def test_a_plan_mixing_a_facets_dataset_is_refused_before_any_read(
    reads: Reads, facets_first: bool
) -> None:
    # The facets dataset names no live source, which a read would refuse; the mix is
    # refused before that read.
    facets = {"alias": "f", "kind": "facets", "fields": ["component"], "sources": ["other"]}
    slot = {"alias": "o", "source_uri": "repo://orders.csv", "dataset_id": "orders"}
    body = _body(
        datasets=[facets, slot] if facets_first else [slot, facets],
        joins=[{"left": _col("x", "o")["column"], "right": _col("component", "f")["column"]}],
    )
    with pytest.raises(ValidationError) as refused:
        asyncio.run(query_app.handle_knowledge_query(KnowledgeQueryInput.model_validate(body)))
    assert refused.value.extra == {"reason": "facet_dataset_alone"}
    assert (reads.lived, reads.declared_of, reads.queries) == ([], [], [])


def test_a_group_by_a_person_field_is_refused_where_the_namespace_denies_it(
    reads: Reads, grouping: Grouping
) -> None:
    """A group-by over a person field is refused before the count set is read, while an
    aggregate over the field and a filter by one person are no grouping and are served."""
    with pytest.raises(ValidationError) as refused:
        _query(fields=("assignee", "points"), group_by=[_col("assignee")])
    assert refused.value.extra == {
        "reason": "person_grouping_denied",
        "fields": ["assignee"],
        "denied_in": ["eng"],
    }
    assert (reads.queries, reads.ran) == ([], [])
    assert grouping.rows == [("knowledge.person_grouping_refused", "eng")]

    _query(
        fields=("assignee", "component"),
        aggregates=[{"fn": "count_distinct", **_col("assignee"), "name": "people"}],
        where=[{**_col("assignee"), "op": "eq", "value": "u-7f3a"}],
    )
    assert len(reads.ran) == 1 and len(grouping.rows) == 1


def test_a_hidden_person_field_is_refused_where_grouping_is_denied_and_masked_where_allowed(
    reads: Reads,
    monkeypatch: pytest.MonkeyPatch,
    grouping: Grouping,
) -> None:
    """A namespace's denial of person grouping applies before field-class masking: a
    group-by over a person field whose class is hidden from the caller is refused as any
    person grouping there is, before the count set is read and with nothing masked; where
    the namespace allows it, the field groups under `masked`."""
    world = classed_world(
        monkeypatch, [Declaration("eng", "assignee", "contact", "facet:tickets/assignee")]
    )
    with pytest.raises(ValidationError) as refused:
        _query(fields=("assignee", "points"), group_by=[_col("assignee")])
    assert refused.value.extra == {
        "reason": "person_grouping_denied",
        "fields": ["assignee"],
        "denied_in": ["eng"],
    }
    assert (reads.queries, reads.ran, world.counted) == ([], [], [])
    assert grouping.rows == [("knowledge.person_grouping_refused", "eng")]

    grouping.denied = ()
    reads.rows = [{"c0": "masked", "c1": 4}]
    out = _query(fields=("assignee", "points"), group_by=[_col("assignee")])
    assert "['masked']" in reads.ran[-1][0] and out.rows == [["masked", 4]]
    assert world.counted == [("contact", "aggregate", 1)]


def test_a_where_on_a_hidden_field_is_refused_before_a_denied_person_group_by(
    reads: Reads,
    monkeypatch: pytest.MonkeyPatch,
    grouping: Grouping,
) -> None:
    """Fails when a plan that compares a hidden field's values and groups by a person field
    the namespace denies grouping on is judged for person grouping first: it would answer
    the 422 and leave a `knowledge.person_grouping_refused` row for a plan refused for
    another fault. The hidden field's 403 comes first, before the namespace's setting or
    the count set is read."""
    classed_world(
        monkeypatch, [Declaration("eng", "component", "customer_id", "facet:tickets/component")]
    )
    with pytest.raises(AuthInsufficientError) as refused:
        _query(
            fields=("assignee", "component"),
            group_by=[_col("assignee")],
            where=[{**_col("component"), "op": "eq", "value": "ACME-7"}],
        )
    assert refused.value.extra == {"reason": "field_class_not_granted", "field": "component"}
    assert (grouping.asked, grouping.rows, reads.queries, reads.ran) == ([], [], [], [])
