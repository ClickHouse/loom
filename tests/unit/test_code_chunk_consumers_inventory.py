"""Every module that names the chunk tables, and how it reads a member of a
multi-branch repository.

A member's chunk content lives in its repository's store, so a chunk statement that
scopes by the member's namespace alone finds nothing. Reads go through
`server/code/store/index/content_store.py`; a module listed as ROUTED resolves its
source there. The others are listed with the reason they read or write as they do; a
new module naming these tables fails here until it is listed.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCANNED = ("server", "scripts", "bench", "dev")
NAMES = re.compile(
    r"code_chunks|code_chunk_members|code_term_|code_store_term_df|code_vector_table|code_doc_stats"
)

# Chunk reads that resolve the member's source through content_store: directly, or
# through CodeRepoBase.chunk_query_all / chunk_query_one.
ROUTED: frozenset[str] = frozenset(
    {
        "server/code/store/index/content_store.py",
        "server/code/store/index/base.py",
        "server/code/store/index/search.py",
        "server/code/store/index/files.py",
        "server/code/store/index/status.py",
        "server/code/store/index/grep.py",
        "server/code/store/index/symbols.py",
        "server/code/store/index/crossref.py",
        "server/code/store/index/contracts.py",
        # the stub read of a namespace (`pending_embed_chunks`: code.calibrate's worker and
        # the recovery's republish ask it of a plain member); the recovery's own key scans
        # name the table by a variable and read the namespaces that hold the rows
        "server/code/store/index/embed_queue.py",
    }
)

# Statement builders whose statements a routed module runs, and modules that name the
# tables only in prose or as count keys, reading through routed methods.
THROUGH_ROUTED: frozenset[str] = frozenset(
    {
        "server/code/domain/index/grep_sql.py",
        "server/code/domain/index/grep_plan.py",
        "server/code/app/index/corpus_stats.py",
        "server/code/app/branch_diff.py",
        "server/code/app/index/round_reads.py",
        "server/code/app/index_status.py",
        "server/code/api/models_status.py",
        "server/code/store/index/answers.py",
    }
)

# Writers, and the store's own maintenance: a member writes nothing until it is
# built into its store, a pinned member's publish copies its own rows into the store, and the store's embed recovery, prefix fill, sweep, release,
# census and statistics job read the namespace that holds the rows, the store itself.
WRITERS_AND_STORE_JOBS: frozenset[str] = frozenset(
    {
        "server/code/app/index/ingest.py",
        "server/code/app/index/ingest_resolve.py",
        "server/code/app/index/ingest_chunks.py",
        "server/code/app/index/store_write.py",
        "server/code/app/index/store_publish.py",
        "server/code/app/index/reembed_model.py",
        "server/code/app/index/embed_reuse.py",
        "server/code/workers/embed_recovery.py",
        "server/code/store/index/prefix_twin.py",
        "server/code/store/index/store_reclaim.py",
        "server/code/store/index/code_repos.py",
        "server/code/store/index/rows.py",
        "server/code/store/index/store_stats.py",
        "server/code/store/index/seed_copy.py",
        "server/code/store/index/repair_evidence.py",
        "server/code/domain/index/prefix_twin.py",
        "server/code/domain/extract/context_text.py",
        "server/code/domain/extract/tokenize.py",
        "server/cli/code_maintenance.py",
        "server/cli/code_backfill.py",
        "server/erasure/store/census.py",
        "server/erasure/store/mutations.py",
    }
)

# Org-wide or table-wide readers: one row per (org, namespace, path, chunk_id) holds
# for a store as for any namespace, a store's embed backlog is its own recovery's, and
# the store's hidden name is left out where hidden names are; schema, codec, compaction
# and backup tooling; settings and benchmarks.
TABLE_WIDE: frozenset[str] = frozenset(
    {
        "server/insights/domain/provider_source_policy.py",
        "server/insights/domain/provider_rebuild.py",
        "server/insights/domain/provider_serving_policy.py",
        "server/insights/app/provider_rebuild_batch.py",
        "server/insights/app/provider_rebuild_page.py",
        "server/insights/app/provider_rebuild_backend.py",
        "server/insights/app/provider_coordinator.py",
        "server/insights/app/provider_runtime.py",
        "server/insights/store/provider_prefix.py",
        "server/code/domain/index/stores.py",
        "server/code/app/index/compaction.py",
        "server/cli/code.py",
        "server/observability/otel_probes.py",
        "server/erasure/store/org_scope.py",
        "server/core/vectors/code_tables.py",
        "server/core/vectors/placeholders.py",
        "server/core/schema/vector_codec_ddl.py",
        "server/settings/catalog.py",
        "scripts/ops/vector_codec_rebuild.py",
        "scripts/gates/docker_provider_data.py",
        "dev/backup_loom.py",
        "dev/restore_loom.py",
        "bench/code_intel_ka_slice.py",
        "bench/code_dependents_replay.py",
        "bench/code_grep_replay.py",
        "scripts/ops/vector_codes_recall.py",
    }
)

GROUPS = (ROUTED, THROUGH_ROUTED, WRITERS_AND_STORE_JOBS, TABLE_WIDE)
LISTED = frozenset().union(*GROUPS)
# How a routed module resolves a member's source.
ROUTE_CALLS = re.compile(r"content_store\.chunk_source\(|chunk_query_(all|one)\(|\.bind\(")


def _naming_modules() -> set[str]:
    out: set[str] = set()
    for top in SCANNED:
        for p in (ROOT / top).rglob("*.py"):
            if NAMES.search(p.read_text(encoding="utf-8", errors="replace")):
                out.add(p.relative_to(ROOT).as_posix())
    return out


def test_every_module_naming_the_chunk_tables_is_listed() -> None:
    unlisted = sorted(_naming_modules() - LISTED)
    assert not unlisted, (
        "these modules name the chunk tables and are not in the content_store inventory; "
        f"route their reads through content_store or list why they need not: {unlisted}"
    )


def test_listed_modules_still_name_the_chunk_tables() -> None:
    stale = sorted(LISTED - _naming_modules())
    assert not stale, f"listed but no longer naming the chunk tables: {stale}"


def test_the_lists_do_not_overlap() -> None:
    assert sum(len(g) for g in GROUPS) == len(LISTED)


def test_a_routed_module_reads_through_content_store() -> None:
    for rel in sorted(ROUTED - {"server/code/store/index/content_store.py"}):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert ROUTE_CALLS.search(text), rel


# SQL that reads a chunk table, and what binds it to the member's source: the source's own
# namespace predicate (`namespace_sql`), `bind`, or a call that binds (`chunk_query_*`).
SQL = re.compile(r"\bFROM\b|\bJOIN\b")
CHUNK_TABLE = re.compile(
    r"loom\.code_chunks\w*|code_vector_table\(|grep_sql\.grep_|_function_chunks\("
)
BOUND_TEXT = re.compile(r"namespace_sql\(|\.bind\(")
ROUTING_CALLS = frozenset({"chunk_query_all", "chunk_query_one", "bind"})

# Statements a routed module sends that are not bound, and why they need not be, as
# (how many such statements the function holds, why): each picks the member's own table or
# the chunk table itself, by whether the namespace shares. A function that gains another
# unbound statement fails until the count says so.
UNBOUND_BY_DESIGN: dict[tuple[str, str], tuple[int, str]] = {
    ("server/code/store/index/files.py", "seed_error_payloads"): (
        1,
        "reads the member rows when the namespace shares and its own chunk rows otherwise",
    ),
    ("server/code/store/index/search.py", "_function_chunks"): (
        1,
        "the FROM and WHERE fragment of two statements; each is bound where `chunk_query_all` takes it",
    ),
    ("server/code/store/index/files.py", "has_retired_file_chunks"): (
        1,
        "reads the member rows when the namespace shares and its own chunk rows otherwise",
    ),
    ("server/code/store/index/files.py", "rows_after_head"): (
        1,
        "counts the member rows when the namespace shares and its own chunk rows otherwise",
    ),
    ("server/code/store/index/grep.py", "statement"): (
        1,
        "the builder both of its callers bind: `src.bind` for the member's own read, and the "
        "source's namespace predicate for the store's scan",
    ),
}


def test_a_routed_module_runs_no_chunk_statement_unbound() -> None:
    """Every SQL statement a routed module writes over a chunk table is bound to the
    member's source in the statement itself (or by the call it is handed to): a member's
    own namespace holds no chunk row, so a statement that is not bound reads nothing for
    it. Judged per statement, not per function: a function that routes one read and
    sends another straight to the client fails on the second."""
    unbound: list[str] = []
    for rel in sorted(ROUTED - {"server/code/store/index/content_store.py"}):
        held: dict[str, list[int]] = {}
        for line, function, bound in _bound_statements(rel):
            if not bound:
                held.setdefault(function, []).append(line)
        for function, lines in held.items():
            allowed = UNBOUND_BY_DESIGN.get((rel, function), (0, ""))[0]
            if len(lines) != allowed:
                unbound.append(f"{rel}:{lines} ({function}: {len(lines)}, listed {allowed})")
    assert not unbound, f"chunk statements not bound to the member's source: {unbound}"


def test_every_statement_left_unbound_by_design_still_exists() -> None:
    gone: list[tuple[str, str]] = []
    for rel, function in UNBOUND_BY_DESIGN:
        unbound = [f for _, f, bound in _bound_statements(rel) if not bound and f == function]
        if len(unbound) != UNBOUND_BY_DESIGN[(rel, function)][0]:
            gone.append((rel, function))
    assert not gone, sorted(gone)


def _bound_statements(rel: str) -> list[tuple[int, str, bool]]:
    return _statements((ROOT / rel).read_text(encoding="utf-8"))


def _statements(source: str) -> list[tuple[int, str, bool]]:
    """Each SQL statement in `source` that reads a chunk table: its line, its function, and
    whether it is bound to the member's source. A statement is a string literal, or a call
    of a `grep_sql` builder; it is bound when it carries the source's own namespace
    predicate or `bind`, is an argument of `chunk_query_all` / `chunk_query_one` (which bind
    it), is held by a name that a routing call takes before the name is assigned again, or
    interpolates a piece the same function built with one of those."""
    tree = ast.parse(source)
    parent = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
    found: list[tuple[int, str, bool]] = []
    for node in ast.walk(tree):
        builder = isinstance(node, ast.Call) and _is_statement_builder(node)
        if not builder and not isinstance(node, ast.JoinedStr | ast.Constant):
            continue
        if isinstance(node, ast.Constant) and not isinstance(node.value, str):
            continue
        up = parent.get(node)
        if isinstance(up, ast.JoinedStr | ast.Expr):  # a part of an f-string; a docstring
            continue
        text = ast.unparse(node)
        function = _enclosing_function(node, parent)
        if not builder and (
            not SQL.search(text)
            or not (CHUNK_TABLE.search(text) or _names_a_vector_table(text, function))
        ):
            continue
        bound = _is_bound(node, text, parent, function)
        found.append((node.lineno, function.name if function else "", bound))
    return found


def _is_statement_builder(call: ast.Call) -> bool:
    """A call of one of the `grep_sql` statement builders."""
    func = call.func
    return (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "grep_sql"
        and func.attr.startswith("grep_")
    )


def _enclosing_function(node: ast.AST, parent: dict[ast.AST, ast.AST]) -> Any:
    while node in parent:
        node = parent[node]
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            return node
    return None


def _assignments(function: Any) -> list[tuple[str, int, ast.expr]]:
    """(name, line, value) of each simple assignment in the function, annotated ones too."""
    out: list[tuple[str, int, ast.expr]] = []
    for stmt in ast.walk(function) if function else ():
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target, value = stmt.target, stmt.value
        else:
            continue
        if isinstance(target, ast.Name):
            out.append((target.id, stmt.lineno, value))
    return out


def _assigned_texts(function: Any) -> dict[str, str]:
    """name -> the source text of what the function assigns to it, one level."""
    return {name: ast.unparse(value) for name, _, value in _assignments(function)}


def _names_a_vector_table(text: str, function: Any) -> bool:
    """The statement interpolates a name the function set to `code_vector_table(...)` or to
    `_chunk_table(...)` (the files module's wrapper over it)."""
    for name, value in _assigned_texts(function).items():
        if ("code_vector_table(" in value or "_chunk_table(" in value) and re.search(
            rf"\{{{name}\}}", text
        ):
            return True
    return False


def _is_bound(node: ast.AST, text: str, parent: dict[ast.AST, ast.AST], function: Any) -> bool:
    if BOUND_TEXT.search(text):
        return True
    for name, value in _assigned_texts(function).items():
        if re.search(rf"\{{{name}\}}", text) and BOUND_TEXT.search(value):
            return True
    up = node
    while up in parent:
        up = parent[up]
        if isinstance(up, ast.Call) and _callee(up) in ROUTING_CALLS:
            return True
        if isinstance(up, ast.FunctionDef | ast.AsyncFunctionDef):
            break
    holder = parent.get(node)
    if function is not None and isinstance(holder, ast.Assign | ast.AnnAssign):
        target = holder.targets[0] if isinstance(holder, ast.Assign) else holder.target
        if isinstance(target, ast.Name):
            # Taken by a routing call before the name holds anything else.
            end = min(
                (
                    line
                    for n, line, _ in _assignments(function)
                    if n == target.id and line > node.lineno
                ),
                default=10**9,
            )
            return any(
                isinstance(call, ast.Call)
                and _callee(call) in ROUTING_CALLS
                and node.lineno <= call.lineno < end
                and any(isinstance(a, ast.Name) and a.id == target.id for a in call.args)
                for call in ast.walk(function)
            )
    return False


def _callee(call: ast.Call) -> str:
    return call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")


def _bound_in(source: str) -> list[tuple[str, bool]]:
    return [(function, bound) for _, function, bound in _statements(source)]


def test_a_grep_builder_call_is_a_statement_that_must_be_bound() -> None:
    source = (
        "class R:\n"
        "    async def a(self, org, ns):\n"
        "        return await self._ch.query_all(grep_sql.grep_chunks_sql(1))\n"
        "    async def b(self, org, ns):\n"
        "        return await self.chunk_query_all(org, ns, grep_sql.grep_chunks_sql(1))\n"
    )
    assert _bound_in(source) == [("a", False), ("b", True)]


def test_a_name_reused_for_an_unbound_then_a_bound_statement_is_judged_per_statement() -> None:
    source = (
        "async def read(self, org, ns):\n"
        '    sql = "SELECT * FROM loom.code_chunks WHERE org = 1"\n'
        "    first = await self._ch.query_all(sql)\n"
        '    sql = "SELECT * FROM loom.code_chunks WHERE org = 2"\n'
        "    return await self.chunk_query_all(org, ns, sql)\n"
    )
    assert _bound_in(source) == [("read", False), ("read", True)]


def test_an_annotated_assignment_holds_a_statement_and_a_vector_table_name() -> None:
    source = (
        "async def read(self, org, ns):\n"
        "    table: str = code_vector_table(1)\n"
        '    sql: str = f"SELECT * FROM {table} WHERE org = 1"\n'
        "    return await self._ch.query_all(sql)\n"
    )
    assert _bound_in(source) == [("read", False)]
