"""Corpus mode: how an answer plans, and which tools it is offered, when its namespace
holds a document corpus, one a document source registers or a repository's document set
targets (a catalogue card of a `CORPUS_CARDS` type). The plan follows the question; the
roster never does, since the tool list leads the prompt prefix the provider caches. Pure:
the catalogue and facet reads are the app layer's (`server.assistant.app.catalogue`)."""

from __future__ import annotations

import re
from typing import Final

from server.assistant.domain import context
from server.knowledge.domain.search_order import recent_words

# The catalogue card types that make a namespace a document corpus: a source it registers,
# in any state, and a repository's document set that targets it.
CORPUS_CARDS: Final = frozenset({"source", "repository_set"})
# Words that ask for a count, a trend or a chart: the plan also reads the analysis
# catalogue a statement is written from.
_AGGREGATE: Final = re.compile(
    r"\b(count|counts|how many|trend|group(?:ed)? by|categori[sz]e|breakdown"
    r"|per (?:day|week|month|quarter)|distribution|top \d+|top n|chart|plot)\b",
    re.I,
)
# Words that name Loom itself, which its own documentation answers.
_LOOM_TERMS: Final = re.compile(r"\bloom\b|\bLOOM_[A-Z0-9_]+\b", re.I)
# The tools a corpus answer is offered: the agent read surface's search and fetch in
# place of the plane searches, lists and grep, the analysis reads, Loom's documentation,
# a memory's versions and links, the namespace's inventory and worklist, which the
# instructions name, and the code tools, so that a code question and any other send the
# same tools.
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
        "memory.chain",
        "namespace.inventory",
        "namespace.worklist",
        "code.search",
        "code.symbol",
    }
)
# What a corpus answer is also offered when a source of its namespace declares facets:
# counts and summaries of documents by facet value.
FACET_ROSTER: Final[frozenset[str]] = frozenset({"knowledge.query"})


def roster(*, facets: bool = False) -> frozenset[str]:
    """The tools a corpus answer is offered: `ROSTER`, and `FACET_ROSTER` too when a
    source of its namespace declares `facets`. Both are namespace facts, never the
    question, so the tool list stays the same whatever is asked."""
    return ROSTER | FACET_ROSTER if facets else ROSTER


def plan(question: str) -> context.Plan:
    """The reads before the first model request of a corpus answer to `question`, the
    newest message as sent: one search of memory and documents with its words and the
    item the dashboard's line names; the analysis catalogue as well for a count, a trend
    or a chart; Loom's documentation as well for a question that names Loom. A greeting
    plans nothing, nor does a question with no word to search for
    (`search_order.recent_words`), which `search.query` refuses."""
    words, item = context.asked(question)
    query = "\n".join(part for part in (item, words) if part)[: context.QUERY_CHARS]
    if context.is_greeting(words) or not recent_words(query):
        return []
    planned: context.Plan = [("search.query", {"query": query, "top_k": 5, "bodies": "excerpt"})]
    if _AGGREGATE.search(words):
        planned.append(("insights.catalog", {}))
    if _LOOM_TERMS.search(words):
        planned.append(("help.search", {"query": query, "limit": 3}))
    return planned


__all__ = ["CORPUS_CARDS", "FACET_ROSTER", "ROSTER", "plan", "roster"]
