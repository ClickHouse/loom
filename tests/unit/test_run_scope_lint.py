"""Every memory-plane reader keeps to the run, and so does the write side.

A run-scope leak has one shape: a leg builds its own WHERE list instead of
sharing the fact leg's `_build_where`, so `run_id` never reaches it. This
lint finds every function in the retrieval and search packages and the tag
filter whose SQL reads loom.memory_embeddings, loom.memory_chunks or
loom.session_summaries and requires it to (a) test `run_id` in a predicate of its
own or through `run_bound`, (b) build its predicates through `_build_where`, or (c) be
on the explicit allow-list below with a reason.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "server" / "memory" / "app"
MODULES = (
    *sorted((APP / "retrieval").glob("*.py")),
    *sorted((APP / "search").glob("*.py")),
    APP / "search_tag_filter.py",
)
_READ = re.compile(r"FROM\s+loom\.(memory_embeddings|memory_chunks|session_summaries)\b")
# A run test the function writes: `run_id = {run_id:String}`, under any alias, or a call
# of `run_bound`, which builds that term. A column it selects or a comment that names the
# run is no test.
_RUN_TEST = re.compile(r"\brun_id\s*=\s*\{|\brun_bound\(")

# Functions that read a memory-plane table and may legitimately carry no run
# predicate, by name, or as `path:name` (the path under server/memory/app) for a name
# another module could reuse.
# Every entry needs a reason; a removed function fails the test so the list cannot rot.
ALLOW: dict[str, str] = {
    # Receive the fact leg's already-built clauses (run_id included by
    # `_build_where`) as arguments; they compose, they do not filter.
    "_fact_leg_sql": "vector_search's SQL phase: receives the `where` list _build_where built there (run included)",
    "_nearest_within_sql": "bm25_hybrid's neighbour test inside _fact_leg_sql: receives that statement's own PREWHERE and WHERE (run included)",
    "superseded_naming_sql": "the replaced rows that use a name of the query: its read of the embedding rows receives the WHERE _build_where built in promoted._matches (run included)",
    "replaced_facts_sql": "the facts a page's rows replaced: its read of the embedding rows receives the WHERE _build_where built in bring_replaced (run included)",
    "head_test_sql": (
        "the fact leg's head set: each identity's newest version under the leg's identity "
        "tests (its PREWHERE, the agent and model tests and `identity_bounds`); "
        "the run test stays in the outer WHERE, as under FINAL, so no replaced version passes"
    ),
    "_probe_key_reuse": "the key-axis corpus-shape probe: key reuse over the whole namespace, no rows read out",
    "_chunk_candidates_sql": "receives the chunk leg's predicates (run included) as a string",
    "_chunk_neighbor_sql": (
        "the neighbour windows of the chunks the leg served: its predicate is "
        "_chunk_identity_pred's terms, which join the bounds `read_bounds` builds (run included)"
    ),
    "_chunk_graph_sql": "stage 1 over the chunks a graph proposed: receives the chunk leg's predicates (run included) as a string",
    "_chunk_overlap_join": (
        "the entity-overlap join over the parents' embedding rows: its WHERE takes the "
        "terms _parent_reach builds, which join the bounds `read_bounds` builds (run included)"
    ),
    "_chunk_stage2_one_trip_sql": "receives the chunk leg's predicates (run included) as a string; both union branches carry them",
    "key_match_sql": "composes the key-match arm's `where` list built in _rows_for_ns (run included)",
    "key_match_component_sql": (
        "the key-match arm over the pooled keys: composes the same `where` list as "
        "key_match_sql (run included, from _key_match_where); its inner read selects "
        "`run_id` for that test"
    ),
    "key_match_precheck_sql": (
        "a keys-only existence probe (`SELECT 1 … LIMIT 1` over memory_key) inside the "
        "key-match arm's namespace, agent, user, session and session set terms "
        "(`key_match_precheck_where`); it reads no FINAL, and a row's run can differ "
        "between its versions, so the run stays with the arm statement it guards; "
        "it returns no row content and only decides whether that statement is issued"
    ),
    "retrieval/summaries.py:session_rows": (
        "the statement fetch_session_summaries hands the class index, for a graph's "
        "candidates or the scan: its WHERE is the `where_sql` built there (run included)"
    ),
    # Point reads by memory identity, not a search window.
    "read_row_tags": "re-reads pooled / served keys for their `tags` — include_tags and the hard tag belt; serves no new row",
    "_chunk_parent_pred": "builds the chunk leg's parent semi-join predicate — narrows the leg that already carries `c.run_id`; serves no row itself",
    "retrieval/chunks.py:parents": "the tag filter's parent read inside _chunk_parent_pred: its WHERE joins the bounds `read_bounds` built there (run included)",
    "_named_chunks": "the parent keys of the chunks a statement names, for _chunk_parent_pred — narrows the leg that already carries `c.run_id`; serves no row itself",
    "_parent_date_join": (
        "the chunk leg's parent-date join, one row per parent key: its WHERE takes the "
        "terms _parent_reach builds, which join the bounds `read_bounds` builds (run included)"
    ),
    "_chunk_session_date_join": (
        "the digest that dates a chunk's session, joined by session id onto chunks the "
        "leg already scoped (run included), inside the read's agent and user; a digest "
        "dates its session under any run, and the join serves no row itself"
    ),
    "_neighbour_parent_keys": "the parent keys of the neighbour windows for _parent_date_join: a superset of keys joined by key onto chunks the leg already scoped; serves no row itself",
    "_key_stats": "the key-match idf weights: key and stem counts over the namespace's keys, no rows read out (as _probe_key_reuse)",
    # Statement builders: the predicates arrive as `where_sql`
    # from `_anchor_pool_where` / `_digest_descent_where`, which carry the run.
    "anchor_pool_sql": "renders the anchor pool's statement over a where_sql built by _anchor_pool_where (run predicate there)",
    "digest_descent_sql": "renders the descent's statement over a where_sql built by _digest_descent_where (run predicate there)",
}


def _functions_with_reads(path: Path) -> dict[str, str]:
    src = path.read_text()
    tree = ast.parse(src)
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            seg = ast.get_source_segment(src, node) or ""
            if _READ.search(seg):
                out[node.name] = seg
    return out


def _all_reads() -> dict[str, tuple[Path, str]]:
    found: dict[str, tuple[Path, str]] = {}
    for m in MODULES:
        for name, seg in _functions_with_reads(m).items():
            found[f"{m.relative_to(APP).as_posix()}:{name}"] = (m, seg)
    return found


def test_build_where_carries_the_run_predicate() -> None:
    from server.memory.domain.search_sql import _build_where
    from server.memory.domain.search_types import SearchQuery

    q = SearchQuery(
        org="o",
        namespace="n",
        scope="private",
        agent="a",
        embedding_model="m",
        query_vec=[0.1],
        top_k=5,
        run_id="r",
    )
    where, params = _build_where(q)
    assert "e.run_id = {run_id:String}" in where and params["run_id"] == "r"


def test_every_memory_plane_reader_is_run_scoped_or_allow_listed() -> None:
    reads = _all_reads()
    assert reads, "no memory-plane reads found — the regex or module paths are stale"
    leaks = []
    for key, (_m, seg) in sorted(reads.items()):
        name = key.split(":", 1)[1]
        scoped = bool(_RUN_TEST.search(seg)) or "_build_where(" in seg
        if not scoped and name not in ALLOW and key not in ALLOW:
            leaks.append(key)
    assert not leaks, (
        f"memory-plane readers with no run predicate and no allow-list reason: {leaks}"
    )


def test_allow_list_names_real_functions() -> None:
    keys = set(_all_reads())
    names = {key.split(":", 1)[1] for key in keys}
    stale = sorted(n for n in ALLOW if n not in names | keys)
    assert not stale, f"allow-list entries no longer read a memory-plane table: {stale}"


# ---------------------------------------------------------------- write side


def test_every_merge_verdict_consults_the_run() -> None:
    """A run's write is the run's row. Every `merge`
    verdict (no insert; another row's id returned) is constructed in ONE
    helper, `merge_or_run_duplicate`, which decides it with the writer's run
    in view; the canonical match calls it, so it cannot drop a run's own write
    as another row's duplicate."""
    # The verdict rule and the check that calls it live in two modules.
    sources = [
        (ROOT / "server" / "memory" / sub / "conflicts.py").read_text() for sub in ("app", "domain")
    ]
    functions = [
        (node, ast.get_source_segment(src, node) or "")
        for src in sources
        for node in ast.walk(ast.parse(src))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    helper = None
    offenders = []
    for node, seg in functions:
        if node.name == "merge_or_run_duplicate":
            helper = seg
        elif 'verdict="merge"' in seg:
            offenders.append(node.name)
    assert helper is not None, "merge_or_run_duplicate is the one place a merge verdict is built"
    assert "new_run_id" in helper, (
        "merge_or_run_duplicate must decide with the writer's run in view"
    )
    assert not offenders, f"merge verdicts constructed outside merge_or_run_duplicate: {offenders}"
    callers = [
        n.name
        for n, seg in functions
        if n.name != "merge_or_run_duplicate" and "merge_or_run_duplicate(" in seg
    ]
    assert {"_verdict_on"} <= set(callers), callers
