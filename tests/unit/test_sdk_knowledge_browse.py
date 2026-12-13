"""The Python SDK's `knowledge.list(delimiter=...)` and `knowledge.get(lines=...)`: each
sends its field only when given, and raises `NotAppliedError` when the server that answered
names the field in `ignored_args`, as a server a release behind does."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from loom import Agent, NotAppliedError

FOUND = {"found": True, "source_uri": "a.md", "content": "two", "line_count": 3}


def _call(answer: dict[str, Any], call: Callable[[Agent], Any]) -> tuple[Any, dict[str, Any]]:
    """What `call` returns over a transport that answers `answer`, and the body it sent."""
    sent: list[dict[str, Any]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=answer)

    async def run() -> Any:
        agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://loom.test")
        agent.transport._client = httpx.AsyncClient(
            transport=httpx.MockTransport(reply), base_url="http://loom.test"
        )
        try:
            return await call(agent)
        finally:
            await agent.close()

    return asyncio.run(run()), sent[0]


def test_list_sends_delimiter_and_raises_when_ignored() -> None:
    out, body = _call(
        {"rows": [], "prefixes": [], "next_cursor": None},
        lambda a: a.knowledge.list(uri_prefix=["docs/"], delimiter="/"),
    )
    assert (body["delimiter"], body["uri_prefix"], out["prefixes"]) == ("/", ["docs/"], [])
    _, plain = _call({"rows": []}, lambda a: a.knowledge.list(uri_prefix=["docs/"]))
    assert "delimiter" not in plain
    with pytest.raises(NotAppliedError) as raised:
        _call(
            {"rows": [], "ignored_args": ["delimiter"]},
            lambda a: a.knowledge.list(delimiter="/"),
        )
    assert (raised.value.fields, raised.value.stored) == (("delimiter",), False)


def test_get_sends_lines_and_raises_when_ignored() -> None:
    out, body = _call(FOUND, lambda a: a.knowledge.get("a.md", lines=(2, 2)))
    assert (body["lines"], out["line_count"]) == ({"start": 2, "end": 2}, 3)
    _, plain = _call(FOUND, lambda a: a.knowledge.get("a.md"))
    assert "lines" not in plain
    # A missing document answers no `line_count` whether or not `lines` was applied.
    missing, _ = _call(
        {"found": False, "source_uri": "b.md"}, lambda a: a.knowledge.get("b.md", lines=(1, 5))
    )
    assert missing is None
    with pytest.raises(NotAppliedError) as raised:
        _call(
            {**FOUND, "line_count": None, "ignored_args": ["lines"]},
            lambda a: a.knowledge.get("a.md", lines=(1, 5)),
        )
    assert (raised.value.fields, raised.value.stored) == (("lines",), False)
