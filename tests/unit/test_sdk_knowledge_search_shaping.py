"""The Python SDK's `knowledge.search` and `search_page` with the fields that shape a
reply: `snippet_chars` is sent and a cut hit says so, while `fields` and a table `format`,
which shape hits into a form `SearchHit` cannot hold, are refused before any request."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from loom import Agent


def _run(method: str, answer: dict[str, Any], *args: Any, **kwargs: Any) -> tuple[Any, list[Any]]:
    """What `agent.knowledge.<method>` returns for the server's `answer`, and the bodies
    it sent."""
    agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")
    sent: list[dict[str, Any]] = []

    async def fake_post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        assert op_path == "/v1/knowledge.search"
        sent.append(payload)
        return answer

    agent.transport.post = fake_post  # type: ignore[method-assign]
    try:
        return asyncio.run(getattr(agent.knowledge, method)(*args, **kwargs)), sent
    finally:
        asyncio.run(agent.close())


_WHOLE = {"source_uri": "doc://a", "namespace": "n"}
_CUT = {
    "source_uri": "doc://a",
    "chunk_idx": 2,
    "content": "the window around ERR_42",
    "tags": [],
    "distance": 0.3,
    "similarity": 0.7,
    "snippet_truncated": True,
    "text_range": {"char_start": 140, "char_end": 164, "line_start": 4, "line_end": 4},
    "next": {"op": "knowledge.get", "arguments": {**_WHOLE, "chars": {"start": 100, "end": 400}}},
}


def test_a_snippet_is_sent_and_a_cut_hit_names_the_read_of_its_whole_passage() -> None:
    """Fails when `snippet_chars` does not reach the request, or when a cut hit drops the
    mark, the window's place or the read of its whole passage."""
    hits, sent = _run("search", {"results": [_CUT]}, "error", snippet_chars=300)
    assert sent[0]["snippet_chars"] == 300
    (hit,) = hits
    assert hit.snippet_truncated is True and hit.text_range == _CUT["text_range"]
    assert hit.next == _CUT["next"]
    whole = {**_CUT, "snippet_truncated": False, "text_range": None, "next": None}
    (plain,), _ = _run("search", {"results": [whole]}, "error")
    assert (plain.snippet_truncated, plain.text_range, plain.next) == (False, None, None)


@pytest.mark.parametrize("method", ["search", "search_page"])
@pytest.mark.parametrize(
    ("shaping", "named"),
    [({"fields": ["title"]}, "fields"), ({"format": "table"}, "format")],
)
def test_a_shaping_field_is_refused_before_any_request(
    method: str, shaping: dict[str, Any], named: str
) -> None:
    """Fails when the client sends a projection or a table, whose hits it would then read
    as no hits or fail to build, rather than refusing it with the call that reads one."""
    agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")
    sent: list[Any] = []

    async def fake_post(*args: Any, **kwargs: Any) -> dict[str, Any]:
        sent.append(args)
        return {"results": [_CUT]}

    agent.transport.post = fake_post  # type: ignore[method-assign]
    try:
        with pytest.raises(ValueError, match=named) as refused:
            asyncio.run(getattr(agent.knowledge, method)("error", **shaping))
    finally:
        asyncio.run(agent.close())
    assert 'agent.call("knowledge.search"' in str(refused.value) and sent == []


def test_the_objects_format_and_no_field_names_are_sent() -> None:
    """Fails when the client refuses what serves whole hits: the objects format, and an
    empty `fields`, which the server reads as every field."""
    hits, sent = _run("search", {"results": [_CUT]}, "error", format="objects", fields=[])
    assert (sent[0]["format"], sent[0]["fields"], len(hits)) == ("objects", [], 1)
