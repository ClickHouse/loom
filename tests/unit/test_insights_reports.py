"""The report compiler owns the statement and binds the authorized scope."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from server.core.errors import DocSetRefusedError, ValidationError
from server.core.label_scope import LabelScope
from server.insights.api.models_analysis import InsightsQueryInput
from server.insights.app import analysis, doc_sets
from server.insights.domain.analysis import TABLES, Table
from server.insights.domain.report import parse
from server.insights.store.report import statement
from server.knowledge.api.models_docset import DocSetSpec


@pytest.mark.parametrize("table", TABLES, ids=lambda table: table.name)
def test_each_source_is_scoped_before_aggregation(table: Table) -> None:
    plan = parse(f"SELECT count() AS n FROM loom.{table.name}")
    label = LabelScope(targets=("space-b",))
    sql, params = statement(plan, "reports", "tenant-a", "space-b", label)
    final = " FINAL" if table.removed_at else ""
    # A table whose rows carry labels takes its whole namespace condition from the scope.
    names = (
        "(namespace = {ls_t0:String})" if table.labels == "head" else "namespace = {scope:String}"
    )
    assert sql == (
        f"SELECT count() AS _r0 FROM reports.{table.name}{final} "
        f"WHERE org = {{tenant:String}} AND {names}"
        + (f" AND {table.live}" if table.removed_at else "")
    )
    named = {"ls_t0" if table.labels == "head" else "scope": "space-b"}
    assert params == {"tenant": "tenant-a", **named}
    assert plan.reads_documents == (table.name == "documents")
    fields = parse(f"SELECT * FROM {table.name}").fields
    assert [f.label() for f in fields] == [c.name for c in table.columns]


def test_values_and_aliases_never_appear_in_the_statement() -> None:
    plan = parse(
        "SELECT actor AS namespace, count(*) AS reports FROM memory "
        "WHERE memory_key = 'it''s my key' AND confidence > 0.25 AND pinned IN (0, 1) "
        "GROUP BY namespace ORDER BY reports DESC LIMIT 37;"
    )
    sql, params = statement(plan, "reports_db", "org-a", "team-b", LabelScope(targets=("team-b",)))
    assert sql == (
        "SELECT actor AS _r0, count() AS _r1 FROM reports_db.memory FINAL "
        "WHERE org = {tenant:String} AND (namespace = {ls_t0:String}) AND tombstoned_at IS NULL "
        "AND memory_key = {p2:String} AND confidence > {p3:Float64} "
        "AND pinned IN ({p4:Int64}, {p5:Int64}) GROUP BY _r0 ORDER BY _r1 DESC LIMIT {p6:Int64}"
    )
    assert params == {
        "tenant": "org-a",
        "ls_t0": "team-b",
        "p2": "it's my key",
        "p3": 0.25,
        "p4": 0,
        "p5": 1,
        "p6": 37,
    }
    assert [f.label() for f in plan.fields] == ["namespace", "reports"]


def test_a_labelled_table_reads_the_namespace_under_the_callers_removals() -> None:
    """A scope that leaves out the namespace's rows that carry a removal the caller does not
    hold, or every row that carries one while the removals are unread, renders its term on
    `reach_removed` after `FINAL`; a table read without a scope is refused."""
    plan = parse("SELECT count() AS n FROM documents")
    lapsed = LabelScope(targets=("team",), unheld={"team": ("other#1:everyone",)})
    sql, params = statement(plan, "db", "o", "team", lapsed)
    assert sql == (
        "SELECT count() AS _r0 FROM db.documents FINAL WHERE org = {tenant:String} AND "
        "(((namespace = {ls_t0:String}) AND NOT hasAny(reach_removed, {ls_u0:Array(String)}))) "
        "AND superseded_at IS NULL"
    )
    assert params == {"tenant": "o", "ls_t0": "team", "ls_u0": ["other#1:everyone"]}
    unread, _ = statement(
        plan, "db", "o", "team", LabelScope(targets=("team",), summary_unread=True)
    )
    assert "AND ((namespace = {ls_t0:String}) AND empty(reach_removed)) AND" in unread
    with pytest.raises(ValueError, match="label scope"):
        statement(plan, "db", "o", "team")


def test_a_report_reads_a_high_memorys_tags_without_its_people_tags() -> None:
    """A report reads no memory value, so wherever it names the `tags` of `memory` (a
    field, a filter, its `ARRAY JOIN`) the statement reads the expression that leaves the
    people tags of a `high` row out. Fails when one of the three reads the stored column,
    or when the tags of `documents`, which are no memory row's, stop being read as
    stored."""
    from server.memory.domain.decision_schema import TAGS_WITHOUT_VALUE_SQL as SERVED

    plan = parse(
        "SELECT memory_key, length(tags) AS n, tag FROM memory ARRAY JOIN tags AS tag "
        "WHERE tags IS NOT NULL AND tag LIKE 'decision:%'"
    )
    label = LabelScope(targets=("team-b",))
    sql, params = statement(plan, "db", "org-a", "team-b", label)
    assert sql == (
        f"SELECT memory_key AS _r0, length({SERVED}) AS _r1, tag AS _r2 FROM db.memory FINAL "
        f"ARRAY JOIN {SERVED} AS tag "
        "WHERE org = {tenant:String} AND (namespace = {ls_t0:String}) AND tombstoned_at IS NULL "
        f"AND {SERVED} IS NOT NULL AND tag LIKE {{p2:String}}"
    )
    assert params == {"tenant": "org-a", "ls_t0": "team-b", "p2": "decision:%"}
    assert [f.label() for f in plan.fields] == ["memory_key", "n", "tag"]
    documents, _ = statement(
        parse("SELECT tags, tag FROM documents ARRAY JOIN tags AS tag"),
        "db",
        "org-a",
        "team-b",
        label,
    )
    assert documents.startswith(
        "SELECT tags AS _r0, tag AS _r1 FROM db.documents FINAL ARRAY JOIN tags AS tag WHERE "
    )


def test_comparison_and_simple_counts_use_only_request_slots() -> None:
    plan = parse("SELECT (SELECT count() FROM docs_red), (SELECT count() FROM docs_blue)")
    assert statement(plan, "db", "o", "n") == (
        "SELECT (SELECT count() FROM docs_s1) AS _r0, (SELECT count() FROM docs_s0) AS _r1",
        {},
    )
    assert plan.reads_documents
    plan = parse("SELECT count() FROM docs_red WHERE source_uri LIKE 'notes/%'")
    assert statement(plan, "db", "o", "n") == (
        "SELECT count() AS _r0 FROM docs_s0 WHERE source_uri LIKE {p0:String}",
        {"p0": "notes/%"},
    )


_FIRST_MATCH = (
    "SELECT multiIf(source_uri IN docs_red, 'red', source_uri IN docs_blue, 'it''s blue', "
    "'neither') AS colour, count() AS n FROM docs_all WHERE title LIKE 'a%' "
    "GROUP BY colour ORDER BY n DESC"
)


def test_a_categorisation_binds_its_labels_and_reads_only_request_slots() -> None:
    # Fails when a document set cannot be split by the first of several sets that holds
    # each member, or when a label or a set's name reaches the statement.
    plan = parse(_FIRST_MATCH)
    assert plan.sets == ("all", "red", "blue") and plan.reads_documents
    assert [f.label() for f in plan.fields] == ["colour", "n"]
    assert statement(plan, "db", "o", "n") == (
        "SELECT multiIf(source_uri IN (SELECT source_uri FROM docs_s2), {p0:String}, "
        "source_uri IN (SELECT source_uri FROM docs_s1), {p1:String}, {p2:String}) AS _r0, "
        "count() AS _r1 FROM docs_s0 WHERE title LIKE {p3:String} "
        "GROUP BY _r0 ORDER BY _r1 DESC",
        {"p0": "red", "p1": "it's blue", "p2": "neither", "p3": "a%"},
    )


def test_a_categorisation_tests_each_set_but_the_one_it_reads_from() -> None:
    # A document a tested set lost falls to a later label; one the set after FROM lost is
    # in no row, so testing that set moves no document.
    assert parse(_FIRST_MATCH).tested == frozenset({"red", "blue"})
    own = parse(
        "SELECT multiIf(source_uri IN docs_all, 'all', source_uri IN docs_red, 'red', 'x') "
        "AS c, count() AS n FROM docs_all GROUP BY c"
    )
    assert own.tested == frozenset({"red"})
    compared = parse("SELECT (SELECT count() FROM docs_red), (SELECT count() FROM docs_blue)")
    assert compared.tested == frozenset()
    assert parse("SELECT count() FROM docs_red WHERE title LIKE 'a%'").tested == frozenset()


@pytest.mark.parametrize(
    ("sql", "counted"),
    [
        (
            "SELECT count() AS n, countDistinct(tag) AS t, uniqExact(title) AS u, "
            "sum(length(title)) AS s, avg(length(title)) AS a, min(dated_at) AS lo, "
            "max(dated_at) AS hi, toString(count()) AS c FROM docs_all ARRAY JOIN tags AS tag",
            (True, True, True, False, False, False, False, False),
        ),
        ("SELECT (SELECT count() FROM docs_red), (SELECT count() FROM docs_blue)", (True, True)),
        (_FIRST_MATCH, (False, True)),
        ("SELECT toStartOfMonth(dated_at) AS m, count() FROM docs_all GROUP BY m", (False, True)),
        ("SELECT * FROM docs_all", (False,) * 6),
    ],
)
def test_a_field_counts_when_a_count_is_its_outermost_function(
    sql: str, counted: tuple[bool, ...]
) -> None:
    # Only a count can only grow with rows a cut set left out; a sum is no count either,
    # since it grows only while every value it adds is not negative.
    assert parse(sql).counted == counted


def test_a_categorisation_reads_only_the_sets_the_call_defines() -> None:
    def checked(names: list[str]) -> list[str]:
        query = InsightsQueryInput(
            org="o", namespace="n", sql=_FIRST_MATCH, doc_sets=dict.fromkeys(names, DocSetSpec())
        )
        return list(doc_sets.checked(query, parse(query.sql)))

    assert checked(["red", "all", "blue"]) == ["all", "blue", "red"]
    with pytest.raises(DocSetRefusedError) as caught:
        checked(["all", "red"])
    assert caught.value.extra == {"reason": "doc_set_unsupplied", "name": "blue"}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM another_table",
        "SELECT value FROM memory",
        "SELECT tombstoned_at FROM memory",
        "SELECT count() FROM documents WHERE superseded_at IS NULL",
        "SELECT unlisted_function(actor) FROM memory",
        "SELECT count() FROM memory SETTINGS max_threads = 1",
        "SELECT count() FROM memory; SELECT 1",
        "SELECT count() FROM documents GROUP BY missing",
        "SELECT count() FROM docs_a JOIN docs_b USING (source_uri)",
        "SELECT count() FROM docs_a WHERE title = 'unfinished",
        "SELECT " + "min(" * 4900,
        "SELECT multiIf(source_uri IN docs_a, 'a', 'b') AS c, count() FROM documents GROUP BY c",
        "SELECT multiIf(source_uri IN docs_a, 'a', 'b'), count() FROM docs_c",
        "SELECT multiIf(source_uri IN docs_a, 1, 0) AS c FROM docs_c",
        "SELECT multiIf(title IN docs_a, 'a', 'b') AS c FROM docs_c",
        "SELECT multiIf(source_uri IN docs_a, 'a') AS c FROM docs_c",
        "SELECT multiIf('b') AS c FROM docs_c",
        "SELECT multiIf(source_uri IN (SELECT 1), 'a', 'b') AS c FROM docs_c",
        "SELECT toString(multiIf(source_uri IN docs_a, 'a', 'b')) AS c FROM docs_c",
        # A set is read only after FROM, in a comparison or in a categorisation's test:
        # no filter or negation tests one, so a cut set can raise no other count.
        "SELECT count() FROM docs_a WHERE source_uri IN docs_b",
        "SELECT count() FROM docs_a WHERE source_uri NOT IN docs_b",
        "SELECT count() FROM docs_a WHERE NOT source_uri IN docs_b",
        "SELECT multiIf(source_uri NOT IN docs_a, 'a', 'b') AS c FROM docs_c",
        "SELECT multiIf(NOT source_uri IN docs_a, 'a', 'b') AS c FROM docs_c",
    ],
)
async def test_unsupported_requests_never_start_a_read(
    sql: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert analysis.settings.ch_analysis_enabled
    monkeypatch.setattr(analysis, "_ready", True)
    blocked = AsyncMock(side_effect=AssertionError("started a read"))
    monkeypatch.setattr(analysis.field_masking, "refuse_hidden", blocked)
    monkeypatch.setattr(analysis.store, "run_statement", blocked)
    monkeypatch.setattr(analysis.doc_sets, "resolve", blocked)
    with pytest.raises(ValidationError, match="report SELECT"):
        await analysis.handle_insights_query(InsightsQueryInput(org="o", namespace="n", sql=sql))
    blocked.assert_not_awaited()
