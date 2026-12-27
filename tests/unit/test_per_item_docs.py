"""The pages that say what per-item protection covers each hold the paragraph that says it.

Each paragraph is found by a sentence that states its fact; a page that loses the fact,
or splits the sentences one paragraph must hold together, fails here."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"

ATTRIBUTION = (
    "Content carried where Loom cannot attribute it is outside the technical guarantee by design"
)
AUDIT = "The read audit records who read which item"

# Each paragraph: its page, and the sentences it holds together.
PARAGRAPHS = {
    "security: attribution": ("architecture/security.md", (ATTRIBUTION, AUDIT)),
    "security: store credentials": (
        "architecture/security.md",
        ("Whoever holds the deployment's store credentials reads beneath every per-item check",),
    ),
    "security: snapshots": (
        "architecture/security.md",
        ("A namespace snapshot is a file in its caller's hands",),
    ),
    "security: publication commands": (
        "architecture/security.md",
        (
            "Loom's publication commands write what they read where no per-item check runs",
            "They send `include_per_item: false` on every bulk read they make",
        ),
    ),
    "security: earlier releases": (
        "architecture/security.md",
        (
            "A publication command of an earlier release sends no `include_per_item`",
            "can carry the per-item rows its own principal wrote after an admitted read",
        ),
    ),
    "document sources: attribution": ("architecture/document-sources.md", (ATTRIBUTION, AUDIT)),
    "knowledge: attribution": ("features/knowledge.md", (ATTRIBUTION, AUDIT)),
    "frameworks: split credentials": (
        "features/integrations/frameworks.md",
        (
            "Attribution follows the run, the session and the token",
            "a client reads through its agent's token and saves through another",
            "share no run or agent session with those reads",
        ),
    ),
    "export: rows left out": (
        "operations/okf-sync.md",
        ("every read `loom export` makes sends `include_per_item: false`",),
    ),
    "export: earlier releases": (
        "operations/okf-sync.md",
        (
            "The `loom export` of an earlier release sends no `include_per_item`",
            "the rows the export's own token or login wrote after a read the items' lists admitted",
        ),
    ),
    "export: restricted count": (
        "operations/okf-sync.md",
        (
            "The summary line counts what that left out without naming an item",
            "A caller no list admits sees no count",
        ),
    ),
    "entity export": (
        "features/entity-graph.md",
        ("holds nothing drawn from either", "`loom entity-export`", "a per-item item"),
    ),
}


def paragraphs(page: str) -> list[str]:
    """The page's paragraphs, each with its line breaks read as spaces."""
    text = (DOCS / page).read_text()
    return [" ".join(p.split()) for p in re.split(r"\n\s*\n", text)]


@pytest.mark.parametrize("name", sorted(PARAGRAPHS))
def test_each_fact_has_its_paragraph(name: str) -> None:
    page, sentences = PARAGRAPHS[name]
    holding = [p for p in paragraphs(page) if sentences[0] in p]
    assert len(holding) == 1, f"{page}: {len(holding)} paragraphs hold {sentences[0]!r}"
    for sentence in sentences[1:]:
        assert sentence in holding[0], f"{page}: {sentence!r} left the paragraph"


def test_the_sections_and_the_rationale_page_exist() -> None:
    assert (
        "\n## Rows that drew on per-item items\n" in (DOCS / "operations/okf-sync.md").read_text()
    )
    assert (
        "\n## What per-item protection covers\n" in (DOCS / "architecture/security.md").read_text()
    )
    rationale = (DOCS / "architecture/per-item-labels.md").read_text()
    for heading in ("## The design", "## What it covers", "## Rejected alternatives"):
        assert f"\n{heading}\n" in rationale, heading
    for alternative in ("Namespace-only labels", "Refusing every write after a mirror read"):
        assert f"**{alternative}.**" in rationale, alternative


def test_the_labels_page_links_the_rationale_page() -> None:
    assert "(per-item-labels.md)" in (DOCS / "architecture/labels.md").read_text()
