"""One assistant answer played offline: a model whose turns are listed (`ScriptedModel`),
and `run_answer`, which streams an answer through the runtime as the chat route does and
returns the events its client reads. A turn can replay a provider stream with citations
through the route's own parser, against the search results the answer's request sent.
`citations_of` checks a text's citations as the answer's check does, and `passing_check`
is the check of a test that runs `agent.run` itself."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from server.assistant.api.models import AssistantCitation
from server.assistant.app import evidence, runtime, tools
from server.assistant.domain.answer_set import AnswerSet
from server.core.errors import LoomServerError
from server.llm import agent as model
from server.llm import agent_http
from server.settings import settings
from tests.unit.clock_fake import ManualClock, idle_time

# What a tool call answers: its structured result, or the response the transport sends.
ToolAnswer = Callable[[str, dict[str, Any]], "dict[str, Any] | Response"]


@dataclass
class Turn:
    """One model turn: answer text, or tool calls as `(tool, arguments)` after any text, or
    `frames`, a provider stream with citations, after `stall` seconds; `raise_` is raised
    before anything streams."""

    text: str = ""
    calls: Sequence[tuple[str, Mapping[str, Any]]] = ()
    raise_: BaseException | None = None
    usage: model.Usage = field(default_factory=lambda: model.Usage(100, 10))
    stall: float = 0.0
    frames: Sequence[Mapping[str, Any]] = ()


class ScriptedModel:
    """A `server.llm.agent.AgentModel` that plays its turns in order, one per request."""

    def __init__(self, turns: Sequence[Turn | str]) -> None:
        self.turns = [Turn(text=t) if isinstance(t, str) else t for t in turns]
        self.requests: list[list[dict[str, Any]]] = []
        # The names of the tools each request offered.
        self.offered: list[list[str]] = []

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        turn: model.Turn,
    ) -> AsyncGenerator[str]:
        del max_tokens
        self.requests.append(messages)
        self.offered.append([t["function"]["name"] for t in tools])
        step = self.turns[len(self.requests) - 1]
        if step.stall:
            await asyncio.sleep(step.stall)
        if step.raise_ is not None:
            raise step.raise_
        if step.frames:
            # The route's parser, against the results the request's rendering sends.
            results: list[model.SearchResult] = []
            agent_http.anthropic_messages(messages, results)
            parser = agent_http.AnthropicStream(turn, results)
            turn.sent = True
            for frame in step.frames:
                if text := parser.feed(dict(frame)):
                    turn.text += text
                    yield text
            parser.finish()
            return
        turn.sent = turn.usage_complete = True
        turn.usage = step.usage
        if step.calls:
            turn.stop = "tool_calls"
            turn.calls = [
                model.ToolCall(f"call-{len(self.requests)}-{i}", name, json.dumps(dict(args)))
                for i, (name, args) in enumerate(step.calls)
            ]
            if step.text:
                turn.text = step.text
                yield step.text
            return
        turn.text, turn.stop = step.text, "stop"
        yield step.text


def citations_of(
    text: str,
    receipts: Sequence[tools.Receipt],
    spans: Sequence[model.CitationSpan] = (),
    *,
    require_quotes: bool = False,
) -> list[AssistantCitation]:
    """`text`'s citations as the answer's check marks them against `receipts` and the
    provider citation `spans`."""
    pairs = evidence._verified(
        text, list(receipts), spans, require_quotes=require_quotes, run_id="test"
    )
    return [cited for cited, _ in pairs]


async def passing_check(_text: str) -> evidence.Checked:
    """A check every text passes."""
    return evidence.Checked(citations=[], failures=[], unknown_names=[], receipts=())


def _no_results(_name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
    return {"results": []}


def _mcp(answer: ToolAnswer) -> Starlette:
    """The MCP endpoint an answer's tool calls reach (`tools.Tools._request`), answering
    each call with `answer`."""

    async def call(request: Request) -> Response:
        body = await request.json()
        params = body["params"]
        got = answer(params["name"], params["arguments"])
        if isinstance(got, Response):
            return got
        result = {"content": [], "structuredContent": got}
        return JSONResponse({"jsonrpc": "2.0", "id": body["id"], "result": result})

    return Starlette(routes=[Route("/mcp", call, methods=["POST"])])


def _event(chunk: bytes) -> Any:
    data = chunk.decode().removeprefix("data: ").strip()
    return data if data == "[DONE]" else json.loads(data)


def run_answer(
    monkeypatch: pytest.MonkeyPatch,
    question: str,
    *,
    turns: Sequence[Turn | str],
    tools_answer: ToolAnswer = _no_results,
    progress: bool = False,
    clock: ManualClock | None = None,
    search_results: bool = False,
    answer_set: AnswerSet | None = None,
    live: bool | None = None,
    offers_live: bool = False,
    scripted: list[ScriptedModel] | None = None,
    citation_retry: bool = True,
    require_quotes: bool = False,
    **overrides: Any,
) -> tuple[runtime.Answer, list[Any]]:
    """Stream one answer to `question` through the runtime: the model plays `turns`, each
    tool call is answered by `tools_answer` behind the MCP transport's own bounds, and
    `overrides` are settings. The spend gate admits every call. With `progress`, the
    stream sends its steps as the streamed chat route does. With `clock`, the answer's
    loop runs on it (`idle_time`): a turn's stall and the answer's deadline move that
    clock alone. With `search_results`, the scripted route sends document reads as search
    results, as a route of `SEARCH_RESULT_PROVIDERS` does. With `answer_set`, the answer
    reads that set, its home namespace first; else `acme-handbook` alone. `live` is the
    request's `live` option, and the answer offers `live.query` when `offers_live`.
    `citation_retry` and `require_quotes` are the request's citation options. With
    `scripted`, the model is appended to it. Returns the answer and the events a client
    reads, decoded, a failure ending them as the route's error event."""
    for name, value in {
        "assistant_enabled": True,
        "assistant_provider": "fake",
        "assistant_model": "",
        "assistant_price_model": "",
        "assistant_max_context_bytes": 200_000,
        "assistant_max_tokens": 1_000_000,
        **overrides,
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _: True)
    if search_results:
        providers = frozenset({settings.assistant_provider})
        monkeypatch.setattr(model, "SEARCH_RESULT_PROVIDERS", providers)

    async def affordable(*_: Any) -> None:
        return None

    played = ScriptedModel(turns)
    if scripted is not None:
        scripted.append(played)
    monkeypatch.setattr(runtime, "_afford", affordable)
    monkeypatch.setattr(model, "model_for", lambda *_: played)
    monkeypatch.setattr(tools, "_app", _mcp(tools_answer))

    async def answer() -> tuple[runtime.Answer, list[Any]]:
        answered = runtime.Answer()
        home = answer_set.home if answer_set else "acme-handbook"
        ticket = runtime.Ticket(
            "acme",
            home,
            "answer-token",
            1,
            "viewer",
            answer_set=answer_set,
            live=live,
            offers_live=offers_live,
            citation_retry=citation_retry,
            require_quotes=require_quotes,
        )
        events: list[Any] = []
        loop = asyncio.get_running_loop()
        with idle_time(loop, clock) if clock else contextlib.nullcontext():
            try:
                async for chunk in runtime.stream(
                    ticket, [{"role": "user", "content": question}], answered, progress=progress
                ):
                    events.append(_event(chunk))
            except LoomServerError as e:
                events.append(_event(runtime.error_event(e)))
        return answered, events

    return asyncio.run(answer())
