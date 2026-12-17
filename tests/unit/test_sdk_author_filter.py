"""A generic SDK call reads every agent's rows where the op's `agent` defaults to them.

`memory.search` reads `agent` as an author filter: an `Agent`'s own name there would answer
only the rows it wrote, while its `memory.search` helper and the server's default read them
all. `Agent.call`, and `agent.client` and `loom call` through it, send "*" there unless the
caller names an agent."""

from __future__ import annotations

from typing import Any

from loom import Agent
from loom.ops import OPS

from server.operations.registry import OPERATIONS_BY_NAME


class _Transport:
    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []

    async def post(self, op_path: str, payload: dict[str, Any], *args: Any, **kw: Any) -> Any:
        self.payloads.append(payload)
        return {"results": []}

    async def aclose(self) -> None:
        return None

    def token_claims(self) -> None:
        return None


async def test_a_generic_read_is_not_narrowed_to_the_callers_own_rows() -> None:
    agent = Agent("acme", "team", "reader-bot", base_url="http://x", api_key="k")
    sent = _Transport()
    agent.transport = sent  # type: ignore[assignment]
    await agent.call("memory.search", {"query": "on-call lead"})
    await agent.client.memory.ask({"query": "on-call lead"})
    await agent.call("memory.search", {"query": "q"}, agent_id="writer-bot")
    await agent.call("memory.search", {"query": "q", "agent": "writer-bot"})
    await agent.call("memory.set", {"memory_key": "k", "value": "v"})
    assert [p["agent"] for p in sent.payloads] == [
        "*",
        "*",
        "writer-bot",
        "writer-bot",
        "reader-bot",
    ]


def test_the_sdk_table_marks_every_op_whose_agent_defaults_to_every_agent() -> None:
    def defaults_to_every_agent(name: str) -> bool:
        model = OPERATIONS_BY_NAME[name].input_model
        field = model.model_fields.get("agent") if model else None
        return field is not None and not field.is_required() and field.default == "*"

    marked = {name for name, spec in OPS.items() if spec.every_agent}
    assert marked == {name for name in OPS if defaults_to_every_agent(name)}
    assert {"memory.search", "memory.ask"} <= marked and "memory.set" not in marked
