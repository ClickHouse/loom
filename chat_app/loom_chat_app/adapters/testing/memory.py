"""A chat platform held in memory: messages, people, posts with their payload and
metadata, acks and an event queue. Tests drive it through `emit`, `messages`, `people`,
`person_error` and `posts`."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from loom_chat_app import inventory
from loom_chat_app.adapters.base import (
    FoundPost,
    MessageRef,
    Person,
    PlatformError,
    PlatformEvent,
    Posted,
    Target,
    ThreadMessage,
)
from loom_chat_app.renderer import ir


def member(user_id: str, **changes: Any) -> Person:
    """A person of the workspace with a verified email, with `changes` applied."""
    person = Person(user_id, f"{user_id}@example.com", True, False, "", False, False, False, "")
    return dataclasses.replace(person, **changes)


def render(doc: ir.Document) -> ir.Payload:
    """The document as plain text, one line per node with text: how the test platforms
    render."""
    text = "\n".join(node.text for node in doc.nodes if node.text)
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
    # A person not listed is a `member` of the workspace.
    people: dict[str, Person] = field(default_factory=dict)
    person_error: PlatformError | None = None  # raised by every person lookup when set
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

    async def person(self, user_id: str) -> Person:
        if self.person_error is not None:
            raise self.person_error
        return self.people.get(user_id) or member(user_id)

    def render(self, doc: ir.Document) -> ir.Payload:
        return render(doc)

    async def post(
        self, target: Target, payload: ir.Rendered, *, metadata: Mapping[str, str]
    ) -> Posted:
        if not isinstance(payload, ir.Rendered) or payload.entry not in inventory.ids():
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
