"""A chat platform held in memory: conversations and their members, messages, people,
posts with their payload and metadata, private posts, marks, session statuses, acks, an
event queue, the scopes the app uses and is granted, and how long its connection has been
down. Tests drive it through `emit`, `conversations`, `members_of`, `messages`, `people`,
the `*_error` fields, `fail`, `latency_s`, `scopes`, `granted`, `down_s`, `posts`,
`updates`, `deleted`, `marks`, `statuses`, `calls` and `lookups`. A person's direct
conversation with the app is `dm_conversation(user_id)`."""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
from collections import Counter
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar

from loom_chat_app import inventory
from loom_chat_app.adapters.base import (
    ConversationInfo,
    ConversationKind,
    ConversationRef,
    FoundPost,
    MessageRef,
    Person,
    PlatformError,
    PlatformEvent,
    Posted,
    SessionState,
    Target,
    ThreadMessage,
    ThreadRef,
)
from loom_chat_app.renderer import ir


def member(user_id: str, **changes: Any) -> Person:
    """A person of the workspace with a verified email, with `changes` applied."""
    person = Person(user_id, f"{user_id}@example.com", True, False, "", False, False, False, "")
    return dataclasses.replace(person, **changes)


def render(doc: ir.Document) -> ir.Payload:
    """The document as plain text, one line per node with text, and its buttons beside:
    how the test platforms render."""
    text = "\n".join(n.text for n in doc.nodes if n.text and not isinstance(n, ir.Button))
    buttons = [[n.action, n.text, n.value] for n in doc.nodes if isinstance(n, ir.Button)]
    return ir.Payload({"text": text, "buttons": buttons} if buttons else {"text": text}, text)


def check_payload(payload: object) -> None:
    if not isinstance(payload, ir.Rendered) or payload.entry not in inventory.ids():
        raise TypeError("post only inventory payloads")


DIRECT = ConversationInfo("direct", external=False)


def dm_conversation(user_id: str) -> str:
    """The conversation a `Target.dm` post to `user_id` lands in."""
    return f"dm-{user_id}"


def target_conversation(target: Target) -> str:
    return target.conversation or dm_conversation(target.dm_user)


@dataclass(frozen=True)
class MemoryPost:
    target: Target
    payload: ir.Rendered
    metadata: Mapping[str, str]  # {} for a private post
    posted: Posted
    private_to: str = ""  # the one user who sees a private post

    @property
    def text(self) -> str:
        return self.payload.text


@dataclass
class MemoryPlatform:
    SETTLED: ClassVar[frozenset[str]] = frozenset({"no_post", "no_mark"})
    GONE: ClassVar[frozenset[str]] = frozenset({"conversation_gone"})
    name: str = "testing"
    messages: dict[MessageRef, ThreadMessage] = field(default_factory=dict)
    # A person not listed is a `member` of the workspace.
    people: dict[str, Person] = field(default_factory=dict)
    person_error: PlatformError | None = None  # raised by every person lookup when set
    # A conversation not listed is a direct conversation with the app.
    conversations: dict[str, ConversationInfo] = field(default_factory=dict)
    conversation_error: PlatformError | None = None
    # A conversation's member ids; one not listed has none.
    members_of: dict[str, list[str]] = field(default_factory=dict)
    members_error: PlatformError | None = None
    people_error: PlatformError | None = None  # raised by every directory read when set
    # What the platform shows: an update replaces a post's payload, a delete removes it.
    posts: list[MemoryPost] = field(default_factory=list)
    updates: list[MemoryPost] = field(default_factory=list)  # each update, as it read
    deleted: list[Posted] = field(default_factory=list)
    marks: list[tuple[MessageRef, str]] = field(default_factory=list)  # placed, not removed
    statuses: list[tuple[ThreadRef, SessionState, str]] = field(default_factory=list)
    status_kinds: frozenset[ConversationKind] = frozenset({"direct", "public", "private"})
    acks: list[PlatformEvent] = field(default_factory=list)
    lookups: Counter[str] = field(default_factory=Counter)  # person and conversation lookups
    calls: list[str] = field(default_factory=list)  # each post, update, delete, mark and status
    # The errors the next calls of a method raise, in order, and every call's wait.
    fail: dict[str, list[PlatformError]] = field(default_factory=dict)
    latency_s: float = 0.0
    _keys: itertools.count[int] = field(default_factory=lambda: itertools.count(1))
    scopes: frozenset[str] = frozenset()  # what the app uses
    granted: frozenset[str] = frozenset()
    down_s: float = 0.0  # what `down_for` answers
    _queue: asyncio.Queue[PlatformEvent] = field(default_factory=asyncio.Queue)

    def scopes_used(self) -> frozenset[str]:
        return self.scopes

    async def granted_scopes(self) -> frozenset[str]:
        return self.granted

    def down_for(self) -> float:
        return self.down_s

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
        self.lookups["person"] += 1
        if self.person_error is not None:
            raise self.person_error
        return self.people.get(user_id) or member(user_id)

    async def conversation(self, ref: ConversationRef) -> ConversationInfo:
        self.lookups["conversation"] += 1
        if self.conversation_error is not None:
            raise self.conversation_error
        return self.conversations.get(ref.conversation, DIRECT)

    async def members(self, ref: ConversationRef) -> list[str]:
        self.lookups["members"] += 1
        if self.members_error is not None:
            raise self.members_error
        return list(self.members_of.get(ref.conversation, ()))

    async def everyone(self) -> list[Person]:
        """The people `people` lists: one not listed is a `member` no directory names."""
        self.lookups["people"] += 1
        if self.people_error is not None:
            raise self.people_error
        return list(self.people.values())

    def render(self, doc: ir.Document) -> ir.Payload:
        return render(doc)

    async def _call(self, method: str) -> None:
        """One platform call: its wait, then the next error injected for it, if any."""
        self.calls.append(method)
        if self.latency_s:
            await asyncio.sleep(self.latency_s)
        if self.fail.get(method):
            raise self.fail[method].pop(0)

    def _shown(self, posted: Posted) -> int:
        for i, post in enumerate(self.posts):
            if post.posted == posted:
                return i
        raise PlatformError("no_post", retryable=False)

    async def post(
        self, target: Target, payload: ir.Rendered, *, metadata: Mapping[str, str]
    ) -> Posted:
        check_payload(payload)
        await self._call("post")
        posted = Posted(target_conversation(target), f"post-{next(self._keys)}")
        self.posts.append(MemoryPost(target, payload, dict(metadata), posted))
        return posted

    async def post_private(self, target: Target, user_id: str, payload: ir.Rendered) -> None:
        check_payload(payload)
        await self._call("post_private")
        posted = Posted(target.conversation, f"private-{next(self._keys)}")
        self.posts.append(MemoryPost(target, payload, {}, posted, private_to=user_id))

    async def update(self, posted: Posted, payload: ir.Rendered) -> None:
        check_payload(payload)
        await self._call("update")
        i = self._shown(posted)
        self.posts[i] = dataclasses.replace(self.posts[i], payload=payload)
        self.updates.append(self.posts[i])

    async def delete(self, posted: Posted) -> None:
        await self._call("delete")
        del self.posts[self._shown(posted)]
        self.deleted.append(posted)

    async def mark(self, ref: MessageRef, mark: str) -> None:
        await self._call("mark")
        if (ref, mark) not in self.marks:
            self.marks.append((ref, mark))

    async def unmark(self, ref: MessageRef, mark: str) -> None:
        await self._call("unmark")
        if (ref, mark) not in self.marks:
            raise PlatformError("no_mark", retryable=False)
        self.marks.remove((ref, mark))

    def status_in(self, kind: ConversationKind) -> bool:
        return kind in self.status_kinds

    async def set_status(
        self, ref: ThreadRef, state: SessionState, *, title: str = "", initiator: str = ""
    ) -> None:
        await self._call("set_status")
        self.statuses.append((ref, state, title))

    async def find_post(self, target: Target, turn_id: str) -> list[FoundPost]:
        if not target.conversation:  # a `Target.dm`: nothing names its conversation
            return []
        return [
            FoundPost(p.posted, p.metadata.get("seq", ""))
            for p in self.posts
            if p.posted.conversation == target.conversation
            and p.metadata.get("turn_id") == turn_id
            and p.metadata.get("part") == "answer"
        ]
