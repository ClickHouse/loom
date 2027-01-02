"""The baseline's project instructions: public-domain PEP 8 prose, cut to the length of
the text the Loom arms add to an attempt's first request (their project instructions,
the MCP server's instructions and the hooks' context), so the arms differ in what the
context says, not in how much of it there is."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

FOLDER = Path(__file__).with_name("neutral-guidance")
TEXT = FOLDER / "pep-0008.md"
MANIFEST = FOLDER / "source.json"
# The text must not point the baseline at Loom, at the solver or at a tool.
FORBIDDEN = re.compile(r"\b(loom|mcp|claude|anthropic|plugin|hook)s?\b", re.IGNORECASE)
# A sentence ends at `.`, maybe inside a closing quote or bracket, or at `!` or `?`,
# maybe inside a closing bracket, before whitespace or the end of its paragraph. An
# abbreviation's period ends none, and neither does a question quoted in a sentence or
# the period of a numbered list item's marker.
SENTENCE_END = re.compile(
    r"(?<!\be\.g)(?<!\bi\.e)(?<!\betc)(?<!\bvs)(?<!\ba\.k\.a)(?<!^\d)(?<!^\d\d)"
    r"(?:\.[\"')]?|[!?]\)?)(?=\s|$)",
    re.IGNORECASE | re.MULTILINE,
)


def source() -> dict:
    """The vendored text and where it came from, checked against its manifest."""
    manifest = json.loads(MANIFEST.read_text())
    text = TEXT.read_text()
    if hashlib.sha256(text.encode()).hexdigest() != manifest["vendored_sha256"]:
        raise PermissionError("The vendored neutral text differs from its manifest")
    if FORBIDDEN.search(text):
        raise PermissionError("The neutral text names Loom, the solver or a tool")
    return {
        "text": text,
        **{
            key: manifest[key]
            for key in ("repository", "path", "commit", "source_sha256", "vendored_sha256")
        },
    }


def sentence_ends(text: str) -> list[int]:
    """Every offset where a prefix of `text` ends a sentence of a paragraph; a heading
    line ends none, so no cut leaves a heading with nothing under it."""
    ends, offset = [], 0
    for paragraph in text.split("\n\n"):
        if not paragraph.startswith("#"):
            ends += [offset + match.end() for match in SENTENCE_END.finditer(paragraph)]
        offset += len(paragraph) + 2
    return ends


def cut(text: str, chars: int) -> str:
    """The prefix of `text` that ends a sentence nearest to `chars` characters."""
    if not 0 < chars <= len(text):
        raise PermissionError(
            f"The neutral text cannot be cut to {chars} characters (it holds {len(text)})"
        )
    return text[: min(sentence_ends(text), key=lambda end: abs(end - chars))] + "\n"
