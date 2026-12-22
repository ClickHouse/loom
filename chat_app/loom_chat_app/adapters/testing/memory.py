"""A chat platform held in memory: messages, posts with their payload and metadata, acks
and an event queue. Tests drive it through `emit`, `messages` and `posts`."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field

from loom_chat_app.adapters.base import (
    FoundPost,
    MessageRef,
    PlatformEvent,
    Posted,
    Target,
    ThreadMessage,
)
from loom_chat_app.renderer import ir


def plain_payload(doc: ir.Document) -> ir.Payload:
    """The document as plain text, one line per node: how the test platforms render."""
    text = "\n".join(node.text for node in doc.nodes)
    return ir.Payload({"text": text}, text)


@dataclass(frozen=True)
class MemoryPost:
    target: Target
    payload: ir.Rendered
    metadata: Mapping[str, str]
    posted: Posted

    @property
    def text(self) -> str:
        return self.payload.text


@dataclass
class MemoryPlatform:
    name: str = "testing"
    messages: dict[MessageRef, ThreadMessage] = field(default_factory=dict)
    posts: list[MemoryPost] = field(default_factory=list)
    acks: list[PlatformEvent] = field(default_factory=list)
    _queue: asyncio.Queue[PlatformEvent] = field(default_factory=asyncio.Queue)

    def scopes_used(self) -> frozenset[str]:
        return frozenset()

    def emit(self, event: PlatformEvent) -> None:
        self._queue.put_nowait(event)

    async def events(self) -> AsyncIterator[PlatformEvent]:
        while True:
            yield await self._queue.get()

    async def ack(self, event: PlatformEvent) -> None:
        self.acks.append(event)

    async def message(self, ref: MessageRef) -> ThreadMessage | None:
        return self.messages.get(ref)

    def render(self, doc: ir.Document) -> ir.Payload:
        return plain_payload(doc)

    async def post(
        self, target: Target, payload: ir.Rendered, *, metadata: Mapping[str, str]
    ) -> Posted:
        if not isinstance(payload, ir.Rendered):
            raise TypeError("post only inventory payloads")
        posted = Posted(target.conversation, f"post-{len(self.posts) + 1}")
        self.posts.append(MemoryPost(target, payload, dict(metadata), posted))
        return posted

    async def find_post(self, target: Target, turn_id: str) -> list[FoundPost]:
        return [
            FoundPost(p.posted, p.metadata.get("seq", ""))
            for p in self.posts
            if p.posted.conversation == target.conversation
            and p.metadata.get("turn_id") == turn_id
            and p.metadata.get("part") == "answer"
        ]
