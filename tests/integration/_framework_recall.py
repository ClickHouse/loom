"""Record an SDK client's memory recall in an interpreter apart from the server.
The client receives the request on stdin and returns the keys and request marks as JSON.
Once a family receives a marked answer, it stops later automatic reads, so each text
gets its own family during automatic work.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from typing import Any

import httpx
from loom.per_item import FIELD, READ_HEADER
from loom.session_protection import SessionProtection

Hook = Callable[[httpx.Response], Awaitable[None]]


def crewai(asked: dict[str, Any], heard: Hook) -> list[str]:
    from loom import SyncAgent
    from loom.integrations.crewai import LoomCrewMemory

    found: list[str] = []
    for text in asked["texts"]:
        family = SessionProtection.create(base=asked["families"])
        with SyncAgent(
            asked["org"],
            asked["namespace"],
            "recaller",
            base_url=asked["base_url"],
            api_key=asked["token"],
            auto_run=False,
            automatic_per_item=asked["setting"],
            session_protection=family,
            declare_session_protection=True,
        ) as agent:
            agent.transport._client.event_hooks["response"].append(heard)
            memory = LoomCrewMemory(agent=agent, honour_abstain=False)
            with family.automatic() if asked["automatic"] else nullcontext():
                found.extend(match.record.id for match in memory.recall(text, limit=10))
    return found


async def autogen(asked: dict[str, Any], heard: Hook) -> list[str]:
    from autogen_core.model_context import BufferedChatCompletionContext
    from autogen_core.models import UserMessage
    from loom import Agent
    from loom.integrations.autogen import LoomMemory

    found: list[str] = []
    for text in asked["texts"]:
        async with Agent(
            asked["org"],
            asked["namespace"],
            "recaller",
            base_url=asked["base_url"],
            api_key=asked["token"],
            auto_run=False,
            automatic_per_item=asked["setting"],
            session_protection=SessionProtection.create(base=asked["families"]),
            declare_session_protection=True,
        ) as agent:
            agent.transport._client.event_hooks["response"].append(heard)
            memory = LoomMemory(agent, top_k=10, honour_abstain=False)
            context = BufferedChatCompletionContext(buffer_size=4)
            await context.add_message(UserMessage(content=text, source="user"))
            result = await memory.update_context(context)
            found += [str(m.metadata["memory_key"]) for m in result.memories.results]
    return found


def recall(framework: str, asked: dict[str, Any]) -> dict[str, Any]:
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

    if framework == "crewai":
        found = crewai(asked, heard)
    elif framework == "autogen":
        found = asyncio.run(autogen(asked, heard))
    else:
        raise ValueError(framework)
    return {"found": found, "sent": sent}


if __name__ == "__main__":
    print(json.dumps(recall(sys.argv[1], json.load(sys.stdin))))
