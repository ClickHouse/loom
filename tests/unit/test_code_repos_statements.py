"""The repository registry's census: every function whose statement names `loom.code_repos`,
directly or through a constant of its module, and how it reads under the Postgres
authority, where the ClickHouse table is the head's mirror without the sealed token
(`server.core.pg_code_repos`):

- `pg`: a statement on the Postgres head; `copy`: the boot copy's read of its source, under
  `source_read`;
- `ch_only`: a ClickHouse statement behind the function's own `pg.enabled()` branch, the
  head standing in for it under Postgres;
- `orgs`: a read of the mirror under a declared `orgs` scope (the barrier);
- `journal`: the table a `governance_journal.governed_write` names, whose stored-row read
  is on the head under Postgres (`governance_fields.TABLE_KEYS`); the write it wraps is a
  site of its own;
- `mention`: a table list, no statement on it.

A new site fails until it is listed: under Postgres no ClickHouse statement reads the
mirror for a column it does not hold, or behind no barrier."""

from __future__ import annotations

import ast
import functools
import re
from pathlib import Path

from server.core.governance_fields import TABLE_KEYS

ROOT = Path(__file__).resolve().parents[2]
_NAMED = re.compile(r"loom\.code_repos(?!\w)")

SITES = {
    "server/cli/instance_export.py::_left_behind": "ch_only",
    "server/cli/secrets.py::reseal_all": "ch_only",
    "server/cli/secrets.py::reseal_postgres": "pg",
    # Another table's key in _KEYS.
    "server/cli/secrets.py::_reseal_registry": "mention",
    "server/cli/secrets.py::_reseal_clickhouse": "mention",
    "server/code/app/index/repo_registry.py::upsert_access": "journal",
    "server/code/app/index/retire.py::code_tables_keyed_by_namespace": "mention",
    "server/code/store/index/code_repos.py::registry_rows": "ch_only",
    "server/code/store/index/code_repos.py::active_code_repo_counts": "ch_only",
    "server/code/store/index/code_repos.py::code_repo_row": "ch_only",
    "server/code/store/index/code_repos.py::is_registered_repository": "ch_only",
    "server/code/store/index/code_repos.py::registered_repository_namespaces": "ch_only",
    "server/code/store/index/code_repos.py::insert_code_repo_row": "journal",
    # insert_code_repo_row's write
    "server/code/store/index/code_repos.py::write": "ch_only",
    "server/code/store/index/code_repos.py::deactivate_code_repo": "journal",
    "server/code/store/index/code_repos.py::_deactivate": "ch_only",
    # The governance inventories, keyed by table.
    "server/core/governance_fields.py::_settled": "mention",
    "server/core/governance_fields.py::_rules": "mention",
    "server/core/governance_fields.py::unclassified_fields": "mention",
    "server/core/governance_fields.py::_carried": "mention",
    "server/core/governance_fields.py::record_key": "mention",
    "server/core/governance_fields.py::rows_by_key": "mention",
    "server/core/pg_code_repos.py::head_values": "mention",
    "server/core/pg_code_repos.py::registry_rows": "pg",
    "server/core/pg_code_repos.py::active_counts": "pg",
    "server/core/pg_code_repos.py::row": "pg",
    "server/core/pg_code_repos.py::is_registered": "pg",
    "server/core/pg_code_repos.py::registered_namespaces": "pg",
    "server/core/pg_code_repos.py::restricted": "pg",
    "server/core/pg_code_repos.py::active_entries": "pg",
    "server/core/pg_code_repos.py::_read_keys": "pg",
    "server/core/pg_code_repos.py::_upsert_sql": "pg",
    "server/core/pg_code_repos.py::put": "pg",
    "server/core/pg_code_repos.py::change_access": "pg",
    "server/core/pg_code_repos.py::deactivate": "pg",
    "server/core/pg_code_repos.py::_copy_page": "pg",
    "server/core/pg_code_repos.py::page": "copy",
    "server/erasure/store/census.py::classified_tables": "mention",
    "server/erasure/store/org_scope.py::pg_counts": "pg",
    "server/erasure/store/steps_pg.py::pg_holds_namespace": "pg",
    "server/identity/store/namespace_census.py::in_use": "orgs",
    "server/insights/store/sql_access.py::restricted": "ch_only",
}
KINDS = ("pg", "copy", "ch_only", "orgs", "journal", "mention")


def _docstrings(tree: ast.AST) -> set[int]:
    kinds = ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
    return {
        id(n.body[0].value)
        for n in ast.walk(tree)
        if isinstance(n, kinds) and n.body and isinstance(n.body[0], ast.Expr)
    }


def _names_table(node: ast.AST, docs: set[int]) -> bool:
    return any(
        isinstance(n, ast.Constant)
        and isinstance(n.value, str)
        and id(n) not in docs
        and bool(_NAMED.search(n.value))
        for n in ast.walk(node)
    )


@functools.cache
def _sites() -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    out = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        tree = ast.parse(path.read_text())
        docs = _docstrings(tree)
        constants = {
            t.id
            for node in tree.body
            if isinstance(node, ast.Assign | ast.AnnAssign)
            and node.value is not None
            and _names_table(node.value, docs)
            for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
            if isinstance(t, ast.Name)
        }
        functions = [
            n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
        ]
        for fn in functions:
            inner = {
                id(n)
                for f in ast.walk(fn)
                if isinstance(f, ast.FunctionDef | ast.AsyncFunctionDef) and f is not fn
                for n in ast.walk(f)
            }
            own = [n for n in ast.walk(fn) if id(n) not in inner]
            named = any(isinstance(n, ast.Constant) and _names_table(n, docs) for n in own) or any(
                isinstance(n, ast.Name) and n.id in constants for n in own
            )
            if named:
                out[f"{path.relative_to(ROOT).as_posix()}::{fn.name}"] = fn
    return out


def test_every_statement_on_the_registry_is_listed() -> None:
    found = _sites()
    assert sorted(found.keys() - SITES.keys()) == [], (
        "a function names loom.code_repos: list it in SITES with how it reads under the "
        "Postgres authority"
    )
    assert sorted(SITES.keys() - found.keys()) == [], "a SITES entry names no such statement"
    assert set(SITES.values()) <= set(KINDS)


def test_a_clickhouse_statement_runs_behind_a_mode_branch_or_a_barrier() -> None:
    # A governed write's stored-row read: the head, not the mirror, which holds no token.
    assert TABLE_KEYS["loom.code_repos"].in_postgres
    found = _sites()
    for site, kind in SITES.items():
        source = ast.unparse(found[site])
        if kind == "ch_only":
            assert "pg.enabled()" in source, site
        elif kind == "orgs":
            assert "pg_mirrors.reading(pg_mirrors.orgs(" in source, site
        elif kind == "copy":
            assert "pg_mirrors.source_read()" in source, site
        elif kind == "journal":
            assert "governance_journal.governed_write(" in source, site
