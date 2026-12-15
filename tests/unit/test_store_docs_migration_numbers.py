"""The docs of the multi-branch store cite its migrations by number: the range of the files
that add its tables and column, and the first of them as the build a rollback is measured
from. A number a renumbering left behind sends an operator to the wrong build."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_STORE_FILES = (
    "code_repo_store_member",
    "code_stores",
    "code_store_term_df",
    "code_registry_versions",
    "code_chunk_member_doc_lines",
    "control_state",
)


def _store_migrations() -> list[int]:
    found = [
        int(p.name.split("_", 1)[0])
        for p in (ROOT / "schemas" / "migrations").glob("*.sql")
        if p.stem.split("_", 1)[1] in _STORE_FILES
    ]
    assert len(found) == len(_STORE_FILES)
    return sorted(found)


def test_the_architecture_names_the_range_of_the_store_migrations() -> None:
    text = (ROOT / "docs/architecture/code-index-architecture.md").read_text(encoding="utf-8")
    cited = re.search(r"Migrations (\d+) to (\d+) add the tables", text)
    assert cited, "the Upgrades paragraph names the migrations"
    numbers = _store_migrations()
    assert (int(cited.group(1)), int(cited.group(2))) == (numbers[0], numbers[-1])


def test_the_rollback_procedure_measures_every_build_from_the_first_store_migration() -> None:
    text = (ROOT / "docs/architecture/rolling-upgrades.md").read_text(encoding="utf-8")
    start = text.index("**Rollback procedure.**")
    procedure = " ".join(text[start : text.index("\n## ", start)].split())
    cited = {int(n) for n in re.findall(r"(?:below|at) (\d+)(?: or later)?", procedure)}
    assert cited == {_store_migrations()[0]}


def test_the_store_rule_lists_every_store_migration_file() -> None:
    text = (ROOT / "docs/architecture/rolling-upgrades.md").read_text(encoding="utf-8")
    start = text.index("269. **Code stores**")
    end = re.search(r"\n(?:## |\d+\. )", text[start + 10 :])
    rule = " ".join(text[start : start + 10 + (end.start() if end else len(text))].split())
    for path in (ROOT / "schemas" / "migrations").glob("*.sql"):
        if path.stem.split("_", 1)[1] in _STORE_FILES:
            assert f"`{path.name}`" in rule, f"rule 269 does not name {path.name}"
