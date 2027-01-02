"""The reads ledger of content shards: every public read of the store modules that read
main's per-document and term tables, each beside its shard twin or the reason it has none
(docs/architecture/content-shards.md#the-twins-of-mains-other-reads).

The covered reads are derived from the source tree: each public function of a module under
`server/` whose statements select from a table content shards hold
(`shard_replaced_tables.GUARDED`), read with its module's helpers and the constants they
name, imported ones too: of the modules of `NAMED`, a statement on any such table, and of
every other module, one on a per-document or term table. A read runs its statement (an
`async def`) or builds one another module nests in its own (a `def`). A new read fails here
until it gets a twin or a reason, and a read removed, or a twin gone, leaves its entry
stale and fails too. Every public read of the twin modules is named here as a twin. The
content tier's switch routes a read to its twin; its reference test reads this ledger.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import re
from collections import defaultdict
from collections.abc import Iterator, Mapping
from functools import cache
from pathlib import Path
from typing import Final

from server.core import ch_names, shard_replaced_tables
from server.knowledge.domain.content_batch import PER_DOCUMENT

ROOT = Path(__file__).resolve().parents[2]

_SHARD_HELD = frozenset(
    t.removeprefix(f"{ch_names.SCHEMA}.") for t in shard_replaced_tables.GUARDED
)
# The per-document tables content shards hold, and the term tables their postings replace.
_PER_DOCUMENT_OR_TERMS = (_SHARD_HELD & set(PER_DOCUMENT)) | {"chunk_terms", "chunk_term_freq"}
_TABLE: Final = re.compile(
    rf"\b{ch_names.SCHEMA}\.({'|'.join(sorted(_SHARD_HELD, key=len, reverse=True))})\b"
)
# The modules whose reads of any table content shards hold are covered.
NAMED: Final = frozenset(
    {
        "server/knowledge/app/bm25.py",
        "server/knowledge/store/chunk_terms.py",
        "server/knowledge/store/discussion_turns.py",
        "server/knowledge/store/document_links.py",
        "server/knowledge/store/document_parses.py",
        "server/knowledge/store/item_links.py",
        "server/knowledge/store/lexical.py",
    }
)
# Modules whose reads are covered whole by one reason.
MODULE_REASONS: Final = {
    "server/cli/": "an operator command that copies, exports or reseals a cell's tables",
    "server/erasure/": (
        "the erasure saga's census and steps: a shard's rows are erased by its own steps"
        " (`shard_erasure`, `content_erasure`)"
    ),
    "server/knowledge/store/content_cutover.py": "the cutover reads the rows it copies",
}

WRITE: Final = (
    "a write's read of the rows it replaces, carries, moves or purges: it moves with the"
    " table's writer, which reads its shard's own copy"
)
PASS: Final = (
    "a background pass's read (anchoring, linking, derivation, backfill, sync, purge,"
    " upkeep): the pass moves with the table's writer"
)
LEG: Final = (
    "a step of main's lexical leg: a shard's search ranks that leg in its own statements"
    " (`content_search.search`)"
)
EXACT_KEYS: Final = (
    "a step of main's exact-key leg, which the shard tier does not have yet: a shard keeps no"
    " chunk's exact lookup keys, and the leg's own change (content-shard-exact-key-leg) adds"
    " them and its ranking"
)
UNROUTED: Final = (
    "a read of an op the content tier's switch does not route to the shards, which it does"
    " for knowledge.get, list, grep, search and outline and the knowledge writes: it gets"
    " its twin with that op's route"
)
NESTED: Final = (
    "a term or subquery main nests in the statements of covered reads, whose entries here"
    " stand for it"
)
UNSERVED: Final = (
    "a filter of a routed op that no shard read serves: a call with it has no shard answer"
    " until the filter gets its twin"
)

# Each covered read, `<module>.<function>`: its twin in `server/knowledge/store`, or the
# reason it has none.
LEDGER: Final = {
    "bm25.corpus_stats": "shard_terms.corpus_stats",
    "bm25.dfs": "shard_terms.dfs",
    "bm25.idfs_for": "shard_terms.idfs_for",
    "bm25.lexical_stats": "shard_terms.lexical_stats",
    "bm25.postings_namespaces": LEG,
    "bm25.pruned_namespaces": LEG,
    "chunk_terms.batch_end": PASS,
    "chunk_terms.chunk_rows_held": NESTED,
    "chunk_terms.delete_version_ids": PASS,
    "chunk_terms.delete_versions": WRITE,
    "chunk_terms.fill": PASS,
    "chunk_terms.group_nearest": LEG,
    "chunk_terms.horizons": LEG,
    "chunk_terms.keys": LEG,
    "chunk_terms.materialize_length": PASS,
    "chunk_terms.missing": PASS,
    "chunk_terms.orphans": PASS,
    "chunk_terms.postings": "shard_terms.postings",
    "chunk_terms.ranked": "shard_terms.ranked",
    "chunk_terms.seed_scores": LEG,
    "chunk_terms.state": PASS,
    "chunk_terms.states": PASS,
    "chunk_terms.unfinished_mutations": PASS,
    "chunk_terms.whole": PASS,
    "credentials.sources": UNROUTED,
    "dataset_query.compile_plan": UNROUTED,
    "datasets.at_version": UNROUTED,
    "datasets.copy_snapshot": WRITE,
    "datasets.forget": WRITE,
    "datasets.forget_published": WRITE,
    "datasets.lookup": UNROUTED,
    "datasets.sample": UNROUTED,
    "discussion_turns.blank_links": PASS,
    "discussion_turns.has_turn_map": WRITE,
    "discussion_turns.item_rows": UNROUTED,
    "discussion_turns.last_said": PASS,
    "discussion_turns.linked_among": PASS,
    "discussion_turns.linked_keys": "shard_turns.linked_keys",
    "discussion_turns.mapped_among": PASS,
    "discussion_turns.pending_count": "shard_turns.pending_count",
    "discussion_turns.pending_documents": "shard_turns.pending_documents",
    "discussion_turns.precision_counts": "shard_turns.precision_counts",
    "discussion_turns.precisions_of": "shard_turns.precisions_of",
    "discussion_turns.revisions_of": PASS,
    "discussion_turns.set_link": WRITE,
    "discussion_turns.source_document_count": "shard_turns.source_document_count",
    "discussion_turns.source_max_version": "shard_turns.source_max_version",
    "discussion_turns.topics": "shard_turns.topics",
    "discussion_turns.turn_maps": "shard_turns.turn_maps",
    "discussion_turns.turn_maps_many": "shard_turns.turn_maps_many",
    "discussion_turns.unlinked_keys": "shard_turns.unlinked_keys",
    "document_anchors.broken": UNROUTED,
    "document_anchors.covering_candidates": UNROUTED,
    "document_anchors.follow_rows_for_commits": PASS,
    "document_anchors.follow_rows_for_paths": PASS,
    "document_anchors.follow_rows_in_namespace": PASS,
    "docset.docset_sql": UNSERVED,
    "docset.facet_sql": UNSERVED,
    "document_anchors.for_documents": "shard_anchors.for_documents",
    "document_anchors.for_documents_many": PASS,
    "document_anchors.glob_rows": PASS,
    "document_anchors.holds_live": PASS,
    "document_anchors.lost_rows": PASS,
    "document_anchors.namespaces_of": UNROUTED,
    "document_anchors.owed_baselines": PASS,
    "document_anchors.totals": UNROUTED,
    "document_anchors.tracking_of": "shard_anchors.tracking_of",
    "document_anchors.uncovered_rows": PASS,
    "document_anchors.unresolved_names": PASS,
    "document_facets.context_facets": UNROUTED,
    "document_facets.counts": UNROUTED,
    "document_facets.facets_record": "shard_facets.facets_record",
    "document_facets.item_facets": "shard_facets.item_facets",
    "document_facets.items_facets": "shard_facets.items_facets",
    "document_facets.live_facets": WRITE,
    "document_facets.presence": UNROUTED,
    "document_links.declaring_namespaces": PASS,
    "document_links.derived_sources": "shard_links.derived_sources",
    "document_links.edges_at": "shard_links.edges_at",
    "document_links.indexed_keys": PASS,
    "document_links.link_probes": PASS,
    "document_links.linked_among": PASS,
    "document_links.linked_slice": PASS,
    "document_links.naming": "shard_links.naming",
    "document_links.next_org": PASS,
    "document_links.of_documents": "shard_links.of_documents",
    "document_links.oldest_live_version": PASS,
    "document_links.page": PASS,
    "document_links.replaced_targets_sql": "shard_links.replaced",
    "document_links.resting_pages": "shard_links.resting_pages",
    "document_links.rests_on_edges": PASS,
    "document_links.resting_term": UNSERVED,
    "document_links.rests_on_namespaces": PASS,
    "document_links.reverse_keys": "shard_links.reverse_keys",
    "document_links.slice_end": PASS,
    "document_marks.closed_by_delete": WRITE,
    "document_marks.daily_events": UNROUTED,
    "document_marks.decision_episodes": PASS,
    "document_marks.decision_open_rows": PASS,
    "document_marks.decision_rows_naming": UNROUTED,
    "document_marks.episode_labels": WRITE,
    "document_marks.event_namespaces_page": UNROUTED,
    "document_marks.held_marks": WRITE,
    "document_marks.history_reads": UNROUTED,
    "document_marks.namespace_open_counts": UNROUTED,
    "document_marks.namespace_states": UNROUTED,
    "document_marks.open_count": UNROUTED,
    "document_marks.open_counts": UNROUTED,
    "document_marks.open_documents_term": UNSERVED,
    "document_marks.open_key_pages": PASS,
    "document_marks.open_key_versions": WRITE,
    "document_marks.open_of_documents": "shard_marks.open_of_documents",
    "document_marks.open_oldest": UNROUTED,
    "document_marks.open_reads": "shard_marks.open_reads",
    "document_marks.open_rows_of_documents": PASS,
    "document_marks.open_summary": UNROUTED,
    "document_marks.pages_naming": UNROUTED,
    "document_marks.precision_counts": UNROUTED,
    "document_marks.repo_namespaces_page": UNSERVED,
    "document_marks.repo_open_count": UNROUTED,
    "document_marks.repository_counts": PASS,
    "document_marks.served_event_namespaces": UNROUTED,
    "document_marks.served_mark_namespaces": UNSERVED,
    "document_marks.served_open_rows": NESTED,
    "document_marks.served_open_term": "shard_reads.served_open_term",
    "document_marks.stale_page": "shard_reads.list_stale_sql",
    "document_parses.cross_links": "shard_parses.cross_links",
    "document_parses.currency": PASS,
    "document_parses.current_of_live": NESTED,
    "document_parses.current_semi_join": "shard_parses.records_of",
    "document_parses.decisions_behind_page": PASS,
    "document_parses.identical_bodies": "shard_parses.identical_bodies",
    "document_parses.link_targets": "shard_parses.link_targets",
    "document_parses.over_budget": "shard_parses.over_budget",
    "document_parses.page_parses": "shard_parses.page_parses",
    "document_parses.parse_coverage": "shard_parses.parse_coverage",
    "document_parses.records": "shard_parses.records",
    "document_parses.repos_of_namespaces": "shard_parses.repos_of_namespaces",
    "document_parses.scoped_page": PASS,
    "document_parses.section_index": "shard_parses.section_index",
    "document_parses.sections_of_many": "shard_parses.sections_of_many",
    "document_parses.text_stamps": WRITE,
    "document_parses.unresolved_links": "shard_parses.unresolved_links",
    "document_parses.warned": "shard_parses.warned",
    "document_purge.purge_documents": WRITE,
    "document_purge.purge_page": PASS,
    "document_purge.purge_revisions": WRITE,
    "document_purge.residue": WRITE,
    "document_purge.residue_by_uri": WRITE,
    "document_purge.revision_plan": WRITE,
    "document_purge.revision_residue": WRITE,
    "document_purge.unfinished_mutations": PASS,
    "facet_query.compile_facet_plan": UNROUTED,
    "field_classes.item_values": "shard_facets.item_values",
    "held_items.carry_decisions": WRITE,
    "held_items.decisions_for": WRITE,
    "held_items.held_by_ref": WRITE,
    "held_items.held_counts": UNROUTED,
    "held_items.item": UNROUTED,
    "held_items.listed": UNROUTED,
    "held_items.relabel": WRITE,
    "held_items.rows_of": WRITE,
    "held_items.stored_rows": WRITE,
    "item_derive.behind_uris": PASS,
    "item_derive.pending_unsourced": PASS,
    "item_links.derivation_records": WRITE,
    "item_links.derivation_totals": "shard_items.derivation_totals",
    "item_links.derivations_by_prefix": "shard_items.derivations_by_prefix",
    "item_links.holds_items": WRITE,
    "item_links.mark_source_pending": WRITE,
    "item_links.pending_items": WRITE,
    "item_links.relabel_record": WRITE,
    "item_links.retract_source_rows": WRITE,
    "item_links.unstamped_since": WRITE,
    "item_links.witness_candidates": "shard_items.witness_candidates",
    "label_removals.count_carriers": PASS,
    "label_removals.distinct_carried": PASS,
    "label_sets.carried_removals": WRITE,
    "lexical.keys_ranked": EXACT_KEYS,
    "lexical.keys_tie_group": EXACT_KEYS,
    "lexical.nearest": LEG,
    "lexical.nearest_sql": LEG,
    "lexical.ranked": LEG,
    "lexical.ranked_sql": LEG,
    "lexical.tie_group": LEG,
    "link_checks.owner_sources": UNROUTED,
    "near_duplicates.section_counts": UNROUTED,
    "retired_purge.holds_postings": PASS,
    "retired_purge.unfinished_mutations": PASS,
    "review_queue.queue_keys": UNROUTED,
    "review_queue.queue_keys_sql": UNROUTED,
    "source_governance.turn_headers": PASS,
    "sources.summaries_unlinked": PASS,
    "speaker_matches.candidate_count": UNROUTED,
    "speaker_matches.candidate_uris": UNROUTED,
    "speaker_matches.deleted_candidate_uris": UNROUTED,
    "speaker_matches.discussion_namespaces": UNROUTED,
    "speaker_matches.discussion_namespaces_sql": UNROUTED,
    "speaker_matches.identified_ids": UNROUTED,
    "speaker_matches.label_counts": UNROUTED,
    "speaker_matches.matching_by_hash": UNROUTED,
    "speaker_matches.named_in_any_version": UNROUTED,
    "speaker_matches.namespaces_matching": UNROUTED,
    "speaker_matches.owed_map_keys": UNROUTED,
    "speaker_matches.pending_uris": UNROUTED,
    "speaker_matches.stored_ids": UNROUTED,
    "speaker_matches.titles_naming": UNROUTED,
    "speaker_matches.titles_naming_org": UNROUTED,
    "speaker_matches.top_labels": UNROUTED,
    "speaker_matches.unchecked_counts": UNROUTED,
    "speaker_matches.versions_naming": UNROUTED,
    "store_loom.facet_counts_sql": UNROUTED,
    "store_loom.projections": UNROUTED,
    "store_loom.rewrite": UNROUTED,
    "term_freq.rebuild": MODULE_REASONS["server/cli/"],
}
REASONS: Final = frozenset(
    {WRITE, PASS, LEG, EXACT_KEYS, UNROUTED, NESTED, UNSERVED, *MODULE_REASONS.values()}
)

# The twin modules, each public read of which twins a covered read or one of `OTHER_TWINS`.
TWIN_MODULES: Final = (
    "shard_anchors",
    "shard_facets",
    "shard_items",
    "shard_links",
    "shard_marks",
    "shard_parses",
    "shard_terms",
    "shard_turns",
)
# The modules a twin lives in: the twin modules, and `shard_reads`, whose statements a
# content list sends.
TWIN_HOMES: Final = (*TWIN_MODULES, "shard_reads")
# Twins of reads outside the covered modules, each with the read it answers.
OTHER_TWINS: Final = {
    "shard_reads.list_ordered_sql": "knowledge.list's `ingested` and `recent` orders",
}


def _strings(node: ast.AST) -> Iterator[str]:
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            yield n.value


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _module_path(dotted: str) -> str:
    return dotted.replace(".", "/") + ".py"


# A `from server... import ...` statement, at any indentation: its module and its names.
_FROM_IMPORT: Final = re.compile(
    r"^[ \t]*from[ \t]+(server(?:\.\w+)+)[ \t]+import[ \t]+(\([^)]*\)|[^\n]*)", re.M
)


def _importers(texts: Mapping[str, str]) -> dict[tuple[str, str], set[str]]:
    """(module path, name) -> the paths of `texts` that import `name` from that module, read
    off their import statements' text, far faster than parsing every file with `ast`."""
    out: dict[tuple[str, str], set[str]] = defaultdict(set)
    for path, text in texts.items():
        for module, names in _FROM_IMPORT.findall(text):
            for name in re.sub(r"#[^\n]*", "", names).strip("()").split(","):
                name = name.split(" as ")[0].strip()
                if name:
                    out[_module_path(module), name].add(path)
    return out


@cache
def _modules() -> dict[str, ast.Module]:
    """The modules of `server/` that name a table content shards hold, and those that
    import a constant of one of them that names one."""
    texts = {str(p.relative_to(ROOT)): p.read_text() for p in (ROOT / "server").rglob("*.py")}
    found = {path: ast.parse(text) for path, text in texts.items() if _TABLE.search(text)}
    importers = _importers(texts)
    for path, tree in list(found.items()):
        for node in tree.body:
            if isinstance(node, ast.Assign):
                targets = node.targets
            else:
                targets = [node.target] if isinstance(node, ast.AnnAssign) else []
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            if not names or not _TABLE.search(" ".join(_strings(node))):
                continue
            for other in sorted({o for n in names for o in importers.get((path, n), ())}):
                found.setdefault(other, ast.parse(texts[other]))
    return found


@cache
def _definitions() -> dict[tuple[str, str], ast.AST]:
    """Each module-level function and constant of `server/`, by (path, name)."""
    found: dict[tuple[str, str], ast.AST] = {}
    for path, tree in _modules().items():
        for node in tree.body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                found[path, node.name] = node
            elif isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    if isinstance(t, ast.Name):
                        found[path, t.id] = node.value
    return found


@cache
def _imported(path: str) -> dict[str, tuple[str, str]]:
    """The names `path` imports from a module of `server/`, by local name."""
    out = {}
    for node in _modules()[path].body:
        if isinstance(node, ast.ImportFrom) and node.module:
            for a in node.names:
                out[a.asname or a.name] = (_module_path(node.module), a.name)
    return out


def _resolved(path: str, name: str) -> tuple[str, str] | None:
    """The definition `name` means in `path`: its own, or a constant it imports (a call
    into another module is that module's read, not this one's)."""
    defs = _definitions()
    if (path, name) in defs:
        return path, name
    found = _imported(path).get(name)
    if found is None or found not in defs:
        return None
    return None if isinstance(defs[found], ast.FunctionDef | ast.AsyncFunctionDef) else found


@cache
def _reach() -> dict[tuple[str, str], tuple[frozenset[str], bool]]:
    """Each definition's shard-held tables and whether it selects, through the definitions
    it names (its module's, and constants it imports), to a fixed point."""
    defs = _definitions()
    tables = {k: set(_TABLE.findall(" ".join(_strings(v)))) for k, v in defs.items()}
    selects = {k: any(re.search(r"\bSELECT\b", s) for s in _strings(v)) for k, v in defs.items()}
    users: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for k, v in defs.items():
        for n in _names(v):
            r = _resolved(k[0], n)
            if r is not None and r != k:
                users.setdefault(r, set()).add(k)
    todo = [k for k in defs if tables[k] or selects[k]]
    while todo:
        r = todo.pop()
        for k in users.get(r, ()):
            if not tables[r] <= tables[k] or (selects[r] and not selects[k]):
                tables[k] |= tables[r]
                selects[k] |= selects[r]
                todo.append(k)
    return {k: (frozenset(tables[k]), selects[k]) for k in defs}


def _covered() -> dict[str, str]:
    """Each covered read, `<module>.<function>`, by the path of its module."""
    reach = _reach()
    out: dict[str, str] = {}
    for (path, name), node in _definitions().items():
        if name.startswith("_") or not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        tables, selects = reach[path, name]
        wanted = tables if path in NAMED else tables & _PER_DOCUMENT_OR_TERMS
        if not selects or not wanted:
            continue
        if any(path.startswith(prefix) for prefix in MODULE_REASONS):
            continue
        key = f"{Path(path).stem}.{name}"
        assert key not in out, f"two covered modules share the name of {key}"
        out[key] = path
    return out


def test_the_scan_finds_reads_through_helpers_and_imported_constants() -> None:
    covered = _covered()
    # A constant of another module names the table (`FACET_ITEMS_TABLE`).
    assert covered["field_classes.item_values"] == "server/knowledge/store/field_classes.py"
    # A helper builds the statement (`_postings_sql`), over a table no other reason names.
    assert "chunk_terms.postings" in covered
    # A statement another module nests in its own (knowledge.list's `rests_on`).
    assert covered["document_links.resting_term"] == "server/knowledge/store/document_links.py"
    # A write with no SELECT is no read.
    assert "document_links.insert" not in covered


def test_the_import_index_reads_every_form_of_a_from_import() -> None:
    texts = {
        "a.py": "from server.x.y import A, B as C  # why\n",
        "b.py": "def f():\n    from server.x.y import (\n        D,  # why\n        E,\n    )\n",
    }
    found = _importers(texts)
    assert {name for (module, name) in found if module == "server/x/y.py"} == {"A", "B", "D", "E"}
    assert found["server/x/y.py", "E"] == {"b.py"}


def test_every_covered_read_has_a_twin_or_a_reason() -> None:
    covered = set(_covered())
    assert sorted(covered - set(LEDGER)) == [], "a read with neither a twin nor a reason"
    assert sorted(set(LEDGER) - covered) == [], "a ledger entry for no covered read"


def test_each_entry_names_a_twin_that_answers_for_its_read_or_a_known_reason() -> None:
    for read, entry in LEDGER.items():
        if entry in REASONS:
            continue
        module, name = entry.split(".")
        assert module in TWIN_HOMES, (read, entry)
        twin = getattr(importlib.import_module(f"server.knowledge.store.{module}"), name)
        assert callable(twin), entry
        doc = inspect.getdoc(twin) or ""
        assert doc.startswith(f"`{read}`"), f"{entry} does not name {read} first"


def test_every_public_read_of_the_twin_modules_is_in_the_ledger() -> None:
    named = {e for e in LEDGER.values() if e not in REASONS} | set(OTHER_TWINS)
    for module in TWIN_MODULES:
        found = importlib.import_module(f"server.knowledge.store.{module}")
        for name in found.__all__:
            value = getattr(found, name)
            if inspect.iscoroutinefunction(value):
                assert f"{module}.{name}" in named, f"{module}.{name} twins no ledgered read"
    for entry in OTHER_TWINS:
        module, name = entry.split(".")
        assert callable(getattr(importlib.import_module(f"server.knowledge.store.{module}"), name))


def test_the_ledger_fails_on_a_covered_read_with_neither_a_twin_nor_a_reason() -> None:
    covered = set(_covered())
    without = {k: v for k, v in LEDGER.items() if k != "discussion_turns.topics"}
    assert covered - set(without) == {"discussion_turns.topics"}
