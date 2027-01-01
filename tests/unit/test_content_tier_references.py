"""References to what content shards replace in Postgres mode
(docs/architecture/content-shards.md#stale-readers): a statement on a cell table the guard
names (`shard_replaced_tables.GUARDED`), a statement on a Postgres table the cutover drops
(`content_cutover.DROPPED_PG`), and an import of `pg_documents`, whose document functions
content shards replace.

Each set is derived from the source tree, so a new reader fails here. A module in it is the
cutover's own (it reads what it copies, inside `shard_replaced_tables.migrating()`), one
ClickHouse-only by construction, or a module the switch still moves (`NOT_MOVED_YET`). The
guard is the backstop: this test is the gate. The switch's later commits move each module of
`NOT_MOVED_YET` onto the shards or mark it ClickHouse-only, and it merges with that ledger
empty; each set is compared exactly, so a module moved leaves its entry stale and fails too.
"""

from __future__ import annotations

import ast
import re
import subprocess
from functools import cache
from pathlib import Path
from typing import Final

from server.core import ch_names, shard_replaced_tables
from server.knowledge.store.content_cutover import DROPPED_PG

ROOT = Path(__file__).resolve().parents[2]

_GUARDED_NAMES = sorted(
    t.removeprefix(f"{ch_names.SCHEMA}.") for t in shard_replaced_tables.GUARDED
)
GUARDED_STATEMENT: Final = re.compile(
    rf"\b(FROM|JOIN|INTO|TABLE)\s+loom\.({'|'.join(_GUARDED_NAMES)})\b"
)
DROPPED_STATEMENT: Final = re.compile(
    rf"\b(FROM|JOIN|INTO|TABLE|UPDATE|EXISTS)\s+loom\.({'|'.join(DROPPED_PG)})\b"
)
PG_DOCUMENTS: Final = "server.knowledge.store.pg_documents"

# The cutover copies from what it names, under `shard_replaced_tables.migrating()`.
CUTOVER: Final = frozenset(
    {"server/knowledge/app/content_cutover.py", "server/knowledge/store/content_cutover.py"}
)
# Their statements read and write tables that `vectors`, `vector_codes`, `vector_centres`
# and segments replace on a shard, so only ClickHouse-only reaches them once their callers
# move (content-tier-cutover part 4).
CLICKHOUSE_ONLY: Final = frozenset(
    {
        "server/core/schema/prechecks.py",
        "server/core/vectors/index/domain.py",
        "server/knowledge/store/chunks.py",
        "server/knowledge/store/vector_copy.py",
        "server/knowledge/store/vector_index.py",
        "server/knowledge/store/vector_recentre.py",
    }
)

# The modules the switch still moves, by what they name.
NOT_MOVED_YET: Final = {
    "guarded": frozenset(
        {
            "server/cli/authority_mover.py",
            "server/cli/instance_export.py",
            "server/cli/instance_import.py",
            "server/cli/instance_mirrored.py",
            "server/core/vectors/index/copy_fill.py",
            "server/core/vectors/index/pg_state.py",
            "server/erasure/store/census.py",
            "server/erasure/store/derived_rows.py",
            "server/erasure/store/exports.py",
            "server/erasure/store/health.py",
            "server/erasure/store/org_deletions.py",
            "server/erasure/store/predicates.py",
            "server/erasure/store/steps_held.py",
            "server/erasure/store/steps_index_vectors.py",
            "server/erasure/store/steps_labels.py",
            "server/erasure/store/steps_memory.py",
            "server/erasure/store/steps_pg.py",
            "server/insights/store/mentor.py",
            "server/knowledge/app/bm25.py",
            "server/knowledge/app/restore_reconcile.py",
            "server/knowledge/app/search.py",
            "server/knowledge/domain/chunk_terms.py",
            "server/knowledge/domain/legal_holds.py",
            "server/knowledge/domain/live_chunks.py",
            "server/knowledge/store/access_sets.py",
            "server/knowledge/store/archive_imports.py",
            "server/knowledge/store/blobs.py",
            "server/knowledge/store/catalog.py",
            "server/knowledge/store/chunk_terms.py",
            "server/knowledge/store/chunk_vector_clear.py",
            "server/knowledge/store/decision_strata.py",
            "server/knowledge/store/discussion_turns.py",
            "server/knowledge/store/document_drafts.py",
            "server/knowledge/store/document_facets.py",
            "server/knowledge/store/document_grep.py",
            "server/knowledge/store/document_label_heads.py",
            "server/knowledge/store/document_links.py",
            "server/knowledge/store/document_marks.py",
            "server/knowledge/store/document_parses.py",
            "server/knowledge/store/document_purge.py",
            "server/knowledge/store/document_text.py",
            "server/knowledge/store/documents.py",
            "server/knowledge/store/facet_query.py",
            "server/knowledge/store/held_items.py",
            "server/knowledge/store/inspect.py",
            "server/knowledge/store/item_derive.py",
            "server/knowledge/store/item_links.py",
            "server/knowledge/store/legal_holds.py",
            "server/knowledge/store/lexical.py",
            "server/knowledge/store/mirrors.py",
            "server/knowledge/store/near_duplicates.py",
            "server/knowledge/store/org_identity.py",
            "server/knowledge/store/past_time.py",
            "server/knowledge/store/restore.py",
            "server/knowledge/store/retired_purge.py",
            "server/knowledge/store/rolling.py",
            "server/knowledge/store/source_access.py",
            "server/knowledge/store/source_candidates.py",
            "server/knowledge/store/source_documents.py",
            "server/knowledge/store/source_governance.py",
            "server/knowledge/store/sources.py",
            "server/knowledge/store/speaker_matches.py",
            "server/knowledge/store/tune.py",
            "server/knowledge/store/vector_method_watch.py",
            "server/knowledge/store/vector_state_copy.py",
            "server/knowledge/workers/retired_purge.py",
            "server/memory/store/curator.py",
            "server/memory/store/decision_sample.py",
            "server/memory/store/decision_sources.py",
            "server/memory/store/learnings.py",
            "server/memory/store/reads.py",
            "server/memory/store/review_queue.py",
            "server/memory/store/term_freq.py",
            "server/observability/integrity_census.py",
            "server/tracker/domain/store_loom.py",
        }
    ),
    "dropped": frozenset(
        {
            "server/cli/authority_mover.py",
            "server/cli/doctor_rollback.py",
            "server/core/pg_cursors.py",
            "server/core/usage_counts.py",
            "server/erasure/store/steps_memory.py",
            "server/erasure/store/steps_pg.py",
            "server/knowledge/domain/owed_originals.py",
            "server/knowledge/domain/sealed_documents.py",
            "server/knowledge/store/document_text.py",
            "server/knowledge/store/pg_datasets.py",
            "server/knowledge/store/pg_documents.py",
            "server/knowledge/store/source_access.py",
            "server/knowledge/store/source_documents.py",
            "server/memory/store/declassify.py",
            "server/memory/store/label_removals.py",
            "server/memory/store/pg_learnings.py",
        }
    ),
    "pg_documents": frozenset(
        {
            "server/boot.py",
            "server/cli/_ch.py",
            "server/cli/authority_mover.py",
            "server/cli/instance_export.py",
            "server/cli/instance_import.py",
            "server/cli/restore.py",
            "server/health.py",
            "server/knowledge/app/catalog_tags.py",
            "server/knowledge/app/content_documents.py",
            "server/knowledge/app/copy_rewrite.py",
            "server/knowledge/app/covering.py",
            "server/knowledge/app/drafts.py",
            "server/knowledge/app/grep.py",
            "server/knowledge/app/ingest_jobs.py",
            "server/knowledge/app/ingest_run.py",
            "server/knowledge/app/inspect.py",
            "server/knowledge/app/move.py",
            "server/knowledge/app/pg_delivery.py",
            "server/knowledge/app/pg_serving.py",
            "server/knowledge/app/restore.py",
            "server/knowledge/app/restore_reconcile.py",
            "server/knowledge/app/speaker_documents.py",
            "server/knowledge/app/texts_boot.py",
            "server/knowledge/app/writes.py",
            "server/knowledge/store/blobs.py",
            "server/knowledge/store/document_purge.py",
            "server/knowledge/store/document_text.py",
            "server/knowledge/store/documents.py",
            "server/knowledge/store/legal_holds.py",
            "server/knowledge/store/pg_datasets.py",
            "server/knowledge/store/shard_heads.py",
            "server/knowledge/store/source_access.py",
            "server/knowledge/store/source_documents.py",
            "server/knowledge/workers/pg_delivery.py",
            "server/knowledge/workers/pg_retention_sweep.py",
        }
    ),
}

# The switch's own modules, which read and write documents on the shards alone.
SWITCHED: Final = (
    "server/knowledge/app/content_ops.py",
    "server/knowledge/app/shard_reads.py",
    "server/knowledge/app/content_search.py",
    "server/knowledge/store/shard_heads.py",
    "server/knowledge/store/shard_segments.py",
)


@cache
def _modules() -> tuple[tuple[str, str], ...]:
    names = subprocess.check_output(["git", "ls-files", "server/*.py"], cwd=ROOT, text=True)
    return tuple((name, (ROOT / name).read_text()) for name in names.split())


def _naming(pattern: re.Pattern[str]) -> set[str]:
    return {name for name, src in _modules() if pattern.search(src)}


def _importing(module: str) -> set[str]:
    package, _, leaf = module.rpartition(".")
    found = set()
    for name, src in _modules():
        if leaf not in src:
            continue
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.ImportFrom) and (
                node.module == module
                or (node.module == package and any(a.name == leaf for a in node.names))
            ):
                found.add(name)
                break
    return found


def test_every_statement_on_a_guarded_table_is_the_cutovers_clickhouse_only_or_listed() -> None:
    found = _naming(GUARDED_STATEMENT)
    assert found - CUTOVER - CLICKHOUSE_ONLY == NOT_MOVED_YET["guarded"]
    assert CLICKHOUSE_ONLY <= found


def test_every_statement_on_a_dropped_postgres_table_is_the_cutovers_or_listed() -> None:
    assert _naming(DROPPED_STATEMENT) - CUTOVER == NOT_MOVED_YET["dropped"]


def test_every_import_of_pg_documents_is_the_cutovers_or_listed() -> None:
    assert _importing(PG_DOCUMENTS) - CUTOVER == NOT_MOVED_YET["pg_documents"]


def test_the_switchs_modules_name_no_replaced_table() -> None:
    sources = dict(_modules())
    for name in SWITCHED:
        assert not GUARDED_STATEMENT.search(sources[name]), name
        assert not DROPPED_STATEMENT.search(sources[name]), name


def test_the_patterns_find_what_they_name() -> None:
    assert GUARDED_STATEMENT.search("SELECT 1 FROM loom.chunks FINAL")
    assert GUARDED_STATEMENT.search("INSERT INTO loom.document_parses (org) VALUES")
    assert not GUARDED_STATEMENT.search("SELECT 1 FROM loom.chunks_other")
    assert not GUARDED_STATEMENT.search("FROM segments WHERE org_id = 1")
    assert DROPPED_STATEMENT.search("DELETE FROM loom.knowledge_heads WHERE org = $1")
    assert not DROPPED_STATEMENT.search("`loom.knowledge_heads` in a comment")
