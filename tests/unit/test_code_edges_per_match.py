"""edges_for_symbols(per_match=k) emits `LIMIT k BY <match column>` after the
ORDER BY and before the flat LIMIT, in the direction's own column, and omits
it when unset."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.store.index import CodeRepo
from tests.unit import clickhouse_local


class _StubCH:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, params or {}))
        return []


def _norm(sql: str) -> str:
    return " ".join(sql.split())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ranking",
    [
        {"per_match": 2},
        {"first_paths": ["a.py"]},
        {"own_first": True},
        {"caller_revision": "a" * 40, "with_revision": True},
    ],
)
async def test_unordered_read_refuses_ranking_options(ranking: dict[str, Any]) -> None:
    ch = _StubCH()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    direction = "callers" if "caller_revision" in ranking else "callees"
    with pytest.raises(ValueError, match="ranked edges require ordering"):
        await repo.edges_for_symbols(
            "o", "n", ["s1"], direction=direction, ordered=False, **ranking
        )
    assert ch.calls == []


@pytest.mark.asyncio
async def test_per_match_caps_rows_per_matched_symbol_in_the_directions_column() -> None:
    ch = _StubCH()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    await repo.edges_for_symbols(
        "o", "n", ["s1", "s2"], direction="callees", limit=500, per_match=12
    )
    sql, params = ch.calls[0]
    n = _norm(sql)
    assert (
        "ORDER BY tier DESC, confidence DESC, path, line, to_qualified_name, from_qualified_name, "
        "to_symbol_id, from_symbol_id LIMIT {per_match:UInt32} BY from_symbol_id LIMIT {limit:UInt32}"
        in n
    )
    assert params["per_match"] == 12 and params["limit"] == 500

    await repo.edges_for_symbols("o", "n", ["s1"], direction="callers", per_match=3)
    sql, params = ch.calls[1]
    assert "LIMIT {per_match:UInt32} BY to_symbol_id" in _norm(sql)


@pytest.mark.asyncio
async def test_first_paths_order_their_call_sites_ahead_of_tier_and_confidence() -> None:
    ch = _StubCH()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    await repo.edges_for_symbols(
        "o", "n", ["s1"], direction="callers", tests_only=True, first_paths=["tests/test_a.py"]
    )
    sql, params = ch.calls[0]
    assert "ORDER BY has({first_paths:Array(String)}, path) DESC, tier DESC, confidence DESC" in (
        _norm(sql)
    )
    assert params["first_paths"] == ["tests/test_a.py"]

    await repo.edges_for_symbols("o", "n", ["s1"], direction="callers", tests_only=True)
    sql, params = ch.calls[1]
    assert "ORDER BY tier DESC, confidence DESC, path, line" in _norm(sql)
    assert "first_paths" not in params and "first_paths" not in sql


@pytest.mark.asyncio
async def test_test_paths_named_reads_the_file_table_for_the_stems_and_their_directories() -> None:
    ch = _StubCH()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    assert await repo.test_paths_named("o", "n", []) == []
    assert ch.calls == []
    await repo.test_paths_named("o", "n", ["app", "app", "blueprints"])
    sql, params = ch.calls[0]
    assert "FROM loom.code_files FINAL" in sql and "ORDER BY named DESC, path" in _norm(sql)
    assert params["stems"] == ["app", "blueprints"]
    assert params["dirs"] == [
        "app",
        "app_tests",
        "test_app",
        "blueprints",
        "blueprints_tests",
        "test_blueprints",
    ]


@pytest.mark.asyncio
async def test_without_per_match_the_statement_is_unchanged() -> None:
    ch = _StubCH()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    await repo.edges_for_symbols("o", "n", ["s1"], direction="callers", limit=1000)
    sql, params = ch.calls[0]
    assert " BY " not in _norm(sql).split("ORDER BY")[1]
    assert "per_match" not in params


@pytest.mark.asyncio
async def test_the_order_is_total_so_a_capped_read_is_reproducible() -> None:
    """(tier, confidence, path, line) ties when one call site has several
    callees; the qualified names close the order so LIMIT and LIMIT BY are
    decided by the data, not by merge order — and the two symbol ids close
    it fully: template instantiations of one name at one
    call line tie on every column before them."""
    ch = _StubCH()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    await repo.edges_for_symbols("o", "n", ["s1"], direction="callees", per_match=3)
    order = _norm(ch.calls[0][0]).split("ORDER BY")[1].split("LIMIT")[0].strip()
    assert order == (
        "tier DESC, confidence DESC, path, line, to_qualified_name, from_qualified_name, "
        "to_symbol_id, from_symbol_id"
    )


@pytest.mark.asyncio
async def test_production_only_leaves_out_test_paths_before_the_limit_in_both_reads() -> None:
    from server.code.domain.index.test_gate import TEST_PATH_PATTERN

    ch = _StubCH()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    await repo.edges_for_symbols(
        "o", "n", ["s1"], direction="callers", limit=500, production_only=True
    )
    await repo.live_call_misses_for_names("o", "n", ["get"], limit=500, production_only=True)
    for sql, params in ch.calls:
        n = _norm(sql)
        where = n.index("AND NOT match(path, {test_path_pattern:String})")
        assert where < n.index("LIMIT {limit:UInt32}")
        assert params["test_path_pattern"] == TEST_PATH_PATTERN

    with pytest.raises(ValueError):
        await repo.edges_for_symbols(
            "o", "n", ["s1"], direction="callers", tests_only=True, production_only=True
        )


@pytest.mark.asyncio
async def test_callers_filter_the_winning_version_before_ranking() -> None:
    ch = _StubCH()
    await CodeRepo(ch).edges_for_symbols(  # type: ignore[arg-type]
        "o",
        "n",
        ["x", "y"],
        direction="callers",
        caller_revision="a" * 40,
        with_revision=True,
        with_sites=True,
        sites_per_caller=3,
    )
    query, params = ch.calls[0]
    sql = _norm(query)
    # Key columns alone ahead of FINAL; the newest version's checks after it.
    assert (
        "FROM loom.code_edges FINAL PREWHERE org = {org:String} AND namespace = {ns:String} "
        "AND to_symbol_id IN {ids:Array(String)} AND edge_kind IN {kinds:Array(String)} "
        "WHERE is_live = 1 AND confidence >= {minc:Float32} "
        "AND indexed_commit = {source_revision:String} ORDER BY"
    ) in sql
    assert "argMax" not in sql and "GROUP BY" not in sql and "SETTINGS" not in sql
    assert "arraySlice(site_ranges, 1, 33) AS site_ranges" in sql
    assert (
        "from_symbol_id, edge_kind LIMIT {caller_sites:UInt32} BY from_symbol_id LIMIT {limit:UInt32}"
        in sql
    )
    assert params["caller_sites"] == 3 and params["ids"] == ["x", "y"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "paths",
    [
        {"tests_only": True},
        {"production_only": True},
        {"outside": ("src/a.py", "tests/")},
    ],
)
async def test_callers_filter_paths_ahead_of_final_and_callees_take_none(
    paths: dict[str, Any],
) -> None:
    """A path is a key column, so its filter sits in the PREWHERE; the callee read keeps
    one WHERE, with no FINAL and no PREWHERE, for the by_from projection."""
    ch = _StubCH()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    await repo.edges_for_symbols("o", "n", ["x"], direction="callers", **paths)
    await repo.edges_for_symbols("o", "n", ["x"], direction="callees", **paths)
    callers, callees = (_norm(sql) for sql, _ in ch.calls)
    key_filter = callers.split(" PREWHERE ", 1)[1].split(" WHERE ", 1)[0]
    assert "path" in key_filter and "is_live" not in key_filter
    assert callers.split(" WHERE ", 1)[1].startswith("is_live = 1 AND confidence >= ")
    assert "FINAL" not in callees and "PREWHERE" not in callees
    assert "path" in callees.split(" WHERE ", 1)[1].split(" GROUP BY ", 1)[0]


@pytest.mark.asyncio
@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_newer_caller_can_disappear_change_commit_or_lose_confidence() -> None:
    columns = """INSERT INTO loom.code_edges
        (org,namespace,tier,edge_kind,to_symbol_id,from_symbol_id,path,line,
         from_qualified_name,to_qualified_name,confidence,indexed_commit,tombstoned_at,version,site_ranges)"""
    prior = (
        columns
        + """
        SELECT 'o','n','scip','calls','x',toString(number),'a.py',number,
               'before','target',1,repeat('a',40),NULL,1,[(1,2)]
        FROM numbers(5)"""
    )
    update = (
        columns
        + """
        SELECT 'o','n','scip','calls','x',toString(number),'a.py',number,
               'after','current',if(number=1,0.25,0.875),repeat(if(number=2,'b','a'),40),
               if(number=0,toDateTime(42),NULL),2,arrayWithConstant(37,(7,8))
        FROM numbers(5)"""
    )
    other = (
        columns
        + """
        SELECT 'o','elsewhere','scip','calls','x','0','a.py',0,
               'outside','target',1,repeat('a',40),NULL,3,[(1,2)]"""
    )
    ch = clickhouse_local.LocalCH(clickhouse_local.ddl("code_edges"), prior, update, other)
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    rows = await repo.edges_for_symbols(
        "o",
        "n",
        ["x"],
        direction="callers",
        min_confidence=0.8,
        caller_revision="a" * 40,
        with_revision=True,
        with_sites=True,
        limit=1,
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["from_symbol_id"] == "3" and row["line"] == 3
    assert row["is_live"] == 1 and row["confidence"] == 0.875
    assert row["from_qualified_name"] == "after" and row["to_qualified_name"] == "current"
    assert row["indexed_commit"] == "a" * 40 and len(row["site_ranges"]) == 33
    assert all(tuple(site) == (7, 8) for site in row["site_ranges"])


@pytest.mark.asyncio
@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("per_match", [None, 1])
async def test_incoming_read_and_write_at_the_same_site_have_a_stable_order(
    per_match: int | None,
) -> None:
    # An insert can select rows from its own destination on the same line.
    ch = clickhouse_local.LocalCH(
        clickhouse_local.ddl("code_edges"),
        """
        INSERT INTO loom.code_edges (org,namespace,tier,edge_kind,to_symbol_id,from_symbol_id,path,line)
        VALUES ('o','n','treesitter','writes','table','query','update.sql',2),
               ('o','n','treesitter','reads','table','query','update.sql',2)""",
    )
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    rows = await repo.edges_for_symbols(
        "o",
        "n",
        ["table"],
        direction="callers",
        edge_kinds=["writes", "reads"],
        limit=2 if per_match else 1,
        per_match=per_match,
    )
    assert [r["edge_kind"] for r in rows] == ["reads"]
