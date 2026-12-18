"""Every delete path on a content table is classified in `REMOVAL_PATHS`.

Static: the path literals `server/` passes to the journal, the rules' reasons and tables,
and each function whose statements delete from a content table, which `DELETE_SITES` maps
to its path, whose tables hold every table the function's statements delete from. A new
delete function fails here until it is classified: a removal, which records before it
writes, or a replace or housekeeping delete with its reason."""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

from server.core import governance_journal
from server.core.governance_journal import ALL, PathRule
from server.erasure.store import census
from tests.unit._table_mentions import is_postgres_module, module_strings

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"

# The calls whose first argument names a path: the journal's, and the plane helpers that
# hand their literal over to `governance_journal.removal`.
PATH_CALLS = frozenset({"removal", "removal_change", "not_journalled", "journalled_by", "_removal"})
DELETE = re.compile(
    r"\bDELETE\s+FROM\b|\bDELETE\s+WHERE\b|\bDROP\s+PARTITION\b|\bTRUNCATE\b", re.IGNORECASE
)
# A statement's words can sit in separate string literals of one call.
MAY_DELETE = re.compile(r"\bDELETE\b|\bPARTITION\b|\bTRUNCATE\b", re.IGNORECASE)
# The table a delete statement takes rows from: a name, or an f-string's `{name}`.
TARGET = re.compile(
    r"\b(?:DELETE\s+FROM|TRUNCATE(?:\s+TABLE)?)\s+([\w.]+|\{[\w.]+\})"
    r"|\bALTER\s+TABLE\s+([\w.]+|\{[\w.]+\})(?:\s+ON\s+CLUSTER\s+\S+)?"
    r"\s+(?:DELETE|DROP\s+PARTITION)\b",
    re.IGNORECASE,
)
# Every step of an erasure saga runs under `journalled_by("erasure.request")`.
ERASURE_STEPS = re.compile(r"^server\.erasure\.store\.steps_\w+:")

# "<module>:<function>" -> the path its deletes belong to.
DELETE_SITES: dict[str, str] = {
    "server.code.store.coverage_watches:clear_watches": "store.settled",
    "server.code.store.index.answers:delete_answer_entry": "code.answer_cache",
    "server.code.store.index.base:delete_state_keys": "code.reindex",
    "server.core.idempotency:check_owned": "store.settled",
    "server.core.idempotency:sweep_expired": "pg.retention_sweep",
    "server.core.idempotency:_pg_release": "store.settled",
    "server.identity.store.instance_transfers:drop_transfers": "store.settled",
    "server.identity.store.instance_transfers:drop_parts": "store.settled",
    "server.identity.store.instance_transfers:drop_older_versions": "store.superseded",
    "server.identity.store.skills:remove_below": "skill.delete",
    "server.knowledge.store.blobs:unwrite": "knowledge.reingest",
    "server.knowledge.store.blobs:delete": "knowledge.document_purge",
    "server.knowledge.store.blobs:_delete_in_postgres": "knowledge.document_purge",
    "server.knowledge.store.blobs:forget_uploads": "knowledge.document_purge",
    "server.knowledge.store.blobs:free_bytes": "knowledge.document_purge",
    "server.knowledge.store.chunk_terms:delete_version_ids": "knowledge.retired_purge",
    "server.knowledge.store.chunks:delete_versions": "erasure.fence",
    "server.knowledge.store.connected_accounts:erase": "connected_account.remove",
    "server.knowledge.store.conversations:unsave_message": "conversation.unsave",
    "server.knowledge.store.datasets:forget": "knowledge.reingest",
    "server.knowledge.store.datasets:forget_published": "knowledge.delete",
    "server.knowledge.store.datasets:forget_snapshot": "knowledge.reingest",
    "server.knowledge.store.discussion_turns:delete_revisions": "knowledge.reingest",
    "server.knowledge.store.document_drafts:delete": "erasure.request",
    "server.knowledge.store.document_purge:_purge_slice": "knowledge.document_purge",
    "server.knowledge.store.gaps:delete_miss": "erasure.fence",
    "server.knowledge.store.gaps:delete_build": "erasure.fence",
    "server.knowledge.store.gaps:delete_misses": "knowledge.gaps_off",
    "server.knowledge.store.gaps:delete_builds": "knowledge.gaps_off",
    "server.knowledge.store.ingestions:clear_uploads": "store.settled",
    "server.knowledge.store.legal_holds:delete_older_versions": "store.superseded",
    "server.knowledge.store.pg_blobs:unwrite": "knowledge.reingest",
    "server.knowledge.store.pg_blobs:delete": "knowledge.document_purge",
    "server.knowledge.store.pg_blobs:delete_uploads": "knowledge.document_purge",
    "server.knowledge.store.pg_blobs:forget_uploads": "knowledge.document_purge",
    "server.knowledge.store.pg_conversation_states:delete_older": "conversation.state_retention",
    "server.knowledge.store.pg_conversation_states:delete_keys": "conversation.state_reconcile",
    "server.knowledge.store.pg_conversation_states:undo_compaction": (
        "conversation.state_reconcile"
    ),
    "server.knowledge.store.pg_datasets:forget": "knowledge.reingest",
    "server.knowledge.store.pg_datasets:forget_published": "knowledge.delete",
    "server.knowledge.store.pg_documents:complete_own": "store.settled",
    "server.knowledge.store.pg_documents:drop_unbacked": "erasure.fence",
    "server.knowledge.store.pg_documents:sweep_settled": "pg.retention_sweep",
    "server.knowledge.store.pg_documents:drop_version": "knowledge.reingest",
    "server.knowledge.store.pg_threads:expire": "pg.retention_sweep",
    "server.knowledge.store.restore:delete_row": "knowledge.restore_undo",
    "server.knowledge.store.retired_purge:delete_chunks": "knowledge.retired_purge",
    "server.knowledge.store.source_controls:delete_namespaces": "erasure.request",
    "server.knowledge.store.source_rules:delete_namespaces": "erasure.request",
    "server.knowledge.store.sources:erase_connected_owner": "connected_account.remove",
    "server.knowledge.store.sources:erase_worker_owner": "connected_account.remove",
    "server.knowledge.store.sources:erase_worker_accounts": "connected_account.remove",
    "server.memory.app.entity_communities:retire_passes": "store.derived",
    "server.memory.app.extraction_queue:clear_queue": "store.settled",
    "server.memory.app.facts:handle_facts_expire_by_adapter": "facts.expire_by_adapter",
    "server.memory.app.projection_failures:clear_failures": "store.settled",
    "server.memory.domain.pg_followers:delete_deliveries_sql": "decision.purge",
    "server.memory.store.code_links:_drop_unlinkable": "store.derived",
    "server.memory.store.decision_purge:delete_embeddings": "decision.purge",
    "server.memory.store.decision_purge:delete_entity_rows": "decision.purge",
    "server.memory.store.decision_purge:delete_versions": "decision.purge",
    "server.memory.store.decision_purge:delete_heads": "decision.purge",
    "server.memory.store.decision_reviews:delete_by_review_ids": "erasure.fence",
    "server.memory.store.decision_reviews:delete_by_memory_ids": "decision.purge",
    "server.memory.store.decision_sources:_delete_keys": "store.derived",
    "server.memory.store.edge_row_links:delete_links": "store.derived",
    "server.memory.store.edge_row_links:delete_links_outside": "store.derived",
    "server.memory.store.instructions:_drop_refs_of_erased": "erasure.fence",
    "server.memory.store.learnings:delete_candidate_through": "store.settled",
    "server.memory.store.pg_context_offloads:delete_heads": "context_offload.reconcile",
    "server.memory.store.pg_journal:trim_redactions": "pg.retention_sweep",
    "server.memory.store.pg_learnings:delete_candidate_through": "store.settled",
    "server.memory.store.pg_memory:sweep_staged": "pg.retention_sweep",
    "server.memory.store.pg_memory:delete_markers": "store.settled",
    "server.memory.store.pg_memory:sweep_erasure_evidence": "pg.retention_sweep",
    "server.memory.store.pg_memory:redact": "memory.redact",
    "server.memory.store.pg_memory:delete_pg_memory_keys": "decision.purge",
    "server.memory.store.pg_records:purge_decision_heads": "decision.purge",
    "server.memory.store.pg_records:purge_records": "memory.redact",
    "server.memory.store.redaction:delete_code_answers_by_key": "memory.redact",
    "server.memory.store.redaction:delete_code_answers_quoting": "memory.redact",
    "server.memory.store.refusals:_delete_old_shared": "memory.demote",
    "server.memory.store.refusals:_delete_old_vector": "erasure.fence",
    "server.memory.store.webhooks:clear_outbox": "store.settled",
    "server.tasks.store.budget_notifications:remove_event": "erasure.fence",
    "server.tasks.store.pg_task_outbox:delete_sent": "store.settled",
    "server.tasks.store.reminders:remove_posted": "tasks.reminder_posted",
    "server.tasks.store.runs:delete_claim": "store.settled",
    "server.tasks.store.runs:truncate_keeper_claims": "store.settled",
}


def _module(path: Path) -> str:
    return ".".join(path.relative_to(ROOT).with_suffix("").parts)


@functools.cache
def _sources() -> tuple[tuple[str, Path, str], ...]:
    return tuple((_module(p), p, p.read_text()) for p in sorted(SERVER.rglob("*.py")))


def path_literals(source: str) -> set[str]:
    """The literal path ids a module passes to the journal's calls."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        owner = func.value if isinstance(func, ast.Attribute) else None
        journal_call = isinstance(owner, ast.Name) and owner.id == "governance_journal"
        if name not in PATH_CALLS or not (journal_call or name == "_removal"):
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            found.add(first.value)
    return found


def _own_strings(fn: ast.AST) -> tuple[list[str], set[str]]:
    """A function's string literals (its docstring left out), an f-string as one text with
    each `{name}` part as written, and the names it reads, nested functions and classes left
    to themselves."""
    body = getattr(fn, "body", [])
    first = body[0] if body else None
    docstring = (
        id(first.value)
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
        else None
    )
    strings, names = [], set()
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        if isinstance(node, ast.JoinedStr):
            strings.append("".join(map(_f_part, node.values)))
            stack.extend(v.value for v in node.values if isinstance(v, ast.FormattedValue))
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) != docstring:
            strings.append(node.value)
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        stack.extend(ast.iter_child_nodes(node))
    return strings, names


def _f_part(value: ast.expr) -> str:
    if isinstance(value, ast.Constant):
        return str(value.value)
    inner = value.value if isinstance(value, ast.FormattedValue) else value
    return "{" + (inner.id if isinstance(inner, ast.Name) else "?") + "}"


class Site(NamedTuple):
    """A delete function: the content tables it names, and those its delete statements
    take rows from, each by its census name."""

    tables: list[str]
    targets: frozenset[str]


def _targets(text: str, constants: Mapping[str, str], candidates: set[str]) -> set[str]:
    """The content tables the delete statements in `text` name, a `{name}` resolved through
    the module's string constants; one through a name the module does not bind is left out."""
    names = (m.group(1) or m.group(2) for m in TARGET.finditer(text))
    resolved = (constants.get(n.strip("{}"), "") if n.startswith("{") else n for n in names)
    return {n for n in resolved if n in candidates}


def delete_sites(
    sources: Iterable[tuple[str, Path, str]], tables: frozenset[str]
) -> dict[str, Site]:
    """ "<module>:<function>" -> each function whose statements delete (`DELETE FROM`,
    `ALTER TABLE … DELETE`, `DROP PARTITION`, `TRUNCATE`) and name a content table, in a
    statement or through a module string constant. A module with a `pg` part in its name
    holds Postgres statements."""
    ch_tables = {t for t in tables if not t.startswith("pg:")}
    pg_tables = {t.removeprefix("pg:") for t in tables if t.startswith("pg:")}
    sites: dict[str, Site] = {}
    for module, path, source in sources:
        if not MAY_DELETE.search(source):  # parsing every module is the slow part
            continue
        tree = ast.parse(source)
        constants = module_strings(tree)
        in_postgres = is_postgres_module(path)
        candidates, prefix = (pg_tables, "pg:") if in_postgres else (ch_tables, "")
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            strings, names = _own_strings(fn)
            text = " ".join(strings)
            if not DELETE.search(text):
                continue
            named = {constants[n] for n in names if n in constants}
            pool = " ".join([text, *named])
            found = sorted(
                t
                for t in candidates
                if re.search(re.escape(t) + r"(?!\w)", pool) or t.split(".")[-1] in named
            )
            if found:
                targets = frozenset(prefix + t for t in _targets(text, constants, candidates))
                sites[f"{module}:{fn.name}"] = Site(found, targets)
    return sites


def unclassified(found: Mapping[str, list[str]], classified: Mapping[str, str]) -> list[str]:
    return sorted(s for s in found if s not in classified and not ERASURE_STEPS.match(s))


def unused_paths(paths: Mapping[str, PathRule], literals: Iterable[str]) -> list[str]:
    """Paths no code enters: a delete site mapped to a path runs in no scope unless some
    `removal`, `not_journalled` or `journalled_by` call names that path."""
    return sorted(set(paths) - set(literals))


@functools.cache
def _literals() -> frozenset[str]:
    found: set[str] = set()
    for _module_name, _path, source in _sources():
        if "governance_journal" in source:
            found |= path_literals(source)
    return frozenset(found)


def test_every_path_literal_is_a_rule():
    assert sorted(_literals() - set(governance_journal.REMOVAL_PATHS)) == []


def test_every_rule_is_used():
    assert unused_paths(governance_journal.REMOVAL_PATHS, _literals()) == []


def test_rules_are_complete():
    for path, rule in governance_journal.REMOVAL_PATHS.items():
        if rule.cls == "removal" and not rule.through:
            assert rule.kind == path, path
            assert not rule.reason, f"{path}: a recording removal needs no reason"
        else:
            assert rule.reason, f"{path} says why it records nothing"
            assert not rule.kind, path
        if rule.through:
            target = governance_journal.REMOVAL_PATHS[rule.through]
            assert target.cls == "removal" and target.kind, path


def test_rule_tables_are_content_tables():
    tables = census.content_tables()
    for path, rule in governance_journal.REMOVAL_PATHS.items():
        assert rule.tables, path
        assert sorted(rule.tables - tables - {ALL}) == [], path


def outside_rule(found: Site, rule: PathRule) -> list[str]:
    """The tables a site's delete statements take rows from that `rule`'s tables do not
    hold ({ALL}: every content table). A module with no `pg` part in its name may hold
    Postgres statements too, so its table counts under either store's name."""
    if ALL in rule.tables:
        return []
    return sorted(t for t in found.targets if not {t, f"pg:{t}"} & rule.tables)


def test_each_delete_site_deletes_only_from_its_paths_tables():
    outside = {}
    for site, found in delete_sites(_sources(), census.content_tables()).items():
        path = "erasure.request" if ERASURE_STEPS.match(site) else DELETE_SITES[site]
        if tables := outside_rule(found, governance_journal.REMOVAL_PATHS[path]):
            outside[site] = (path, tables)
    assert outside == {}, "add each table to the tables of the site's path"


def test_every_delete_site_is_classified():
    found = delete_sites(_sources(), census.content_tables())
    assert unclassified(found, DELETE_SITES) == [], (
        "a function deletes from a content table: map it in DELETE_SITES to its path in "
        "governance_journal.REMOVAL_PATHS (a removal that records, or a replace or "
        "housekeeping delete with its reason)"
    )
    assert sorted(set(DELETE_SITES) - set(found)) == [], "a DELETE_SITES entry deletes nothing"
    assert sorted(set(DELETE_SITES.values()) - set(governance_journal.REMOVAL_PATHS)) == []


def test_the_checks_catch_a_seeded_miss():
    module = (
        "async def drop_rows(ch):\n"
        "    await ch.execute('DELETE FROM loom.memory WHERE org = {org:String}')\n"
        "\n"
        "async def kept(ch):\n"
        "    '''DELETE FROM loom.memory in a docstring is not a statement.'''\n"
    )
    found = delete_sites(
        [("server.memory.store.seeded", Path("seeded.py"), module)], census.content_tables()
    )
    site = "server.memory.store.seeded:drop_rows"
    assert found == {site: Site(["loom.memory"], frozenset({"loom.memory"}))}
    assert unclassified(found, DELETE_SITES) == [site]
    # A path whose tables leave out the table it deletes from names that table.
    narrow = PathRule("replace", frozenset({"loom.chunks"}), "op", reason="x")
    assert outside_rule(found[site], narrow) == ["loom.memory"]
    assert outside_rule(found[site], PathRule("replace", frozenset({ALL}), "op", reason="x")) == []

    seeded = {
        **governance_journal.REMOVAL_PATHS,
        "seeded.unused": PathRule("housekeeping", frozenset({"loom.memory"}), "worker", reason="x"),
    }
    assert unused_paths(seeded, _literals()) == ["seeded.unused"]
    assert path_literals("governance_journal.not_journalled('seeded.path')") == {"seeded.path"}


def test_the_outbox_reasons_bound_how_long_ids_stay_plain():
    from server.erasure.store.steps_pg import PG_NO_MEMORY_CONTENT

    for reason in (
        census.NO_MEMORY_CONTENT["loom.governance_outbox"],
        PG_NO_MEMORY_CONTENT["loom.governance_outbox"],
    ):
        assert "keep period (the longest backup interval plus 7 days)" in reason
