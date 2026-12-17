"""Every site that names a deployment configuration table moved to Postgres is accounted for.

Under the Postgres authority such a table is read and written in Postgres alone once the
one-time step `table_copied:<table>` of the upgrade's boot has copied it
(`boot.MODE_STEPS`). A ClickHouse statement on it left on a path that mode reaches would
read rows nobody writes any more. So this census walks every module under server/ with no
`pg` part in its file name (those hold the Postgres statements) and finds each site, a
top-level function, a method or a module's own statements (`<module>`), that names a moved
table: in a statement (an SQL keyword beside `loom.<table>`), as a bare table literal, or
by loading a module-level name bound to one, by name or through its module. Docstrings and
logger names are not sites. Each site must be in MOVED with its kind:

- `pg:<function>`: the Postgres-mode function the site reaches under `pg.enabled()`
  instead (it must exist);
- `copy`: the first boot's copy's ClickHouse read;
- `ch_only`: a path or text only ClickHouse-only reaches;
- `classification`: a table list that classifies and reads nothing.

An entry no site matches fails too, so the map stays exact.
"""

from __future__ import annotations

import ast
import functools
import importlib
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
KINDS = ("copy", "ch_only", "classification")

MOVED: dict[str, dict[str, str]] = {
    "runtime_overrides": {
        "server/core/runtime_overrides.py:<module>": "ch_only",
        "server/core/runtime_overrides.py:_write": "pg:server.core.pg_overrides.write",
        "server/core/runtime_overrides.py:load": "pg:server.core.pg_overrides.rows",
        "server/core/runtime_overrides.py:copy_step": "copy",
        "server/erasure/store/census.py:<module>": "classification",
        "server/erasure/store/org_scope.py:<module>": "classification",
    },
    "provider_configuration": {
        "server/insights/store/provider_configuration.py:<module>": "ch_only",
        "server/insights/store/provider_configuration.py:configurations": (
            "pg:server.insights.store.pg_provider_configuration.rows"
        ),
        "server/insights/store/provider_configuration.py:write_configuration": (
            "pg:server.insights.store.pg_provider_configuration.write"
        ),
        # The copy's source, which the migration fence admits the files on before it copies.
        "server/insights/store/provider_configuration.py:clickhouse_configurations": "copy",
        "server/insights/store/provider_configuration.py:copy_step": "copy",
        # SEALED's entries, which `reseal_all` skips under Postgres, where PG_SEALED's are
        # resealed by `reseal_postgres`.
        "server/cli/secrets.py:<module>": "ch_only",
        "server/erasure/store/census.py:<module>": "classification",
        "server/erasure/store/org_scope.py:<module>": "classification",
    },
    "org_model_calls": {
        "server/identity/store/model_calls.py:insert_row": "pg:server.core.pg_model_calls.write",
        "server/identity/store/model_calls.py:get": "pg:server.core.pg_model_calls.row",
        "server/boot.py:_copy_model_calls": "copy",
        "server/llm/customer.py:_read": "pg:server.core.pg_model_calls.switched_off",
        "server/memory/app/extraction_queue.py:drop_waiting": (
            "pg:server.core.pg_model_calls.long_off"
        ),
        "server/erasure/store/census.py:<module>": "classification",
        "server/erasure/store/org_scope.py:<module>": "classification",
    },
    "namespace_types": {
        "server/memory/app/namespace_types.py:_type_row": "pg:server.core.pg_namespace_types.row",
        "server/memory/app/namespace_types.py:_type_rows": (
            "pg:server.core.pg_namespace_types.listed"
        ),
        "server/boot.py:_copy_types": "copy",
        # The types commit in the head's transaction (`_write_registered`).
        "server/identity/app/namespace.py:handle_namespace_register": (
            "pg:server.core.pg_namespace_types.put"
        ),
        "server/identity/app/namespace_snapshot.py:_restore_types": (
            "pg:server.core.pg_namespace_types.write"
        ),
        "server/cli/instance_export.py:_identity_sections": (
            "pg:server.core.pg_namespace_types.in_orgs"
        ),
        "server/erasure/store/census.py:<module>": "classification",
        "server/erasure/store/org_scope.py:<module>": "classification",
    },
    "org_retention": {
        # The three cell-wide passes are not sites: `pg_org_retention.source` gives what
        # they read, the table itself under ClickHouse-only.
        "server/identity/store/retention.py:org_days": "pg:server.core.pg_org_retention.days",
        "server/identity/store/retention.py:org_row": "pg:server.core.pg_org_retention.row",
        "server/identity/store/retention.py:insert_org_row": (
            "pg:server.core.pg_org_retention.write"
        ),
        "server/boot.py:_copy_org_retention": "copy",
        "server/storage/retention_overrides.py:fetch_org_defaults": (
            "pg:server.core.pg_org_retention.defaults"
        ),
        "server/erasure/store/retention_backfill.py:_org_items": (
            "pg:server.core.pg_org_retention.page"
        ),
        # Beside the head's row, in its statement (`pg_registry.ORG_DAYS`).
        "server/identity/app/namespace.py:_registry_row": "pg:server.core.pg_registry.row",
        "server/knowledge/store/conversations.py:session_reach_rows": (
            "pg:server.core.pg_registry.select"
        ),
        # Past-time's directory leg, which the Postgres mode does not read.
        "server/memory/store/past_time.py:<module>": "ch_only",
        "server/erasure/store/census.py:<module>": "classification",
        "server/erasure/store/org_scope.py:<module>": "classification",
    },
    "sql_access": {
        "server/insights/store/sql_access.py:grants": (
            "pg:server.insights.store.pg_sql_access.grants"
        ),
        "server/insights/store/sql_access.py:covering": (
            "pg:server.insights.store.pg_sql_access.covering"
        ),
        # `rescope`'s ClickHouse-only read and write: under Postgres both are
        # `pg_sql_access.rescope`'s transaction.
        "server/insights/store/sql_access.py:held": "ch_only",
        "server/insights/store/sql_access.py:write_rows": "ch_only",
        "server/insights/store/sql_access.py:copy_step": "copy",
        # The copy's refusal while the SQL surface still reads the ClickHouse table.
        "server/insights/store/sql_access.py:_require_moved": "copy",
        # STATE_TABLES' entry, which `in_use` skips under Postgres (POSTGRES_HEADS).
        "server/identity/store/namespace_census.py:<module>": "ch_only",
        "server/erasure/store/census.py:<module>": "classification",
        "server/erasure/store/org_scope.py:<module>": "classification",
    },
    "instances": {
        "server/core/instances.py:<module>": "ch_only",
        "server/core/instances.py:beat": "pg:server.core.pg_instances.upsert",
        # `read_live`'s KeeperMap read: under Postgres it reads `pg_instances.live`.
        "server/core/instances.py:_read_live_keeper": "ch_only",
        "server/core/instances.py:read_below": "pg:server.core.pg_instances.below",
        "server/core/instances.py:_prune": "pg:server.core.pg_instances.prune",
        "server/core/instances.py:copy_step": "copy",
        "server/erasure/store/census.py:<module>": "classification",
        "server/erasure/store/org_scope.py:<module>": "classification",
    },
}

_SQL = re.compile(r"\b(SELECT|INSERT|FROM|INTO|ALTER|TABLE|JOIN|UPDATE|DELETE|OPTIMIZE)\b")


def _names_table(text: str, name: str) -> bool:
    if re.search(re.escape(name) + r"(?!\w)", text) and _SQL.search(text):
        return True
    return text.strip() in (name, f"{name} FINAL")


def _strings(node: ast.AST) -> list[str]:
    """The string literals under `node`, docstrings and logger names left out."""
    skipped = set()
    for inner in ast.walk(node):
        body = getattr(inner, "body", None)
        if isinstance(inner, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = body[0] if body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                skipped.add(id(first.value))
        if isinstance(inner, ast.Call) and ast.unparse(inner.func).endswith("getLogger"):
            skipped.update(id(arg) for arg in inner.args)
    return [
        inner.value
        for inner in ast.walk(node)
        if isinstance(inner, ast.Constant) and isinstance(inner.value, str)
        if id(inner) not in skipped
    ]


def _bound(tree: ast.Module, name: str) -> set[str]:
    """The module-level names bound to the table's name."""
    out = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            if isinstance(node.value.value, str) and node.value.value.strip() in (
                name,
                f"{name} FINAL",
            ):
                out |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    return out


def _sites(tree: ast.Module) -> dict[str, ast.AST]:
    sites: dict[str, ast.AST] = {}
    rest: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            sites[node.name] = node
        elif isinstance(node, ast.ClassDef):
            for inner in node.body:
                if isinstance(inner, ast.FunctionDef | ast.AsyncFunctionDef):
                    sites[f"{node.name}.{inner.name}"] = inner
                else:
                    rest.append(inner)
        else:
            rest.append(node)
    sites["<module>"] = ast.Module(body=rest, type_ignores=[])
    return sites


def _loaded(tree: ast.Module) -> dict[str, str]:
    """Local name -> the dotted name an import binds it to."""
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for a in node.names:
                names[a.asname or a.name] = f"{node.module}.{a.name}"
        elif isinstance(node, ast.Import):
            for a in node.names:
                names[a.asname or a.name] = a.name
    return names


def _loads(node: ast.AST, own: set[str], bound: set[str], aliases: dict[str, str]) -> bool:
    for inner in ast.walk(node):
        if isinstance(inner, ast.Name) and isinstance(inner.ctx, ast.Load):
            if inner.id in own or aliases.get(inner.id) in bound:
                return True
        if isinstance(inner, ast.Attribute) and isinstance(inner.value, ast.Name):
            module = aliases.get(inner.value.id)
            if module and f"{module}.{inner.attr}" in bound:
                return True
    return False


def census(paths: list[Path], tables: list[str]) -> dict[str, set[str]]:
    """Each table -> the sites (`path:site`) that name it."""
    trees = {p: ast.parse(p.read_text(encoding="utf-8")) for p in paths}
    dotted = {p: ".".join(p.relative_to(ROOT).with_suffix("").parts) for p in paths}
    found: dict[str, set[str]] = {t: set() for t in tables}
    for table in tables:
        name = f"loom.{table}"
        bound = {f"{dotted[p]}.{b}" for p, t in trees.items() for b in _bound(t, name)}
        for path, tree in trees.items():
            own, aliases = _bound(tree, name), _loaded(tree)
            for site, node in _sites(tree).items():
                if any(_names_table(s, name) for s in _strings(node)) or _loads(
                    node, own, bound, aliases
                ):
                    found[table].add(f"{path.relative_to(ROOT).as_posix()}:{site}")
    return found


@functools.cache
def _server_census() -> dict[str, set[str]]:
    paths = [
        p for p in sorted((ROOT / "server").rglob("*.py")) if "pg" not in re.split(r"[_.]", p.name)
    ]
    return census(paths, list(MOVED))


def test_every_site_naming_a_moved_table_is_listed() -> None:
    found = _server_census()
    for table, sites in MOVED.items():
        assert sorted(found[table] - set(sites)) == [], f"{table}: sites MOVED does not list"
        assert sorted(set(sites) - found[table]) == [], f"{table}: MOVED lists no such site"


@pytest.mark.parametrize("table", sorted(MOVED))
def test_each_kind_is_known_and_each_postgres_function_exists(table: str) -> None:
    for site, kind in MOVED[table].items():
        if not kind.startswith("pg:"):
            assert kind in KINDS, (site, kind)
            continue
        module, _, name = kind.removeprefix("pg:").rpartition(".")
        assert callable(getattr(importlib.import_module(module), name, None)), (site, kind)


def test_a_site_with_a_postgres_function_branches_on_the_mode() -> None:
    for table, sites in MOVED.items():
        for site, kind in sites.items():
            if kind.startswith("pg:"):
                path, name = site.split(":")
                node = _sites(ast.parse((ROOT / path).read_text()))[name]
                assert "pg.enabled()" in ast.unparse(node), (table, site)


def test_the_boot_copies_the_tables_this_census_covers() -> None:
    from server import boot

    copied = [s.split(":", 1)[1] for s in boot.MODE_STEPS if s.startswith("table_copied:")]
    assert sorted(copied) == sorted(MOVED)


def test_a_docstring_or_logger_name_is_not_a_site(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    path = tmp_path / "prose.py"
    path.write_text(
        '"""Rows of `loom.runtime_overrides`."""\n'
        "import logging\n\n"
        'log = logging.getLogger("loom.runtime_overrides")\n\n\n'
        "def help():\n"
        '    """Reads loom.runtime_overrides."""\n'
        "    log.info('x')\n\n\n"
        "async def read(ch):\n"
        '    return await ch.query_all("SELECT 1 FROM loom.runtime_overrides FINAL")\n',
    )
    assert census([path], ["runtime_overrides"]) == {"runtime_overrides": {"prose.py:read"}}


def test_a_table_constant_loaded_through_its_module_is_a_site(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    (tmp_path / "pkg").mkdir()
    owner = tmp_path / "pkg" / "owner.py"
    owner.write_text('TABLE = "loom.runtime_overrides"\n')
    user = tmp_path / "pkg" / "user.py"
    user.write_text(
        "from pkg import owner\n\n\ndef write(ch, rows):\n    return ch.insert(owner.TABLE, rows)\n"
    )
    assert census([owner, user], ["runtime_overrides"]) == {
        "runtime_overrides": {"pkg/owner.py:<module>", "pkg/user.py:write"}
    }
