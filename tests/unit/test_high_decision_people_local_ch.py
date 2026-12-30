"""The people of a `high` decision on clickhouse-local, over the production definition of
`loom.memory`: a read that serves a row without its value serves none of its people tags,
so the list and its count keep no `high` row under a person filter or a tag filter that
names a people tag, and a count by tag or a report counts no people tag of a `high` row."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.tag_sql import TagFilter
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.domain.decision_filters import DecisionFilter
from server.memory.store import inspect
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

OWNER = "decision:owner:ka"
MAKER = "decision:maker:kb"
TAGS = ["decision", "deploy", OWNER, MAKER]
IDENT = memory_repo.Identity(org="o", namespace="n", agent="*", user_id="*", session_id="*")


def _row(key: str, sensitivity: str, tags: list[str] | None = None) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, status, tags, sensitivity) VALUES"
        f" ('o', 'n', 'bot', '-', '-', '{key}', 'decision', '\"v\"', 1, 'active',"
        f" {tags or TAGS!r}, '{sensitivity}')"
    )


# Two decisions of one owner and one decision maker, one of them `high`.
SETUP = (ddl("memory"), _row("plain", ""), _row("secret", "high"))


async def _listed(**filters: Any) -> tuple[list[str], int]:
    """The keys the list keeps under `filters`, in key order, and its count."""
    ch = LocalCH(*SETUP)
    rows = await memory_repo.list_by_namespace(
        IDENT, ch=ch, scope=WHOLE_NAMESPACE, order_by="memory_key_asc", **filters
    )
    total = await memory_repo.count_by_namespace(IDENT, ch=ch, scope=WHOLE_NAMESPACE, **filters)
    return [r.memory_key for r in rows], total


@pytest.mark.asyncio
@pytest.mark.parametrize("group", [(OWNER,), (MAKER,)])
async def test_a_person_filter_lists_and_counts_no_high_decision(group: tuple[str, ...]) -> None:
    """Fails when the page or the count under `owner` or `decision_maker` keeps the
    person's `high` decision."""
    assert await _listed(decision_filter=DecisionFilter(tag_groups=(group,))) == (["plain"], 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tag_filter",
    [
        TagFilter((OWNER,), "folded_any"),
        TagFilter(("deploy", "Decision:Maker:KB"), "folded_all"),
        TagFilter(("nothing", OWNER), "exact_any"),
    ],
)
async def test_a_tag_filter_naming_a_people_tag_lists_and_counts_no_high_row(
    tag_filter: TagFilter,
) -> None:
    """Fails when a `tags` filter that names a people tag, with any one or with every one
    of its tags, keeps the `high` decision on the page or in the count."""
    assert await _listed(tag_filter=tag_filter) == (["plain"], 1)


@pytest.mark.asyncio
async def test_a_filter_that_names_no_person_keeps_the_high_row() -> None:
    """Fails when a tag filter naming no people tag, or no filter, leaves the `high`
    decision out: it is listed without its value."""
    both = (["plain", "secret"], 2)
    assert await _listed() == both
    assert await _listed(tag_filter=TagFilter(("deploy",), "folded_any")) == both


@pytest.mark.asyncio
async def test_the_most_used_tags_count_no_people_tag_of_a_high_row() -> None:
    """`memory.inspect` counts a view's tags. Fails when a people tag of the `high` row
    is counted, or one of its other tags is not."""
    found = await inspect.view_tags(
        "o", "n", "agent", "bot", "own", scope=WHOLE_NAMESPACE, limit=10, ch=LocalCH(*SETUP)
    )
    assert {r["tag"]: int(r["rows"]) for r in found} == {
        "decision": 2,
        "deploy": 2,
        OWNER: 1,
        MAKER: 1,
    }


@pytest.mark.asyncio
async def test_the_taxonomy_counts_no_people_tag_of_a_high_row() -> None:
    """`namespace.taxonomy` counts a namespace's tags. Fails when a people tag of the
    `high` row is counted, or one of its other tags is not."""
    from server.identity.api.models_namespace_catalog import NamespaceTaxonomyInput
    from server.identity.app import namespace_catalog

    rows = await namespace_catalog._scans(
        LocalCH(*SETUP), NamespaceTaxonomyInput(org="o", namespace="n")
    )
    assert {r["value"]: int(r["count"]) for r in rows if r["kind"] == "tag"} == {
        "decision": 2,
        "deploy": 2,
        OWNER: 1,
        MAKER: 1,
    }


def _reported(text: str) -> list[list[Any]]:
    """The rows `insights.query` reads for the report `text`, each as its values."""
    from server.insights.domain.report import parse
    from server.insights.store.report import statement

    sql, params = statement(parse(text), "loom", "o", "n")
    return [list(r.values()) for r in run(list(SETUP), sql, params)]


def test_a_report_reads_no_people_tag_of_a_high_row() -> None:
    """`insights.query` reads a memory's tags and never its value. Fails when a report
    counts the `high` row under a people tag, keeps it under a filter on one, serves one
    among its `tags`, or drops another of its tags."""
    counted = _reported(
        "SELECT tag, count() AS n FROM memory ARRAY JOIN tags AS tag GROUP BY tag ORDER BY tag"
    )
    assert {tag: int(n) for tag, n in counted} == {"decision": 2, "deploy": 2, OWNER: 1, MAKER: 1}
    named = f"SELECT memory_key FROM memory ARRAY JOIN tags AS tag WHERE tag = '{OWNER}'"
    assert _reported(named) == [["plain"]]
    served = _reported("SELECT memory_key, tags FROM memory ORDER BY memory_key")
    assert served == [["plain", TAGS], ["secret", ["decision", "deploy"]]]


def test_the_statement_form_strips_what_the_helper_strips() -> None:
    """The tags a statement counts of a `high` row are those the read's own helper
    serves, in any case of the prefix. Fails when the two forms disagree."""
    from server.memory.domain.decision_schema import TAGS_WITHOUT_VALUE_SQL, without_people_tags

    tags = ["deploy", "Decision:Owner:ka", MAKER, "decision:outcome-known", "owner:x"]
    rows = run(
        [],
        f"SELECT sensitivity, {TAGS_WITHOUT_VALUE_SQL} AS served FROM (SELECT"
        " arrayJoin(['high', 'medium', '']) AS sensitivity, {tags:Array(String)} AS tags)",
        {"tags": tags},
    )
    kept = without_people_tags(tags)
    assert kept == ["deploy", "decision:outcome-known", "owner:x"]
    assert {r["sensitivity"]: r["served"] for r in rows} == {"high": kept, "medium": tags, "": tags}
