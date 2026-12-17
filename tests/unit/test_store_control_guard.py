"""Nothing outside the Keeper store control touches the store control tables.

`CodeStoreControl` is the only way a caller reaches the `code_store/` and `code_store_reads/` keys of
loom.control_state, loom.code_store_intents and the registry an earlier build kept in
loom.code_stores (loom.code_registry_versions with it), so the compare-and-set sequences on
them can be changed in one place (`server/code/app/index/store_control`). The scan reads
every module under server/ with ast and fails on, outside the Keeper package and the
statements it owns (`server/code/store/index/store_control.py`):

- a string that names one of the tables (a docstring is prose, not a statement);
- the table constants (`STORE_KEY_PREFIX`, `READS_PREFIX`, `INTENTS_TABLE`, `EARLIER_REGISTRY_TABLE`);
- a call of a statement over them (`store_keys`, `store_key`, `create_store_key`,
  `cas_store_key`, `report_store_reads`, `store_reads`, `earlier_registry_rows`,
  `pin_store_paths`, `delete_store_intents`).

The files below are the census of other areas: each declares a table by name for its own
purpose (the erasure census, the org-scope classes of every ClickHouse table, the registry
tables a retired entry's views are refreshed after), and none writes the control state.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "server/code/app/index/store_control/keeper/"
STATEMENTS = "server/code/store/index/store_control.py"

# file -> why it names a control table without being the control
DECLARATIONS = {
    "server/erasure/store/census.py": "the erasure census lists every table by name",
    "server/erasure/store/org_scope.py": "the org-scope class of every ClickHouse table",
    "server/code/app/index/retire.py": "the registry tables a retired entry's views are refreshed after",
}

TABLE = re.compile(r"\bloom\.(code_stores|code_store_intents|code_registry_versions)\b")
CONSTANTS = {
    "INTENTS_TABLE",
    "STORE_KEY_PREFIX",
    "READS_PREFIX",
    "EARLIER_REGISTRY_TABLE",
    "EARLIER_VERSIONS_TABLE",
}
STATEMENT_CALLS = {
    "store_keys",
    "store_key",
    "create_store_key",
    "cas_store_key",
    "report_store_reads",
    "store_reads",
    "earlier_registry_rows",
    "pin_store_paths",
    "delete_store_intents",
}


def _docstrings(tree: ast.AST) -> set[int]:
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            out.add(id(node.value))  # a string standing alone is prose
    return out


def _uses(path: Path) -> list[str]:
    tree = ast.parse(path.read_text())
    prose = _docstrings(tree)
    found: list[str] = []
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in prose and TABLE.search(node.value):
                found.append(f"{line}: names a control table")
        elif isinstance(node, ast.Name) and node.id in CONSTANTS:
            found.append(f"{line}: {node.id}")
        elif isinstance(node, ast.alias) and node.name in CONSTANTS:
            found.append(f"{node.name} imported")
        elif isinstance(node, ast.Attribute) and node.attr in CONSTANTS | STATEMENT_CALLS:
            found.append(f"{line}: .{node.attr}")
    return found


def test_no_module_outside_the_keeper_package_touches_the_control_tables() -> None:
    offenders: dict[str, list[str]] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(PACKAGE) or rel == STATEMENTS or rel in DECLARATIONS:
            continue
        if uses := _uses(path):
            offenders[rel] = uses
    assert not offenders, (
        "these modules reach the store control tables without CodeStoreControl "
        f"(server/code/app/index/store_control): {offenders}"
    )


def test_the_declarations_still_name_a_table() -> None:
    """An entry that stopped naming one is deleted from `DECLARATIONS`."""
    stale = [rel for rel in DECLARATIONS if not _uses(ROOT / rel)]
    assert not stale, f"no longer name a control table: {stale}"
