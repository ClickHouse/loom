"""The ledger of the Postgres-mode writers that content shards replace, and the shard write each
one's call sites switch to (docs/architecture/content-writers.md#shard-writes).

The modules are derived from the source tree by the switch's greps: a statement on a cell table
the stale-reader guard names (`shard_replaced_tables.GUARDED`), a statement on a Postgres table
the cutover drops (`content_cutover.DROPPED_PG`), an import of `pg_documents`, a write of
either kind of table by a statement, a table constant included, and a call of a store write of
the documents, their chunks or the cursors' members (`STORE_WRITES`). Every module found is in
the ledger: a writer, with the tables it writes and, for each, its shard writes, the reason it
has none or the family still to add them, or a module that writes none of them (`NOT_WRITERS`).
A new module the greps find fails here until it is listed, and a module found writing a table
must list it. A writer's function that has no shard twin names its reason (`Writer.no_twin`).

Every family of writers has its shard writes (`PENDING` is empty).
"""

from __future__ import annotations

import ast
import importlib
import inspect
import re
import subprocess
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, Final

import pytest

from server.core import ch_names, shard_replaced_tables
from server.knowledge.app import content_effects
from server.knowledge.app import datasets as app_datasets
from server.knowledge.store.content_cutover import DROPPED_PG

ROOT = Path(__file__).resolve().parents[2]

GUARDED_NAMES: Final = sorted(
    t.removeprefix(f"{ch_names.SCHEMA}.") for t in shard_replaced_tables.GUARDED
)
REPLACED: Final = frozenset({*GUARDED_NAMES, *DROPPED_PG})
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
# Text a write through a table constant needs; a source with none is not parsed for one.
_CONSTANT_WRITE: Final = re.compile(rf"insert\w*\(\s*[A-Z_]|{_VERB}\{{[A-Z_]")
_WRITE_WORDS: Final = ("insert", "INSERT", "ALTER", "DELETE", "TRUNCATE", "UPDATE")

_VECTORS: Final = tuple(t for t in GUARDED_NAMES if t.startswith("chunk_vectors"))
_HEADS: Final = ("documents", "knowledge_heads")
_CHUNKS: Final = ("chunks", "chunk_ivf")
_RETIRED: Final = ("chunk_supersessions",)

# The store writes of the documents, their chunks and the cursors' members, `module:function`,
# and the replaced tables each writes: a module that calls one writes those tables, whatever
# it names.
STORE_WRITES: Final[dict[str, tuple[str, ...]]] = {
    "server.knowledge.store.documents:insert_one": _HEADS,
    "server.knowledge.store.documents:insert_many": _HEADS,
    "server.knowledge.store.documents:publish": ("documents", *_RETIRED),
    "server.knowledge.store.documents:drop_committed": ("knowledge_heads", "knowledge_deliveries"),
    "server.knowledge.app.chunk_writes:insert_chunks": _CHUNKS,
    "server.knowledge.app.chunk_writes:copy_revision": _CHUNKS,
    "server.knowledge.app.chunk_writes:copy_revisions": _CHUNKS,
    "server.knowledge.app.chunk_writes:unretire": _RETIRED,
    "server.knowledge.app.chunk_writes:carry_retirements": _RETIRED,
    "server.knowledge.app.chunk_writes:reset_after_erasure": _VECTORS,
    "server.knowledge.store.chunks:insert_chunks": ("chunks",),
    "server.knowledge.store.chunks:copy_revision": ("chunks",),
    "server.knowledge.store.chunks:copy_revisions": ("chunks",),
    "server.knowledge.store.chunks:delete_versions": _CHUNKS,
    "server.knowledge.store.chunks:mark_doc_superseded": _RETIRED,
    "server.knowledge.store.chunks:mark_docs_superseded": _RETIRED,
    "server.knowledge.store.chunks:retire_versions": _RETIRED,
    "server.knowledge.store.chunks:carry_retirements": _RETIRED,
    "server.core.pg_cursors:put": ("cursor_entries",),
    "server.core.pg_cursors:copy_page": ("cursor_entries",),
    "server.core.pg_cursors:delete_namespaces": ("cursor_entries",),
}
_STORE_MODULES: Final = frozenset(t.partition(":")[0] for t in STORE_WRITES)
# Each store module's package and name: a module that calls one of its writes names both.
_STORE_NAMES: Final = frozenset(m.rpartition(".")[::2] for m in _STORE_MODULES)
# Text a call of a store write needs; a source with none is not parsed for one.
_STORE_CALLS: Final = tuple(sorted({f"{t.partition(':')[2]}(" for t in STORE_WRITES}))

# The cutover reads what it copies, under `shard_replaced_tables.migrating()`.
CUTOVER: Final = frozenset(
    {"server/knowledge/app/content_cutover.py", "server/knowledge/store/content_cutover.py"}
)
# The shard modules whose statements name a content shard's own tables bare, as a cell
# statement may name the cell's: they name no replaced cell table.
SHARD_STATEMENTS: Final = frozenset(
    {
        "server/erasure/store/content_passes.py",
        "server/knowledge/store/content_restores.py",
        "server/knowledge/store/shard_carried.py",
    }
)
REPLACED_CELL_TABLE: Final = re.compile(rf"\bloom\.({_TABLES})\b")

# Why a writer's write of a table has no shard twin.
DROPPED: Final = "a Postgres document table step 9 drops; content shards hold its rows"
PUBLICATION: Final = (
    "main's publication of Postgres heads to the cell, which the switch deletes with every "
    "wait on it: a shard's batch commits its own heads"
)
CHUNKS: Final = (
    "the cell's chunk rows, their vector copies, retirements or term rows: a shard's writer "
    "builds segments, postings and term counts from a shard write's cut "
    "(`content_documents.Text`) and retires a version with its head; ClickHouse-only keeps it"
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
ACCESS_SETS: Final = (
    "an access mirror's sets on the cell's copy rows, kept outside the Postgres authority "
    "alone (`mirror_access_sets.kept`): a shard's head names its access group, and a head "
    "change moves the document's code rows to its new one"
)
PROJECTION: Final = (
    "main's projection of its Postgres catalog (`loom.knowledge_datasets`, which step 9 "
    "drops) onto the cell: a shard's `datasets` rows are the catalog "
    "(`content_effects.insert_catalog`)"
)
UNSERVED: Final = (
    "a delete of the rows of a version a newer one replaced, a deletion retired or a writer "
    "took back: a shard keeps them as it keeps the version's segments, until the "
    "retired-version purge deletes them; a taken-back version holds no key to open them, "
    "and the masking pass deletes an erased or withdrawn version's"
)
WITH_THE_WRITE: Final = (
    "a write's held rows taken back when its document did not land: a shard write sends "
    "them with the document (`content_documents.commit`'s `carried`), so they land with its "
    "head or not at all"
)
UNKEPT_LABEL: Final = (
    "a derivation record's label columns, which a shard does not keep "
    "(`content_cutover.UNKEPT_COLUMNS`): it serves the record through its head, which "
    "carries the label"
)


@dataclass(frozen=True)
class Writer:
    """A module's writes of some of the replaced tables, `tables`, and one of: the shard
    writes (`module:function`) its Postgres-mode call sites switch to, why the switch
    deletes them with nothing in their place, or the family whose shard writes are still to
    come (`PENDING`). A module whose tables go different ways lists one for each. `twins`:
    each of its functions whose call sites switch to a shard write, with that write;
    `no_twin`: each whose call sites switch to none, with the reason."""

    tables: tuple[str, ...]
    shard_writes: tuple[str, ...] = ()
    reason: str = ""
    pending: str = ""
    no_twin: Mapping[str, str] = field(default_factory=dict)
    twins: Mapping[str, str] = field(default_factory=dict)


_MANY = "server.knowledge.app.content_documents:insert_many"
_ONE = "server.knowledge.app.content_documents:insert_one"
_PUBLISH = "server.knowledge.app.content_ingest:publish"
_RECHECK = "server.knowledge.app.content_ingest:recheck"
_COPY = "server.knowledge.app.content_documents:copy"
_TAKE_BACK = "server.knowledge.app.content_documents:take_back"
_RESTORE = "server.knowledge.app.content_documents:restore"
_DROP_RESTORED = "server.knowledge.app.content_documents:drop_restored"
_PUT_SYNC = "server.knowledge.app.content_documents:put_sync"
_PUT_HEAD = "server.knowledge.store.shard_sync:put"
_COPY_SYNC = "server.knowledge.store.shard_sync:copy_page"
_EFFECTS = "server.knowledge.app.content_effects:"


def _effects(
    tables: tuple[str, ...], twins: Mapping[str, str], no_twin: Mapping[str, str] | None = None
) -> Writer:
    """An effects store module's writes of `tables`: each write function by the
    `content_effects` function that replaces it, and those with no twin by their reason."""
    full = {f: _EFFECTS + twin for f, twin in twins.items()}
    shard_writes = tuple(dict.fromkeys(full.values()))
    return Writer(tables, shard_writes, twins=full, no_twin=no_twin or {})


WRITERS: Final[dict[str, tuple[Writer, ...]]] = {
    # 1: ingest runs, hidden-text rechecks and bulk writes. Their chunks go with the shard
    # write's cut.
    "server/knowledge/app/ingest_run.py": (
        Writer(_HEADS, (_PUBLISH, _RECHECK)),
        Writer((*_CHUNKS, *_RETIRED), reason=CHUNKS),
        Writer(_VECTORS, reason=VECTOR_INDEX),
    ),
    # A single write, a bulk add and a bulk delete, through the documents store.
    "server/knowledge/app/writes.py": (
        Writer(_HEADS, (_MANY, _ONE)),
        Writer((*_CHUNKS, *_RETIRED), reason=CHUNKS),
        Writer(_VECTORS, reason=VECTOR_INDEX),
    ),
    "server/knowledge/store/documents.py": (
        Writer(_HEADS, (_MANY, _ONE)),
        Writer(_RETIRED, reason=CHUNKS),
    ),
    # `loom authority migrate` writes a ClickHouse-authority deployment's documents.
    "server/cli/authority_mover.py": (
        Writer(
            ("knowledge_heads", "knowledge_datasets"),
            ("server.knowledge.app.content_documents:commit",),
        ),
    ),
    # 2: move, restore, and the mirror and source-worker syncs.
    # A move's copy, its source's tombstone and the copy's take-back, the copy's Postgres
    # head and delivery among it (`documents.drop_committed`).
    "server/knowledge/app/move.py": (
        Writer((*_HEADS, "knowledge_deliveries"), (_COPY, _ONE, _TAKE_BACK)),
        Writer((*_CHUNKS, *_RETIRED), reason=CHUNKS),
        Writer(_VECTORS, reason=VECTOR_INDEX),
    ),
    # A restore's write-back and its undo: the restored version deleted again, or erased
    # at once when an erasure may reach it (`_drop_restored`).
    "server/knowledge/app/restore.py": (
        Writer((*_HEADS, "knowledge_deliveries"), (_RESTORE, _ONE, _DROP_RESTORED)),
        Writer((*_CHUNKS, *_RETIRED), reason=CHUNKS),
        Writer(_VECTORS, reason=VECTOR_INDEX),
    ),
    # The syncs rewrite their documents' heads through the documents store; their state
    # goes through `sources.write_state` (`sources.py`).
    "server/knowledge/app/source_sync_mirror.py": (Writer(_HEADS, (_MANY,)),),
    "server/knowledge/app/source_worker_turns.py": (Writer(_HEADS, (_ONE,)),),
    # `unretire` is a restore's; `delete_row` a restore's undo under an erasure or a move's
    # take-back.
    "server/knowledge/store/restore.py": (
        Writer(("chunk_supersessions", "documents"), (_RESTORE, _DROP_RESTORED, _TAKE_BACK)),
    ),
    # `delete_namespaces` is the namespace erasure's (`steps_pg.py`).
    "server/core/pg_cursors.py": (Writer(("cursor_entries",), (_PUT_SYNC, _PUT_HEAD, _COPY_SYNC)),),
    # A source's sync state with its members (`write_state`), a mirror's included.
    "server/knowledge/store/sources.py": (Writer(("cursor_entries",), (_PUT_SYNC,)),),
    # The boot copy of the sync states ClickHouse kept, with their members.
    "server/knowledge/app/source_states_boot.py": (Writer(("cursor_entries",), (_COPY_SYNC,)),),
    # The sweep's positions: heads with no members.
    "server/knowledge/workers/blob_gc.py": (Writer(("cursor_entries",), (_PUT_HEAD,)),),
    "server/knowledge/store/access_sets.py": (Writer(("chunk_ivf",), reason=ACCESS_SETS),),
    # 3: the per-document tables the effects write, each store write by the shard write that
    # replaces it (`twins`). A write that rewrites stored rows reads them off the shard and
    # carries them again; a view's rows are written with its source's.
    "server/knowledge/store/datasets.py": (
        _effects(
            ("datasets", "dataset_rows"),
            {
                "insert_catalog": "insert_catalog",
                "insert_rows": "insert_dataset_rows",
                "copy_snapshot": "copy_snapshot",
                "forget_snapshot": "forget_snapshot",
            },
            {"project": PROJECTION, "forget": UNSERVED, "forget_published": UNSERVED},
        ),
    ),
    "server/knowledge/store/discussion_turns.py": (
        _effects(
            ("discussion_turns",),
            {
                "write_turn_maps": "write_turn_maps",
                "set_link": "set_link",
                "blank_links": "blank_links",
            },
            # A purge's delete of retired revisions' maps, or a move's take-back of its copy's.
            {"delete_revisions": UNSERVED},
        ),
    ),
    "server/knowledge/store/document_anchors.py": (
        _effects(("document_anchors",), {"insert": "insert_anchors"}),
    ),
    "server/knowledge/store/document_facets.py": (
        _effects(("document_facets",), {"insert_facets": "insert_facets"}),
    ),
    "server/knowledge/store/document_links.py": (
        _effects(("document_links", "document_link_targets"), {"insert": "insert_links"}),
    ),
    "server/knowledge/store/document_marks.py": (
        _effects(
            ("document_marks", "document_mark_events", "document_open_marks"),
            {"insert": "insert_marks"},
        ),
    ),
    "server/knowledge/store/document_parses.py": (
        _effects(("document_parses",), {"insert": "insert_parses"}),
    ),
    "server/knowledge/store/held_items.py": (
        _effects(
            ("knowledge_held_items",),
            {
                "insert_held": "insert_held",
                "relabel": "relabel_held",
                "retire_absent": "retire_absent",
                "carry_decisions": "carry_decisions",
                "drop_superseded": "drop_superseded",
            },
            {"restore": WITH_THE_WRITE},
        ),
    ),
    "server/knowledge/store/item_links.py": (
        _effects(
            ("document_facets", "document_facet_items", "item_derivations"),
            {
                "insert_derivations": "insert_derivations",
                "retract_source_rows": "retract_source_rows",
                "mark_source_pending": "mark_source_pending",
            },
            {"relabel_record": UNKEPT_LABEL},
        ),
    ),
    # No shard twin.
    "server/knowledge/store/pg_documents.py": (
        Writer(
            ("knowledge_heads", "knowledge_deliveries", "knowledge_published", "erased_documents"),
            reason=DROPPED,
        ),
        Writer(("knowledge_datasets",), reason=DROPPED),
    ),
    "server/knowledge/store/pg_datasets.py": (Writer(("knowledge_datasets",), reason=DROPPED),),
    "server/knowledge/domain/sealed_documents.py": (
        Writer(("knowledge_published",), reason=PUBLICATION),
    ),
    "server/knowledge/app/pg_delivery.py": (
        Writer(("documents", "knowledge_deliveries", *_RETIRED), reason=PUBLICATION),
    ),
    "server/knowledge/app/texts_boot.py": (Writer(("knowledge_published",), reason=PUBLICATION),),
    "server/knowledge/app/restore_reconcile.py": (Writer(_HEADS, reason=PUBLICATION),),
    "server/knowledge/workers/pg_retention_sweep.py": (
        Writer(("knowledge_deliveries", "erased_documents"), reason=PUBLICATION),
    ),
    "server/knowledge/store/chunks.py": (Writer((*_CHUNKS, *_RETIRED), reason=CHUNKS),),
    "server/knowledge/app/chunk_writes.py": (Writer((*_CHUNKS, *_RETIRED), reason=CHUNKS),),
    "server/knowledge/app/dedup.py": (Writer(_RETIRED, reason=CHUNKS),),
    "server/insights/app/provider_rebuild_backend.py": (Writer(_RETIRED, reason=CHUNKS),),
    "server/knowledge/store/chunk_terms.py": (Writer(("chunk_terms", "chunks"), reason=CHUNKS),),
    "server/knowledge/store/chunk_vector_clear.py": (Writer(("chunks",), reason=CHUNKS),),
    "server/core/schema/chunks_text_index_merges.py": (Writer(("chunks",), reason=CHUNKS),),
    "server/memory/store/term_freq.py": (Writer(("chunk_term_freq",), reason=CHUNKS),),
    "server/core/schema/prechecks.py": (Writer(("chunk_ivf",), reason=VECTOR_INDEX),),
    "server/core/vectors/index/pg_state.py": (
        Writer(("chunk_vector_state",), reason=VECTOR_INDEX),
    ),
    "server/knowledge/store/vector_copy.py": (Writer(("chunk_ivf",), reason=VECTOR_INDEX),),
    "server/knowledge/store/vector_index.py": (Writer(_VECTORS, reason=VECTOR_INDEX),),
    "server/knowledge/store/document_purge.py": (
        Writer((*_CHUNKS, *_RETIRED, "datasets", "dataset_rows", "documents"), reason=PURGE),
    ),
    "server/knowledge/store/retired_purge.py": (Writer((*_CHUNKS, *_RETIRED), reason=PURGE),),
    "server/knowledge/workers/retired_purge.py": (Writer(("chunks",), reason=PURGE),),
    "server/knowledge/store/document_label_heads.py": (
        Writer(("document_label_heads",), reason=LABELS),
    ),
    "server/erasure/store/steps_held.py": (Writer(("documents", "chunks"), reason=ERASURE),),
    "server/erasure/store/steps_index_vectors.py": (Writer(_VECTORS, reason=ERASURE),),
    "server/erasure/store/steps_labels.py": (Writer(("documents", "chunks"), reason=ERASURE),),
    "server/erasure/store/steps_memory.py": (Writer(("chunks", "chunk_ivf"), reason=ERASURE),),
    "server/erasure/store/steps_pg.py": (
        Writer(
            (
                "knowledge_heads",
                "knowledge_deliveries",
                "knowledge_published",
                "erased_documents",
                "knowledge_datasets",
                "chunk_vector_state",
                "cursor_entries",
            ),
            reason=ERASURE,
        ),
    ),
}

# The families whose shard writes are still to come; the change that adds the last emptied
# it.
PENDING: Final[frozenset[str]] = frozenset()

# The call sites that write per-document rows before their document's version is written,
# each with the store writes it calls: their shard write would find no version and refuse.
# The switch moves each into its document's own write, `content_documents.commit`'s
# `carried`, with the rows `content_effects.carried_rows` builds, so nothing is refused.
# Each carries a few rows a document into that one batch: its held rows, or a catalog row a
# dataset.
BEFORE_THE_DOCUMENT: Final = {
    # A metadata edit's or a hidden-text recheck's catalog rows at the version it writes,
    # naming the snapshot the version before served: the snapshot's rows stay on that
    # version, found by (dataset_id, snapshot_id) as main finds them, and the
    # retired-version purge carries them onto the newest version whose catalog names them
    # before it deletes that one's (`content_passes.carry_forward`).
    "server.knowledge.app.datasets:carry": ("insert_catalog",),
    # A write's held rows: a bulk write's, an ingest's and a move's copy's.
    "server.knowledge.app.screening:HeldWrite.insert": ("insert_held",),
}

# The call sites that write a new snapshot's rows, and the catalog rows naming them, before
# their document's version is written, each with the store writes it calls. The switch
# moves each after its document's write, as no commit carries a snapshot's rows
# (`content_effects.carried_rows` refuses them): the snapshot's rows a page of at most
# `content_effects.SNAPSHOT_PAGE` rows a batch, as main inserts them a statement and checks
# the ingest's lease before each, every page onto the version just written, which its head
# lets every pass and erasure find; then its catalog rows, so no read finds a catalog whose
# rows are not all in. Until they land, the version serves without that dataset.
AFTER_THE_DOCUMENT: Final = {
    # An ingest's catalog rows and its snapshots' rows. A retyped approval's `_write` runs
    # after its document's write already.
    "server.knowledge.app.datasets:publish": ("insert_catalog",),
    "server.knowledge.app.datasets:_write": ("insert_rows",),
    # A move's copied catalog rows and snapshots, the snapshot read off the source's shard
    # a page at a time (`content_effects.copy_snapshot`).
    "server.knowledge.app.move:_copy": ("copy_snapshot", "insert_catalog"),
}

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
        "server/erasure/store/content_passes.py",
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
        "server/knowledge/app/content_effects.py",
        "server/knowledge/app/content_ingest.py",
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
        "server/knowledge/store/content_restores.py",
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
        "server/knowledge/store/shard_carried.py",
        "server/knowledge/store/shard_heads.py",
        "server/knowledge/store/shard_segments.py",
        "server/knowledge/store/source_access.py",
        "server/knowledge/store/source_candidates.py",
        "server/knowledge/store/source_documents.py",
        "server/knowledge/store/source_governance.py",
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


@cache
def _module_constants(module: str) -> dict[str, str]:
    """The table constants of the module named `module`, {} for one outside the tree."""
    path = ROOT / (module.replace(".", "/") + ".py")
    return _constants(path.read_text()) if path.exists() else {}


def _by_constant(src: str, tree: ast.AST) -> set[str]:
    """The replaced tables `src` writes through a table constant of its own or one it
    imports."""
    constants = _constants(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            other = _module_constants(node.module)
            for a in node.names:
                if a.name in other:
                    constants.setdefault(a.asname or a.name, other[a.name])
    return {
        table
        for name, table in constants.items()
        if re.search(rf"insert\w*\(\s*{name}\b|{_VERB}\{{{name}\}}", src)
    }


def _store_calls(tree: ast.AST) -> set[str]:
    """The store writes (`STORE_WRITES`) the module `tree` calls: `module.function(...)`
    through the module imported under its own name or any other, or the function imported
    from it."""
    modules: dict[str, str] = {}
    functions: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            for a in node.names:
                if f"{node.module}.{a.name}" in _STORE_MODULES:
                    modules[a.asname or a.name] = f"{node.module}.{a.name}"
                elif f"{node.module}:{a.name}" in STORE_WRITES:
                    functions[a.asname or a.name] = f"{node.module}:{a.name}"
        elif isinstance(node, ast.Import):
            modules.update(
                {a.asname: a.name for a in node.names if a.asname and a.name in _STORE_MODULES}
            )
    found = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if isinstance(f, ast.Attribute) and isinstance(f.value, (ast.Name, ast.Attribute)):
            # A module imported without a name is called by its full one.
            owner = ast.unparse(f.value)
            target = f"{modules.get(owner, owner)}:{f.attr}"
        elif isinstance(f, ast.Name):
            target = functions.get(f.id, "")
        else:
            continue
        if target in STORE_WRITES:
            found.add(target)
    return found


def written(src: str) -> set[str]:
    """The replaced tables `src` writes: by a statement that names one, through a table
    constant of its own or one it imports, or by calling a store write (`STORE_WRITES`)."""
    found = {m.group(1) for m in WRITE_STATEMENT.finditer(src)}
    found |= {m.group(1) for m in WRITE_CALL.finditer(src)}
    # Cheap text checks first: most modules hold neither, and are not parsed.
    by_constant = any(w in src for w in _WRITE_WORDS) and bool(_CONSTANT_WRITE.search(src))
    # A call through the module names the function; a function imported under another name
    # is imported from the module's full name.
    calls = any(p in src and leaf in src for p, leaf in _STORE_NAMES) and (
        any(c in src for c in _STORE_CALLS) or any(m in src for m in _STORE_MODULES)
    )
    if not (by_constant or calls):
        return found
    tree = ast.parse(src)
    if by_constant:
        found |= _by_constant(src, tree)
    if calls:
        found |= {t for call in _store_calls(tree) for t in STORE_WRITES[call]}
    return found


@cache
def _found() -> dict[str, set[str]]:
    """Every module the greps find, with the replaced tables it writes."""
    out = {}
    for name, src in _modules():
        tables = written(src)
        # A statement names `loom.<table>`.
        named = "loom." in src and bool(
            GUARDED_STATEMENT.search(src) or DROPPED_STATEMENT.search(src)
        )
        if tables or named or _imports_pg_documents(src):
            out[name] = tables
    return out


def _tables(name: str) -> list[str]:
    return [t for w in WRITERS[name] for t in w.tables]


def test_every_module_the_greps_find_is_in_the_ledger() -> None:
    found = set(_found()) - CUTOVER
    assert set(WRITERS).isdisjoint(NOT_WRITERS)
    assert sorted(found - set(WRITERS) - NOT_WRITERS) == [], "a module to list"
    assert sorted((set(WRITERS) | NOT_WRITERS) - found) == [], "a module no grep finds"


def test_a_module_found_writing_a_table_lists_it() -> None:
    for name, tables in _found().items():
        if name in CUTOVER or not tables:
            continue
        if name in SHARD_STATEMENTS:
            assert not REPLACED_CELL_TABLE.search((ROOT / name).read_text()), name
            continue
        assert name in WRITERS, name
        assert tables <= set(_tables(name)), (name, sorted(tables - set(_tables(name))))


def test_each_table_a_writer_lists_goes_one_way() -> None:
    """Each table a writer lists has its shard writes, a reason or a pending family, and
    only one of them."""
    for name, writers in WRITERS.items():
        tables = _tables(name)
        assert len(tables) == len(set(tables)), name
        assert set(tables) <= REPLACED, name
        for w in writers:
            assert w.tables, name
            assert [bool(w.shard_writes), bool(w.reason), bool(w.pending)].count(True) == 1, name
            assert not w.pending or w.pending in PENDING, name


def test_each_store_write_is_a_coroutine_of_replaced_tables() -> None:
    for target, tables in STORE_WRITES.items():
        module, _, function = target.partition(":")
        assert inspect.iscoroutinefunction(getattr(importlib.import_module(module), function))
        assert tables and set(tables) <= REPLACED, target


def test_each_shard_write_is_a_coroutine_whose_module_names_no_replaced_table() -> None:
    for writers in WRITERS.values():
        for target in {t for w in writers for t in w.shard_writes}:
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


@pytest.mark.parametrize(
    "src",
    [
        "from server.knowledge.store import documents as documents_repo\n"
        "async def f(): await documents_repo.insert_one(row, admission=a, over=0)",
        "async def f():\n"
        "    from server.knowledge.store import documents\n"
        "    await documents.insert_many(rows, admission=a, over={})",
        "from server.knowledge.store.documents import insert_many as put\n"
        "async def f(): await put(rows, admission=a, over={})",
        "import server.knowledge.store.documents as documents_repo\n"
        "async def f(): await documents_repo.insert_one(row, admission=a, over=0)",
        "import server.knowledge.store.documents\n"
        "async def f(): await server.knowledge.store.documents.insert_many(rows, admission=a)",
    ],
)
def test_a_call_of_a_store_write_is_a_write_of_its_tables(src: str) -> None:
    """Fails when a module that writes documents through the store, as the syncs do, is not
    found writing them."""
    assert written(src) == set(_HEADS)
    # A read of the store, or a write of another module's of the same name, is none.
    assert written(src.replace("insert_", "get_")) == set()
    assert (
        written(
            src.replace("store.documents", "store.other").replace(
                "store import documents", "store import other"
            )
        )
        == set()
    )


def test_each_function_with_no_twin_is_a_writers_function_with_a_reason() -> None:
    for name, writers in WRITERS.items():
        module = importlib.import_module(name.removesuffix(".py").replace("/", "."))
        for function, reason in (f for w in writers for f in w.no_twin.items()):
            assert inspect.iscoroutinefunction(getattr(module, function)), (name, function)
            assert reason, (name, function)
        for function in (f for w in writers for f in w.twins):
            assert inspect.iscoroutinefunction(getattr(module, function)), (name, function)


def _module_sql(
    tree: ast.Module, src: str, direct: Callable[[str], set[str]]
) -> dict[str, set[str]]:
    """The tables each module-level constant of `tree` writes, through its own text or a
    constant it names."""
    own: dict[str, set[str]] = {}
    names: dict[str, set[str]] = {}
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Name):
                    own[t.id] = direct(ast.get_source_segment(src, node) or "")
                    names[t.id] = {n.id for n in ast.walk(node.value) if isinstance(n, ast.Name)}
    found = {name: set(tables) for name, tables in own.items()}
    for _ in own:  # until no constant adds a table
        for name, named in names.items():
            found[name] |= {t for n in named for t in found.get(n, set())}
    return found


def write_functions(src: str, tables: Collection[str]) -> set[str]:
    """The public coroutines of the module `src` that write one of `tables`: by a statement
    or an insert that names one, a table constant or a module constant whose text writes
    one, an insert into a table their caller names, or a module function they call that
    does."""
    tree = ast.parse(src)
    constants = _constants(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            other = _module_constants(node.module)
            constants |= {a.asname or a.name: other[a.name] for a in node.names if a.name in other}

    def direct(text: str) -> set[str]:
        found = {m.group(1) for m in WRITE_STATEMENT.finditer(text)}
        found |= {m.group(1) for m in WRITE_CALL.finditer(text)}
        return found | {
            table
            for name, table in constants.items()
            if re.search(rf"insert\w*\(\s*{name}\b|{_VERB}\{{{name}\}}", text)
        }

    sql = _module_sql(tree, src, direct)
    functions = {
        n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    own: dict[str, set[str]] = {}
    calls: dict[str, set[str]] = {}
    for name, node in functions.items():
        names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
        params = {a.arg for a in node.args.args + node.args.kwonlyargs}
        inserts_param = any(
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "insert"
            and n.args
            and isinstance(n.args[0], ast.Name)
            and n.args[0].id in params
            for n in ast.walk(node)
        )
        own[name] = direct(ast.get_source_segment(src, node) or "")
        own[name] |= {t for n in names for t in sql.get(n, set())}
        own[name] |= set(tables) if inserts_param else set()
        calls[name] = names & set(functions)

    def writes(name: str, seen: frozenset[str] = frozenset()) -> set[str]:
        out = set(own[name])
        for callee in calls[name] - seen - {name}:
            out |= writes(callee, seen | {name})
        return out

    return {
        name
        for name, node in functions.items()
        if isinstance(node, ast.AsyncFunctionDef)
        and not name.startswith("_")
        and writes(name) & set(tables)
    }


def test_each_write_function_of_an_effects_store_module_has_a_twin_or_a_reason() -> None:
    """Fails when an effects store module gains a public function that writes its tables
    with neither a shard write nor a reason, as `blank_links` had."""
    for name, writers in WRITERS.items():
        twinned = {f for w in writers for f in w.twins}
        if not twinned:
            continue
        listed = twinned | {f for w in writers for f in w.no_twin}
        found = write_functions((ROOT / name).read_text(), _tables(name))
        assert sorted(found - listed) == [], name
        assert sorted(listed - found) == [], name


@pytest.mark.parametrize(
    "body",
    [
        'await client.execute(f"DELETE FROM {TABLE} WHERE x")',
        "await client.insert(TABLE, rows)",
        'await client.execute(f"{_REWRITE}x)")',
        "await _helper()",
        "await client.insert(table, rows)",
    ],
)
def test_a_new_write_function_of_an_effects_store_module_is_found(body: str) -> None:
    src = (
        'TABLE = "loom.discussion_turns"\n'
        '_REWRITE = f"INSERT INTO {TABLE} SELECT * FROM (SELECT * FROM {TABLE} WHERE "\n'
        "async def _helper(): await client.insert(TABLE, [])\n"
        f"async def wipe(table, rows): {body}\n"
        "async def read(): await client.query_all(f'SELECT * FROM {TABLE}')\n"
    )
    assert write_functions(src, ["discussion_turns"]) == {"wipe"}


def _call_site(target: str) -> Any:
    module, _, path = target.partition(":")
    found: Any = importlib.import_module(module)
    for part in path.split("."):
        found = getattr(found, part)
    return found


def test_each_call_site_before_its_document_calls_an_effects_store_write() -> None:
    twinned = {f for ws in WRITERS.values() for w in ws for f in w.twins}
    for target, writes in (BEFORE_THE_DOCUMENT | AFTER_THE_DOCUMENT).items():
        src = inspect.getsource(_call_site(target))
        for write in writes:
            assert write in twinned, (target, write)
            assert f".{write}(" in src, (target, write)
    assert not BEFORE_THE_DOCUMENT.keys() & AFTER_THE_DOCUMENT.keys()


def test_a_snapshots_rows_go_a_page_a_batch_as_main_writes_them_a_statement() -> None:
    """Fails where a shard write takes a page of a snapshot larger than main's statement,
    or a commit's carried rows take a snapshot."""
    assert content_effects.SNAPSHOT_PAGE == app_datasets._BATCH
