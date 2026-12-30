"""The functions under server/ that hold a statement writing a table, for the censuses that
list them (`test_label_derivation_census.py`, `test_chunk_insert_sites.py`), and each such
statement, for the walk that orders it after a leg's label (`test_derivation_legs.py`).
The label derivation census's list of the statements writing a labelled or dependent
table, `CONTENT_SITES`, is here, since the walk reads its carries too.

A statement is a `.insert(<table>, ...)` call or an SQL literal (`INSERT INTO <table>`, or
a statement a census names). A table is read from a string, an f-string, a module's
string constant or one imported from another server module. A ClickHouse client's
`.insert(` whose table none of those names is unresolved: it is listed in `UNRESOLVED`
with the tables it may write, and a census counts it for those, so a table passed in a
variable is never missed. A `.insert(` on any other receiver (a list, a store module's
own wrapper) is the statement it calls, which is matched where it is written.
"""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path

from server.core import label_scope
from server.core.governance_fields import TABLE_KEYS
from server.core.vectors.index.classes import CLASS_INDEXES
from server.knowledge.store.vector_method_watch import STATE_SPECS
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX

ROOT = Path(__file__).resolve().parents[2]

# (file under ROOT, function): a statement at module level under the name it is assigned to.
Site = tuple[str, str]

INSERT_INTO = re.compile(r"\bINSERT\s+INTO\s+(loom\.\w+)\b")
# The receiver of a ClickHouse client's insert: `ch`, `client`, `get_client()` and the like.
_CLIENT = re.compile(r"(?:^|[.(])(?:ch|client|_client|get_client|_default_client)\b")

_SECRETS = frozenset(
    {
        "loom.signing_keys",
        "loom.code_repos",
        "loom.qa_sources",
        "loom.knowledge_sources",
        "loom.knowledge_source_push",
        "loom.query_history_sources",
        "loom.live_sources",
        "loom.connected_accounts",
        "loom.provider_configuration",
        "loom.oauth_state",
        "loom.analysis_secrets",
    }
)
_MIRRORS = frozenset({"loom.code_repos", "loom.namespaces"})

# Each ClickHouse client insert whose table is not named where it is written: the tables
# it may write (none a census lists, when empty), and why.
UNRESOLVED: dict[Site, tuple[frozenset[str], str]] = {
    ("server/cli/deployment_move.py", "_release_source"): (
        frozenset({"loom.deployment_moves"}),
        "a move's record in the database of the deployment it releases",
    ),
    ("server/cli/deployment_move.py", "_write_move"): (
        frozenset({"loom.deployment_moves"}),
        "a move's record in the source's or the target's database",
    ),
    ("server/cli/instance_absorb.py", "_record_move"): (
        frozenset({"loom.deployment_moves"}),
        "an absorb's record in the source's or the target's database",
    ),
    ("server/cli/instance_import.py", "_carry"): (
        frozenset(
            {
                "loom.namespace_types",
                "loom.namespace_policies",
                "loom.namespace_guides",
                "loom.entity_decisions",
            }
        ),
        "an imported namespace's types, policies, guide revisions and identity decisions",
    ),
    ("server/cli/move_ch.py", "_record"): (
        frozenset({"loom.move_partitions"}),
        "a copied partition's record in the database a move keeps its records in",
    ),
    ("server/cli/secrets.py", "_reseal_clickhouse"): (
        _SECRETS,
        "a sealed column of a table that holds secrets, sealed again under a new key",
    ),
    ("server/cli/secrets.py", "reseal_all"): (
        _SECRETS,
        "a sealed column of a table that holds secrets, sealed again under a new key",
    ),
    ("server/core/ch.py", "_q"): (
        frozenset(),
        "the client's own insert, which every statement this module lists is sent through",
    ),
    ("server/core/chdb.py", "_fenced_insert"): (
        frozenset(),
        "the temporary table a fenced insert stages its rows in",
    ),
    ("server/core/governance_replay.py", "write"): (
        frozenset(TABLE_KEYS),
        "a reconcile's planned version rows of a journalled table",
    ),
    ("server/core/pg_mirrors.py", "_send"): (
        _MIRRORS,
        "a Postgres mirror's rows: the code repositories and the namespace registry",
    ),
    ("server/core/pg_mirrors.py", "rebuild"): (
        _MIRRORS,
        "the twin a mirror's rebuild fills and exchanges for its table",
    ),
    ("server/core/sealed_keys.py", "insert"): (
        frozenset({"loom.entity_hash_key", "loom.knowledge_hold_key"}),
        "a sealed key's one row, in the key's own table",
    ),
    ("server/core/vectors/index/class_index.py", "write_rows"): (
        frozenset(index.index_table for index in CLASS_INDEXES.values()),
        "a class's index rows, copied from a batch of one of its base tables",
    ),
    ("server/core/vectors/index/state.py", "write_report_slots"): (
        frozenset(spec.state_table for spec in STATE_SPECS),
        "the threshold watch writes report slots to each vector class's state table",
    ),
    ("server/identity/app/policy_witness.py", "_write"): (
        frozenset({"loom.agent_events", "loom.memory_exposures"}),
        "a history policy's event and exposure rows",
    ),
    ("server/insights/store/usage.py", "write"): (
        frozenset({"loom.usage_meter"}),
        "usage meter rows",
    ),
    ("server/insights/store/audit_markers.py", "write_expired"): (
        frozenset({"loom.audit_removal_markers"}),
        "the audit chain's expiry markers",
    ),
    ("server/knowledge/store/document_marks.py", "insert"): (
        frozenset({"loom.document_marks", "loom.document_open_marks", "loom.document_mark_events"}),
        "a document's mark tables",
    ),
    ("server/knowledge/store/thread_turns.py", "replace_table"): (
        frozenset({"loom.conversation_threads"}),
        "the twin a thread projection's rebuild fills and exchanges for it",
    ),
    ("server/knowledge/store/vector_index.py", "insert_index_rows"): (
        frozenset(
            {
                "loom.chunk_vectors",
                "loom.chunk_vectors_2",
                "loom.chunk_vectors_3",
                "loom.chunk_vectors_4",
            }
        ),
        "a chunk batch's index rows, in the graph table the namespace's index is placed in",
    ),
    ("server/llm/cache.py", "_bg"): (
        frozenset(),
        "the model response cache, whose table a setting names",
    ),
    ("server/memory/app/projections.py", "_insert_triples"): (
        frozenset({"loom.entity_triples", "loom.entity_triple_memories"}),
        "a memory's graph triples",
    ),
    ("server/memory/app/reembed.py", "_rewrite_page"): (
        frozenset({"loom.entity_vectors", "loom.conversation_embeddings"}),
        "a re-embed's vector rows, each with every other column of the row it rewrites",
    ),
    ("server/memory/app/search/telemetry.py", "_bg"): (
        frozenset({"loom.search_trace_log", "loom.query_nodes"}),
        "a search's trace and query nodes",
    ),
    ("server/memory/store/copy_writes.py", "insert_copy_rows"): (
        frozenset({"loom.memory_ivf", "loom.memory_chunk_ivf"}),
        "a batch's rows in a memory coded copy, of a namespace whose method is `ivf`",
    ),
    ("server/memory/store/entity_repair.py", "insert_rederived"): (
        frozenset(
            {
                "loom.entity_edge_rows",
                "loom.entity_edges",
                "loom.entity_edge_memories",
                "loom.entity_triple_rows",
                "loom.entity_triples",
                "loom.entity_triple_memories",
            }
        ),
        "re-derived graph link rows",
    ),
    ("server/memory/store/index_store.py", "insert"): (
        frozenset({MEMORY_INDEX.index_table, MEMORY_CHUNK_INDEX.index_table}),
        "a memory or memory chunk index's rows, copied from a batch of its base table",
    ),
    ("server/memory/store/read_receipts.py", "insert"): (
        frozenset({"loom.read_receipts", "loom.read_receipts_private"}),
        "a read batch's receipts",
    ),
    ("server/memory/store/read_receipts.py", "insert_committed"): (
        frozenset({"loom.read_receipts", "loom.read_receipts_private"}),
        "a read's receipts, written before its reply",
    ),
    ("server/observability/otel_exporters.py", "export"): (
        frozenset(),
        "the telemetry export tables",
    ),
    ("server/tracker/store/github_feed.py", "put_items"): (
        frozenset({"feed_issues", "feed_prs", "feed_comments"}),
        "a tracker feed's records",
    ),
    ("server/workers/pg_publish_jobs.py", "insert"): (
        frozenset(
            {
                "loom.memory_records",
                "loom.memory_record_fields",
                "loom.memory_record_conflicts",
                "loom.conversation_states",
            }
        ),
        "a projection the Postgres authority publishes: rows a request committed",
    ),
}


# The tables whose rows a label covers: a labelled row's, and those a read takes with it.
CONTENT_TABLES = label_scope.LABELLED_TABLES | label_scope.DEPENDENT_TABLES

# (file, function) of each insert into a content table -> what labels or carries its rows:
# `op:<name>` for one op's write, `worker:<name>` for one worker's, `carry:<why>` for a
# rewrite or copy whose rows keep the label columns of the rows they replace, and
# `store:<why>` for the one insert of a table that ops and workers reach, whose rows
# take the label columns their caller computed. A statement at module level is listed
# under the name it is assigned to.
CONTENT_SITES: dict[tuple[str, str], str] = {
    ("server/core/schema/prechecks.py", "FILL_COPY"): (
        "carry:the copy rows an upgrade writes for the chunk rows that lack one, selected "
        "from those rows with their label columns"
    ),
    ("server/identity/store/skills.py", "insert_rows"): (
        "store:the skill rows of skill.save, skill.fork, skill.decide and skill.delete; the "
        "first three are listed in UNLABELLED, and skill.delete rewrites a row it read with "
        "its columns"
    ),
    ("server/knowledge/store/access_sets.py", "RESTAMP_COPY"): (
        "carry:a move to a new access set copies the chunk index rows with their label columns"
    ),
    ("server/knowledge/store/chunks.py", "insert_chunks"): (
        "store:the chunks of a document write, each with its document row's label set"
    ),
    ("server/knowledge/store/chunks.py", "copy_revision"): (
        "carry:a move or a revision copy inserts a document's chunks again, columns kept"
    ),
    ("server/knowledge/store/chunks.py", "copy_revisions"): (
        "carry:a tag rewrite copies chunks to their document's new version, columns kept"
    ),
    ("server/knowledge/store/conversations.py", "append"): "op:conversation.append",
    ("server/knowledge/store/vector_copy.py", "_INSERT"): (
        "carry:the copy rows of chunk rows, written from those rows with their label columns"
    ),
    ("server/knowledge/store/vector_copy.py", "insert_copy_rows"): (
        "store:the copy rows of a chunk batch, each with its chunk row's label columns"
    ),
    ("server/knowledge/store/conversations.py", "insert_embedding"): (
        "store:the vector row of a stored turn, with the turn's label columns"
    ),
    ("server/knowledge/store/conversations.py", "_embedding_versions"): (
        "carry:a turn's vector rows again, with the turn's label columns"
    ),
    ("server/knowledge/store/conversations.py", "_reconcile_sql"): (
        "carry:the vector rows a turn lacks, built from the turn's row and its columns"
    ),
    ("server/knowledge/store/conversations.py", "backfill_embedding_repos"): (
        "carry:copies recent live embedding rows with their label columns, filling repo"
    ),
    ("server/knowledge/store/documents.py", "publish"): (
        "store:the document rows of every knowledge write: knowledge.upsert and "
        "knowledge.bulk_add label theirs, the ingest ops declare theirs, the others are "
        "listed in UNLABELLED"
    ),
    ("server/knowledge/store/reports.py", "insert_version"): "op:knowledge.reports.update",
    ("server/memory/app/reembed.py", "_rewrite_page"): (
        "carry:a re-embed rewrites a turn's vector rows with every other column, label "
        "columns included"
    ),
    ("server/workers/pg_publish_jobs.py", "insert"): (
        "carry:publishes the record rows a request committed to the Postgres authority, with "
        "the label columns it stored"
    ),
    ("server/memory/app/consolidate.py", "_write_summary_vector"): (
        "carry:the vector row of a merged summary, with the summary row's label, the union "
        "of the merged rows' labels"
    ),
    ("server/memory/app/records.py", "restamp_records"): (
        "carry:a record's fields rewritten in place, with the record's label columns"
    ),
    ("server/memory/app/records.py", "_write_in_clickhouse"): "op:memory.record.write",
    # A decision's closed record version, which only decision.record writes.
    ("server/memory/app/records.py", "write_closed_record"): "op:decision.record",
    ("server/memory/app/working_memory.py", "_insert"): "op:working_memory.set",
    ("server/memory/store/inserts.py", "insert_memory_versions"): (
        "store:the memory rows of every memory write, each with the label its op computed "
        "or carried"
    ),
    ("server/memory/store/inserts.py", "insert_embedding_rows"): (
        "store:the vector rows of stored memories, each with its memory row's label set"
    ),
    ("server/memory/store/pg_shared.py", "insert_vectors"): (
        "carry:the shared tier's vector rows of a promoted memory, with its row's columns"
    ),
    ("server/memory/store/shared.py", "insert_shared_embedding"): (
        "carry:the shared tier's vector row of a promoted memory, with its row's columns"
    ),
    ("server/memory/store/pg_working_memory.py", "_LOCK"): (
        "store:a placeholder row that locks a new block's key, holding no content"
    ),
    ("server/memory/store/pg_working_memory.py", "_PUT"): (
        "store:a block's row under the authority, with the label its op computed"
    ),
    ("server/memory/store/pg_working_memory.py", "_COPY"): (
        "carry:the boot copy of every block, label columns included"
    ),
    ("server/memory/store/record_rewrites.py", "_RESTAMP"): (
        "carry:a record rewritten in place, with its label columns"
    ),
    ("server/memory/store/record_rewrites.py", "delete_below"): (
        "carry:an erasure's rewrite of a record written again at its first version, with the "
        "rewritten row's label columns"
    ),
    ("server/memory/store/records.py", "_COPY_ACTIVE_RECORDS"): (
        "carry:active records copied with every column, label columns included"
    ),
    ("server/memory/store/records.py", "insert_copies"): (
        "carry:a moved decision's records and field rows, written again in the other store "
        "of its collection with every column of the rows read, label columns included"
    ),
    ("server/memory/store/refusals.py", "insert_content_rows"): (
        "store:the raw chunks of a memory write, with the memory row's label set, and of a "
        "capture's turns, with the label set of the facts it stores apart"
    ),
    ("server/memory/store/session_briefs.py", "insert"): "op:session.brief_save",
    ("server/memory/store/session_briefs.py", "insert_committed"): "op:session.brief_save",
}


@functools.cache
def _module_constants(rel: str) -> Mapping[str, str]:
    """The string constants assigned at the top of the module at `rel`, by name."""
    path = ROOT / rel
    if not path.is_file():
        return {}
    return _assigned(ast.parse(path.read_text()))


def _assigned(tree: ast.Module) -> dict[str, str]:
    out: dict[str, str] = {}
    for node in tree.body:
        targets = (
            node.targets
            if isinstance(node, ast.Assign)
            else [node.target]
            if isinstance(node, ast.AnnAssign)
            else []
        )
        value = getattr(node, "value", None)
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            out |= {t.id: value.value for t in targets if isinstance(t, ast.Name)}
    return out


def constants(tree: ast.Module) -> dict[str, str]:
    """The module's string constants and those it imports by name from a server module."""
    out = _assigned(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not (node.module or "").startswith("server"):
            continue
        base = str(node.module).replace(".", "/")
        held = {**_module_constants(f"{base}/__init__.py"), **_module_constants(f"{base}.py")}
        for alias in node.names:
            if alias.name in held:
                out[alias.asname or alias.name] = held[alias.name]
    return out


@functools.cache
def _insert_constants(rel: str, root: Path = ROOT) -> frozenset[str]:
    """The names of the string constants at the top of the module at `rel` under `root`
    that hold an INSERT; the module is parsed only when its text names one."""
    path = root / rel
    if not path.is_file() or "INSERT" not in (source := path.read_text()):
        return frozenset()
    return frozenset(
        name for name, value in _assigned(ast.parse(source)).items() if "INSERT" in value
    )


def may_insert(source: str, imports: Iterable[tuple[str, str | None]], root: Path = ROOT) -> bool:
    """Whether `statements` may find an insert in the module of `source`, which imports
    `imports` (each a module and the name taken from it, None for the module itself): its
    text names an insert, or it imports a constant of a server module under `root` that
    holds one, which it may run by name (`constants`). A walk skips the search in the
    other modules."""
    if "insert" in source or "INSERT" in source:
        return True
    return any(
        name is not None
        and module.startswith("server")
        and any(
            name in _insert_constants(f"{module.replace('.', '/')}{end}", root)
            for end in ("/__init__.py", ".py")
        )
        for module, name in imports
    )


def text(node: ast.AST, consts: Mapping[str, str]) -> str:
    """A string literal's text, a named constant's, or an f-string's with each named
    constant in place and every other expression as `{source}`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id, "")
    if isinstance(node, ast.JoinedStr):
        parts = []
        for part in node.values:
            if isinstance(part, ast.Constant):
                parts.append(str(part.value))
            elif isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Name):
                parts.append(consts.get(part.value.id, "{" + part.value.id + "}"))
            else:
                parts.append("{" + ast.unparse(part) + "}")
        return "".join(parts)
    return ""


def _resolved(table: str) -> bool:
    return bool(table) and "{" not in table


def sites(
    source: str,
    rel: str,
    tables: Collection[str],
    *,
    statement: re.Pattern[str] | None = None,
    unresolved: Mapping[Site, tuple[frozenset[str], str]] = UNRESOLVED,
) -> tuple[set[Site], set[Site]]:
    """The sites of the module `source` (at `rel`) that write one of `tables`, and those
    holding a client insert whose table is unresolved and not in `unresolved`. A listed
    unresolved insert writes the tables it is listed with. `statement`: another SQL
    statement that counts as a write."""
    unknown: set[Site] = set()
    found = {
        site
        for _, site in statements(
            ast.parse(source),
            rel,
            tables,
            statement=statement,
            unresolved=unresolved,
            unknown=unknown,
        )
    }
    return found, unknown


def statements(
    tree: ast.Module,
    rel: str,
    tables: Collection[str],
    *,
    statement: re.Pattern[str] | None = None,
    unresolved: Mapping[Site, tuple[frozenset[str], str]] = UNRESOLVED,
    unknown: set[Site] | None = None,
) -> list[tuple[ast.AST, Site]]:
    """Each node of the module `tree` (at `rel`) that writes one of `tables`, with its
    site, as `sites` finds them; a client insert whose table is unresolved and not in
    `unresolved` adds its site to `unknown`."""
    consts = constants(tree)
    found: list[tuple[ast.AST, Site]] = []
    missing: set[Site] = set() if unknown is None else unknown

    def writes(node: ast.AST, where: str) -> bool:
        if not isinstance(node, ast.Call):
            sql = text(node, consts)
            return any(t in tables for t in INSERT_INTO.findall(sql)) or bool(
                statement and statement.search(sql)
            )
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "insert" and node.args):
            return False
        table = text(node.args[0], consts)
        if _resolved(table):
            return table in tables
        if not _CLIENT.search(ast.unparse(func.value)):
            return False
        if (rel, where) not in unresolved:
            missing.add((rel, where))
            return False
        return bool(unresolved[(rel, where)][0] & set(tables))

    def visit(node: ast.AST, where: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            where = node.name
        elif isinstance(node, ast.Assign | ast.AnnAssign) and not where:
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            where = target.id if isinstance(target, ast.Name) else ""
        if writes(node, where):
            found.append((node, (rel, where)))
        if isinstance(node, ast.JoinedStr):
            return  # its parts are fragments of the one statement
        for child in ast.iter_child_nodes(node):
            visit(child, where)

    visit(tree, "")
    return found


def server_sites(
    tables: Collection[str],
    *,
    statement: re.Pattern[str] | None = None,
    unresolved: Mapping[Site, tuple[frozenset[str], str]] = UNRESOLVED,
) -> tuple[set[Site], set[Site]]:
    """`sites` over every module under server/."""
    found: set[Site] = set()
    unknown: set[Site] = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        rel = str(path.relative_to(ROOT))
        f, u = sites(path.read_text(), rel, tables, statement=statement, unresolved=unresolved)
        found |= f
        unknown |= u
    return found, unknown
