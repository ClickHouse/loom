"""The people of a `high` decision on clickhouse-local, over the production definition of
`loom.memory`: a read that serves a row without its value serves none of its people tags,
so the list and its count keep no `high` row under a person filter or a tag filter that
names a people tag, and a count by tag or a report counts no people tag of a `high` row."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.label_scope import LabelScope
from server.core.tag_sql import TagFilter
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.domain.decision_filters import DecisionFilter
from server.memory.store import inspect
from server.memory.store.past_time import HeadFilters, ScopeQuery, scope_reduction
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
@pytest.mark.parametrize(
    "tag",
    # U+0130 and U+212A lower to an ASCII letter under some case mappings only.
    ["dec\u0130sion:owner:ka", "DEC\u0130S\u0130ON:MAKER:KB", "decision:ma\u212aer:kb"],
)
async def test_a_tag_a_case_mapping_folds_onto_a_people_tag_lists_no_high_row(tag: str) -> None:
    """The any-case match lowers the asked tags in the store. Fails when a tag the store
    may fold onto a people tag keeps the `high` decision on the page or in the count,
    whatever the store's mapping makes of it."""
    keys, total = await _listed(tag_filter=TagFilter((tag,), "folded_any"))
    assert "secret" not in keys and total == len(keys)


def _ns(at: datetime) -> int:
    return int(at.timestamp()) * 1_000_000_000


# A list at the bound, two versions of a key before it and two after; a key written
# again after a delete starts a later life, with a later `created_at`.
V1, V2, BOUND, V3, V4 = (_ns(datetime(2026, 1, 1, hour, tzinfo=UTC)) for hour in (1, 2, 3, 4, 5))
LATER_LIFE = _ns(datetime(2026, 6, 1, tzinfo=UTC))


def _version(
    key: str,
    version: int,
    sensitivity: str,
    *,
    tags: list[str] | None = None,
    deleted: bool = False,
) -> str:
    created = "2026-06-01 00:00:00" if version >= LATER_LIFE else "2026-01-01 01:00:00"
    deleted_at = "'2026-01-01 05:00:00'" if deleted else "NULL"
    return (
        f"('o', 'n', 'bot', '-', '-', '{key}', 'decision', '\"v\"', {version}, 'active',"
        f" '{created}', {deleted_at}, {TAGS if tags is None else tags!r}, '{sensitivity}')"
    )


HISTORY = (
    ddl("memory_versions"),
    ddl("erasure_requests"),
    "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id, memory_key,"
    " memory_type, value, version, status, created_at, tombstoned_at, tags, sensitivity) VALUES "
    + ", ".join(
        [
            # Never `high`.
            _version("plain", V1, ""),
            _version("open", V1, "", tags=["decision", "deploy"]),
            # `high` at the bound.
            _version("now", V1, "high"),
            _version("sealed", V1, "high", tags=["decision", "deploy"]),
            # `high` in an older version only: the head at the bound is not.
            _version("older", V1, "high"),
            _version("older", V2, ""),
            # `high` in a version written after the bound.
            _version("after", V1, ""),
            _version("after", V3, "high"),
            # Deleted after the bound and written again as `high`.
            _version("later", V1, ""),
            _version("later", V4, "", deleted=True),
            _version("later", LATER_LIFE, "high"),
        ]
    ),
)


def _named(tag_filter: TagFilter | None) -> list[str]:
    """The keys the list's reduction names at the bound under `tag_filter`."""
    sql, params = scope_reduction(
        ScopeQuery(
            "o", "n", "*", "*", "*", head=HeadFilters(served=("active",), tag_filter=tag_filter)
        ),
        BOUND,
        scope=WHOLE_NAMESPACE,
        label=LabelScope(targets=("n",)),
        after=None,
        limit=100,
        since_s=BOUND // 1_000_000_000,
        margin_s=60,
        world=None,
    )
    return [r["memory_key"] for r in run(list(HISTORY), sql, params)]


@pytest.mark.parametrize(
    ("tag_filter", "named"),
    [
        (TagFilter((OWNER,), "folded_any"), ["plain"]),
        (TagFilter(("deploy", "Decision:Maker:KB"), "folded_all"), ["plain"]),
        (TagFilter(("deploy",), "folded_any", exclude=(OWNER,)), ["open"]),
    ],
)
def test_a_list_at_another_time_names_no_key_ever_high_under_a_people_tag(
    tag_filter: TagFilter, named: list[str]
) -> None:
    """Fails when the statement of a list at another time, under a tag filter that names
    a people tag among the tags it requires or leaves out, names a key that is `high` at
    the bound, in an older version only, in a version written after the bound, or in a
    later life of the key: the page would judge it and count it in what it covers."""
    assert _named(tag_filter) == named


def test_a_list_at_another_time_names_a_high_key_under_any_other_filter() -> None:
    """Fails when a list at another time whose filter names no people tag, or with no tag
    filter, leaves a `high` key out: it is listed without its value and its people tags."""
    every = ["after", "later", "now", "older", "open", "plain", "sealed"]
    assert _named(None) == every
    assert _named(TagFilter(("deploy",), "folded_any")) == every
    assert _named(TagFilter(("deploy",), "folded_any", exclude=("x",))) == every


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

    sql, params = statement(parse(text), "loom", "o", "n", LabelScope(targets=("n",)))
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
