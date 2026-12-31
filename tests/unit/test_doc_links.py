"""Every relative link in the Markdown docs resolves, anchors included.

Covers the repo-root docs, docs/, deploy/, the top-level README of each integration and
SDK and the agent skills, rules and subagents under .claude/. External URLs are not
fetched. An anchor is checked against the GitHub slugs of the target's headings. A page
under docs/ writes no placeholder or comparison as a bare `<`, which the docs site reads
as an element.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.unit.markdown_links import anchors, bare_angles, links
from tests.unit.tracked_files import tracked

ROOT = Path(__file__).resolve().parents[2]
DOCS = sorted(
    {
        *ROOT.glob("*.md"),
        *(ROOT / p for p in tracked("docs", "deploy") if p.endswith(".md")),
        *(ROOT / "integrations").glob("*/README.md"),
        ROOT / "integrations" / "README.md",
        *(ROOT / "sdk").glob("*/README.md"),
        *(ROOT / p for p in tracked(".claude/skills") if p.endswith(".md")),
        *(ROOT / p for p in tracked(".claude/rules", ".claude/agents") if p.endswith(".md")),
    }
)


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_relative_links_resolve(doc: Path) -> None:
    broken = []
    for target in links(doc):
        if re.match(r"^[a-z][a-z0-9+.-]*:", target) or target.startswith("//"):
            continue
        file_part, _, anchor = target.partition("#")
        dest = (doc.parent / file_part).resolve() if file_part else doc
        if not dest.exists():
            broken.append(target)
        elif anchor and dest.suffix == ".md" and anchor.lower() not in anchors(dest):
            broken.append(target)
    assert not broken, broken


@pytest.mark.parametrize(
    "doc",
    [doc for doc in DOCS if doc.is_relative_to(ROOT / "docs")],
    ids=lambda p: str(p.relative_to(ROOT)),
)
def test_no_bare_angle_bracket_on_a_docs_page(doc: Path) -> None:
    found = [f"{doc.relative_to(ROOT)}:{n}: {token}" for n, token in bare_angles(doc.read_text())]
    assert not found, (
        "the docs site shows nothing for an unknown element, and stops its build on a page "
        "it compiles as MDX. A placeholder goes in a code span or a fence (indented code is "
        "a paragraph to MDX). A literal `<` is written `&lt;` (`\\u003c` in a script's JSON). "
        "An element the pages need is added to `HTML_ELEMENTS` in "
        "tests/unit/markdown_links.py. A generated page is fixed in its source text or its "
        "generator, never by hand.\n" + "\n".join(found)
    )
