"""The scripted-answer harness: one assistant answer on the chat route of the server itself,
in this process (`_in_process`), over the suite's stores, with a scripted model in place of
the provider (`tests/unit/_assistant_script.py`'s `ScriptedModel`).

The offline provider calls no tool, so an answer that asks it reads nothing: a case that
says an answer cites what it read, or that a read left something out, needs the model to
make the calls. Here each call the script makes goes through the answer's own in-process
`/mcp?toolset=assistant` gate under the answer token the route mints from the asker's, so
what the answer reads, and what it is refused, is the server's own. A case asserts on the
tool results the model was sent (`ScriptedAnswer.results`) and on the events the client
read (`ScriptedAnswer.checked`, `ScriptedAnswer.wire`).

In this process, not an owned child, so a case's stand-ins (fleet marks, stored settings)
hold for the answer's reads as they do for its seeding."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tests.integration import _in_process
from tests.unit._assistant_script import ScriptedModel, Turn

ROUTE = "/v1/assistant/chat/completions"


@dataclass
class ScriptedAnswer:
    """One answer: the model that played its script and the events the client read."""

    model: ScriptedModel
    events: list[Any]

    @property
    def checked(self) -> dict[str, Any]:
        """The answer's `loom.citations` event: its checked citations, support, searches,
        coverage, steps and `decision_history`."""
        return next(
            e for e in self.events if isinstance(e, dict) and e.get("object") == "loom.citations"
        )

    @property
    def text(self) -> str:
        """The answer's text as it streamed."""
        return "".join(
            choice.get("delta", {}).get("content") or ""
            for e in self.events
            if isinstance(e, dict) and e.get("object") == "chat.completion.chunk"
            for choice in e.get("choices", ())
        )

    def results(self, tool: str) -> list[Any]:
        """The result of each call of `tool` the model was sent, in call order, as its
        last request held them."""
        messages = self.model.requests[-1] if self.model.requests else []
        named = {
            call["id"]: call["function"]["name"]
            for m in messages
            if m.get("role") == "assistant"
            for call in m.get("tool_calls") or ()
        }
        return [
            json.loads(m["content"])
            for m in messages
            if m.get("role") == "tool" and named.get(m.get("tool_call_id")) == tool
        ]

    @property
    def wire(self) -> str:
        """Everything the answer showed anyone: the events the client read and every
        message the model was sent, as one JSON text."""
        return json.dumps([self.events, self.model.requests], ensure_ascii=False)


def answering(monkeypatch: pytest.MonkeyPatch) -> Callable[[Any], None]:
    """What turns the assistant's chat route on for an app: its provider the offline one
    that `run_case` replaces and a spend gate that admits every answer, then the route's
    `attach`, which points the answer's tool calls at that app (`tools.set_app`). The app
    the route sends tool calls to is put back at teardown, so no later answer calls this
    one once its stores are closed."""
    from server.assistant.app import routes, runtime, tools
    from server.settings import settings

    for name, value in {
        "assistant_enabled": True,
        "assistant_provider": "fake",
        "assistant_model": "",
        "assistant_price_model": "",
    }.items():
        monkeypatch.setattr(settings, name, value)

    async def affordable(*_: Any) -> None:
        return None

    monkeypatch.setattr(runtime, "_afford", affordable)
    monkeypatch.setattr(tools, "_app", None)
    return routes.attach


@contextlib.asynccontextmanager
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """A client of the server in this process (`_in_process.application`) with the
    assistant's chat route on (`answering`)."""
    attach = answering(monkeypatch)
    async with _in_process.application(monkeypatch) as app:
        attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url=_in_process.BASE_URL, timeout=120
        ) as client:
            yield client


async def run_case(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    token: str,
    home: str,
    turns: Sequence[Turn | str],
    *,
    question: str,
    namespaces: Sequence[str] | None = None,
    headers: Mapping[str, str] | None = None,
) -> ScriptedAnswer:
    """Ask `question` on the chat route of `served`'s server as `token`'s caller, home
    `home`, reading `namespaces` besides it (its default answer set when None), with
    `headers` added, streamed; the model plays `turns`."""
    from server.llm import agent as model

    scripted = ScriptedModel(turns)
    monkeypatch.setattr(model, "model_for", lambda *_: scripted)
    loom: dict[str, Any] = {} if namespaces is None else {"namespaces": list(namespaces)}
    response = await client.post(
        ROUTE,
        json={
            "messages": [{"role": "user", "content": question}],
            "stream": True,
            "loom": loom,
        },
        headers={"Authorization": f"Bearer {token}", "X-Loom-Namespace": home, **(headers or {})},
    )
    assert response.status_code == 200, response.text[:500]
    events = [
        data if data == "[DONE]" else json.loads(data)
        for line in response.text.splitlines()
        if (data := line.removeprefix("data: ").strip()) and line.startswith("data: ")
    ]
    return ScriptedAnswer(scripted, events)


__all__ = ["ROUTE", "ScriptedAnswer", "Turn", "answering", "run_case", "served"]
