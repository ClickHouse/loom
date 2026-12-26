"""An erasure of a code namespace closes only when its rows are gone from every table the
purge deletes from, whatever ClickHouse reported for the mutation. A part restored from a
backup can answer a delete `is_done` and keep its rows, so the residue census recounts every
purged table. CH-free."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from server.code.app.index import retire
from server.core.vectors import code_tables as vector_code_tables
from server.erasure.app.saga_steps import ErasureResidueError
from server.erasure.store import census as erasure_census
from server.erasure.store import steps_memory as memory_steps
from server.settings import settings

_PURGED = [
    "code_call_sites_unresolved",
    "code_caller_guards",
    "code_chunks",
    "code_chunks_prefix",
    "code_context_packs",
    "code_coverage_files",
    "code_coverage_watches",
    "code_doc_stats",
    "code_edges",
    "code_files",
    "code_gh_items",
    "code_index_state",
    "code_pr_history",
    "code_pr_reviews",
    "code_review_briefs",
    "code_scip_batches",
    "code_scip_parts",
    "code_search_memo",
    "code_summaries",
    "code_symbol_ids",
    "code_symbol_names",
    "code_symbol_stats",
    "code_symbols",
    "code_term_freq",
    "code_test_facets",
    "code_test_map",
    "code_unit_risk",
    "code_unit_signal",
]
_FROM = re.compile(r"(?:DELETE FROM|ALTER TABLE|FROM)\s+(loom\.\w+)")


class _RowsCH:
    """Rows per table. A delete clears its table unless the table is `skipped`, which still
    reports the mutation done: the restored-part case."""

    def __init__(self, tables: list[str], rows: int, skipped: set[str]) -> None:
        self.tables = tables
        self.rows = {f"loom.{t}": rows for t in tables}
        self.skipped = skipped

    async def query_all(self, sql, params=None):
        if "groupUniqArray" in sql:
            return [{"table": t, "cols": ["org", "namespace"]} for t in self.tables]
        if "system.mutations" not in sql:
            return []
        return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]

    async def query_one(self, sql, params=None):
        found = _FROM.search(sql)
        return {"n": self.rows.get(found.group(1), 0) if found else 0}

    async def execute(self, sql, params=None):
        found = _FROM.search(sql)
        if found and found.group(1) not in self.skipped:
            self.rows[found.group(1)] = 0


def _erase_then_count(ch: Any) -> dict[str, int]:
    async def run() -> dict[str, int]:
        await memory_steps.purge_code_index_by_namespace(
            "o",
            "code-repo",
            code_tables=retire.code_tables_keyed_by_namespace,
            refresh_views=retire.refresh_code_views,
            ch=ch,
        )
        return await erasure_census.table_residue("o", "namespace", "code-repo", ch=ch)

    return asyncio.run(run())


def test_a_clean_delete_leaves_no_residue_in_any_purged_table() -> None:
    per_table = _erase_then_count(_RowsCH(_PURGED, rows=3, skipped=set()))
    assert {t: n for t, n in per_table.items() if n} == {}
    assert {f"loom.{t}" for t in _PURGED} <= set(per_table)


def test_a_mutation_reported_done_over_surviving_rows_is_residue_that_names_the_tables() -> None:
    skipped = {"loom.code_files", "loom.code_edges"}
    per_table = _erase_then_count(_RowsCH(_PURGED, rows=3, skipped=skipped))
    assert {t: n for t, n in per_table.items() if n} == {t: 3 for t in skipped}
    message = str(ErasureResidueError(per_table))
    assert "loom.code_files" in message and "loom.code_edges" in message
    # the step that deletes them runs again when the saga resumes
    assert erasure_census.steps_to_reopen({t: 3 for t in skipped}, "namespace") == {
        "code_index.purge"
    }


def test_the_census_counts_every_table_the_purge_deletes_from() -> None:
    owned = set(erasure_census.step_owners("namespace")["code_index.purge"])
    assert owned == set(erasure_census.CODE_INDEX_TABLES)
    assert "loom.code_files" in owned and "loom.code_symbols" in owned
    # a table a refreshable view replaces whole is rebuilt, not counted
    assert "loom.code_term_df" not in owned


def test_mapped_vector_table_residue_is_counted_and_reopens_code_index_purge(monkeypatch) -> None:
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps({"alt": {"table": "loom.alt_chunks", "dim": 256}}),
    )
    vector_code_tables.reset()
    try:
        per_table = _erase_then_count(
            _RowsCH([*_PURGED, "alt_chunks"], rows=3, skipped={"loom.alt_chunks"})
        )
        assert {t: n for t, n in per_table.items() if n} == {"loom.alt_chunks": 3}
        assert "loom.alt_chunks" in str(ErasureResidueError(per_table))
        assert "loom.alt_chunks" in erasure_census.step_owners("namespace")["code_index.purge"]
        assert erasure_census.steps_to_reopen({"loom.alt_chunks": 3}, "namespace") == {
            "code_index.purge"
        }
    finally:
        vector_code_tables.reset()


def test_mapped_vector_table_clean_delete_leaves_no_residue(monkeypatch) -> None:
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps({"alt": {"table": "loom.alt_chunks", "dim": 256}}),
    )
    vector_code_tables.reset()
    try:
        per_table = _erase_then_count(_RowsCH([*_PURGED, "alt_chunks"], rows=3, skipped=set()))
        assert {t: n for t, n in per_table.items() if n} == {}
        assert per_table["loom.alt_chunks"] == 0
    finally:
        vector_code_tables.reset()


class _RowsWithViewsCH(_RowsCH):
    def __init__(self, tables: list[str], *, views: set[str], rows: int, skipped: set[str]) -> None:
        super().__init__(tables, rows=rows, skipped=skipped)
        self.views = views

    async def query_all(self, sql, params=None):
        if "groupUniqArray" in sql:
            wanted = set((params or {}).get("tables") or self.tables)
            return [
                {"table": t, "cols": ["org", "namespace"]}
                for t in self.tables
                if t in wanted and t not in self.views
            ]
        return await super().query_all(sql, params)


def test_mapped_ineligible_view_is_excluded_from_both_purge_and_census(monkeypatch, caplog) -> None:
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps(
            {
                "valid": {"table": "loom.alt_chunks", "dim": 256},
                "view": {"table": "loom.alt_view", "dim": 256},
            }
        ),
    )
    vector_code_tables.reset()
    try:
        ch = _RowsWithViewsCH(
            [*_PURGED, "alt_chunks", "alt_view"],
            views={"alt_view"},
            rows=3,
            skipped=set(),
        )
        with caplog.at_level("WARNING", logger="server.core.vectors.code_tables"):
            for _ in range(2):
                per_table = _erase_then_count(ch)
                assert {t: n for t, n in per_table.items() if n} == {}
                assert per_table["loom.alt_chunks"] == 0
                assert "loom.alt_view" not in per_table
                assert erasure_census.steps_to_reopen(per_table, "namespace") == set()
        warnings = "\n".join(r.getMessage() for r in caplog.records)
        assert "loom.alt_view" in warnings
    finally:
        vector_code_tables.reset()


def test_mapped_code_prefixed_refresh_target_is_excluded_from_both_purge_and_census(
    monkeypatch, caplog
) -> None:
    """When loom.code_extra is mapped and replaced by a refreshable view in another
    database, both purge and census exclude it even if the prefix scan would see it."""

    class _PrefixedRefreshCH(_RowsCH):
        async def query_all(self, sql, params=None):
            if "groupUniqArray" in sql:
                if "database = {db:String}" in sql:
                    wanted = set((params or {}).get("tables") or ())
                    return [
                        {"table": t, "cols": ["org", "namespace"]}
                        for t in self.tables
                        if t in wanted and t != "code_extra"
                    ]
                # Even if a stub ignores the refresh subquery on the prefix scan,
                # the mapped check must still reject loom.code_extra.
                return [{"table": t, "cols": ["org", "namespace"]} for t in self.tables]
            return await super().query_all(sql, params)

    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps(
            {
                "valid": {"table": "loom.alt_chunks", "dim": 256},
                "extra": {"table": "loom.code_extra", "dim": 256},
            }
        ),
    )
    vector_code_tables.reset()
    try:
        ch = _PrefixedRefreshCH(
            [*_PURGED, "alt_chunks", "code_extra"],
            rows=3,
            skipped={"loom.code_extra"},
        )
        with caplog.at_level("WARNING", logger="server.core.vectors.code_tables"):
            assert asyncio.run(retire.code_tables_keyed_by_namespace(ch)) == [
                *[f"loom.{t}" for t in _PURGED],
                "loom.alt_chunks",
            ]
            per_table = _erase_then_count(ch)
            assert {t: n for t, n in per_table.items() if n} == {}
            assert "loom.code_extra" not in per_table
            assert erasure_census.steps_to_reopen(per_table, "namespace") == set()
        assert "loom.code_extra" in "\n".join(r.getMessage() for r in caplog.records)
    finally:
        vector_code_tables.reset()
