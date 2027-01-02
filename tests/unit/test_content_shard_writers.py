"""The ledger of the Postgres-mode writers that content shards replace, and the shard write each
one's call sites switch to (docs/architecture/content-writers.md#shard-writes).

The modules are derived from the source tree by the switch's greps: a statement on a cell table
the stale-reader guard names (`shard_replaced_tables.GUARDED`), a statement on a Postgres table
the cutover drops (`content_cutover.DROPPED_PG`), an import of `pg_documents`, and a write of
either kind of table by a statement, a table constant included. Every module found is in the
ledger: a writer, with the tables it writes and its shard writes or the reason it has none, or
a module that writes none of them (`NOT_WRITERS`). A new module that names such a table fails
here until it is listed, and a writer by statement cannot be listed as no writer.

Two families of writers have no shard writes yet (`PENDING`): move, restore and the mirror and
source-worker syncs; and the per-document tables the effects write. The change that adds the
last of them leaves `PENDING` empty.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import re
import subprocess
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Final

from server.core import ch_names, shard_replaced_tables
from server.knowledge.store.content_cutover import DROPPED_PG

ROOT = Path(__file__).resolve().parents[2]

GUARDED_NAMES: Final = sorted(
    t.removeprefix(f"{ch_names.SCHEMA}.") for t in shard_replaced_tables.GUARDED
)
_TABLES: Final = "|".join([*GUARDED_NAMES, *DROPPED_PG])
GUARDED_STATEMENT: Final = re.compile(
    rf"\b(FROM|JOIN|INTO|TABLE)\s+loom\.({'|'.join(GUARDED_NAMES)})\b"
)
DROPPED_STATEMENT: Final = re.compile(
    rf"\b(FROM|JOIN|INTO|TABLE|UPDATE|EXISTS)\s+loom\.({'|'.join(DROPPED_PG)})\b"
)
PG_DOCUMENTS: Final = "server.knowledge.store.pg_documents"
_VERB: Final = r"(?:INSERT\s+INTO|ALTER\s+TABLE|DELETE\s+FROM|TRUNCATE\s+TABLE|UPDATE)\s+"
# A write naming the table, or a module constant that names it (`TABLE = "loom.chunks"`).
WRITE_STATEMENT: Final = re.compile(_VERB + rf"(?:loom\.)?({_TABLES})\b")
WRITE_CALL: Final = re.compile(rf"insert\w*\(\s*\"loom\.({_TABLES})\"")
TABLE_CONSTANT: Final = re.compile(
    rf"^\s*([A-Z_][A-Z0-9_]*)\s*(?::\s*Final(?:\[str\])?)?\s*=\s*[\"']loom\.({_TABLES})[\"']",
    re.MULTILINE,
)

# The cutover reads what it copies, under `shard_replaced_tables.migrating()`.
CUTOVER: Final = frozenset({"server/knowledge/store/content_cutover.py"})

# Why a writer has no shard twin.
DROPPED: Final = "a Postgres document table step 9 drops; content shards hold its rows"
PUBLICATION: Final = (
    "main's publication of Postgres heads to the cell, which the switch deletes with every "
    "wait on it: a shard's batch commits its own heads"
)
CHUNKS: Final = (
    "the cell's chunk rows or their term rows: a shard's writer builds segments, postings and "
    "term counts from a shard write's cut (`content_documents.Text`); ClickHouse-only keeps it"
)
VECTOR_INDEX: Final = (
    "the cell's vector index, which a shard's writer replaces with its own codes and "
    "training (`content_vectors`, `vector_training`); ClickHouse-only keeps it"
)
PURGE: Final = (
    "a purge of main's retired versions; a shard's masking pass removes an ended version's rows"
)
LABELS: Final = "a document's label head, which a shard serves from its head row's label columns"
ERASURE: Final = (
    "an erasure step on main's tables, which erasure reaches until step 9 records its end "
    "(`content_erasure` erases on shards)"
)


@dataclass(frozen=True)
class Writer:
    """A module that writes one of the replaced tables: `tables`, and the shard writes
    (`module:function`) its Postgres-mode call sites switch to, or why it has none, or the
    family whose shard writes are still to come (`PENDING`)."""

    tables: tuple[str, ...]
    shard_writes: tuple[str, ...] = ()
    reason: str = ""
    pending: str = ""


_SINGLE = "server.knowledge.app.content_documents:commit"
_MANY = "server.knowledge.app.content_documents:insert_many"
_ONE = "server.knowledge.app.content_documents:insert_one"
_DOCUMENT = ("chunks", "documents", "knowledge_heads")
_PG_DOCUMENTS = (
    "knowledge_heads",
    "knowledge_deliveries",
    "knowledge_published",
    "erased_documents",
)
_VECTORS = tuple(t for t in GUARDED_NAMES if t.startswith("chunk_vectors"))

WRITERS: Final[dict[str, Writer]] = {
    # 1: ingest runs and bulk writes.
    "server/knowledge/app/ingest_run.py": Writer(
        _DOCUMENT, ("server.knowledge.app.content_ingest:publish",)
    ),
    # A single write's commit, a bulk add's and a bulk delete's.
    "server/knowledge/app/writes.py": Writer(_DOCUMENT, (_SINGLE, _MANY, _ONE)),
    "server/knowledge/store/documents.py": Writer(("documents", "knowledge_heads"), (_MANY, _ONE)),
    # `loom authority migrate` writes a ClickHouse-authority deployment's documents.
    "server/cli/authority_mover.py": Writer(("knowledge_heads", "knowledge_datasets"), (_SINGLE,)),
    # 2: move, restore, and the mirror and source-worker syncs.
    "server/knowledge/app/move.py": Writer(_DOCUMENT, pending="moves"),
    "server/knowledge/app/restore.py": Writer(_DOCUMENT, pending="moves"),
    "server/knowledge/store/restore.py": Writer(
        ("chunk_supersessions", "documents"), pending="moves"
    ),
    "server/core/pg_cursors.py": Writer(("cursor_entries",), pending="moves"),
    "server/knowledge/store/access_sets.py": Writer(("chunk_ivf",), pending="moves"),
    # 3: the per-document tables the effects write.
    "server/knowledge/store/datasets.py": Writer(("datasets", "dataset_rows"), pending="effects"),
    "server/knowledge/store/discussion_turns.py": Writer(("discussion_turns",), pending="effects"),
    "server/knowledge/store/document_anchors.py": Writer(("document_anchors",), pending="effects"),
    "server/knowledge/store/document_facets.py": Writer(("document_facets",), pending="effects"),
    "server/knowledge/store/document_links.py": Writer(
        ("document_links", "document_link_targets"), pending="effects"
    ),
    "server/knowledge/store/document_marks.py": Writer(
        ("document_marks", "document_mark_events", "document_open_marks"), pending="effects"
    ),
    "server/knowledge/store/document_parses.py": Writer(("document_parses",), pending="effects"),
    "server/knowledge/store/held_items.py": Writer(("knowledge_held_items",), pending="effects"),
    "server/knowledge/store/item_links.py": Writer(
        ("document_facets", "document_facet_items", "item_derivations"), pending="effects"
    ),
    # No shard twin.
    "server/knowledge/store/pg_documents.py": Writer(
        (*_PG_DOCUMENTS, "knowledge_datasets"), reason=DROPPED
    ),
    "server/knowledge/store/pg_datasets.py": Writer(("knowledge_datasets",), reason=DROPPED),
    "server/knowledge/domain/sealed_documents.py": Writer(
        ("knowledge_published",), reason=PUBLICATION
    ),
    "server/knowledge/app/pg_delivery.py": Writer(
        ("documents", "knowledge_deliveries"), reason=PUBLICATION
    ),
    "server/knowledge/app/texts_boot.py": Writer(("knowledge_published",), reason=PUBLICATION),
    "server/knowledge/app/restore_reconcile.py": Writer(
        ("documents", "knowledge_heads"), reason=PUBLICATION
    ),
    "server/knowledge/workers/pg_retention_sweep.py": Writer(
        ("knowledge_deliveries", "erased_documents"), reason=PUBLICATION
    ),
    "server/knowledge/store/chunks.py": Writer(
        ("chunks", "chunk_ivf", "chunk_supersessions"), reason=CHUNKS
    ),
    "server/knowledge/store/chunk_terms.py": Writer(("chunk_terms", "chunks"), reason=CHUNKS),
    "server/knowledge/store/chunk_vector_clear.py": Writer(("chunks",), reason=CHUNKS),
    "server/core/schema/chunks_text_index_merges.py": Writer(("chunks",), reason=CHUNKS),
    "server/memory/store/term_freq.py": Writer(("chunk_term_freq",), reason=CHUNKS),
    "server/core/schema/prechecks.py": Writer(("chunk_ivf",), reason=VECTOR_INDEX),
    "server/core/vectors/index/pg_state.py": Writer(("chunk_vector_state",), reason=VECTOR_INDEX),
    "server/knowledge/store/vector_copy.py": Writer(("chunk_ivf",), reason=VECTOR_INDEX),
    "server/knowledge/store/vector_index.py": Writer(_VECTORS, reason=VECTOR_INDEX),
    "server/knowledge/store/document_purge.py": Writer(
        ("chunk_supersessions", "datasets", "dataset_rows", "documents"), reason=PURGE
    ),
    "server/knowledge/store/retired_purge.py": Writer(
        ("chunks", "chunk_ivf", "chunk_supersessions"), reason=PURGE
    ),
    "server/knowledge/workers/retired_purge.py": Writer(("chunks",), reason=PURGE),
    "server/knowledge/store/document_label_heads.py": Writer(
        ("document_label_heads",), reason=LABELS
    ),
    "server/erasure/store/steps_held.py": Writer(("documents", "chunks"), reason=ERASURE),
    "server/erasure/store/steps_index_vectors.py": Writer(_VECTORS, reason=ERASURE),
    "server/erasure/store/steps_labels.py": Writer(("documents", "chunks"), reason=ERASURE),
    "server/erasure/store/steps_memory.py": Writer(("chunks", "chunk_ivf"), reason=ERASURE),
    "server/erasure/store/steps_pg.py": Writer(
        (*_PG_DOCUMENTS, "knowledge_datasets", "chunk_vector_state"), reason=ERASURE
    ),
}

# The families whose shard writes are still to come; the change that adds the last empties it.
PENDING: Final = {"moves": "move, restore and the syncs", "effects": "per-document tables"}

# The modules found that write none of the replaced tables: they read them (the switch's
# shard reads replace those reads), name them in a list, or import `pg_documents` for a
# helper, a type or an error. The shard modules are among them.
NOT_WRITERS: Final = frozenset(
    {
        "server/boot.py",
        "server/cli/_ch.py",
        "server/cli/doctor_rollback.py",
        "server/cli/instance_export.py",
        "server/cli/instance_import.py",
        "server/cli/instance_mirrored.py",
        "server/cli/restore.py",
        "server/core/usage_counts.py",
        "server/core/vectors/index/copy_fill.py",
        "server/core/vectors/index/domain.py",
        "server/erasure/store/census.py",
        "server/erasure/store/derived_rows.py",
        "server/erasure/store/exports.py",
        "server/erasure/store/health.py",
        "server/erasure/store/org_deletions.py",
        "server/erasure/store/predicates.py",
        "server/health.py",
        "server/insights/store/mentor.py",
        "server/knowledge/app/bm25.py",
        "server/knowledge/app/catalog_tags.py",
        "server/knowledge/app/content_documents.py",
        "server/knowledge/app/copy_rewrite.py",
        "server/knowledge/app/covering.py",
        "server/knowledge/app/drafts.py",
        "server/knowledge/app/grep.py",
        "server/knowledge/app/ingest_jobs.py",
        "server/knowledge/app/inspect.py",
        "server/knowledge/app/pg_serving.py",
        "server/knowledge/app/search.py",
        "server/knowledge/app/speaker_documents.py",
        "server/knowledge/domain/chunk_terms.py",
        "server/knowledge/domain/legal_holds.py",
        "server/knowledge/domain/live_chunks.py",
        "server/knowledge/domain/owed_originals.py",
        "server/knowledge/store/archive_imports.py",
        "server/knowledge/store/blobs.py",
        "server/knowledge/store/catalog.py",
        "server/knowledge/store/decision_strata.py",
        "server/knowledge/store/document_drafts.py",
        "server/knowledge/store/document_grep.py",
        "server/knowledge/store/document_text.py",
        "server/knowledge/store/facet_query.py",
        "server/knowledge/store/inspect.py",
        "server/knowledge/store/item_derive.py",
        "server/knowledge/store/legal_holds.py",
        "server/knowledge/store/lexical.py",
        "server/knowledge/store/mirrors.py",
        "server/knowledge/store/near_duplicates.py",
        "server/knowledge/store/org_identity.py",
        "server/knowledge/store/past_time.py",
        "server/knowledge/store/rolling.py",
        "server/knowledge/store/shard_heads.py",
        "server/knowledge/store/shard_segments.py",
        "server/knowledge/store/source_access.py",
        "server/knowledge/store/source_candidates.py",
        "server/knowledge/store/source_documents.py",
        "server/knowledge/store/source_governance.py",
        "server/knowledge/store/sources.py",
        "server/knowledge/store/speaker_matches.py",
        "server/knowledge/store/tune.py",
        "server/knowledge/store/vector_method_watch.py",
        "server/knowledge/store/vector_recentre.py",
        "server/knowledge/store/vector_state_copy.py",
        "server/knowledge/workers/pg_delivery.py",
        "server/memory/store/curator.py",
        "server/memory/store/decision_sample.py",
        "server/memory/store/decision_sources.py",
        "server/memory/store/declassify.py",
        "server/memory/store/label_removals.py",
        "server/memory/store/learnings.py",
        "server/memory/store/pg_learnings.py",
        "server/memory/store/reads.py",
        "server/memory/store/review_queue.py",
        "server/observability/integrity_census.py",
        "server/tracker/domain/store_loom.py",
    }
)


@cache
def _modules() -> tuple[tuple[str, str], ...]:
    names = subprocess.check_output(["git", "ls-files", "server/*.py"], cwd=ROOT, text=True)
    return tuple((name, (ROOT / name).read_text()) for name in names.split())


def _imports_pg_documents(src: str) -> bool:
    package, _, leaf = PG_DOCUMENTS.rpartition(".")
    if leaf not in src:
        return False
    return any(
        isinstance(node, ast.ImportFrom)
        and (
            node.module == PG_DOCUMENTS
            or (node.module == package and any(a.name == leaf for a in node.names))
        )
        for node in ast.walk(ast.parse(src))
    )


def _constants(src: str) -> dict[str, str]:
    return {m.group(1): m.group(2) for m in TABLE_CONSTANT.finditer(src)}


def written(src: str) -> set[str]:
    """The replaced tables `src` writes by a statement: named in it, or through a table
    constant of its own or one it imports."""
    found = {m.group(1) for m in WRITE_STATEMENT.finditer(src)}
    found |= {m.group(1) for m in WRITE_CALL.finditer(src)}
    constants = _constants(src)
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ImportFrom) and node.module:
            path = ROOT / (node.module.replace(".", "/") + ".py")
            other = _constants(path.read_text()) if path.exists() else {}
            for a in node.names:
                if a.name in other:
                    constants.setdefault(a.asname or a.name, other[a.name])
    for name, table in constants.items():
        if re.search(rf"insert\w*\(\s*{name}\b|{_VERB}\{{{name}\}}", src):
            found.add(table)
    return found


@cache
def _found() -> dict[str, set[str]]:
    """Every module the greps find, with the tables it writes by a statement."""
    out = {}
    for name, src in _modules():
        tables = written(src)
        if (
            tables
            or GUARDED_STATEMENT.search(src)
            or DROPPED_STATEMENT.search(src)
            or _imports_pg_documents(src)
        ):
            out[name] = tables
    return out


def test_every_module_the_greps_find_is_in_the_ledger() -> None:
    found = set(_found()) - CUTOVER
    assert set(WRITERS).isdisjoint(NOT_WRITERS)
    assert sorted(found - set(WRITERS) - NOT_WRITERS) == [], "a module to list"
    assert sorted((set(WRITERS) | NOT_WRITERS) - found) == [], "a module no grep finds"


def test_a_writer_by_statement_is_listed_as_a_writer_of_what_it_writes() -> None:
    for name, tables in _found().items():
        if name in CUTOVER or not tables:
            continue
        assert name in WRITERS, name
        assert tables <= set(WRITERS[name].tables), name


def test_each_writer_has_its_shard_writes_or_a_reason_or_a_pending_family() -> None:
    replaced = {*GUARDED_NAMES, *DROPPED_PG}
    for name, w in WRITERS.items():
        assert w.tables and set(w.tables) <= replaced, name
        kinds = [bool(w.shard_writes), bool(w.reason), bool(w.pending)]
        assert kinds.count(True) == 1, name
        assert not w.pending or w.pending in PENDING, name


def test_each_shard_write_is_a_coroutine_whose_module_names_no_replaced_table() -> None:
    for w in WRITERS.values():
        for target in w.shard_writes:
            module, _, function = target.partition(":")
            assert inspect.iscoroutinefunction(getattr(importlib.import_module(module), function))
            src = (ROOT / (module.replace(".", "/") + ".py")).read_text()
            assert not GUARDED_STATEMENT.search(src), target
            assert not DROPPED_STATEMENT.search(src), target
            assert not written(src), target


def test_the_patterns_find_what_they_name() -> None:
    assert GUARDED_STATEMENT.search("SELECT 1 FROM loom.chunks FINAL")
    assert not GUARDED_STATEMENT.search("SELECT 1 FROM loom.chunks_other")
    assert DROPPED_STATEMENT.search("DELETE FROM loom.knowledge_heads WHERE org = $1")
    assert not DROPPED_STATEMENT.search("`loom.knowledge_heads` in a comment")
    assert written('SQL = "INSERT INTO loom.document_parses (org) VALUES"') == {"document_parses"}
    held = 'TABLE = "loom.knowledge_held_items"\n'
    assert written(held + 'SQL = f"DELETE FROM {TABLE} WHERE x"') == {"knowledge_held_items"}
    assert written(held + "c.insert(TABLE, rows)") == {"knowledge_held_items"}
    assert written('c.insert("loom.chunks", rows)') == {"chunks"}
    assert written('TABLE = "loom.chunks"\nSQL = f"SELECT * FROM {TABLE}"') == set()
