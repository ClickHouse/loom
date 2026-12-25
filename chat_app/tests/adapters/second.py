"""A second in-memory platform, unlike the first in every way the core must not rely on:
its own message keys, a 500-character text limit, a body of its own shape and post
metadata kept beside the posts rather than on them. The core suite runs on both.

Tests drive it as they drive the first: `messages`, `people`, `person_error`,
`conversations`, `members_of`, `posts`, `marks` and `acks`. Importing the module
registers it under its name.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field

from loom_chat_app import adapters, inventory
from loom_chat_app.adapters.base import (
    ConversationInfo,
    ConversationRef,
    FoundPost,
    MessageRef,
    Person,
    PlatformError,
    PlatformEvent,
    Posted,
    Target,
    ThreadMessage,
)
from loom_chat_app.adapters.testing import DIRECT, MemoryPost, member, target_conversation
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.renderer import ir

NAME = "second"
TEXT_MAX = 500


def render(doc: ir.Document) -> ir.Payload:
    """Every node with text as one paragraph, cut at the platform's limit."""
    text = "\n\n".join(node.text for node in doc.nodes if node.text)
    kept = text[:TEXT_MAX]
    return ir.Payload({"content": kept, "format": "plain"}, kept, len(text) - len(kept))


@dataclass
class SecondPlatform:
    name: str = NAME
    messages: dict[MessageRef, ThreadMessage] = field(default_factory=dict)
    people: dict[str, Person] = field(default_factory=dict)
    person_error: PlatformError | None = None
    conversations: dict[str, ConversationInfo] = field(default_factory=dict)
    members_of: dict[str, list[str]] = field(default_factory=dict)
    posts: list[MemoryPost] = field(default_factory=list)  # what the test reads
    marks: list[tuple[MessageRef, str]] = field(default_factory=list)
    acks: list[PlatformEvent] = field(default_factory=list)
    # What the platform keeps: post metadata by post id, apart from the posts.
    _metadata: dict[str, tuple[str, Mapping[str, str]]] = field(default_factory=dict)
    _queue: asyncio.Queue[PlatformEvent] = field(default_factory=asyncio.Queue)

    def scopes_used(self) -> frozenset[str]:
        return frozenset()

    async def granted_scopes(self) -> frozenset[str]:
        return frozenset()

    def down_for(self) -> float:
        return 0.0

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

    async def conversation(self, ref: ConversationRef) -> ConversationInfo:
        return self.conversations.get(ref.conversation, DIRECT)

    async def members(self, ref: ConversationRef) -> list[str]:
        return list(self.members_of.get(ref.conversation, ()))

    async def everyone(self) -> list[Person]:
        return list(self.people.values())

    def render(self, doc: ir.Document) -> ir.Payload:
        return render(doc)

    async def post(
        self, target: Target, payload: ir.Rendered, *, metadata: Mapping[str, str]
    ) -> Posted:
        if not isinstance(payload, ir.Rendered) or payload.entry not in inventory.ids():
            raise TypeError("post only inventory payloads")
        post_id = f"c-{len(self._metadata) + 1}"
        conversation = target_conversation(target)
        self._metadata[post_id] = (conversation, dict(metadata))
        posted = Posted(conversation, post_id)
        self.posts.append(MemoryPost(target, payload, dict(metadata), posted))
        return posted

    async def post_private(self, target: Target, user_id: str, payload: ir.Rendered) -> None:
        if not isinstance(payload, ir.Rendered) or payload.entry not in inventory.ids():
            raise TypeError("post only inventory payloads")
        posted = Posted(target.conversation, f"p-{len(self.posts) + 1}")
        self.posts.append(MemoryPost(target, payload, {}, posted, private_to=user_id))

    async def mark(self, ref: MessageRef, mark: str) -> None:
        self.marks.append((ref, mark))

    async def find_post(self, target: Target, turn_id: str) -> list[FoundPost]:
        if not target.conversation:
            return []
        return [
            FoundPost(Posted(conversation, post_id), meta.get("seq", ""))
            for post_id, (conversation, meta) in self._metadata.items()
            if conversation == target.conversation
            and meta.get("turn_id") == turn_id
            and meta.get("part") == "answer"
        ]


def factory(cfg: ChatAppConfig) -> SecondPlatform:
    return SecondPlatform()


adapters.register(NAME, factory, render)
