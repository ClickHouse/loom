"""What the core needs from a chat platform, in platform-neutral references."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal, Protocol

from loom_chat_app.renderer import ir

# The metadata type every post of the app carries. A chat source in Loom leaves a post so
# marked out of its copies, so this is the value Loom's chat source reads.
POST_TYPE: Final = "loom_answer"


@dataclass(frozen=True)
class MessageRef:
    conversation: str
    key: str


@dataclass(frozen=True)
class ThreadRef:
    conversation: str
    thread_key: str


@dataclass(frozen=True)
class Target:
    """Where a post goes: a thread, or with `thread_key` '' the top of the conversation."""

    conversation: str
    thread_key: str


@dataclass(frozen=True)
class Posted:
    conversation: str
    key: str
    kind: Literal["message", "file"] = "message"


@dataclass(frozen=True)
class FoundPost:
    """One answer post `find_post` found."""

    posted: Posted
    seq: str = ""  # "k/n" on a part of an answer posted as several messages


@dataclass(frozen=True)
class PlatformEvent:
    kind: Literal["mention", "direct", "follow_up", "edit", "deleted", "action", "stop", "other"]
    platform: str
    workspace: str
    conversation: str
    key: str
    # The thread root's key in a thread, the message's own key at the top of a channel,
    # and '' at the top of a direct conversation: the scope the app answers in order.
    thread_key: str
    requester: str
    posted_at: datetime
    from_bot: bool
    # "" for a plain message, "file" for one with a file, "broadcast_reply" for a thread
    # reply also sent to the conversation; any other value is a system message.
    subtype: str
    delivery_tag: str  # what `ack` needs

    @property
    def ref(self) -> MessageRef:
        return MessageRef(self.conversation, self.key)


@dataclass(frozen=True)
class Person:
    """A platform user as the core reads them."""

    user_id: str
    email: str
    email_verified: bool  # the platform confirmed the email is the person's
    is_bot: bool
    bot_id: str
    is_guest: bool
    deactivated: bool
    external: bool  # a member of another organisation
    display_name: str


@dataclass(frozen=True)
class ThreadMessage:
    ref: MessageRef
    author: str
    text: str
    from_bot: bool


class PlatformError(Exception):
    """A platform call failed; `retryable` says whether the same call can succeed later."""

    def __init__(self, code: str, *, retryable: bool) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class Adapter(Protocol):
    name: str

    def scopes_used(self) -> frozenset[str]: ...

    def events(self) -> AsyncIterator[PlatformEvent]:
        """The platform's events, for as long as the replica runs: the iterator never
        ends on its own. One that ends, or raises, ends the replica after a drain."""
        ...

    async def ack(self, event: PlatformEvent) -> None:
        """Tell the platform the event is stored; it stops redelivering it."""

    async def message(self, ref: MessageRef) -> ThreadMessage | None:
        """The message as it reads now; None once it was deleted."""

    async def person(self, user_id: str) -> Person:
        """The platform user; `PlatformError` when the lookup fails."""

    def render(self, doc: ir.Document) -> ir.Payload:
        """The platform payload of a document. Only `inventory.render` calls it, and seals
        what it returns."""

    async def post(
        self, target: Target, payload: ir.Rendered, *, metadata: Mapping[str, str]
    ) -> Posted:
        """Post an inventory payload, carrying `metadata` with the post. A payload whose
        entry the inventory lacks is refused."""

    async def find_post(self, target: Target, turn_id: str) -> list[FoundPost]:
        """The app's posts in the target's conversation whose metadata names this turn
        and the part "answer", in posting order; [] when there are none. A progress
        message, a note or a pointer never counts."""
