"""An assistant answer's tool calls, and the reads it makes for itself, read per-item
content as the answer's request asked.

`assistant.ask` takes `include_per_item`, and its tool calls are requests of their own on
the in-process MCP connection of the assistant toolset. Every call of an op that takes the
field carries the value the answer's scope was resolved from, whatever the model sent, as
the answer's other forced arguments do; the model is never offered the field. A read the
answer makes for itself, such as its catalogue, sends the value in its body. The
connection's `?include_per_item=` sets no tool call's field, on any toolset.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from server.assistant.app import agent, catalogue, service, tools
from server.assistant.domain import corpus_context
from server.core import per_item_scope
from server.core.per_item_scope import CensusClass, Items, RequestFacts, Rows, resolve
from server.knowledge.api.models_catalog import CatalogCard, CatalogItem, KnowledgeCatalogOutput
from server.operations.arguments import PerItemInput
from server.operations.base import Operation, Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import mcp, mcp_call
from tests.unit._assistant_script import passing_check, tool_call
from tests.unit.mcp_probe import _Out, serve_probe

ASKED: list[per_item_scope.Sent] = [None, False, "own", True]


@pytest.mark.parametrize("asked", ASKED)
def test_a_call_of_an_op_that_takes_the_field_carries_what_the_answer_asked(
    asked: per_item_scope.Sent,
) -> None:
    """Forced on `memory.get`, which takes the field, when the answer sent one; never on
    `help.search`, which takes none; offered to the model on neither."""
    native = tools.Tools("acme", "n", "alice", "answer", include_per_item=asked)
    carried = {} if asked is None else {per_item_scope.FIELD: asked}
    assert {
        k: v for k, v in native.forced("memory.get").items() if k == per_item_scope.FIELD
    } == carried
    assert per_item_scope.FIELD not in native.forced("help.search")
    for descriptor in native.descriptors(frozenset({"memory.get", "help.search"})):
        assert per_item_scope.FIELD not in json.dumps(descriptor)


async def test_an_answer_asks_what_its_request_was_resolved_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ask's gate bound its scope; the chat route, outside the op endpoint, bound none."""
    asked: list[per_item_scope.Sent] = []

    class Built(Exception):
        """Stops the answer once its tools are built."""

    def built(*_a: Any, include_per_item: per_item_scope.Sent, **_k: Any) -> tools.Tools:
        asked.append(include_per_item)
        raise Built

    monkeypatch.setattr(agent, "Tools", built)
    monkeypatch.setattr(
        service, "current_definition", lambda: service.Definition("fake", "claude-haiku-4-5")
    )

    async def answer() -> None:
        history = [{"role": "user", "content": "our deployment policy"}]
        run = agent.run(
            "acme",
            "n",
            "t",
            "viewer",
            history,
            agent.State(),
            reader_digest="r",
            check=passing_check,
        )
        with pytest.raises(Built):
            await anext(run)

    facts = RequestFacts(op="assistant.ask", transport="http")
    for sent in ASKED:
        with per_item_scope.bound(resolve(CensusClass.READ, sent, facts)):
            await answer()
    await answer()
    assert asked == [*ASKED, None]


class _KeyedRead(PerItemInput):
    """`memory.get`'s input as the probe reads it: a key, and the field."""

    org: str = ""
    namespace: str = ""
    agent: str = "-"
    memory_key: str = ""


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[per_item_scope.PerItemScope]:
    """The server's own MCP endpoint, as the answer's calls reach it: `memory.get`, a read
    that takes `include_per_item`, and `help.search`, an op with no census class that takes
    none, each keeping the per-item scope its call ran under."""
    probe = serve_probe(monkeypatch)
    answer_token = replace(
        probe["tokens"]["alice"], consumer="loom-assistant", token_id="assistant-answer-scope"
    )
    seen: list[per_item_scope.PerItemScope] = []

    async def handler(_inp: Any) -> _Out:
        seen.append(per_item_scope.current())
        return _Out()

    def op(name: str, **changed: Any) -> Operation:
        return replace(
            mcp_call.TOOLS_BY_NAME["loom_test_refusal_probe"],
            name=name,
            handler=handler,
            idempotent=True,
            required_role=Role.VIEWER,
            **changed,
        )

    async def readable(*_a: Any) -> tuple[bool, bool]:
        return True, False

    async def unscreened(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setitem(
        mcp_call.TOOLS_BY_NAME, "loom_memory_get", op("memory.get", input_model=_KeyedRead)
    )
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, "loom_help_search", op("help.search"))
    monkeypatch.setattr(settings, "mcp_auth_mode", "required")
    monkeypatch.setattr("server.auth.jwt.authenticate_token", AsyncMock(return_value=answer_token))
    monkeypatch.setattr("server.transport.mcp_auth._may_read", readable)
    monkeypatch.setattr(mcp, "_screen_tool_call", unscreened)
    app = FastAPI()
    mcp.attach(app)
    monkeypatch.setattr(tools, "_app", app)
    return seen


def test_each_call_of_an_answer_reads_as_the_answer_asked(
    served: list[per_item_scope.PerItemScope],
) -> None:
    async def calls() -> None:
        for asked in ASKED:
            native = tools.Tools("acme", "n", "alice", "answer-scope", include_per_item=asked)
            record = await tool_call(
                native, "loom_memory_get", {"memory_key": "k"}, origin="model_tool"
            )
            assert record.outcome == "ok", record

    asyncio.run(calls())
    assert [(s.items, s.rows, s.requested) for s in served] == [
        (Items.ADMITTED, Rows.ADMITTED, None),
        (Items.NONE, Rows.NONE, False),
        (Items.NONE, Rows.OWN, "own"),
        (Items.ADMITTED, Rows.ADMITTED, True),
    ]


def test_a_call_of_an_op_that_takes_no_field_reads_as_one_that_asked_nothing(
    served: list[per_item_scope.PerItemScope],
) -> None:
    """`help.search` takes no `include_per_item`, so the answer's value does not reach it:
    on every URL it reads as an unclassified op that was sent none."""
    assert OPERATIONS_BY_NAME["help.search"].census_class is None

    async def calls() -> None:
        for asked in ASKED:
            native = tools.Tools("acme", "n", "alice", "answer-scope", include_per_item=asked)
            record = await tool_call(
                native, "loom_help_search", {"query": "retention"}, origin="model_tool"
            )
            assert record.outcome == "ok", record

    asyncio.run(calls())
    assert [(s.items, s.rows, s.counts, s.requested) for s in served] == [
        (Items.ADMITTED, Rows.ADMITTED, False, None)
    ] * len(ASKED)


@pytest.mark.parametrize("toolset", ["core", "assistant"])
def test_a_tool_call_keeps_its_own_field_whatever_the_url_names(
    toolset: str, served: list[per_item_scope.PerItemScope]
) -> None:
    """The URL's value is the primer's alone: a call that sends no field reads as one that
    asked nothing, on the assistant's connection too."""

    async def call() -> dict[str, Any]:
        transport = httpx.ASGITransport(app=tools._app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            response = await client.post(
                f"/mcp?toolset={toolset}&include_per_item=false",
                headers={"Authorization": "Bearer alice", "Accept": "application/json"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "loom_memory_get",
                        "arguments": {"org": "acme", "namespace": "n", "memory_key": "k"},
                    },
                },
            )
        return response.json()

    answer = asyncio.run(call())
    assert not answer["result"]["isError"], answer
    assert [(s.items, s.rows, s.requested) for s in served] == [
        (Items.ADMITTED, Rows.ADMITTED, None)
    ]


# A mirrored copy's item, which the catalogue lists only under a scope that serves per-item
# items.
MIRRORED_ITEM = "launch-plans"


@pytest.fixture
def catalogued(monkeypatch: pytest.MonkeyPatch) -> list[per_item_scope.PerItemScope]:
    """The server's own op endpoint, as the answer's catalogue read reaches it:
    `knowledge.catalog` answers one source, listing its mirrored item only where the
    request's scope serves per-item items, and keeps the scope each read ran under."""
    from server.transport import http as http_mod

    serve_probe(monkeypatch)
    seen: list[per_item_scope.PerItemScope] = []

    async def handler(_inp: Any) -> KnowledgeCatalogOutput:
        scope = per_item_scope.current()
        seen.append(scope)
        item = CatalogItem(key="channel:c1", name=MIRRORED_ITEM, visibility="full")
        card = CatalogCard(
            name="chat",
            namespace="n",
            kind="chat",
            engine="native",
            owner="namespace",
            state="current",
            items=[item] if scope.items is Items.ADMITTED else [],
        )
        return KnowledgeCatalogOutput(sources=[card])

    op = replace(OPERATIONS_BY_NAME["knowledge.catalog"], handler=handler)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    app = FastAPI()
    app.include_router(http_mod.build_router())
    monkeypatch.setattr(tools, "_app", app)
    return seen


def test_a_corpus_answer_asked_false_lists_no_mirrored_item(
    catalogued: list[per_item_scope.PerItemScope],
) -> None:
    """Two answers of one reader, one asking nothing and one asking `false`: each reads the
    catalogue as it asked, and the second does not take the first's kept catalogue."""

    async def listed(asked: per_item_scope.Sent) -> str:
        answer = tools.Tools("acme", "n", "alice", "answer", include_per_item=asked)
        read = await catalogue.read(answer, ["n"], reader_digest="r", mirrored=True)
        assert catalogue.corpus_of(read) and not read.failed, read
        return corpus_context.render_catalogue(
            read.cards, 10_000, more=read.more, nonce_of=lambda _text: "n0"
        )

    unasked, refused = asyncio.run(listed(None)), asyncio.run(listed(False))
    assert MIRRORED_ITEM in unasked and MIRRORED_ITEM not in refused
    assert [(s.items, s.requested) for s in catalogued] == [
        (Items.ADMITTED, None),
        (Items.NONE, False),
    ]
