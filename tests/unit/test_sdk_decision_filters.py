"""The Python SDK's `memory.list` and `decision.precedents` send `owner`,
`decision_maker`, `origin`, `since` and `until` when they are given and no key for one
that is not, so a server that predates the filters is not sent them by a call that does
not use them."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from loom import Agent

_CALLS = [("memory", "list", ()), ("decision", "precedents", ("roll back the image",))]


def _sent(client: str, method: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
    agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")
    sent: list[dict[str, Any]] = []

    async def fake_post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        assert op_path == f"/v1/{client}.{method}"
        sent.append(payload)
        return {"entries": [], "truncated": False, "precedents": []}

    agent.transport.post = fake_post  # type: ignore[method-assign]
    try:
        asyncio.run(getattr(getattr(agent, client), method)(*args, **kwargs))
    finally:
        asyncio.run(agent.close())
    return sent[0]


@pytest.mark.parametrize(("client", "method", "args"), _CALLS)
def test_the_decision_filters_reach_the_request(
    client: str, method: str, args: tuple[str, ...]
) -> None:
    """A datetime is sent as ISO 8601 with its offset: fails when the client drops a
    filter, or sends a time the server reads in another zone."""
    since = datetime(2026, 3, 1, 9, 0, tzinfo=timezone(timedelta(hours=2)))
    until = datetime(2026, 3, 31, tzinfo=UTC)
    payload = _sent(
        client,
        method,
        *args,
        owner="entity:person/ana",
        decision_maker="ben@example.com",
        origin="meeting",
        since=since,
        until=until,
    )
    assert (payload["owner"], payload["decision_maker"]) == ("entity:person/ana", "ben@example.com")
    assert payload["origin"] == "meeting"
    assert payload["since"] == "2026-03-01T09:00:00+02:00"
    assert payload["until"] == "2026-03-31T00:00:00+00:00"


@pytest.mark.parametrize(("client", "method", "args"), _CALLS)
def test_a_call_without_the_filters_sends_none_of_their_keys(
    client: str, method: str, args: tuple[str, ...]
) -> None:
    sent = set(_sent(client, method, *args))
    assert not {"owner", "decision_maker", "origin", "since", "until"} & sent
