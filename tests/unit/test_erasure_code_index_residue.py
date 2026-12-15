"""An erasure of a code namespace closes only when its rows are gone from every table the
purge deletes from, whatever ClickHouse reported for the mutation. A part restored from a
backup can answer a delete `is_done` and keep its rows, so the residue census recounts every
purged table. CH-free."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from server.code.app.index import retire
from server.erasure.app.saga_steps import ErasureResidueError
from server.erasure.store import census as erasure_census
from server.erasure.store import steps_memory as memory_steps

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
    assert owned == set(erasure_census.CODE_INDEX_TABLES) | {erasure_census.SEED_DOCUMENTS}
    assert "loom.code_files" in owned and "loom.code_symbols" in owned
    # a table a refreshable view replaces whole is rebuilt, not counted
    assert "loom.code_term_df" not in owned


def test_the_multi_branch_stores_tables_are_classified() -> None:
    """The member rows and the store's statistics are keyed by (org, namespace) and counted
    under `code_index.purge`; the registry, its versions and the writers' pins are no
    namespace's content, named in the census's exemptions."""
    owned = set(erasure_census.step_owners("namespace")["code_index.purge"])
    assert {"loom.code_chunk_members", "loom.code_store_term_df"} <= owned
    for table in ("loom.code_stores", "loom.code_registry_versions", "loom.code_store_intents"):
        assert table not in erasure_census.census_tables("namespace")
        assert table in erasure_census.NO_MEMORY_CONTENT
    # a store step that deletes no table of the census still has to be named
    assert {"code_store.release", "code_store.forget"} <= set(erasure_census.STEP_ONLY_TABLES)
