"""The user pages and the plugin's skills say what happened to a memory in the words of
docs/glossary.md. Fenced blocks and inline code are not read: they hold names and output."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import pytest

from tests.unit.markdown_links import prose
from tests.unit.tracked_files import ROOT, tracked

PAGES = {
    path: prose((ROOT / path).read_text())
    for path in tracked(
        "docs/getting-started",
        "docs/concepts",
        "docs/features",
        "docs/guides",
        "docs/use-cases",
        "integrations/claude-code-plugin/skills",
    )
    if path.endswith(".md")
}
WORDS = (
    "Code changed",
    "Code removed",
    "Expire",
    "Likely used",
    "Lower confidence",
    "Misled",
    "No signal",
    "Out of date",
    "Possibly renamed",
    "Private",
    "Protected",
    "Served",
    "Used",
    "Verified",
)
_MEMORY = r"(?:memor(?:y|ies)|lessons?|facts?|notes?|rows?|procedures?)"
_LINKED = "docs/use-cases/memory-linked-to-code.md"


@dataclass(frozen=True)
class Old:
    regex: str
    instead: str
    # File: the exact part of a sentence that keeps the old words.
    allowed: dict[str, tuple[str, ...]] = field(default_factory=dict)


RELIED = Old(
    r"\brelied[- ]on\b",
    "used",
    {
        # The title the server answers for this advice.
        "docs/features/memory/writing.md": ("No graded run relied on it",),
        # A document source, not a memory.
        "docs/features/knowledge.md": ("but not to be relied on alone",),
    },
)
OLD = {
    "stale": Old(
        r"\b(?:stale|outdated) (?:memor(?:y|ies)|lessons?|facts?|notes?)\b"
        r"|\b(?:memor(?:y|ies)|lessons?|facts?) (?:made|is|are|was|were) (?:stale|outdated)\b",
        "code changed, or out of date for a merged or closed item",
        {
            # The words people search the web for, in the titles and questions.
            _LINKED: (
                "detecting stale memories after code changes",
                "How do I detect stale memories in",
            ),
            "docs/use-cases/index.md": ("Detecting stale memories after code changes",),
        },
    ),
    # "Recalled memory" stays: it names what the plugin's recall adds, in the plugin's words.
    "recalled": Old(
        rf"\b(?:{_MEMORY}|keys?|writes?) (?:is|are|was|were) (?:not )?recalled\b"
        r"|\b(?:run|session|agent)s? recalled\b",
        "served",
    ),
    "injected": Old(
        rf"\binject(?:s|ed|ing)?\b[^.]{{0,60}}\b(?:{_MEMORY}|recall|context)\b",
        "added to the prompt",
    ),
    "demoted": Old(
        rf"\bdemot(?:e|es|ed|ing) (?:(?:the|a|an|your|its|their) )?{_MEMORY}\b",
        "lower the confidence of",
    ),
}


def _found(old: Old) -> list[str]:
    hits = []
    for path, text in PAGES.items():
        for part in old.allowed.get(path, ()):
            text = text.replace(part, "")
        hits += [
            f"{path}: …{text[max(0, m.start() - 40) : m.end() + 40]}…"
            for m in re.finditer(old.regex, text, re.IGNORECASE)
        ]
    return hits


def test_no_page_says_a_run_relied_on_a_memory() -> None:
    assert not _found(RELIED), f"write {RELIED.instead!r}"


@pytest.mark.parametrize("old", OLD.values(), ids=OLD)
def test_no_page_uses_an_old_word(old: Old) -> None:
    assert not _found(old), f"write {old.instead!r}"


def test_every_allowed_sentence_is_still_on_its_page() -> None:
    gone = [
        (path, part)
        for old in (RELIED, *OLD.values())
        for path, parts in old.allowed.items()
        for part in parts
        if part not in PAGES[path]
    ]
    assert not gone


def test_each_word_has_one_glossary_entry() -> None:
    entries = re.findall(r"^\*\*(.+?)\*\*", (ROOT / "docs/glossary.md").read_text(), re.MULTILINE)
    assert {word: entries.count(word) for word in WORDS} == dict.fromkeys(WORDS, 1)
