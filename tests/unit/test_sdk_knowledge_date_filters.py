"""The Python SDK's `knowledge.search` and `knowledge.list` send `since`, `until` and
`tags_every`, and `knowledge.search` its `order`, when they are given and no key for one
that is not, so a server that predates a field is not sent it by a call that does not
use it."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from loom import Agent


def _sent(method: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
    agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")
    sent: list[dict[str, Any]] = []

    async def fake_post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        assert op_path == f"/v1/knowledge.{method}"
        sent.append(payload)
        return {"results": [], "rows": []}

    agent.transport.post = fake_post  # type: ignore[method-assign]
    try:
        asyncio.run(getattr(agent.knowledge, method)(*args, **kwargs))
    finally:
        asyncio.run(agent.close())
    return sent[0]


@pytest.mark.parametrize(("method", "args"), [("search", ("deploy",)), ("list", ())])
def test_a_date_range_reaches_the_request(method: str, args: tuple[str, ...]) -> None:
    """A datetime is sent as ISO 8601 with its offset and a text as it is: fails when
    the client drops a bound, or sends a time the server reads in another zone."""
    since = datetime(2024, 3, 1, 9, 0, tzinfo=timezone(timedelta(hours=2)))
    payload = _sent(method, *args, since=since, until="2024-03-31T00:00:00Z")
    assert payload["since"] == "2024-03-01T09:00:00+02:00"
    assert payload["until"] == "2024-03-31T00:00:00Z"


@pytest.mark.parametrize(("method", "args"), [("search", ("deploy",)), ("list", ())])
def test_a_call_without_the_filters_sends_none_of_their_keys(
    method: str, args: tuple[str, ...]
) -> None:
    assert not {"since", "until", "tags_every"} & set(_sent(method, *args, tags=["a"]))


def test_search_sends_the_every_tag_switch() -> None:
    payload = _sent("search", "deploy", tags=["a", "b"], tags_every=True)
    assert payload["tags"] == ["a", "b"] and payload["tags_every"] is True


def test_search_sends_the_order_only_when_it_is_recent() -> None:
    """Fails when the client drops `order`, or sends the default to a server that
    predates the field."""
    payload = _sent("search", "deploy", order="recent", search_mode="lexical")
    assert payload["order"] == "recent" and payload["search_mode"] == "lexical"
    assert "order" not in _sent("search", "deploy")
    assert "order" not in _sent("search", "deploy", order="relevance")
