"""Every relative link in the Markdown docs resolves, anchors included.

Covers the repo-root docs, docs/, the integration and SDK READMEs and the agent skills,
rules and subagents under .claude/. External URLs are not fetched. An anchor is checked
against the GitHub slugs of the target's headings.

A page under docs/ that the docs site compiles as MDX holds no tag or brace its build
stops at.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.unit.markdown_links import anchors, links, uncompiled_tags
from tests.unit.tracked_files import tracked

ROOT = Path(__file__).resolve().parents[2]
DOCS = sorted(
    {
        *ROOT.glob("*.md"),
        *(ROOT / p for p in tracked("docs") if p.endswith(".md")),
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
def test_no_tag_or_brace_stops_the_docs_site_build(doc: Path) -> None:
    """Fails when a page the docs site compiles as MDX holds, outside a fence and a code span,
    a `<` or a `{` its build stops at: the build of the whole site fails on that page."""
    stops = uncompiled_tags(doc, landing=doc == ROOT / "docs" / "index.md")
    assert not stops, (
        "".join(f"\n{doc.relative_to(ROOT)}:{line}: {tag!r}" for line, tag in stops)
        + "\nThe docs site compiles this page as MDX, where a `<` that no space follows opens an"
        " element that must close and a `{` opens a JavaScript expression: its build stops at"
        " each of these. Put a placeholder in a code span (`<name>`, `{name}`), or close the"
        " element in the paragraph that opens it, or open and close it on lines of their own."
    )
