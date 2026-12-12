"""The request validators of conversation.search (server.knowledge.api.models_conversations)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from server.knowledge.api.models_conversations import ConversationSearchInput


def _search(**kw: Any) -> ConversationSearchInput:
    return ConversationSearchInput(org="o", namespace="ns", agent="*", **kw)


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({}, "needs a query, a phrase, a since/until window or a thread_id"),
        ({"query": "  ", "phrase": "  "}, "needs a query, a phrase"),
        ({"phrase": "x", "search_mode": "semantic"}, 'search_mode "semantic" needs a query'),
        ({"phrase": "x", "order": "relevance"}, 'order "relevance" needs a query'),
        ({"since": "2026-11-02", "until": "2026-11-01T12:00:00Z"}, "since is after until"),
    ],
)
def test_a_search_with_nothing_to_search_by_is_refused(kw: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _search(**kw)


def test_any_one_bound_is_enough() -> None:
    for kw in ({"query": "x"}, {"phrase": "x"}, {"since": "2026-11-01"}, {"thread_id": "t"}):
        _search(**kw)


def test_a_bare_until_date_covers_the_whole_day_and_naive_times_are_utc() -> None:
    q = _search(since="2026-11-01", until="2026-11-01")
    assert q.since == datetime(2026, 11, 1, tzinfo=UTC)
    assert q.until == datetime(2026, 11, 1, 23, 59, 59, 999000, tzinfo=UTC)
    assert _search(since="2026-11-01T10:00:00").since == datetime(2026, 11, 1, 10, tzinfo=UTC)


def test_a_blank_phrase_is_none() -> None:
    assert _search(query="x", phrase="  ").phrase is None
    assert _search(phrase=" reset ").phrase == "reset"
