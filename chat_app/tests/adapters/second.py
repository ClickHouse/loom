"""A second in-memory platform, unlike the first in every way the core must not rely on:
its own message keys, a 500-character text limit, a body of its own shape, post
metadata kept beside the posts rather than on them, error codes of its own, file ids of
its own and no session status anywhere. The core suite runs on both.

Tests drive it as they drive the first: `messages`, `thread_of`, `people`,
`person_error`, `conversations`, `members_of`, `members_error`, `now`, `posts`,
`updates`, `deleted`, `marks`, `statuses`, `homes`, `prompts`, `calls`, `fail`, `acks`,
`files`, `dialogs`, `admins` and `admin_error`. Its links name a message its own way.
Importing the module registers it under its name.
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import ClassVar

from loom_chat_app import adapters, inventory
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
    Prompt,
    SessionState,
    Target,
    ThreadMessage,
    ThreadRef,
)
from loom_chat_app.adapters.testing import (
    DIRECT,
    MemoryFile,
    MemoryPost,
    member,
    target_conversation,
)
from loom_chat_app.adapters.testing.memory import drop_file, in_thread, kept_post, since
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.renderer import ir
from loom_chat_app.renderer.split import Limits

NAME = "second"
TEXT_MAX = 500


# Small messages, and no table but as code.
LIMITS = Limits(
    blocks_per_message=10,
    chars_per_block=TEXT_MAX,
    chars_per_message=TEXT_MAX,
    table_rows=20,
    table_cols=10,
    table_chars_per_message=TEXT_MAX,
    tables_per_message=0,
)


def render(doc: ir.Document) -> ir.Payload:
    """The document's plain text as one paragraph, cut at the platform's limit, each image
    as an attachment, and each button as an action under it, with the confirmation of
    those that ask for one."""
    text = ir.plain(doc)
    kept = text[:TEXT_MAX]
    body: dict[str, object] = {"content": kept, "format": "plain"}
    if images := [{"file": n.file, "alt": n.alt} for n in doc.nodes if isinstance(n, ir.Image)]:
        body["attachments"] = images
    buttons = [b for n in doc.nodes if isinstance(n, ir.Actions) for b in n.buttons]
    if actions := {b.action: b.value for b in buttons}:
        body["actions"] = actions
    if confirm := {b.action: b.confirm for b in buttons if b.confirm is not None}:
        body["confirm"] = {a: dataclasses.asdict(c) for a, c in confirm.items()}
    return ir.Payload(body, kept, len(text) - len(kept))


def plain_mentions(text: str) -> str:
    """Its mention syntax, `{@user}`, as `@user`."""
    return re.sub(r"\{@([^{}]+)\}", r"@\1", text)


@dataclass
class SecondPlatform:
    SETTLED: ClassVar[frozenset[str]] = frozenset({"absent"})
    GONE: ClassVar[frozenset[str]] = frozenset({"closed"})
    name: str = NAME
    limits: Limits = LIMITS
    messages: dict[MessageRef, ThreadMessage] = field(default_factory=dict)
    thread_of: dict[MessageRef, str] = field(default_factory=dict)
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    people: dict[str, Person] = field(default_factory=dict)
    person_error: PlatformError | None = None
    conversations: dict[str, ConversationInfo] = field(default_factory=dict)
    members_of: dict[str, list[str]] = field(default_factory=dict)
    members_error: PlatformError | None = None
    posts: list[MemoryPost] = field(default_factory=list)  # what the test reads
    updates: list[MemoryPost] = field(default_factory=list)
    deleted: list[Posted] = field(default_factory=list)
    files: list[MemoryFile] = field(default_factory=list)
    dialogs: list[tuple[str, ir.Dialog]] = field(default_factory=list)
    admins: set[str] = field(default_factory=set)
    admin_error: PlatformError | None = None
    marks: list[tuple[MessageRef, str]] = field(default_factory=list)
    statuses: list[tuple[ThreadRef, SessionState, str]] = field(default_factory=list)
    homes: list[tuple[str, ir.Rendered]] = field(default_factory=list)
    prompts: list[tuple[ThreadRef, tuple[Prompt, ...]]] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    fail: dict[str, list[PlatformError]] = field(default_factory=dict)
    acks: list[PlatformEvent] = field(default_factory=list)
    # What the platform keeps: post metadata by post id, apart from the posts.
    _metadata: dict[str, tuple[str, Mapping[str, str]]] = field(default_factory=dict)
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))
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

    async def thread(self, ref: ThreadRef, *, before: datetime, keep: int) -> list[ThreadMessage]:
        return in_thread(self.messages, self.thread_of, ref)

    async def count_since(
        self, conversation: str, thread_key: str, after: datetime, *, limit: int
    ) -> tuple[int, bool]:
        return since(self.messages, self.thread_of, conversation, thread_key, after, limit)

    async def permalink(self, ref: MessageRef, thread_key: str = "") -> str:
        return f"second://{ref.conversation}/{thread_key or ref.key}#{ref.key}"

    async def person(self, user_id: str) -> Person:
        if self.person_error is not None:
            raise self.person_error
        return self.people.get(user_id) or member(user_id)

    async def conversation(self, ref: ConversationRef) -> ConversationInfo:
        return self.conversations.get(ref.conversation, DIRECT)

    async def members(self, ref: ConversationRef) -> list[str]:
        if self.members_error is not None:
            raise self.members_error
        return list(self.members_of.get(ref.conversation, ()))

    async def everyone(self) -> list[Person]:
        return list(self.people.values())

    def render(self, doc: ir.Document) -> ir.Payload:
        return render(doc)

    async def plain_mentions(self, text: str) -> str:
        return plain_mentions(text)

    async def post(
        self, target: Target, payload: ir.Rendered, *, metadata: Mapping[str, str]
    ) -> Posted:
        inventory.check_payload(payload)
        self._call("post")
        post_id = f"c-{next(self._ids)}"
        conversation = target_conversation(target)
        self._metadata[post_id] = (conversation, dict(metadata))
        posted = Posted(conversation, post_id)
        self.posts.append(MemoryPost(target, payload, dict(metadata), posted))
        ref = MessageRef(conversation, post_id)
        self.messages[ref] = kept_post(posted, payload, metadata.get("part", ""), self.now())
        if target.thread_key:
            self.thread_of[ref] = target.thread_key
        return posted

    async def post_private(self, target: Target, user_id: str, payload: ir.Rendered) -> None:
        inventory.check_payload(payload)
        self._call("post_private")
        posted = Posted(target.conversation, f"p-{next(self._ids)}")
        self.posts.append(MemoryPost(target, payload, {}, posted, private_to=user_id))

    def _call(self, method: str) -> None:
        self.calls.append(method)
        if self.fail.get(method):
            raise self.fail[method].pop(0)

    def _shown(self, posted: Posted) -> int:
        found = [i for i, post in enumerate(self.posts) if post.posted == posted]
        if not found:
            raise PlatformError("absent", retryable=False)
        return found[0]

    async def update(self, posted: Posted, payload: ir.Rendered) -> None:
        inventory.check_payload(payload)
        self._call("update")
        i = self._shown(posted)
        self.posts[i] = dataclasses.replace(self.posts[i], payload=payload)
        self.updates.append(self.posts[i])
        ref = MessageRef(posted.conversation, posted.key)
        self.messages[ref] = dataclasses.replace(self.messages[ref], text=payload.text)

    async def delete(self, posted: Posted) -> None:
        self._call("delete")
        if posted.kind == "file":
            try:
                self.files = drop_file(self.files, posted)
            except PlatformError:
                raise PlatformError("absent", retryable=False) from None
        else:
            del self.posts[self._shown(posted)]
            self._metadata.pop(posted.key, None)
            self.messages.pop(MessageRef(posted.conversation, posted.key), None)
        self.deleted.append(posted)

    async def upload(self, png: bytes, *, title: str, alt: str) -> Posted:
        self._call("upload")
        posted = Posted("", f"blob-{next(self._ids)}", "file")
        self.files.append(MemoryFile(posted, png, title, alt))
        return posted

    async def open_dialog(self, trigger: str, dialog: ir.Dialog) -> None:
        inventory.check_dialog(dialog)
        self._call("open_dialog")
        self.dialogs.append((trigger, dialog))

    async def is_workspace_admin(self, user_id: str) -> bool:
        self._call("is_workspace_admin")
        if self.admin_error is not None:
            raise self.admin_error
        return user_id in self.admins

    async def mark(self, ref: MessageRef, mark: str) -> None:
        self._call("mark")
        if (ref, mark) not in self.marks:
            self.marks.append((ref, mark))

    async def unmark(self, ref: MessageRef, mark: str) -> None:
        self._call("unmark")
        if (ref, mark) not in self.marks:
            raise PlatformError("absent", retryable=False)
        self.marks.remove((ref, mark))

    def status_in(self, kind: ConversationKind) -> bool:
        return False

    async def set_status(
        self, ref: ThreadRef, state: SessionState, *, title: str = "", initiator: str = ""
    ) -> None:
        self._call("set_status")
        self.statuses.append((ref, state, title))

    async def publish_home(self, user_id: str, view: ir.Rendered) -> None:
        inventory.check_payload(view)
        if view.place != "home":
            raise ValueError("a Home view is an entry rendered for home")
        self._call("publish_home")
        self.homes.append((user_id, view))

    async def set_prompts(self, ref: ThreadRef, prompts: Sequence[Prompt]) -> None:
        self._call("set_prompts")
        self.prompts.append((ref, tuple(prompts)))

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


adapters.register(NAME, factory, render, LIMITS)
