"""A chat platform held in memory: conversations and their members, messages and the
threads they reply in, people, posts with their payload and metadata, private posts,
marks, session statuses, Home views, suggested prompts, acks, an event queue, the scopes
the app uses and is granted, how long its connection has been down, uploaded files,
opened dialogs and the workspace's admins. Tests drive it through `emit`,
`conversations`, `members_of`, `messages`, `thread_of`, `people`, the `*_error` fields,
`fail`, `latency_s`, `scopes`, `granted`, `down_s`, `now`, `posts`, `updates`,
`deleted`, `marks`, `statuses`, `homes`, `prompts`, `calls`, `lookups`, `files`,
`dialogs` and `admins`. A person's direct conversation with the app is
`dm_conversation(user_id)`. Each post of the app is also a message, sent at `now()`,
which reads of the conversation return."""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import re
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, ClassVar, Final

from loom_chat_app import inventory
from loom_chat_app.adapters.base import (
    THREAD_MAX,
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
from loom_chat_app.renderer import ir
from loom_chat_app.renderer.split import Limits

_MENTION: Final = re.compile(r"<[@!]([^<>|]+)>")


def member(user_id: str, **changes: Any) -> Person:
    """A person of the workspace with a verified email, with `changes` applied."""
    person = Person(user_id, f"{user_id}@example.com", True, False, "", False, False, False, "")
    return dataclasses.replace(person, **changes)


# What one message takes: the first platform's limits, with tables shown as code.
LIMITS: Final = Limits(
    blocks_per_message=50,
    chars_per_block=3000,
    chars_per_message=12000,
    table_rows=20,
    table_cols=20,
    table_chars_per_message=10000,
    tables_per_message=0,
)


def _buttons(doc: ir.Document) -> list[ir.Button]:
    return [b for n in doc.nodes if isinstance(n, ir.Actions) for b in n.buttons]


def render(doc: ir.Document) -> ir.Payload:
    """The document as plain text, one line per block with text, its images by file, and
    its buttons beside, with the names in words and the confirmations of those that have
    them, by action: how the test platforms render."""
    text = "\n".join(t for n in doc.nodes if (t := ir.plain_blocks((n,))))
    body: dict[str, Any] = {"text": text}
    if images := [n.file for n in doc.nodes if isinstance(n, ir.Image)]:
        body["images"] = images
    if buttons := _buttons(doc):
        body["buttons"] = [[b.action, b.text, b.value] for b in buttons]
        if labels := {b.action: b.label for b in buttons if b.label}:
            body["labels"] = labels
        if confirms := {b.action: b.confirm for b in buttons if b.confirm is not None}:
            body["confirms"] = {a: dataclasses.asdict(c) for a, c in confirms.items()}
    return ir.Payload(body, text)


def plain_mentions(text: str) -> str:
    """The test platforms' mention syntax, `<@user>` and `<!broadcast>`, as `@` names."""
    return _MENTION.sub(lambda m: "@" + m.group(1), text)


def message(
    ref: MessageRef,
    author: str,
    text: str,
    sent_at: datetime,
    *,
    from_bot: bool = False,
    author_name: str = "",
    is_self: bool = False,
    meta_part: str = "",
) -> ThreadMessage:
    """A message as the test platforms keep it: its text already in the one rendering."""
    return ThreadMessage(ref, author, text, from_bot, author_name, is_self, (), meta_part, sent_at)


def kept_post(posted: Posted, payload: ir.Rendered, part: str, sent_at: datetime) -> ThreadMessage:
    """A post of the app as a later read of its conversation returns it."""
    ref = MessageRef(posted.conversation, posted.key)
    return message(ref, "app", payload.text, sent_at, from_bot=True, is_self=True, meta_part=part)


def in_thread(
    messages: Mapping[MessageRef, ThreadMessage],
    thread_of: Mapping[MessageRef, str],
    ref: ThreadRef,
) -> list[ThreadMessage]:
    """The thread's messages, oldest first: its root and the replies in it, at most
    `THREAD_MAX`."""
    return sorted(
        (
            m
            for m in messages.values()
            if m.ref.conversation == ref.conversation
            and ref.thread_key in (m.ref.key, thread_of.get(m.ref))
        ),
        key=lambda m: m.sent_at,
    )[:THREAD_MAX]


def since(
    messages: Mapping[MessageRef, ThreadMessage],
    thread_of: Mapping[MessageRef, str],
    conversation: str,
    thread_key: str,
    after: datetime,
    limit: int,
) -> tuple[int, bool]:
    """How many messages anyone but the app posted after `after`, in the thread
    `thread_key` or at the top of the conversation: at most `limit`, and whether there
    were more."""
    n = sum(
        1
        for m in messages.values()
        if m.ref.conversation == conversation
        and thread_of.get(m.ref, "") == thread_key
        and m.sent_at > after
        and not m.is_self
    )
    return min(n, limit), n > limit


def drop_file(files: list[MemoryFile], posted: Posted) -> list[MemoryFile]:
    """`files` without the uploaded file `posted`; `no_post` when none is it."""
    kept = [f for f in files if f.posted != posted]
    if len(kept) == len(files):
        raise PlatformError("no_post", retryable=False)
    return kept


DIRECT = ConversationInfo("direct", external=False)


def dm_conversation(user_id: str) -> str:
    """The conversation a `Target.dm` post to `user_id` lands in."""
    return f"dm-{user_id}"


def target_conversation(target: Target) -> str:
    return target.conversation or dm_conversation(target.dm_user)


@dataclass(frozen=True)
class MemoryFile:
    """A file the app uploaded: shared with no conversation, so no read returns it."""

    posted: Posted
    png: bytes
    title: str
    alt: str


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
    limits: Limits = LIMITS
    messages: dict[MessageRef, ThreadMessage] = field(default_factory=dict)
    # The thread each reply is in, by its root's key; a message not listed is in none.
    thread_of: dict[MessageRef, str] = field(default_factory=dict)
    now: Callable[[], datetime] = lambda: datetime.now(UTC)  # when a post is sent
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
    files: list[MemoryFile] = field(default_factory=list)  # uploaded, not deleted
    dialogs: list[tuple[str, ir.Dialog]] = field(default_factory=list)  # (trigger, dialog)
    admins: set[str] = field(default_factory=set)  # who administers or owns the workspace
    admin_error: PlatformError | None = None  # raised by every admin check when set
    marks: list[tuple[MessageRef, str]] = field(default_factory=list)  # placed, not removed
    statuses: list[tuple[ThreadRef, SessionState, str]] = field(default_factory=list)
    homes: list[tuple[str, ir.Rendered]] = field(default_factory=list)  # (user id, view)
    prompts: list[tuple[ThreadRef, tuple[Prompt, ...]]] = field(default_factory=list)
    status_kinds: frozenset[ConversationKind] = frozenset({"direct", "public", "private"})
    acks: list[PlatformEvent] = field(default_factory=list)
    lookups: Counter[str] = field(default_factory=Counter)  # person and conversation lookups
    # Each post, update, delete, mark, status, upload, dialog and admin check.
    calls: list[str] = field(default_factory=list)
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

    async def thread(self, ref: ThreadRef, *, before: datetime, keep: int) -> list[ThreadMessage]:
        self.lookups["thread"] += 1
        return in_thread(self.messages, self.thread_of, ref)

    async def count_since(
        self, conversation: str, thread_key: str, after: datetime, *, limit: int
    ) -> tuple[int, bool]:
        return since(self.messages, self.thread_of, conversation, thread_key, after, limit)

    async def permalink(self, ref: MessageRef, thread_key: str = "") -> str:
        link = f"https://chat.example.com/{ref.conversation}/{ref.key}"
        return f"{link}?thread={thread_key}" if thread_key else link

    def _keep(self, target: Target, posted: Posted, payload: ir.Rendered, part: str) -> None:
        ref = MessageRef(posted.conversation, posted.key)
        self.messages[ref] = kept_post(posted, payload, part, self.now())
        if target.thread_key:
            self.thread_of[ref] = target.thread_key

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

    async def plain_mentions(self, text: str) -> str:
        return plain_mentions(text)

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
        inventory.check_payload(payload)
        await self._call("post")
        posted = Posted(target_conversation(target), f"post-{next(self._keys)}")
        self.posts.append(MemoryPost(target, payload, dict(metadata), posted))
        self._keep(target, posted, payload, metadata.get("part", ""))
        return posted

    async def post_private(self, target: Target, user_id: str, payload: ir.Rendered) -> None:
        inventory.check_payload(payload)
        await self._call("post_private")
        posted = Posted(target.conversation, f"private-{next(self._keys)}")
        self.posts.append(MemoryPost(target, payload, {}, posted, private_to=user_id))

    async def update(self, posted: Posted, payload: ir.Rendered) -> None:
        inventory.check_payload(payload)
        await self._call("update")
        i = self._shown(posted)
        self.posts[i] = dataclasses.replace(self.posts[i], payload=payload)
        self.updates.append(self.posts[i])
        ref = MessageRef(posted.conversation, posted.key)
        self.messages[ref] = dataclasses.replace(self.messages[ref], text=payload.text)

    async def delete(self, posted: Posted) -> None:
        await self._call("delete")
        if posted.kind == "file":
            self.files = drop_file(self.files, posted)
        else:
            del self.posts[self._shown(posted)]
            self.messages.pop(MessageRef(posted.conversation, posted.key), None)
        self.deleted.append(posted)

    async def upload(self, png: bytes, *, title: str, alt: str) -> Posted:
        await self._call("upload")
        posted = Posted("", f"file-{next(self._keys)}", "file")
        self.files.append(MemoryFile(posted, png, title, alt))
        return posted

    async def open_dialog(self, trigger: str, dialog: ir.Dialog) -> None:
        inventory.check_dialog(dialog)
        await self._call("open_dialog")
        self.dialogs.append((trigger, dialog))

    async def is_workspace_admin(self, user_id: str) -> bool:
        await self._call("is_workspace_admin")
        if self.admin_error is not None:
            raise self.admin_error
        return user_id in self.admins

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

    async def publish_home(self, user_id: str, view: ir.Rendered) -> None:
        inventory.check_payload(view)
        if view.place != "home":
            raise ValueError("a Home view is an entry rendered for home")
        await self._call("publish_home")
        self.homes.append((user_id, view))

    async def set_prompts(self, ref: ThreadRef, prompts: Sequence[Prompt]) -> None:
        await self._call("set_prompts")
        self.prompts.append((ref, tuple(prompts)))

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
