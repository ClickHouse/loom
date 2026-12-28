"""A facets dataset's statement (`facet_query.compile_facet_plan`), the presence read
beside it (`document_facets.presence`) and a search's counts of a field hidden from the
caller (`document_facets.counts`), run on clickhouse-local over the production
`document_facets` and `chunks` tables.

A defect these fail on: an aggregate over raw facet rows, which counts an item's
revisions and a tombstoned value; an item counted once per passage; an item outside the
count set or another namespace counted; a combinator that answers 0 for a group with no
value of the field; a datetime averaged as a DateTime64 or returned in another zone; a
month bucket that wraps; a multi-valued group counted once; a quantile that is not the
interpolated exact one; an overall count that leaves out the items holding none of the
named fields; a value stored under another type than the one declared read as the
field's; and a hidden field's values grouped, measured or counted apart, or an item
holding two of them counted twice."""

from __future__ import annotations

import asyncio
import random
import statistics
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.api.models_query import KnowledgeQueryInput
from server.knowledge.domain.docset import facet_sql
from server.knowledge.domain.facet_counts import DeclaredField, fold_counts
from server.knowledge.domain.facet_query import FacetPlan, resolve_facets
from server.knowledge.store import document_facets
from server.knowledge.store import facet_query as store
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

DECLARED = {
    "component": DeclaredField(frozenset({"keyword"})),
    "created_at": DeclaredField(frozenset({"datetime"})),
    "ttr": DeclaredField(frozenset({"duration"})),
}
FIELDS = ["component", "created_at", "ttr"]


def _facet(uri: str, field: str, value: str, kind: str, **kw: Any) -> str:
    cols: dict[str, str] = {
        "org": "'acme'",
        "namespace": f"'{kw.get('ns', 'eng')}'",
        "field": f"'{field}'",
        "value": f"'{value}'",
        "source_uri": f"'{uri}'",
        "value_type": f"'{kind}'",
        "rule_id": "'r'",
        "revision": "1",
        "actor": "'sync'",
        "source_class": "'external'",
        "removed": str(kw.get("removed", 0)),
        "version": str(kw.get("version", 1)),
    }
    if kind in ("duration", "number"):
        cols["value_number"] = value
    if kind == "datetime":
        cols["value_time"] = f"toDateTime64('{value}', 3, 'UTC')"
    return (
        f"INSERT INTO loom.document_facets ({', '.join(cols)}) VALUES ({', '.join(cols.values())})"
    )


def _chunk(uri: str, idx: int = 0, ns: str = "eng") -> str:
    """One embedded passage of `uri`."""
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, tags, "
        f"embedding_model, embedding_dim, embedding) VALUES ('acme', '{ns}', '{uri}', {idx}, "
        "'text', [], 'm', 3072, arrayWithConstant(3072, toBFloat16(0.1)))"
    )


SETUP = [
    "SET enable_quantized_codec = 1",
    ddl("document_facets"),
    ddl("chunks"),
    # r1, read in two passages, its component written twice, its time to resolve revised:
    # the old value is tombstoned at the revision that wrote the new one.
    _facet("r1", "component", "A", "keyword"),
    _facet("r1", "component", "A", "keyword", version=2),
    _facet("r1", "created_at", "2026-01-05 10:00:00.250", "datetime"),
    _facet("r1", "ttr", "999", "duration"),
    _facet("r1", "ttr", "999", "duration", version=2, removed=1),
    _facet("r1", "ttr", "100", "duration", version=2),
    _chunk("r1", 0),
    _chunk("r1", 1),
    # r2 holds two components.
    _facet("r2", "component", "A", "keyword"),
    _facet("r2", "component", "B", "keyword"),
    _facet("r2", "created_at", "2026-01-20 00:00:00", "datetime"),
    _facet("r2", "ttr", "200", "duration"),
    _chunk("r2"),
    # r3's time to resolve is also stored once under a type the field is not declared as.
    _facet("r3", "component", "B", "keyword"),
    _facet("r3", "created_at", "2026-02-01 00:00:00", "datetime"),
    _facet("r3", "ttr", "400", "duration"),
    _facet("r3", "ttr", "7", "keyword"),
    _chunk("r3"),
    # r4 has no time to resolve, r5 no facet at all.
    _facet("r4", "component", "B", "keyword"),
    _facet("r4", "created_at", "2026-02-15 00:00:00", "datetime"),
    _chunk("r4"),
    _chunk("r5"),
    # r6 has facets but no live passage; r7 lives in another namespace.
    _facet("r6", "component", "A", "keyword"),
    _facet("r6", "ttr", "5000", "duration"),
    _facet("r7", "component", "A", "keyword", ns="ops"),
    _facet("r7", "ttr", "5000", "duration", ns="ops"),
    _chunk("r7", ns="ops"),
]
SCOPE = ["org = {org:String}", "namespace IN {nss:Array(String)}", "embedding_dim > 0"]
BOUND = {"org": "acme", "nss": ["eng"]}


def _plan(
    setup: list[str] | None = None, hidden: frozenset[str] = frozenset(), **kw: Any
) -> tuple[FacetPlan, list[dict[str, Any]]]:
    """The plan of `kw`, the fields of `hidden` hidden, and the rows its statement returns
    over SETUP (or `setup`)."""
    body = {
        "org": "acme",
        "namespace": "eng",
        "datasets": [{"kind": "facets", "fields": FIELDS}],
        **kw,
    }
    plan = resolve_facets(
        KnowledgeQueryInput.model_validate(body).model_dump(exclude={"org", "namespace"}),
        DECLARED,
        hidden=hidden,
    )
    terms, bound = facet_sql(plan.filters)
    sql, params = store.compile_facet_plan(plan, SCOPE + terms, BOUND | bound, mirrors=False)
    return plan, run(setup or SETUP, sql, params)


def _col(name: str) -> dict[str, Any]:
    return {"column": {"column": name}}


def test_document_count_reads_one_item_per_address_in_scope() -> None:
    other = _chunk("outside").replace("'acme'", "'elsewhere'")
    sql = store.document_count(SCOPE, mirrors=False)
    assert run([*SETUP, other], sql, BOUND) == [{"n": 5}]


def test_document_prefix_stops_before_a_mirrors_storage_suffix() -> None:
    sid = "00000000-0000-0000-0000-000000000001"
    setup = [*SETUP, _chunk(f"manual/a#{sid}", ns="mirror")]
    where = ["namespace = 'mirror'", "startsWith(source_uri, {pfx0:String})"]
    params = {"mirrors": ["mirror"], "home_from": [f"mirror#{sid}"], "home_to": ["eng"]}
    sql = store.document_count(where, mirrors=True, has_prefix=True)
    assert run(setup, sql, {**params, "pfx0": "manual/a"}) == [{"n": 1}]
    assert run(setup, sql, {**params, "pfx0": "manual/a#"}) == [{"n": 0}]


def test_groups_count_each_item_once_per_value_and_month() -> None:
    _, rows = _plan(
        group_by=[_col("component"), {**_col("created_at"), "bucket": "month"}],
        aggregates=[
            {"fn": "count", "name": "n"},
            {"fn": "p95", **_col("ttr"), "name": "p95_ttr"},
            {"fn": "count", **_col("ttr"), "name": "with_ttr"},
        ],
    )
    assert [(r["c0"], r["c1"], int(r["c2"]), r["c3"], int(r["c4"])) for r in rows] == [
        ("A", "2026-01-01", 2, pytest.approx(195.0), 2),
        ("B", "2026-01-01", 1, 200.0, 1),
        ("B", "2026-02-01", 2, 400.0, 1),
    ]


def test_an_overall_plan_reads_every_item_of_the_count_set() -> None:
    _, (row,) = _plan(
        aggregates=[
            {"fn": "count", "name": "items"},
            {"fn": "count", **_col("ttr"), "name": "with_ttr"},
            {"fn": "sum", **_col("ttr"), "name": "total"},
            {"fn": "p50", **_col("ttr"), "name": "median"},
            {"fn": "count_distinct", **_col("component"), "name": "components"},
            {"fn": "min", **_col("created_at"), "name": "first"},
            {"fn": "avg", **_col("created_at"), "name": "mean_at"},
        ]
    )
    # r5 holds no facet and still is an item; r6 and r7 are none of the count set's.
    assert int(row["c0"]) == 5 and int(row["c1"]) == 3
    assert (row["c2"], row["c3"], int(row["c4"])) == (700.0, 200.0, 2)
    # Instants in UTC to the millisecond, averaged in epoch milliseconds.
    assert row["c5"] == "2026-01-05 10:00:00.250"
    stamps = [
        datetime(2026, 1, 5, 10, 0, 0, 250_000, UTC),
        datetime(2026, 1, 20, tzinfo=UTC),
        datetime(2026, 2, 1, tzinfo=UTC),
        datetime(2026, 2, 15, tzinfo=UTC),
    ]
    mean_ms = round(statistics.fmean(s.timestamp() * 1000 for s in stamps))
    mean = datetime.fromtimestamp(mean_ms / 1000, UTC)
    assert row["c6"] == f"{mean:%Y-%m-%d %H:%M:%S}.{mean.microsecond // 1000:03d}"


def test_a_group_with_no_value_of_a_field_answers_null() -> None:
    _, (row,) = _plan(
        where=[
            {**_col("component"), "op": "eq", "value": "B"},
            {**_col("created_at"), "op": "gt", "value": "2026-02-10"},
        ],
        group_by=[_col("component")],
        aggregates=[
            {"fn": "sum", **_col("ttr"), "name": "total"},
            {"fn": "p95", **_col("ttr"), "name": "p95"},
            {"fn": "max", **_col("ttr"), "name": "longest"},
            {"fn": "avg", **_col("created_at"), "name": "at"},
        ],
    )
    assert (row["c0"], row["c1"], row["c2"], row["c3"]) == ("B", None, None, None)
    assert row["c4"] == "2026-02-15 00:00:00.000"


def test_filters_keep_the_count_set_and_null_tests_read_presence() -> None:
    _, ranged = _plan(
        where=[{**_col("ttr"), "op": "ge", "value": 150}],
        group_by=[_col("component")],
        aggregates=[{"fn": "count", "name": "n"}],
    )
    assert [(r["c0"], int(r["c1"])) for r in ranged] == [("A", 1), ("B", 2)]
    _, (missing,) = _plan(
        where=[{**_col("ttr"), "op": "is_null"}], aggregates=[{"fn": "count", "name": "n"}]
    )
    assert int(missing["c0"]) == 2  # r4, and r5, which holds no facet
    _, (held,) = _plan(
        where=[{**_col("ttr"), "op": "not_null"}], aggregates=[{"fn": "count", "name": "n"}]
    )
    assert int(held["c0"]) == 3
    _, (none,) = _plan(
        where=[{**_col("component"), "op": "eq", "value": "Z"}],
        aggregates=[{"fn": "count", "name": "n"}, {"fn": "sum", **_col("ttr"), "name": "s"}],
    )
    assert (int(none["c0"]), none["c1"]) == (0, None)


def test_a_value_of_another_type_is_no_value_of_the_field() -> None:
    # r8's only time to resolve is stored as a keyword: its column is empty, and every
    # filter reads it as an item without one.
    setup = [*SETUP, _facet("r8", "ttr", "9", "keyword"), _chunk("r8")]
    aggregates = [{"fn": "count", "name": "n"}, {"fn": "count", **_col("ttr"), "name": "with"}]
    _, (missing,) = _plan(setup, where=[{**_col("ttr"), "op": "is_null"}], aggregates=aggregates)
    assert (int(missing["c0"]), int(missing["c1"])) == (3, 0)  # r4, r5 and r8
    _, (held,) = _plan(setup, where=[{**_col("ttr"), "op": "not_null"}], aggregates=aggregates)
    assert (int(held["c0"]), int(held["c1"])) == (3, 3)  # r1, r2 and r3
    _, (one_of,) = _plan(
        setup, where=[{**_col("ttr"), "op": "eq", "value": 9}], aggregates=aggregates
    )
    assert int(one_of["c0"]) == 0


def test_a_mirrored_copy_counts_as_its_homes_item() -> None:
    sid = "0" * 8 + "-0000-0000-0000-" + "0" * 12
    setup = [
        "SET enable_quantized_codec = 1",
        ddl("document_facets"),
        ddl("chunks"),
        _facet("doc", "component", "A", "keyword"),
        _chunk("doc"),
        _facet(f"doc#{sid}", "component", "A", "keyword", ns="acl-x"),
        _facet(f"doc#{sid}", "ttr", "30", "duration", ns="acl-x"),
        _chunk(f"doc#{sid}", ns="acl-x"),
        _chunk("plain"),
    ]
    bound = {
        "org": "acme",
        "nss": ["acl-x", "eng"],
        "mirrors": ["acl-x"],
        "home_from": [f"acl-x#{sid}"],
        "home_to": ["eng"],
    }
    for grouped in (False, True):
        body = {
            "org": "acme",
            "namespace": "eng",
            "datasets": [{"kind": "facets", "fields": FIELDS}],
            "group_by": [_col("component")] if grouped else [],
            "aggregates": [
                {"fn": "count", "name": "n"},
                {"fn": "count", **_col("ttr"), "name": "timed"},
            ],
        }
        plan = resolve_facets(
            KnowledgeQueryInput.model_validate(body).model_dump(exclude={"org", "namespace"}),
            DECLARED,
        )
        sql, params = store.compile_facet_plan(plan, SCOPE, bound, mirrors=True)
        (row,) = run(setup, sql, params)
        # One item read in its home and its mirror; with no group, `plain` too.
        counted = (int(row["c1"]), int(row["c2"])) if grouped else (int(row["c0"]), int(row["c1"]))
        assert counted == ((1, 1) if grouped else (2, 1))


def test_a_day_bucket_and_an_instant_group_read_in_utc() -> None:
    _, rows = _plan(
        where=[{**_col("component"), "op": "eq", "value": "A"}],
        group_by=[{**_col("created_at"), "bucket": "day", "name": "day"}, _col("created_at")],
        aggregates=[{"fn": "count", "name": "n"}],
    )
    assert [(r["c0"], r["c1"]) for r in rows] == [
        ("2026-01-05", "2026-01-05 10:00:00.250"),
        ("2026-01-20", "2026-01-20 00:00:00.000"),
    ]


def test_more_groups_than_the_limit_are_cut_one_past_it() -> None:
    plan, rows = _plan(
        group_by=[_col("component")], aggregates=[{"fn": "count", "name": "n"}], limit=1
    )
    assert plan.limit == 1 and len(rows) == 2  # one more says the result was cut


def test_quantiles_are_the_interpolated_exact_ones() -> None:
    rng = random.Random(7)
    values = [round(rng.uniform(1, 10_000), 3) for _ in range(41)]
    setup = ["SET enable_quantized_codec = 1", ddl("document_facets"), ddl("chunks")]
    for i, v in enumerate(values):
        setup += [_facet(f"q{i}", "ttr", repr(v), "duration"), _chunk(f"q{i}")]
    _, (row,) = _plan(
        setup,
        aggregates=[
            {"fn": "p50", **_col("ttr"), "name": "p50"},
            {"fn": "p95", **_col("ttr"), "name": "p95"},
        ],
    )
    cuts = statistics.quantiles(values, n=100, method="inclusive")
    assert row["c0"] == pytest.approx(cuts[49])
    assert row["c1"] == pytest.approx(cuts[94])


def test_a_hidden_column_groups_its_items_once_under_masked_and_measures_only_its_count() -> None:
    _, rows = _plan(
        hidden=frozenset({"component", "ttr"}),
        group_by=[_col("component")],
        aggregates=[
            {"fn": "count", "name": "n"},
            {"fn": "count", **_col("ttr"), "name": "timed"},
            {"fn": "sum", **_col("ttr"), "name": "total"},
            {"fn": "count_distinct", **_col("component"), "name": "d"},
        ],
    )
    # r2 holds A and B, and counts once; r5 holds no component.
    assert [(r["c0"], int(r["c1"]), int(r["c2"]), r["c3"], r["c4"]) for r in rows] == [
        ("masked", 4, 3, None, None)
    ]


def test_counts_of_a_hidden_field_answer_one_value_masked() -> None:
    def counted(masked: list[tuple[str, str]]) -> Any:
        rows = asyncio.run(
            document_facets.counts(
                SCOPE,
                BOUND,
                fields=["component"],
                values=5,
                mirrors=False,
                masked=masked,
                ch=LocalCH(*SETUP),
            )
        )
        return fold_counts(rows, ["component"])["component"]

    hidden = counted([("eng", "component")])
    assert (hidden.values, hidden.other_count, hidden.distinct_values, hidden.missing) == (
        (("masked", 4),),
        0,
        1,
        1,
    )
    # A pair of another namespace masks nothing here.
    assert counted([("ops", "component")]).values == (("B", 3), ("A", 2))


def test_presence_counts_the_items_holding_each_field_under_its_type() -> None:
    found = asyncio.run(
        document_facets.presence(
            SCOPE,
            BOUND,
            columns=[("component", "keyword"), ("ttr", "duration"), ("created_at", "keyword")],
            mirrors=False,
            ch=LocalCH(*SETUP),
        )
    )
    # created_at is stored as a datetime, so none holds it as a keyword.
    assert found == {"": 5, "component": 4, "ttr": 3}
