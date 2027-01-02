"""Statements whose table names come from system.tables at run time, and the security
mirror scope each declares (`server.core.pg_mirrors`).

The mirror census of a table reads string literals; a statement built from names read
out of system.tables has none, yet the guard sees it when one of those names is a
registered mirror. Each such site is listed here with the scope its call declares or the
reason it never reads a mirror's rows through the guard. A site listed as a message takes
no client and calls no statement method or parameter itself; a helper it calls is not
followed. A new site fails until it is listed. `skip` is a closed list, and so are the
modules that read a mirror with no barrier (`source_read`). A call is found however the
module imports pg_mirrors or its members."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from string import Formatter

ROOT = Path(__file__).resolve().parents[2]

# The tables `loom cell move` copies or clears (`server/cli/cell_move_inventory.py`), which
# leave the security mirrors to their heads' deliveries (rule `mirror`).
_MOVE_COPIES = "the tables a move copies or clears, no security mirror among them"
# The cell tables content shards replace (`server/core/shard_replaced_tables.py`), document
# tables only: the cutover's copy pages and counts the per-document ones, its step 9 empties
# each.
_SHARD_REPLACED = "the cell tables content shards replace, no security mirror among them"

# `<path>::<function>` -> the scope the call declares (`orgs`, `skip`, `patch`, `source`),
# or why the statement never reads a mirror's rows through the guard.
SITES = {
    # Declared scopes.
    "server/cli/cell_move_remove.py::_ch_orgs": "orgs",
    "server/erasure/store/org_scope.py::count_orgs": "orgs",
    "server/identity/store/namespace_census.py::in_use": "orgs",
    "server/identity/store/namespace_census.py::_org_probe": "orgs",
    "server/insights/store/usage.py::held_ch_bytes": "source",
    "server/insights/store/usage_measures.py::storage_by_namespace": "source",
    # Never a mirror's rows through the guard.
    "server/cli/authority_mover.py::_check_lockable": "a message",
    "server/cli/authority_mover.py::_holds_copied": "a Postgres statement",
    "server/cli/authority_mover.py::_pages": "the tables the authority move copies",
    "server/cli/authority_mover.py::_partition_fingerprints": "the tables the authority move copies",
    "server/cli/authority_mover.py::_scope_insert": "a Postgres statement",
    "server/cli/authority_mover.py::copy_scope": "a Postgres statement",
    "server/cli/cell_move_copy.py::_patch_sets": "system.parts, no mirror",
    "server/cli/cell_move_copy.py::_sets_at": _MOVE_COPIES,
    "server/cli/cell_move_copy.py::ch_units": _MOVE_COPIES,
    "server/cli/cell_move_copy.py::clear_ch": _MOVE_COPIES,
    "server/cli/cell_move_copy.py::clear_pg": "a Postgres statement",
    "server/cli/cell_move_copy.py::_write": _MOVE_COPIES,
    "server/cli/cell_move_copy.py::copy_pg_unit": "a Postgres statement",
    "server/cli/cell_move_copy.py::drop_pg_unit": "a Postgres statement",
    "server/cli/cell_move_copy.py::drop_staging": "a move's own staging table",
    "server/cli/cell_move_copy.py::fingerprint_sql": _MOVE_COPIES,
    "server/cli/cell_move_copy.py::pg_units": "a Postgres statement",
    "server/cli/cell_move_copy.py::read_sql": _MOVE_COPIES,
    "server/cli/cell_move_copy.py::select": "a Postgres statement",
    "server/cli/cell_move_fence.py::_inserts": "system.processes, no mirror",
    "server/cli/cell_move_fence.py::add": "a constraint, which writes no row, in `publishing()`",
    "server/cli/cell_move_fence.py::drop": "a constraint, which writes no row, in `publishing()`",
    "server/cli/cell_move_fence.py::moves_shown": "system.tables, no mirror",
    "server/cli/cell_move_fence.py::mutations": "system.mutations, no mirror",
    "server/cli/cell_move_fence.py::shown": "system.tables, no mirror",
    "server/cli/cell_move_fence.py::unproved": "system.tables, no mirror",
    "server/cli/backup.py::_cmd_restore": "a message",
    "server/cli/backup.py::_foreign_refusal": "a message",
    "server/cli/backup.py::_next_steps": "a message",
    "server/cli/backup.py::_print_plan": "a message",
    "server/cli/backup.py::_read_unsure": (
        "DROP TABLE of the definition-only copy a restore's read made, which reads no rows"
    ),
    "server/cli/backup.py::_restore_failure": "a message",
    "server/cli/backup.py::_take": "SYSTEM SYNC REPLICA reads no rows",
    "server/cli/backup.py::_take_backup_definitions": "a restore, which publishes the mirrors it writes",
    "server/cli/backup.py::restore_refusal": "a message",
    # Removal at a cell, under the move's org in `loom cell move remove` and behind the
    # cell's barrier in `loom cell restore`, which runs with the cell stopped.
    "server/cli/cell_move_remove.py::_insert_row": "the `org.move_out` row of audit_log, no mirror",
    "server/cli/cell_move_remove.py::_move_records": "a Postgres statement",
    "server/cli/cell_move_remove.py::_pg_holds": "a Postgres statement",
    "server/cli/cell_move_remove.py::_pg_orgs": "a Postgres statement",
    "server/cli/cell_move_remove.py::audit_days": "audit_log, no mirror",
    "server/cli/cell_move_remove.py::delete_stamps": "control_state, no mirror",
    "server/cli/cell_move_remove.py::write_move_out": "audit_log, no mirror",
    "server/cli/cell_scan.py::reverse_clickhouse": "DESCRIBE reads no rows",
    "server/cli/cell_scan.py::ch_scan_sql": "judge_clickhouse never scans a mirror",
    "server/cli/cell_writers.py::_view_reads_outside": "a message",
    "server/cli/deployment_move.py::_check_no_copy_mark": "a deployment move's own clients",
    "server/cli/deployment_move.py::_check_unclaimed": "a deployment move's own clients",
    "server/cli/deployment_move.py::_moves": "a deployment move's own clients",
    "server/cli/deployment_move.py::_next_epoch": "a deployment move's own clients",
    "server/cli/deployment_move.py::_recorded_authority": "a deployment move's own clients",
    "server/cli/deployment_move.py::_release_source": "a deployment move's own clients",
    "server/cli/deployment_move.py::check_direction": "a message",
    "server/cli/deployment_move.py::forget_moves": "a deployment move's own clients",
    "server/cli/doctor.py::_doctor_llm_provider_check": "a message",
    "server/knowledge/store/content_cutover.py::delete_documents_class": (
        "the census tables with a `vector_class` column, no security mirror among them"
    ),
    "server/knowledge/store/content_cutover.py::drop_pg_tables": "a Postgres statement",
    "server/knowledge/store/content_cutover.py::row_count": _SHARD_REPLACED,
    "server/knowledge/store/content_cutover.py::rows_page": _SHARD_REPLACED,
    "server/knowledge/store/content_cutover.py::truncate": _SHARD_REPLACED,
    "server/knowledge/store/content_metering.py::_table_bytes_sql": (
        "a content shard's own tables, no mirror among them"
    ),
    "server/cli/instance_absorb.py::_abandon_on": "an absorb's own clients",
    "server/cli/instance_absorb.py::_bucket_objects": "an absorb's own clients",
    "server/cli/instance_absorb.py::_check_rename": "an absorb's own clients",
    "server/cli/instance_absorb.py::_directory_states": "an absorb's own clients",
    "server/cli/instance_absorb.py::_forget_move": "an absorb's own clients",
    "server/cli/instance_absorb.py::_landed_rows": "an absorb's own clients",
    "server/cli/instance_absorb.py::_move_row": "an absorb's own clients",
    "server/cli/instance_absorb.py::_plan": "an absorb's own clients",
    "server/cli/instance_absorb.py::_refuse_absorbed_elsewhere": "an absorb's own clients",
    "server/cli/instance_absorb.py::_refuse_custom_retention": "an absorb's own clients",
    "server/cli/instance_absorb.py::_refuse_moved_away": "an absorb's own clients",
    "server/cli/instance_absorb.py::_refuse_other_postgres": "an absorb's own clients",
    "server/cli/instance_absorb.py::_released_since": "an absorb's own clients",
    "server/cli/instance_absorb.py::_source_deployment": "an absorb's own clients",
    "server/cli/instance_absorb.py::_wait_for_erasures": "an absorb's own clients",
    "server/cli/instance_absorb.py::write": "an absorb's own clients",
    "server/cli/move_ch.py::_copy_keys": "a deployment move's own clients",
    "server/cli/move_ch.py::_copy_partition": "a deployment move's own clients",
    "server/cli/move_ch.py::_copy_relaid": "a deployment move's own clients",
    "server/cli/move_ch.py::_copy_table": "a deployment move's own clients",
    "server/cli/move_ch.py::_newest_ledger_row": "an absorb's own clients",
    "server/cli/move_ch.py::_select": "a deployment move's own clients",
    "server/cli/move_ch.py::cost": "an absorb's own clients",
    "server/cli/move_ch.py::create_staging": "a deployment move's or an absorb's own client",
    "server/cli/move_ch.py::hold_views": "a deployment move's own clients",
    "server/cli/move_ch.py::ledger_marks": "an absorb's own clients",
    "server/cli/move_ch.py::live_processes": "a deployment move's or an absorb's own clients",
    "server/cli/move_ch.py::readable_rows": "a deployment move's own clients",
    "server/cli/move_ch.py::recorded": "a deployment move's own clients",
    "server/cli/move_ch.py::tally": "a deployment move's own clients",
    "server/cli/move_ch.py::unsettled_views": "a deployment move's or an absorb's own clients",
    "server/code/app/index/retire.py::refresh_code_views": (
        "SYSTEM REFRESH VIEW, which the guard passes as touching no rows"
    ),
    # Code chunk tables (`server.core.vectors.code_tables`); `weight_sql` reads the twin's
    # engine from system.tables.
    "server/code/store/index/prefix_twin.py::fill_sql": "a configured code twin, no mirror",
    "server/code/store/index/prefix_twin.py::fill_twin": "a configured code twin, no mirror",
    "server/code/store/index/prefix_twin.py::purge_sql": (
        "a configured code twin and its base label's chunk table, no mirror"
    ),
    "server/code/store/index/prefix_twin.py::weight_sql": "a configured code twin, no mirror",
    "server/core/backup_groups.py::_table_list": "a backup or restore statement",
    "server/core/backup_groups.py::restore_statement": "a backup or restore statement",
    "server/core/backup_groups.py::structure_statement": "a backup or restore statement",
    "server/core/backup_groups.py::truncate_statement": "a restore, which publishes the mirrors it writes",
    "server/core/chdb.py::_with_tables": "chDB, which runs without Postgres",
    "server/core/chdb.py::_fenced_insert": "chDB, which runs without Postgres",
    "server/core/chdb.py::_release": "chDB, which runs without Postgres",
    "server/core/rmt_carry.py::_processes_sql": "system.processes",
    "server/core/rmt_carry.py::_newest_versions": "a carried memory table",
    "server/core/rmt_carry.py::_writers_sql": "system.processes",
    "server/core/schema/block_columns.py::apply": "the migration runner's client",
    "server/core/schema/content_migrate.py::set_figure": (
        "ALTER TABLE MODIFY SETTING on a content shard's own tables, which reads no rows"
    ),
    "server/core/schema/mode_views.py::statement": "a view's DDL",
    "server/core/schema/prechecks.py::_refuse_while_held": "the migration runner's client",
    "server/core/schema/preflight.py::_readable": "the migration runner's client",
    "server/core/schema/preflight.py::replicas_sql": "a system table on every replica",
    "server/core/schema/quorum_parts.py::statement": (
        "the migration runner's client, or a restore's, which publishes the mirrors it writes"
    ),
    "server/core/schema/staging_tables.py::staging_engine_ddl": (
        "a restore's, a deployment move's, an absorb's or a cell move's client"
    ),
    "server/core/schema/staging_tables.py::staging_statement": (
        "a restore's, a deployment move's, an absorb's or a cell move's client"
    ),
    "server/core/schema/table_rebuild.py::apply": "the migration runner's client",
    "server/core/schema/table_rebuild.py::copy_sql": (
        "the runner's twin copy, or the shared table's unpartition copy"
    ),
    "server/core/schema/table_rebuild.py::exchange_twin": "the migration runner's client",
    "server/core/schema/table_rebuild.py::guidance": "a message",
    "server/core/schema/table_rebuild.py::row_count": "the migration runner's client",
    "server/core/schema/table_rebuild.py::swap_in": "the rebuild tools' migration client",
    "server/core/schema/table_rebuild.py::tool_command": "a message",
    "server/core/schema/view_cutover.py::running_sql": "system.view_refreshes",
    "server/erasure/store/org_scope.py::_batch_sql": "a Postgres statement",
    "server/erasure/store/org_scope.py::_next_keys": "a Postgres statement",
    "server/erasure/store/org_scope.py::delete_content_keys": "a Postgres statement",
    "server/erasure/store/org_scope.py::pg_counts": "a Postgres statement",
    "server/erasure/store/provider_copies.py::copy_residue": "embedding tables",
    "server/insights/store/admin.py::events_tail": "the agent events views",
    "server/insights/store/admin.py::consumers": "the agent events views",
    "server/insights/store/admin.py::consumer_tagging": "the agent events views",
    "server/insights/store/admin.py::fleet_cost": "the agent events views",
    "server/insights/store/analysis.py::count_rows": "the analyst user's own client",
    "server/insights/store/analysis.py::read_unsigned": "the analyst user's own client",
    "server/insights/domain/sql_surface_pg.py::closed_sql": "a view's DDL",
    "server/insights/domain/sql_surface_pg.py::restricted_sql": "a view's DDL",
    "server/insights/domain/sql_surface_pg.py::role_access_sql": "a Postgres statement",
    "server/insights/domain/sql_surface_pg.py::scope_sql": "a view's DDL",
    "server/insights/store/provider_cleanup.py::cleanup_rebuild_copies": (
        "the provider rebuild's copies of embedding tables"
    ),
    "server/insights/store/provider_cleanup.py::discard_rebuild_copies": (
        "the provider rebuild's copies of embedding tables"
    ),
    "server/insights/store/provider_prepared.py::_count": "embedding tables",
    "server/insights/store/provider_prepared.py::_verify_copy": "embedding tables",
    "server/insights/store/provider_prepared.py::prepare_live_table": "embedding tables",
    "server/insights/store/provider_publish.py::publish_prepared_table": "embedding tables",
    "server/insights/store/provider_staging.py::_source_selection": "embedding tables",
    "server/insights/store/provider_staging.py::complete_snapshot": "embedding tables",
    "server/insights/store/provider_staging.py::create_snapshot": "embedding tables",
    "server/insights/store/provider_staging.py::discard_snapshot": "embedding tables",
    "server/insights/store/provider_staging.py::snapshot_page": "embedding tables",
    "server/insights/store/provider_target.py::_insert_patches": "embedding tables",
    "server/insights/store/provider_target.py::ensure_target": "embedding tables",
    "server/insights/store/usage.py::_held_pg_sql": "a Postgres statement",
    "server/insights/store/usage_measures.py::compute_sql": "both ledger streams",
    "server/insights/store/provider_verify.py::_holds_plain_emptied": "embedding tables",
    "server/insights/store/provider_verify.py::verify_live_key_uniqueness": "embedding tables",
    "server/insights/store/provider_verify.py::verify_reembedded_target": "embedding tables",
    "server/insights/store/provider_views.py::rebind_rebuild_views": (
        "the provider rebuild's views over embedding tables"
    ),
    "server/insights/store/sql_surface_pg.py::link_rows": "a PostgreSQL-engine table",
    "server/insights/store/sql_surface_pg.py::read_tables": "the PostgreSQL-engine tables",
    "server/insights/store/sql_surface_pg.py::replicas": "system.server_settings",
    "server/insights/store/sql_surface_pg.py::source_counts": "views over Postgres",
    "server/insights/store/sql_surface_pg.py::view_counts": "the probe user's own client",
    "server/memory/store/code_links.py::sweep_page": "the code-link and event-ref tables",
    "server/memory/store/code_links.py::_drop_unlinkable": "the code-link and event-ref tables",
    "server/memory/store/code_links.py::_drop_unlinkable_pg": "the code-link and event-ref tables",
    "server/memory/store/pg_shared.py::_delete_counted": "the shared copies and their vectors",
    "server/memory/store/restore_backlog.py::_insert": (
        "the memory, vector and audit tables a reconcile republishes"
    ),
    "server/storage/retention_overrides.py::compute_alters": "retention targets, no mirror",
    "server/storage/retention_overrides.py::installed_ttl": "retention targets, no mirror",
    "server/storage/retention_overrides.py::_install": "retention targets, no mirror",
    "server/tracker/app/onboarding.py::_read_one_row_each": "a team's tables",
    "server/tracker/app/onboarding.py::_read_one_row_each_mapped": "a team's mapped tables",
    "server/tracker/store/github_feed.py::create_table": "the GitHub feed tables",
    "server/tracker/store/github_feed.py::item_view": "the GitHub feed tables",
    "server/tracker/store/github_feed.py::_next_version": "the GitHub feed tables",
}

# The cell-wide scans that may leave out the orgs owing a mirror delivery: their work for
# such an org waits for a later pass, and leaving it out admits, deletes, keeps and records
# nothing for good.
SKIP_SITES: set[str] = set()

# The modules that read a mirror's ClickHouse rows as they stand, with no barrier: the boot
# copies read the tables they copy to their heads, and the held-bytes meter and
# cost.summary's storage measure count rows: a stale row holds as many bytes as a fresh one.
SOURCE_READERS = {
    "server/core/pg_code_repos.py",
    "server/core/pg_registry.py",
    "server/insights/store/usage.py",
    "server/insights/store/usage_measures.py",
}

# The modules that declare scopes for their callers: the registry's `skipping` and
# `patching`, whose sites the registry's census lists (tests/unit/test_moved_access_tables.py).
_SCOPE_HELPERS = {"server/core/pg_mirrors.py", "server/core/pg_registry.py"}

# How `_text` writes an f-string's values: a module constant's as a name, since the
# census reads its literal, and any other as a run-time part.
_CONSTANT_PART = "K"
_RUN = "\x00"
# A table named at run time: a keyword (`IF [NOT] EXISTS` after it, for DDL), then a name
# that starts with a run-time part or whose table part holds one: `{name}`, `{db}.memory`
# (a database named at run time hides even a literal table from the literal census),
# `loom.{name}`, backticked or not.
_NAMED_AT_RUN_TIME = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|TABLES?|VIEW)\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?"
    rf"(?:`?[\w{_RUN}]+`?\.)?`?\w*{_RUN}",
    re.IGNORECASE,
)
# A statement method: a `CHClient`'s `query_one`, `query_all`, `query_columns`, `raw_*`,
# `execute` and `insert` (server/core/ch.py), and every driver method that takes a
# statement or an insert target (`ch_names._SQL_METHODS`, `ch_names._INSERT_METHODS`):
# `query` and each `query_*` but `query_tag`, `command`, `insert_df`, `insert_arrow` and
# `create_insert_context`.
_STATEMENT_CALL = re.compile(
    r"query(?:_(?!tag$)\w+)?|raw_\w+|execute|insert(?:_df|_arrow)?|create_insert_context|command"
)
# `src`, `dst` and `tgt` name the clients a deployment move and an absorb open on the
# source and target ClickHouse.
_CLIENT_PARAMS = {"ch", "client", "dst", "src", "tgt"}


def _constant(node: ast.expr) -> bool:
    """A module constant (`MEMORY`, `x.MEMORY`): its value is a literal the census reads."""
    if isinstance(node, ast.Name):
        return node.id.isupper()
    return isinstance(node, ast.Attribute) and node.attr.isupper()


def _functions(tree: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]


def _server_modules() -> list[tuple[str, str, ast.Module]]:
    out = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text()
        out.append((path.relative_to(ROOT).as_posix(), text, ast.parse(text)))
    return out


def _text(node: ast.JoinedStr) -> str:
    """`node`'s text, each value written as `_CONSTANT_PART` or `_RUN`."""
    out = []
    for part in node.values:
        if isinstance(part, ast.Constant):
            out.append(str(part.value))
            continue
        assert isinstance(part, ast.FormattedValue)  # the only other part of an f-string
        out.append(_CONSTANT_PART if _constant(part.value) else _RUN)
    return "".join(out)


def _built_from_names(fn: ast.AST) -> bool:
    """Whether `fn` puts a run-time value where an f-string names a table."""
    return any(
        _NAMED_AT_RUN_TIME.search(_text(node))
        for node in ast.walk(fn)
        if isinstance(node, ast.JoinedStr)
    )


def _templates(tree: ast.Module) -> dict[str, str]:
    """The string constants of `tree`'s module, by name, annotated or not."""
    out = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign | ast.AnnAssign):
            continue
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            out |= {t.id: node.value.value for t in targets if isinstance(t, ast.Name)}
    return out


def _formats_table(fn: ast.AST, templates: dict[str, str]) -> bool:
    """A named field of a SQL template can take the same table name as an f-string."""
    for call in ast.walk(fn):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            continue
        receiver = call.func.value
        if call.func.attr != "format" or not isinstance(receiver, ast.Name):
            continue
        if receiver.id not in templates:
            continue
        dynamic = {
            kw.arg
            for kw in call.keywords
            if kw.arg and not isinstance(kw.value, ast.Constant) and not _constant(kw.value)
        }
        # Parse escaped braces as literals: {{orgs:Array(String)}} binds a query parameter.
        sql = "".join(
            text + ("" if field is None else _RUN if field in dynamic else _CONSTANT_PART)
            for text, field, _, _ in Formatter().parse(templates[receiver.id])
        )
        if _NAMED_AT_RUN_TIME.search(sql):
            return True
    return False


def _sends(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    """What lets `fn` send a ClickHouse statement itself: a client parameter, or a call of
    a statement method, of `get_client` or of one of its parameters (a statement passed
    in as a callable); None for none. A helper it calls is not followed."""
    args = fn.args
    params = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
        annotation = ast.unparse(arg.annotation) if arg.annotation else ""
        if arg.arg in _CLIENT_PARAMS or "Client" in annotation:
            return f"takes the client `{arg.arg}`"
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if _STATEMENT_CALL.fullmatch(name) or name == "get_client":
            return f"calls `{ast.unparse(func)}`"
        if isinstance(func, ast.Name) and name in params:
            return f"calls its parameter `{name}`"
    return None


def _sites() -> set[str]:
    found = set()
    for path, text, tree in _server_modules():
        if "system.tables" not in text:
            continue
        templates = _templates(tree)
        for fn in _functions(tree):
            if _built_from_names(fn) or _formats_table(fn, templates):
                found.add(f"{path}::{fn.name}")
    return found


_MODULE = "server.core.pg_mirrors"
# The names a module binds to pg_mirrors, and those bound to its members (name -> member).
_Bindings = tuple[set[str], dict[str, str]]


def _bindings(module: ast.AST) -> _Bindings:
    """What `module` binds to pg_mirrors and its members, in any import form and at any
    depth."""
    modules = {_MODULE}
    members: dict[str, str] = {}
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            modules.update(a.asname for a in node.names if a.name == _MODULE and a.asname)
        elif isinstance(node, ast.ImportFrom) and node.module == "server.core":
            modules.update(a.asname or a.name for a in node.names if a.name == "pg_mirrors")
        elif isinstance(node, ast.ImportFrom) and node.module == _MODULE:
            members.update((a.asname or a.name, a.name) for a in node.names)
    return modules, members


def _member(bindings: _Bindings, call: ast.expr) -> str | None:
    """The pg_mirrors member `call` calls, if it calls one."""
    if not isinstance(call, ast.Call):
        return None
    modules, members = bindings
    func = call.func
    if isinstance(func, ast.Attribute) and ast.unparse(func.value) in modules:
        return func.attr
    if isinstance(func, ast.Name):
        return members.get(func.id)
    return None


def _calls(bindings: _Bindings, node: ast.AST, name: str) -> list[ast.Call]:
    """The calls of pg_mirrors' `name` in `node`, under its module's `bindings`."""
    return [n for n in ast.walk(node) if isinstance(n, ast.Call) and _member(bindings, n) == name]


def test_every_statement_built_from_system_tables_names_is_listed() -> None:
    found = _sites()
    assert sorted(found - SITES.keys()) == [], (
        "a statement takes its table name from system.tables at run time: declare its "
        "mirror scope (`with pg_mirrors.reading(...)`) and list it in SITES"
    )
    assert sorted(SITES.keys() - found) == [], "a SITES entry names no such statement"


def test_each_listed_scope_is_declared_at_its_site() -> None:
    modules = {path: tree for path, _, tree in _server_modules()}
    for site, scope in SITES.items():
        if scope not in ("orgs", "skip", "patch", "source"):
            continue
        path, name = site.split("::")
        tree = modules[path]
        (fn,) = [f for f in _functions(tree) if f.name == name]
        bindings = _bindings(tree)
        declared = {_member(bindings, c.args[0]) for c in _calls(bindings, fn, "reading") if c.args}
        if _calls(bindings, fn, "source_read"):
            declared.add("source")
        assert scope in declared, f"{site} is listed as {scope} but declares {declared or 'none'}"


def test_a_site_listed_as_a_message_takes_no_client_and_calls_no_statement_method() -> None:
    modules = {path: tree for path, _, tree in _server_modules()}
    for site, scope in SITES.items():
        if scope != "a message":
            continue
        path, name = site.split("::")
        (fn,) = [f for f in _functions(modules[path]) if f.name == name]
        sends = _sends(fn)
        assert sends is None, f"{site} is listed as a message but {sends}"


def test_only_the_listed_scans_skip_owing_orgs() -> None:
    skipping = set()
    for path, _, tree in _server_modules():
        bindings = _bindings(tree)
        for fn in _functions(tree):
            if _calls(bindings, fn, "skip") and path not in _SCOPE_HELPERS:
                skipping.add(f"{path}::{fn.name}")
    assert skipping <= SKIP_SITES, (
        "only a scan whose deferral admits, deletes, keeps and records nothing for good "
        "declares skip; any other read with no org declares patch"
    )


def test_only_the_listed_modules_read_a_mirror_with_no_barrier() -> None:
    readers = {
        path
        for path, _, tree in _server_modules()
        if _calls(_bindings(tree), tree, "source_read") and path != "server/core/pg_mirrors.py"
    }
    assert readers <= SOURCE_READERS


def test_a_scope_is_built_by_its_constructor_alone() -> None:
    building = {
        path
        for path, _, tree in _server_modules()
        if _calls(_bindings(tree), tree, "Scope") and path != "server/core/pg_mirrors.py"
    }
    assert building == set(), "declare a scope with orgs, skip, patch or source_read"


def test_calls_are_found_in_every_import_form() -> None:
    tree = ast.parse(
        "import server.core.pg_mirrors as pm\n"
        "from server.core.pg_mirrors import skip as s, source_read\n"
        "def f():\n"
        "    from server.core import pg_mirrors\n"
        "    pm.skip('org'); s('org'); pg_mirrors.skip('org'); other.skip('org')\n"
        "    server.core.pg_mirrors.Scope('source'); source_read()\n"
    )
    bindings = _bindings(tree)
    assert len(_calls(bindings, tree, "skip")) == 3
    assert len(_calls(bindings, tree, "Scope")) == len(_calls(bindings, tree, "source_read")) == 1


def _function(source: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    (fn,) = _functions(ast.parse(source))
    return fn


def test_a_table_named_at_run_time_is_found_bare_or_qualified() -> None:
    for named in (
        "{name}",
        "loom.{name}",
        "{db}.{name}",
        "{db}.namespaces",
        "loom.`{name}`",
        "`{db}`.`{name}`",
    ):
        source = f'def f(db, name):\n    return f"SELECT count() FROM {named} WHERE x"\n'
        assert _built_from_names(_function(source)), named
    for ddl in (
        "DROP TABLE IF EXISTS {name} SYNC",
        "CREATE TABLE IF NOT EXISTS loom.{name} (x UInt8)",
        "DROP VIEW loom.`{name}` SYNC",
        "EXCHANGE TABLES loom.{name} AND loom.{twin}",
    ):
        source = f'def f(name, twin):\n    return f"{ddl}"\n'
        assert _built_from_names(_function(source)), ddl
    for literal in ("loom.{MEMORY}", "loom.memory", "{x.MEMORY}"):
        source = f'def f():\n    return f"SELECT 1 FROM {literal}"\n'
        assert not _built_from_names(_function(source)), literal
    # A message that says "table" before a value names no table.
    message = 'def f(kind, on):\n    return f"a {kind} table{on}: attach it"\n'
    assert not _built_from_names(_function(message))


def test_only_a_template_field_naming_a_table_counts() -> None:
    templates = {
        "COUNT": "SELECT count() FROM {table} WHERE org IN {{orgs:Array(String)}}",
        "BY_KEY": "SELECT key FROM loom.memory WHERE key = {table}",
    }
    assert _formats_table(_function("def f(t): return COUNT.format(table=t)"), templates)
    assert not _formats_table(_function("def f(t): return BY_KEY.format(table=t)"), templates)
    assert not _formats_table(_function("def f(): return COUNT.format(table=MEMORY)"), templates)


def test_a_modules_templates_are_read_annotated_or_not() -> None:
    tree = ast.parse('A = "x {table}"\nB: Final = "y {table}"\nC: str\nD = 1\nE.f = "z"\n')
    assert _templates(tree) == {"A": "x {table}", "B": "y {table}"}


def test_every_driver_statement_method_is_a_statement_call() -> None:
    from server.core import ch_names

    methods = set(ch_names._SQL_METHODS) | ch_names._INSERT_METHODS
    assert {m for m in methods if not _STATEMENT_CALL.fullmatch(m)} == set()
    assert not _STATEMENT_CALL.fullmatch("query_tag")


def test_a_message_site_that_can_send_a_statement_is_caught() -> None:
    message = 'def f(table: str) -> str:\n    return f"rebuild {table} first"\n'
    assert _sends(_function(message)) is None
    for source, sends in (
        ("async def f(ch, table): ...", "takes the client `ch`"),
        ("async def f(c: CHClient, table): ...", "takes the client `c`"),
        ("async def f(src, table): ...", "takes the client `src`"),
        ("async def f(dst, table): ...", "takes the client `dst`"),
        ("async def f(tgt, target): ...", "takes the client `tgt`"),
        ("async def f(t):\n    await run(get_client(), t)", "calls `get_client`"),
        ("async def f(t):\n    await other.query_all(t)", "calls `other.query_all`"),
        ("async def f(t):\n    await other.raw_stream(t)", "calls `other.raw_stream`"),
        ("def f(t):\n    other.query_rows_stream(t)", "calls `other.query_rows_stream`"),
        ("async def f(t, rows):\n    await other.insert(t, rows)", "calls `other.insert`"),
        ("def f(t, frame):\n    other.insert_df(t, frame)", "calls `other.insert_df`"),
        ("def f(t, cl=None):\n    cl.command(f'DROP TABLE {t}')", "calls `cl.command`"),
        ("async def f(t, db):\n    await db.execute(t)", "calls `db.execute`"),
        ("async def f(t):\n    await execute(t)", "calls `execute`"),
        ("async def f(run, t):\n    await run(f'SELECT 1 FROM {t}')", "calls its parameter `run`"),
    ):
        assert _sends(_function(source)) == sends, source
