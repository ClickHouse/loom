"""AutoGen's memory recall over HTTP, run as a script by an interpreter whose path holds the
SDK's `autogen` extra and the standard library alone: `autogen-core` pins a `protobuf`
below the one the server's environment needs, so the two cannot share a path.
`test_sdk_per_item_recall.py` runs this file with `python -S -P` and the extra's private
target on `PYTHONPATH`, so no module comes from the server's environment. It imports
nothing of the test tooling.

It reads one request on stdin, a JSON object: `base_url`, `org`, `namespace`, `token`,
`setting` (the client's `automatic_per_item`), `headers` (sent with every request: the
suite's declaration of session protection, which nothing adds in this process) and
`texts`. For each text, `LoomMemory`'s `update_context` reads the memories that match it
as a user message, and the script prints one JSON object: `found`, the memory keys each
read served, and `sent`, each request the client sent with its op, its read mark, the
`include_per_item` it sent ("-" for none), and whether its answer is marked `mirrored` and
which fields it names in `ignored_args`."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

import httpx
from autogen_core.model_context import BufferedChatCompletionContext
from autogen_core.models import UserMessage
from loom import Agent
from loom.integrations.autogen import LoomMemory
from loom.per_item import FIELD, READ_HEADER


async def recall(asked: dict[str, Any]) -> dict[str, Any]:
    sent: list[dict[str, Any]] = []

    async def heard(response: httpx.Response) -> None:
        await response.aread()
        request, answer = response.request, response.json()
        sent.append(
            {
                "op": request.url.path.removeprefix("/v1/"),
                "read": request.headers.get(READ_HEADER),
                "per_item": json.loads(request.content).get(FIELD, "-"),
                "mirrored": answer.get("mirrored") is True,
                "ignored": answer.get("ignored_args") or [],
            }
        )

    found: list[str] = []
    async with Agent(
        asked["org"],
        asked["namespace"],
        "recaller",
        base_url=asked["base_url"],
        api_key=asked["token"],
        auto_run=False,
        automatic_per_item=asked["setting"],
    ) as agent:
        agent.transport._client.headers.update(asked["headers"])
        agent.transport._client.event_hooks["response"].append(heard)
        memory = LoomMemory(agent, top_k=10, honour_abstain=False)
        for text in asked["texts"]:
            context = BufferedChatCompletionContext(buffer_size=4)
            await context.add_message(UserMessage(content=text, source="user"))
            result = await memory.update_context(context)
            found += [str(m.metadata["memory_key"]) for m in result.memories.results]
    return {"found": found, "sent": sent}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(recall(json.load(sys.stdin)))))
