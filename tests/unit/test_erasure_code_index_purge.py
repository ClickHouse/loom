"""A namespace-scope erasure of a code namespace purges the
repository index. The step reads the code tables from the live schema and
runs them through the saga's count-then-mutate (DELETE in every mode,
lightweight on the three content tables, awaited by tag); every table it purges
is a census row the step owns, bar the one a refreshable view rebuilds, and the
static tuple is held to the schema. CH-free."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from server.code.app.index import retire
from server.core import ch_names
from server.core.vectors import code_tables as vector_code_tables
from server.erasure.app import saga_steps
from server.erasure.store import census as erasure_census
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import steps_graph as graph_steps
from server.erasure.store import steps_memory as memory_steps
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
_CREATE = re.compile(
    r"CREATE TABLE\s+(?:IF NOT EXISTS\s+)?`?loom`?\.`?(code_\w+)`?[^\n]*\n(.*?)\n\)", re.S
)


class _StubCH:
    """system.columns answers the table scan; count() answers `count`;
    every mutation is recorded; system.mutations reports done at once."""

    def __init__(self, tables: list[str], count: int = 1) -> None:
        self.tables = tables
        self.count = count
        self.counts: list[tuple[str, dict[str, Any]]] = []
        self.commands: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql, params=None):
        if "system.columns" in sql:
            return [{"table": t, "cols": ["org", "namespace", "x"]} for t in self.tables]
        return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]

    async def query_one(self, sql, params=None):
        self.counts.append((sql, params or {}))
        return {"n": self.count}

    async def execute(self, sql, params=None):
        self.commands.append((sql, params or {}))


def _purge(org: str, namespace: Any, *, ch: Any) -> Any:
    return memory_steps.purge_code_index_by_namespace(
        org,
        namespace,
        code_tables=retire.code_tables_keyed_by_namespace,
        refresh_views=retire.refresh_code_views,
        ch=ch,
    )


def _schema_code_tables_keyed_by_namespace() -> set[str]:
    text = (ROOT / "schemas" / "schema.sql").read_text()
    out: set[str] = set()
    for name, body in _CREATE.findall(text):
        cols = set(re.findall(r"^\s*`(\w+)`", body, re.M))
        if {"org", "namespace"} <= cols:
            out.add(f"loom.{name}")
    return out - retire.KEEP_TABLES - {"loom.code_repos"}


def test_the_step_purges_every_code_table_the_schema_keys_by_namespace() -> None:
    ch = _StubCH(["code_chunks", "code_symbols", "code_summaries", "code_edges"], count=4)
    n = asyncio.run(_purge("o", ["a", "b"], ch=ch))
    assert n == 16
    tables = [
        sql.split("FROM ")[1].split()[0]
        if sql.lstrip().startswith("DELETE FROM")
        else sql.split("ALTER TABLE")[1].split()[0]
        for sql, _ in ch.commands
    ]
    assert tables == [
        "loom.code_chunks",
        "loom.code_symbols",
        "loom.code_summaries",
        "loom.code_edges",
    ]
    # the two wide content tables: lightweight DELETE; the narrow ones: a plain mutation
    kinds = [
        "lightweight" if s.lstrip().startswith("DELETE FROM") else "mutation"
        for s, _ in ch.commands
    ]
    assert kinds == ["lightweight", "mutation", "lightweight", "mutation"]
    for sql, params in ch.commands:
        assert "DELETE" in sql and "UPDATE" not in sql and "tombstoned_at" not in sql
        assert "(org = {org:String} AND namespace IN {ns:Array(String)})" in sql
        assert params["ns"] == ["a", "b"]
    for sql, _ in ch.counts:
        assert " FINAL" not in sql  # no live predicate: every row is the repository's


def test_a_memory_namespace_pays_one_count_per_table_and_issues_nothing() -> None:
    ch = _StubCH(["code_chunks", "code_symbols"], count=0)
    n = asyncio.run(_purge("o", "memory-ns", ch=ch))
    assert n == 0 and ch.commands == [] and len(ch.counts) == 2
    assert all(params["ns"] == "memory-ns" for _, params in ch.counts)
    assert all("namespace = {ns:String}" in sql for sql, _ in ch.counts)


def test_the_step_is_in_the_namespace_saga_and_owns_the_content_tables() -> None:
    names = [name for name, _ in saga_steps._LATE_STEPS_NS]
    # the vocabulary refs anchored in the code namespace leave right after its index
    assert names[-2:] == ["code_index.purge", "ontology_code_refs.purge"]
    assert "code_index.purge" not in {name for name, _ in saga_steps._LATE_STEPS_USER}
    owners = erasure_census.step_owners("namespace")
    assert set(owners["code_index.purge"]) == set(erasure_census.CODE_INDEX_TABLES)
    assert "code_index.purge" not in erasure_census.step_owners(
        "user_id"
    )  # no user axis on the index
    assert "loom.code_chunks" not in erasure_census.census_tables("user_id")
    # residue in a content table re-opens the step on resume
    assert erasure_census.steps_to_reopen({"loom.code_chunks": 3}, "namespace") == {
        "code_index.purge"
    }
    assert erasure_census.steps_to_reopen({"loom.code_summaries": 1}, "namespace") == {
        "code_index.purge"
    }


def test_the_static_table_set_matches_the_schema() -> None:
    """The step reads its tables from system.columns; the registry classifies
    the same set statically. A code table added to the schema without a
    classification fails here, the day it lands."""
    censused = {s.table for s in erasure_census._CENSUS if s.ns_step == "code_index.purge"}
    static = censused | set(erasure_census.STEP_ONLY_TABLES["code_index.purge"])
    assert static == _schema_code_tables_keyed_by_namespace(), (
        static ^ _schema_code_tables_keyed_by_namespace()
    )
    # what stays out is configuration, telemetry or the answer cache, classified apart
    assert "loom.code_repos" in erasure_census.NO_MEMORY_CONTENT
    answers = {s.table: s for s in erasure_census._CENSUS}["loom.code_answers"]
    assert answers.ns_step == answers.user_step == "code_answers.delete"
    # the code telemetry, the hook events included, is the telemetry step's in both scopes
    census = {s.table: s for s in erasure_census._CENSUS}
    for kept in ("loom.code_search_trace", "loom.code_search_outcome", "loom.code_hook_events"):
        assert kept in retire.KEEP_TABLES
        assert census[kept].ns_step == census[kept].user_step == "code_search_trace.delete"
    # run links carry the run's namespace and are the run ledger's step in every scope
    links = census["loom.code_run_links"]
    assert "loom.code_run_links" in retire.KEEP_TABLES
    assert links.ns_step == links.user_step == links.session_step == "run_ledger.delete"
    # Census coverage is independent of which delete form the table supports.
    assert censused & erasure_mutations.LIGHTWEIGHT_PURGE_TABLES == {
        "loom.code_chunks",
        "loom.code_summaries",
        "loom.code_paths_parts",
    }
    assert (
        not set(erasure_census.STEP_ONLY_TABLES["code_index.purge"])
        & erasure_mutations.LIGHTWEIGHT_PURGE_TABLES
    )


def test_a_purge_that_removed_rows_refreshes_the_derived_code_tables(monkeypatch) -> None:
    """code_term_df is rebuilt by its view, not mutated: after a purge the view is
    refreshed so the erased namespace's rows leave now, not at the next hour."""
    started: list[int] = []

    async def fake_refresh(ch):
        started.append(1)
        return ["code_term_df_refresh"]

    monkeypatch.setattr(retire, "refresh_code_views", fake_refresh)
    asyncio.run(_purge("o", "a", ch=_StubCH(["code_chunks"], count=2)))
    assert started == [1]
    started.clear()
    asyncio.run(_purge("o", "a", ch=_StubCH(["code_chunks"], count=0)))
    assert started == []  # nothing removed, nothing to rebuild


def test_the_saga_step_reads_the_code_tables_through_retire(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    async def fake_purge(org, namespace, *, code_tables, refresh_views, ch=None):
        seen.update(
            org=org, namespace=namespace, code_tables=code_tables, refresh_views=refresh_views
        )
        return 7

    freed: list[str] = []

    async def fake_free(org: str, **_: Any) -> int:
        freed.append(org)
        return 2

    monkeypatch.setattr(memory_steps, "purge_code_index_by_namespace", fake_purge)
    monkeypatch.setattr("server.code.app.index.store_sweep.free_org", fake_free)
    # the rows the purge removed and the rows its freeing of the repository's store took
    assert asyncio.run(saga_steps._step_purge_code_index_by_ns("o", "ns")) == 9
    assert freed == ["o"]
    assert seen == {
        "org": "o",
        "namespace": "ns",
        "code_tables": retire.code_tables_keyed_by_namespace,
        "refresh_views": retire.refresh_code_views,
    }


def _asked_in(sql: str) -> bool:
    """The predicate reaches a row by the namespace it was asked in: `namespace` itself,
    not only `memory_namespace`, the memory an answer quoted."""
    return bool(re.search(r"(?<![\w])namespace (=|IN) \{ns:", sql))


def test_the_answer_cache_of_an_erased_code_namespace_is_deleted_with_it() -> None:
    """An answer asked in the erased code namespace carries the repository's code in its
    text, so the step deletes it with the namespace."""
    ch = _StubCH([], count=2)
    n = asyncio.run(graph_steps.delete_code_answers_by_namespace("o", "code-repo", ch=ch))
    assert n == 2
    ((count_sql, count_params),) = ch.counts
    assert "loom.code_answers" in count_sql and _asked_in(count_sql)
    ((delete_sql, delete_params),) = ch.commands
    assert delete_sql.lstrip().startswith("DELETE FROM loom.code_answers")  # lightweight
    assert _asked_in(delete_sql)
    assert count_params["ns"] == delete_params["ns"] == "code-repo"


def test_a_namespace_list_reaches_the_answers_asked_in_any_of_them() -> None:
    ch = _StubCH([], count=1)
    asyncio.run(graph_steps.delete_code_answers_by_namespace("o", ["a", "b"], ch=ch))
    ((delete_sql, delete_params),) = ch.commands
    assert _asked_in(delete_sql) and "namespace = {ns:String}" not in delete_sql
    assert delete_params["ns"] == ["a", "b"]


def test_the_census_counts_the_answers_asked_in_the_erased_namespace() -> None:
    """The residue census reads the same predicate the step deletes by, so an answer left
    asked in the erased namespace fails the erasure instead of passing it."""
    sub = {s.table: s for s in erasure_census._CENSUS}["loom.code_answers"]
    assert sub.ns_pred is not None and _asked_in(sub.ns_pred)
    assert "memory_namespace" in sub.ns_pred  # the memory-quoting answers stay counted
    assert "answer != ''" in sub.ns_pred  # a tombstone holding no text is not residue


class _MetadataCH:
    """Fake CH that filters system.columns/system.tables by database, requested table
    names, engine kind, and non-append refresh targets."""

    def __init__(
        self,
        tables: dict[tuple[str, str], tuple[str, list[str]]],
        *,
        refresh_targets: set[tuple[str, str]] | None = None,
    ) -> None:
        self.tables = tables
        self.refresh_targets = refresh_targets or set()
        self.queries: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        p = dict(params or {})
        self.queries.append((sql, p))
        if "system.columns" not in sql:
            return []
        if "database = {db:String}" in sql:
            db = p["db"]
            wanted = set(p["tables"])
            return [
                {"table": name, "cols": cols}
                for (tdb, name), (engine, cols) in sorted(self.tables.items())
                if tdb == db
                and name in wanted
                and "View" not in engine
                and (tdb, name) not in self.refresh_targets
            ]
        return [
            {"table": name, "cols": cols}
            for (tdb, name), (engine, cols) in sorted(self.tables.items())
            if tdb == ch_names.database()
            and name.startswith("code_")
            and "View" not in engine
            and (tdb, name) not in self.refresh_targets
        ]


def test_purge_covers_mapped_vector_table_outside_code_prefix(monkeypatch) -> None:
    """A vector table mapped outside the code_ prefix is purged alongside the live-schema
    code tables for the erased org and namespace."""
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps({"alt": {"table": "loom.alt_chunks", "dim": 256}}),
    )
    vector_code_tables.reset()
    try:
        ch = _StubCH(["code_chunks", "alt_chunks"], count=2)
        n = asyncio.run(_purge("o", "code-repo", ch=ch))
        assert n == 4
        tables = [
            sql.split("FROM ")[1].split()[0]
            if sql.lstrip().startswith("DELETE FROM")
            else sql.split("ALTER TABLE")[1].split()[0]
            for sql, _ in ch.commands
        ]
        assert tables == ["loom.code_chunks", "loom.alt_chunks"]
        for _, params in ch.commands:
            assert params["org"] == "o"
            assert params["ns"] == "code-repo"
    finally:
        vector_code_tables.reset()


def test_mapped_vector_tables_deduplicate_existing_and_shared_tables(monkeypatch) -> None:
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps(
            {
                "primary": {"table": "loom.code_chunks", "dim": 3072},
                "alt_a": {"table": "alt_chunks", "dim": 256},
                "alt_b": {"table": "loom.alt_chunks", "dim": 256},
                "ext": {"table": "analytics.ext_chunks", "dim": 128},
            }
        ),
    )
    vector_code_tables.reset()
    try:
        ch = _MetadataCH(
            {
                ("loom", "code_chunks"): ("MergeTree", ["org", "namespace", "embedding"]),
                ("loom", "alt_chunks"): ("MergeTree", ["org", "namespace", "embedding"]),
                ("analytics", "ext_chunks"): ("MergeTree", ["org", "namespace", "embedding"]),
            }
        )
        tables = asyncio.run(retire.code_tables_keyed_by_namespace(ch))
        assert tables == ["loom.code_chunks", "analytics.ext_chunks", "loom.alt_chunks"]
    finally:
        vector_code_tables.reset()


def test_mapped_vector_tables_exclude_kept_and_registry_tables(monkeypatch) -> None:
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps(
            {
                "bad_reg": {"table": "loom.code_repos", "dim": 8},
                "bad_keep": {"table": "loom.code_answers", "dim": 8},
            }
        ),
    )
    vector_code_tables.reset()
    try:
        ch = _MetadataCH(
            {
                ("loom", "code_chunks"): ("MergeTree", ["org", "namespace", "embedding"]),
                ("loom", "code_repos"): ("MergeTree", ["org", "namespace", "repo"]),
                ("loom", "code_answers"): ("MergeTree", ["org", "namespace", "answer"]),
            }
        )
        tables = asyncio.run(retire.code_tables_keyed_by_namespace(ch))
        assert tables == ["loom.code_chunks"]
    finally:
        vector_code_tables.reset()


def test_mapped_vector_tables_apply_live_metadata_exclusions(monkeypatch, caplog) -> None:
    """Mapped vector tables are checked against their database's live metadata for
    views, non-append refresh targets, and (org, namespace) columns before purging."""
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps(
            {
                "valid_alt": {"table": "loom.alt_chunks", "dim": 256},
                "refresh_target": {"table": "loom.code_term_df", "dim": 256},
                "view_target": {"table": "loom.alt_view", "dim": 256},
                "missing_ns": {"table": "loom.alt_no_ns", "dim": 256},
                "other_db": {"table": "analytics.ext_chunks", "dim": 128},
            }
        ),
    )
    vector_code_tables.reset()
    try:
        ch = _MetadataCH(
            {
                ("loom", "code_chunks"): ("MergeTree", ["org", "namespace", "embedding"]),
                ("loom", "alt_chunks"): ("MergeTree", ["org", "namespace", "embedding"]),
                ("loom", "code_term_df"): ("MergeTree", ["org", "namespace", "df"]),
                ("loom", "alt_view"): ("MaterializedView", ["org", "namespace", "embedding"]),
                ("loom", "alt_no_ns"): ("MergeTree", ["org", "path"]),
                ("analytics", "ext_chunks"): ("MergeTree", ["org", "namespace", "embedding"]),
            },
            refresh_targets={("loom", "code_term_df")},
        )
        with caplog.at_level("WARNING", logger="server.core.vectors.code_tables"):
            tables = asyncio.run(retire.code_tables_keyed_by_namespace(ch))
        assert tables == ["loom.code_chunks", "analytics.ext_chunks", "loom.alt_chunks"]
        mapped_queries = [q for q in ch.queries if "database = {db:String}" in q[0]]
        assert len(mapped_queries) == 2
        for sql, _ in mapped_queries:
            assert "table IN {tables:Array(String)}" in sql
            assert "engine NOT LIKE '%View%'" in sql
            assert "engine = 'MaterializedView'" in sql
            assert "NOT match(create_table_query" in sql
            assert "if(" in sql and "extract(create_table_query," in sql
            assert r"\\bAPPEND\\b" in sql
        warnings = "\n".join(r.getMessage() for r in caplog.records)
        assert "loom.code_term_df" in warnings
        assert "loom.alt_view" in warnings
        assert "loom.alt_no_ns" in warnings
    finally:
        vector_code_tables.reset()


def test_cross_database_refresh_target_is_excluded_while_same_name_in_other_db_is_purged(
    monkeypatch, caplog
) -> None:
    """A refreshable materialized view in another database targeting analytics.ext_chunks
    excludes analytics.ext_chunks while still purging other_db.ext_chunks."""
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps(
            {
                "refreshed": {"table": "analytics.ext_chunks", "dim": 128},
                "unmanaged": {"table": "other_db.ext_chunks", "dim": 128},
            }
        ),
    )
    vector_code_tables.reset()
    try:
        ch = _MetadataCH(
            {
                ("loom", "code_chunks"): ("MergeTree", ["org", "namespace", "embedding"]),
                ("analytics", "ext_chunks"): ("MergeTree", ["org", "namespace", "embedding"]),
                ("other_db", "ext_chunks"): ("MergeTree", ["org", "namespace", "embedding"]),
            },
            refresh_targets={("analytics", "ext_chunks")},
        )
        with caplog.at_level("WARNING", logger="server.core.vectors.code_tables"):
            tables = asyncio.run(retire.code_tables_keyed_by_namespace(ch))
        assert tables == ["loom.code_chunks", "other_db.ext_chunks"]
        mapped_queries = [q for q in ch.queries if "database = {db:String}" in q[0]]
        assert len(mapped_queries) == 2
        for sql, _ in mapped_queries:
            mv_part = sql.split("engine = 'MaterializedView'")[1]
            assert "WHERE database = {db:String}" not in mv_part
            assert "if(" in mv_part and "database" in mv_part and "= {db:String}" in mv_part
        warnings = "\n".join(r.getMessage() for r in caplog.records)
        assert "analytics.ext_chunks" in warnings
        assert "other_db.ext_chunks" not in warnings
    finally:
        vector_code_tables.reset()


def test_mapped_code_prefixed_target_with_cross_db_refresh_view_is_excluded(
    monkeypatch, caplog
) -> None:
    """A mapped loom.code_* table replaced by a refreshable view in another database
    is excluded by both the prefix query and the mapped-table check."""
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps({"extra": {"table": "loom.code_extra", "dim": 256}}),
    )
    vector_code_tables.reset()
    try:
        ch = _MetadataCH(
            {
                ("loom", "code_chunks"): ("MergeTree", ["org", "namespace", "embedding"]),
                ("loom", "code_extra"): ("MergeTree", ["org", "namespace", "embedding"]),
            },
            refresh_targets={("loom", "code_extra")},
        )
        with caplog.at_level("WARNING", logger="server.core.vectors.code_tables"):
            tables = asyncio.run(retire.code_tables_keyed_by_namespace(ch))
        assert tables == ["loom.code_chunks"]
        prefix_sql = ch.queries[0][0]
        prefix_mv_part = prefix_sql.split("engine = 'MaterializedView'")[1]
        assert "WHERE database = currentDatabase()" not in prefix_mv_part
        assert "if(" in prefix_mv_part and "currentDatabase()" in prefix_mv_part
        mapped_queries = [q for q in ch.queries if "database = {db:String}" in q[0]]
        assert len(mapped_queries) == 1 and mapped_queries[0][1] == {
            "db": "loom",
            "tables": ["code_extra"],
        }
        assert "loom.code_extra" in "\n".join(r.getMessage() for r in caplog.records)
    finally:
        vector_code_tables.reset()


def test_renamed_database_applies_exclusions_dedup_and_census_by_physical_identity(
    monkeypatch,
) -> None:
    """With a renamed CH database, mapped references to that database's registry, kept
    tables, and aliased code tables match by physical (database, table) identity."""
    monkeypatch.setattr(settings, "ch_database", "warehouse")
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps(
            {
                "reg": {"table": "warehouse.code_repos", "dim": 8},
                "links": {"table": "warehouse.code_run_links", "dim": 8},
                "primary": {"table": "warehouse.code_chunks", "dim": 3072},
                "alt_alias": {"table": "loom.alt_chunks", "dim": 256},
                "alt_phys": {"table": "warehouse.alt_chunks", "dim": 256},
            }
        ),
    )
    vector_code_tables.reset()
    try:
        ch = _MetadataCH(
            {
                ("warehouse", "code_chunks"): ("MergeTree", ["org", "namespace", "embedding"]),
                ("warehouse", "code_repos"): ("MergeTree", ["org", "namespace", "repo"]),
                ("warehouse", "code_run_links"): ("MergeTree", ["org", "namespace", "run_id"]),
                ("warehouse", "alt_chunks"): ("MergeTree", ["org", "namespace", "embedding"]),
            }
        )
        tables = asyncio.run(retire.code_tables_keyed_by_namespace(ch))
        assert tables == ["loom.code_chunks", "loom.alt_chunks"]
        assert "warehouse.code_repos" not in tables
        assert "warehouse.code_run_links" not in tables
        assert "warehouse.code_chunks" not in tables
        assert "warehouse.alt_chunks" not in tables
        census_ns = erasure_census.census_tables("namespace")
        owners = erasure_census.step_owners("namespace")["code_index.purge"]
        assert "warehouse.code_repos" not in census_ns and "warehouse.code_repos" not in owners
        assert (
            "warehouse.code_run_links" not in census_ns and "warehouse.code_run_links" not in owners
        )
        assert "warehouse.code_chunks" not in census_ns and "warehouse.code_chunks" not in owners
        assert "loom.alt_chunks" in census_ns and "loom.alt_chunks" in owners
        assert "warehouse.alt_chunks" not in census_ns and "warehouse.alt_chunks" not in owners
    finally:
        vector_code_tables.reset()
