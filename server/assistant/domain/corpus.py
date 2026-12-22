"""Corpus mode: how an answer plans, and which tools it is offered, when its namespace
holds a document corpus, one a document source registers or a repository's document set
targets (`is_corpus`, counted from the catalogue's cards). The plan follows the question;
the roster never does, since the tool list leads the prompt prefix the provider caches.
Pure: the catalogue read is the app layer's (`server.assistant.app.catalogue`)."""

from __future__ import annotations

import re
from typing import Final

from server.assistant.domain import context

# Words that ask for a count, a trend or a chart: the plan also reads the analysis
# catalogue a statement is written from.
_AGGREGATE: Final = re.compile(
    r"\b(count|counts|how many|trend|group(?:ed)? by|categori[sz]e|breakdown"
    r"|per (?:day|week|month|quarter)|distribution|top \d+|top n|chart|plot)\b",
    re.I,
)
# Words that name Loom itself, which its own documentation answers.
_LOOM_TERMS: Final = re.compile(r"\bloom\b|\bLOOM_[A-Z0-9_]+\b", re.I)
# The plan's search: its question and item, at most this many characters.
_QUERY_CHARS: Final = 500

# The tools a corpus answer is offered: the agent read surface's search and fetch in
# place of the plane searches, lists and grep, the analysis reads, Loom's documentation,
# a memory's versions, the namespace's inventory and worklist, which the instructions
# name, and the code tools, so that a code question and any other send the same tools.
ROSTER: Final[frozenset[str]] = frozenset(
    {
        "search.query",
        "knowledge.get",
        "insights.catalog",
        "insights.query",
        "help.search",
        "help.get",
        "memory.get",
        "memory.history",
        "namespace.inventory",
        "namespace.worklist",
        "code.search",
        "code.symbol",
    }
)


def is_corpus(sources: int, repository_document_sets: int) -> bool:
    """Whether a namespace holds a document corpus: it registers a source, in any state,
    or a repository's document set targets it."""
    return sources > 0 or repository_document_sets > 0


def plan(question: str) -> context.Plan:
    """The reads before the first model request of a corpus answer to `question`, the
    newest message as sent: one search of memory and documents with its words and the
    item the dashboard's line names; the analysis catalogue as well for a count, a trend
    or a chart; Loom's documentation as well for a question that names Loom. A greeting
    plans nothing."""
    words, item = context.asked(question)
    if context.is_greeting(words):
        return []
    query = "\n".join(part for part in (item, words) if part)[:_QUERY_CHARS]
    planned: context.Plan = [("search.query", {"query": query, "top_k": 5, "bodies": "excerpt"})]
    if _AGGREGATE.search(words):
        planned.append(("insights.catalog", {}))
    if _LOOM_TERMS.search(words):
        planned.append(("help.search", {"query": query, "limit": 3}))
    return planned


def roster() -> frozenset[str]:
    """The ops a corpus answer is offered, whatever its question."""
    return ROSTER


__all__ = ["ROSTER", "is_corpus", "plan", "roster"]
