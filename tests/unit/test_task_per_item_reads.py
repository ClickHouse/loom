"""Every statement under `server/` that reads `loom.tasks` or `loom.task_events` takes the
line rule: it leaves out the labelled lines its reader's check refuses
(`rows.per_item_candidates`), or has an exemption with its reason in
`task_per_item_reads.json`, reviewed like code. A statement is a function or a module
constant whose SQL text reads one of the tables; an exemption is a statement that serves
no line's text to a reader, whose callers check each row they serve, or that reads the
lines for that check."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXEMPT: dict[str, str] = json.loads(
    (Path(__file__).with_name("task_per_item_reads.json")).read_text(encoding="utf-8")
)

# A read of either table; a delete is no read.
_READS = re.compile(r"(?<!DELETE )\b(?:FROM|JOIN)\s+loom\.(?:tasks|task_events)\b", re.I)
_TAKES_RULE = re.compile(r"\bper_item_candidates(?:_pg)?\(")


def _strings(node: ast.AST) -> list[str]:
    return [
        n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]


def _statements(path: Path, base: Path) -> dict[str, bool]:
    """Each statement of `path` that reads a task table, by `file::name`, with whether it
    takes the rule."""
    text = path.read_text(encoding="utf-8")
    found: dict[str, bool] = {}

    def visit(body: list[ast.stmt]) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                visit(node.body)
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name, part = node.name, node
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                target = node.targets[0] if isinstance(node, ast.Assign) else node.target
                name, part = getattr(target, "id", "?"), node.value
            else:
                continue
            if any(_READS.search(s) for s in _strings(part)):
                source = ast.get_source_segment(text, node) or ""
                found[f"{path.relative_to(base).as_posix()}::{name}"] = bool(
                    _TAKES_RULE.search(source)
                )

    visit(ast.parse(text).body)
    return found


def statements(root: Path, base: Path) -> dict[str, bool]:
    out: dict[str, bool] = {}
    for path in sorted(root.rglob("*.py")):
        out.update(_statements(path, base))
    return out


def test_every_task_read_takes_the_line_rule() -> None:
    found = statements(ROOT / "server", ROOT)
    missing = sorted(site for site, ok in found.items() if not ok and site not in EXEMPT)
    assert missing == [], (
        "these statements read loom.tasks or loom.task_events without the line rule: "
        "add rows.per_item_candidates, or an exemption with its reason to "
        f"tests/unit/task_per_item_reads.json: {missing}"
    )


def test_every_exemption_is_a_read_that_needs_it() -> None:
    found = statements(ROOT / "server", ROOT)
    stale = sorted(site for site in EXEMPT if found.get(site, True))
    assert stale == [], f"no longer a read without the rule; drop the exemption: {stale}"
    assert all(reason.strip() for reason in EXEMPT.values())


def test_a_new_read_without_the_rule_fails(tmp_path: Path) -> None:
    (tmp_path / "plain.py").write_text(
        'async def titles(ch):\n    return await ch.query_all("SELECT title FROM loom.tasks")\n'
    )
    (tmp_path / "ruled.py").write_text(
        "def titles(left, params):\n"
        "    where = per_item_candidates(left, params)\n"
        '    return f"SELECT title FROM loom.task_events WHERE {where}"\n'
    )
    # Naming the line's columns is no filter: the rows would be served unchecked.
    (tmp_path / "named.py").write_text(
        'TITLES = "SELECT title, item_set_id, kept_person FROM loom.tasks"\n'
    )
    (tmp_path / "gone.py").write_text('DROP = "DELETE FROM loom.tasks WHERE org = 1"\n')
    assert statements(tmp_path, tmp_path) == {
        "named.py::TITLES": False,
        "plain.py::titles": False,
        "ruled.py::titles": True,
    }
