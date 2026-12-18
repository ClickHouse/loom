"""Each op of the surface census that names a feature page has a bullet in that page's
"Where to use it" section: it starts with the op's name in a code span, links the op's
section of the operations reference, names the command that reaches it (`loom call <op>`,
or a dedicated command of `tests/unit/dedicated_commands.json`) and, for an op the
dashboard calls, the dashboard."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
from loom.cli import _reference

ROOT = Path(__file__).resolve().parents[2]
ROWS: list[dict[str, Any]] = json.loads((ROOT / "tests/unit/new_op_roles.json").read_text())
COMMANDS: list[dict[str, Any]] = json.loads(
    (ROOT / "tests/unit/dedicated_commands.json").read_text()
)
HEADING = re.compile(r"^(#{2,3}) (.+?)\s*$")


def section(text: str, title: str = "Where to use it") -> list[str] | None:
    """The lines of the one `##` or `###` section named `title`, up to the next heading of
    its level or above; None when the page has none or several."""
    lines = text.splitlines()
    starts = [i for i, ln in enumerate(lines) if (m := HEADING.match(ln)) and m[2] == title]
    if len(starts) != 1:
        return None
    level = len(HEADING.match(lines[starts[0]])[1])  # type: ignore[index]
    out: list[str] = []
    for line in lines[starts[0] + 1 :]:
        if (m := re.match(r"^(#+) ", line)) and len(m[1]) <= level:
            break
        out.append(line)
    return out


def bullets(lines: list[str]) -> list[str]:
    """Each `- ` bullet of `lines`, joined with its indented continuation lines."""
    out: list[str] = []
    for line in lines:
        if line.startswith("- "):
            out.append(line[2:])
        elif out and line.startswith("  ") and line.strip():
            out[-1] += " " + line.strip()
    return out


def problems(page: Path, row: dict[str, Any]) -> list[str]:
    """How `page`'s "Where to use it" section fails `row`'s op."""
    op = row["op"]
    lines = section(page.read_text(encoding="utf-8"))
    if lines is None:
        return ['the page has no single "## Where to use it" section']
    found = [b for b in bullets(lines) if b.startswith(f"`{op}`")]
    if not found:
        return [f"no bullet of the section starts with `{op}`"]
    bullet = found[0]
    reference, anchor = _reference(op)
    target = os.path.relpath(ROOT / "docs" / reference, page.parent)
    out: list[str] = []
    if f"]({target}#{anchor})" not in bullet:
        out.append(f"the bullet links {target}#{anchor}")
    commands = [f"loom call {op}"] + [
        "loom " + " ".join(c["words"]) for c in COMMANDS if op in c["ops"]
    ]
    if not any(c in bullet for c in commands):
        out.append(f"the bullet names one of {commands}")
    if row["dashboard"] == "call_site" and "dashboard" not in bullet:
        out.append("the dashboard calls the op: the bullet names where")
    return out


@pytest.mark.parametrize("row", [r for r in ROWS if r["doc_page"]], ids=lambda r: r["op"])
def test_the_feature_page_says_where_to_use_the_op(row: dict[str, Any]) -> None:
    assert not problems(ROOT / row["doc_page"], row)


def test_a_page_without_the_section_or_with_a_wrong_anchor_fails(tmp_path: Path) -> None:
    row = {"op": "knowledge.source.set_rules", "dashboard": "call_site"}
    page = tmp_path / "docs" / "features" / "probe.md"
    page.parent.mkdir(parents=True)
    page.write_text("# Probe\n\n## Usage\n\n- `knowledge.source.set_rules`: in the dashboard\n")
    assert problems(page, row) == ['the page has no single "## Where to use it" section']
    target = os.path.relpath(ROOT / "docs/reference/operations/knowledge.md", page.parent)
    page.write_text(
        "# Probe\n\n## Where to use it\n\n"
        f"- `knowledge.source.set_rules` ([reference]({target}#knowledgesource)):\n"
        "  in the dashboard; `loom call knowledge.source.set_rules`.\n"
    )
    assert problems(page, row) == [f"the bullet links {target}#knowledgesourceset_rules"]
    page.write_text(page.read_text().replace("#knowledgesource)", "#knowledgesourceset_rules)"))
    assert problems(page, row) == []
