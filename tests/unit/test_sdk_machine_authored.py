"""`agent.knowledge.get`, `search` and `search_page` send `machine_authored` only when it
is not the default, and raise `NotAppliedError` when the server that answered does not
know it.

A defect these fail on: a body that carries `demote` (a server a release behind would name
it in `ignored_args` on every read), or an `exclude` that a server a release behind
ignored, handed back as though the text bots and agents wrote were left out."""

from __future__ import annotations

import functools
import json
from typing import Any

import httpx
import pytest
from loom import Agent, NotAppliedError

ANSWER: dict[str, Any] = {"found": True, "source_uri": "kb://a.md", "content": "x", "results": []}


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"bodies": [], "answer": ANSWER}

    def handle(req: httpx.Request) -> httpx.Response:
        state["bodies"].append(dict(json.loads(req.content)))
        return httpx.Response(200, json=state["answer"])

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    return state


def _agent() -> Agent:
    return Agent("acme", "support", "a", base_url="http://loom.test", api_key="k", auto_run=False)


async def test_the_default_is_not_sent(server: dict[str, Any]) -> None:
    async with _agent() as a:
        await a.knowledge.get("kb://a.md")
        await a.knowledge.search("refunds")
        await a.knowledge.get("kb://a.md", machine_authored="exclude")
        await a.knowledge.search_page("refunds", machine_authored="include")
    plain_get, plain_search, excluded, included = server["bodies"]
    assert "machine_authored" not in plain_get and "machine_authored" not in plain_search
    assert (excluded["machine_authored"], included["machine_authored"]) == ("exclude", "include")


@pytest.mark.parametrize(
    ("method", "args"),
    [("get", ("kb://a.md",)), ("search", ("refunds",)), ("search_page", ("refunds",))],
)
async def test_a_server_that_does_not_know_machine_authored_raises(
    server: dict[str, Any], method: str, args: tuple[Any, ...]
) -> None:
    server["answer"] = {**ANSWER, "ignored_args": ["machine_authored"]}
    async with _agent() as a:
        call = getattr(a.knowledge, method)
        with pytest.raises(NotAppliedError) as e:
            await call(*args, machine_authored="exclude")
        assert e.value.fields == ("machine_authored",)
        # Not sent, not checked.
        await call(*args)
