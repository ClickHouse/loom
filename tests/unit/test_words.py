"""The user pages, the plugin's skills, the dashboard and the commands say what happened to a
memory in the words of docs/glossary.md. A page's fenced blocks and inline code are not read:
they hold names and output. Nor are the comments and field names of the code."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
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
# The question a guide answers, as people search the web for it: its title, and the text of
# the links to it.
_STALE_GUIDE = "trusting stale memory"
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
                _STALE_GUIDE,
            ),
            "docs/features/skills.md": (_STALE_GUIDE,),
            "docs/guides/index.md": (_STALE_GUIDE,),
            "docs/guides/stop-ai-agents-from-trusting-stale-memory.md": (_STALE_GUIDE,),
            "docs/use-cases/agent-memory.md": (_STALE_GUIDE,),
            "docs/use-cases/index.md": ("Detecting stale memories after code changes",),
            "docs/guides/compare-coding-agent-memory.md": (
                "How do I detect stale memories in my coding agent",
            ),
        },
    ),
    # "Recalled memory" stays: it names what the plugin's recall adds, in the plugin's words.
    "recalled": Old(
        rf"\b(?:{_MEMORY}|keys?|writes?) (?:is|are|was|were) (?:not )?recalled\b"
        r"|\b(?:run|session|agent|read)s? (?:that )?recalled\b|\b(?:last|ever|not) recalled\b",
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
# "Recall" alone stays: it names the feature that serves memories, and its measure.
RECALLED_LABEL = Old(r"\brecall(?:ed|s (?:it|them))\b", "served")
# `/*` after a letter is a glob in a string, and `//` after a colon a URL.
_COMMENT = re.compile(r"(?<![^\s{])(?:/\*.*?\*/|//[^\n]*)", re.DOTALL)
_TS_FIELD = re.compile(r"\.recalled\b|^\s*recalled\??:", re.MULTILINE)


def _dashboard_text(source: str) -> str:
    return " ".join(_TS_FIELD.sub("", _COMMENT.sub("", source)).split())


def _command_text(source: str) -> str:
    """The strings of a module, less the field names it reads with `.get`."""
    nodes = list(ast.walk(ast.parse(source)))
    fields = {
        id(node.args[0])
        for node in nodes
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and node.args
    }
    return " ".join(
        " ".join(node.value.split())
        for node in nodes
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in fields
    )


def _labels() -> dict[str, str]:
    dashboard = {
        path: _dashboard_text((ROOT / path).read_text())
        for path in tracked("frontend/src")
        if re.search(r"(?<!\.test)\.tsx?$", path) and "/test/" not in path
    }
    commands = {
        path: _command_text((ROOT / path).read_text())
        for path in tracked("sdk/python/loom", "server/cli")
        if re.search(r"/(?:cli/.+|cli|cli_\w+|session_words)\.py$", path)
    }
    return dashboard | commands


def _found(old: Old, texts: Mapping[str, str] = PAGES) -> list[str]:
    hits = []
    for path, text in texts.items():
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


def test_no_label_says_that_a_memory_was_recalled() -> None:
    assert not _found(RECALLED_LABEL, _labels()), f"write {RECALLED_LABEL.instead!r}"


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
