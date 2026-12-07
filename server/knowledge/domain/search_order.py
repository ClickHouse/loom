"""`order: "recent"` on `knowledge.search`: what a search ordered by date may not ask
for, and the key its hits are ordered by. Pure: no I/O.
"""

from __future__ import annotations

from datetime import datetime

from server.core.errors import (
    OrderRecentNeedsAWordError,
    OrderRecentNeedsLexicalError,
    OrderRecentNoRerankError,
)

# The `source` of a hit ordered by date. Its `distance` is no cosine, so it is not the
# `knowledge` marker the retrieval-quality metrics read a similarity from.
UNSCORED_SOURCE = "knowledge_recent"


def check_recent(*, search_mode: str, rerank: str, narrow_spans: bool, tokens: list[str]) -> None:
    """Refuse what a search ordered by date cannot serve, each message naming the fix
    first. `rerank` of "" and "none" name no reranker, and `tokens` are the query's
    words as the lexical leg matches them."""
    if search_mode != "lexical":
        raise OrderRecentNeedsLexicalError(
            'Set search_mode to "lexical" to order by date. ClickHouse pushes the top-k '
            "into the vector scan only when the distance is the one sort key."
        )
    if rerank not in ("", "none") or narrow_spans:
        raise OrderRecentNoRerankError(
            'Leave out rerank and narrow_spans to order by date, or send order "relevance". '
            "A reranker reorders the page, and span narrowing embeds the query, which a "
            "search ordered by date does not."
        )
    if not tokens:
        raise OrderRecentNeedsAWordError(
            "Put a word to match in the query, or use knowledge.list with since and until "
            "to read documents by date without a word to match."
        )


def newest_first(
    dated_at: datetime | None, namespace: str, source_uri: str, doc_version: int
) -> tuple[datetime, str, str, int]:
    """The key the order statement sorts its rows by, for a merge of the pages it
    ordered and for a position in the order (`search_cursor.Position`): largest first
    is newest first, then namespace, address and document version descending."""
    return (dated_at or datetime.min, namespace, source_uri, doc_version)


__all__ = ["UNSCORED_SOURCE", "check_recent", "newest_first"]
