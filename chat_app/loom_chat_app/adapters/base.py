"""What the core needs from a chat platform, in platform-neutral references."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import ClassVar, Final, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from loom_chat_app.renderer import ir
from loom_chat_app.renderer.split import Limits

# The metadata type every post of the app carries. A chat source in Loom leaves a post so
# marked out of its copies, so this is the value Loom's chat source reads.
POST_TYPE: Final = "loom_answer"

# What a post is to its turn, in the metadata every post carries: `consent`, `renewal`
# and `connect` are the lines sent to the asker alone after a direct-message answer
# (`private_lines`).
Part = Literal[
    "answer", "progress", "stopped", "note", "chart", "pointer", "consent", "renewal", "connect"
]

# A one-to-one conversation with the app, one with several people and the app, a channel
# anyone in the workspace may join, or one only its members see.
ConversationKind = Literal["direct", "group_direct", "public", "private"]
# The platform's session status of a thread: working on an answer, or not.
SessionState = Literal["processing", "idle"]
# The most messages `Adapter.thread` reads of one thread, its oldest first.
THREAD_MAX: Final = 2000
# The events that start no turn and are never stored: a person opened the app's Home, or
# started a new conversation with the app in the platform's agent view.
HOME_EVENTS: Final = frozenset({"home_opened", "conversation_started"})
# The most suggested prompts a conversation shows.
PROMPTS_MAX: Final = 4


@dataclass(frozen=True)
class MessageRef:
    conversation: str
    key: str


@dataclass(frozen=True)
class ThreadRef:
    conversation: str
    thread_key: str


@dataclass(frozen=True)
class ConversationRef:
    workspace: str
    conversation: str


@dataclass(frozen=True)
class ConversationInfo:
    """A conversation as the admission check reads it."""

    kind: ConversationKind
    # Shared with, or pending to, another organisation; for a direct conversation, one
    # with a person of another organisation.
    external: bool


@dataclass(frozen=True)
class Target:
    """Where a post goes: a thread, with `thread_key` '' the top of the conversation, or
    with `dm_user` alone a person's direct conversation with the app (`dm`)."""

    conversation: str
    thread_key: str
    dm_user: str = ""

    @classmethod
    def dm(cls, user_id: str) -> Target:
        """The direct conversation of `user_id` with the app, named by the person alone:
        the platform answers a post there with the conversation (`Posted.conversation`),
        and nothing else names it."""
        return cls("", "", user_id)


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


class Prompt(BaseModel):
    """A suggested prompt of a new conversation: the title its button shows, and the
    message a click sends. The config's `ui.suggested_prompts` holds these."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str = Field(min_length=1, max_length=40)
    message: str = Field(min_length=1, max_length=300)


@dataclass(frozen=True)
class PlatformEvent:
    # A person opening the app's Home (kind "home_opened") is `requester`, with no
    # conversation; a new conversation in the agent view ("conversation_started") names
    # its conversation, its thread in `thread_key`, and who started it in `requester`.
    kind: Literal[
        "mention",
        "direct",
        "follow_up",
        "edit",
        "deleted",
        "action",
        "stop",
        "dialog_submit",
        "home_opened",
        "conversation_started",
        "other",
    ]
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
    bot_id: str = ""  # the posting bot's id when `from_bot`
    # A button click (kind "action"): the neutral action it asks for, such as "stop", and
    # the value the button carries. `requester` is who clicked and `key` the message the
    # button is on. A platform stop (kind "stop") names its thread in `thread_key`.
    action: str = ""
    value: str = ""
    # What a click hands `Adapter.open_dialog` to open a dialog for the clicker, briefly.
    trigger: str = ""
    # A dialog sent (kind "dialog_submit"): its entry in `action`, what its fields hold
    # by name, a field left empty left out, and the `private` its dialog carried.
    # `requester` is who sent it.
    values: Mapping[str, str] = field(default_factory=dict)
    private: str = ""
    # An edit (kind "edit"), which an adapter delivers only from a direct conversation
    # with the app: whether it added a mention of the app the message lacked. `key` and
    # `posted_at` are the edited message's own.
    mention_added: bool = False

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
    workspace: str = ""  # the workspace the person belongs to, when the platform says
    # The organisation of several workspaces the person belongs to, when the platform
    # groups workspaces into one.
    organisation: str = ""


@dataclass(frozen=True)
class ThreadMessage:
    """A message as the core reads it, in the one plain rendering every adapter writes
    with `threads`' helpers: conversation references, mentions and links as text, the
    app's own mention removed, attachments as lines, and for the app's answers the
    sources as their titles."""

    ref: MessageRef
    author: str  # the author's platform user id; a bot's id for a bot without a user
    text: str
    from_bot: bool  # posted by any bot or app, the app itself included
    author_name: str  # a display name, a bot's name, or "": a label, never identity
    is_self: bool  # posted by the app
    files: tuple[str, ...]  # the names of its attachments
    meta_part: str  # the `part` of the app's post metadata; "" on any other message
    sent_at: datetime


# The code of a directory read past the most people the adapter reads: unlike another
# failure, it fails the same way until the workspace shrinks.
TOO_MANY_PEOPLE: Final = "too_many_people"


class PlatformError(Exception):
    """A platform call failed; `retryable` says whether the same call can succeed later."""

    def __init__(self, code: str, *, retryable: bool) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class PlatformRateLimited(PlatformError):
    """The platform refused the call for now: asking again before `retry_after_s` is
    refused too."""

    def __init__(self, retry_after_s: float) -> None:
        super().__init__("ratelimited", retryable=True)
        self.retry_after_s = retry_after_s


class Adapter(Protocol):
    """A chat platform. The signals' calls, `update`, `delete`, `mark`, `unmark`,
    `set_status` and the `post` of a progress message (metadata part `progress`), raise
    `PlatformRateLimited` on a rate limit at once, never waiting it out: the core decides
    how long a signal may wait."""

    name: str
    # The error codes of a clearing call (`unmark`, `delete`, `set_status` idle) meaning
    # it is already as wanted, and those meaning nothing is left to clear: the
    # conversation is gone or the app left it.
    SETTLED: ClassVar[frozenset[str]]
    GONE: ClassVar[frozenset[str]]
    # What one message of the platform takes: the splitter keeps every post within it.
    limits: Limits

    def scopes_used(self) -> frozenset[str]:
        """The platform permissions the adapter's calls and events need."""

    async def granted_scopes(self) -> frozenset[str]:
        """The permissions the platform granted the app's credential;
        `PlatformError` when the platform does not say."""

    def down_for(self) -> float:
        """Seconds the event connection has been down: since `events()` started, or
        since the last open connection closed. 0 while one is open, and before `events()`
        starts, so a replica that has not opened it yet is not down."""

    def events(self) -> AsyncIterator[PlatformEvent]:
        """The platform's events, for as long as the replica runs: the iterator never
        ends on its own. One that ends, or raises, ends the replica after a drain."""
        ...

    async def ack(self, event: PlatformEvent) -> None:
        """Tell the platform the event is stored; it stops redelivering it."""

    async def message(self, ref: MessageRef) -> ThreadMessage | None:
        """The message as it reads now; None once it was deleted."""

    async def thread(self, ref: ThreadRef, *, before: datetime, keep: int) -> list[ThreadMessage]:
        """The thread's messages, the app's own included, oldest first from its root, at
        most `THREAD_MAX`; once the thread is gone, those read before it went ([] when it
        was gone from the first read). Of the others' messages, only the newest `keep`
        with text sent before `before` need their text and author's name: an adapter may
        leave both "" on the rest rather than look up the names they show."""

    async def count_since(
        self, conversation: str, thread_key: str, after: datetime, *, limit: int
    ) -> tuple[int, bool]:
        """How many messages anyone but the app posted after `after`: in the thread
        `thread_key`, or at the top of the conversation when it is "". At most `limit`,
        and whether there were more, or more than the adapter reads."""

    async def permalink(self, ref: MessageRef, thread_key: str = "") -> str:
        """A link that opens the message, a reply in the thread `thread_key` when one is
        named."""

    async def person(self, user_id: str) -> Person:
        """The platform user; `PlatformError` when the lookup fails."""

    async def conversation(self, ref: ConversationRef) -> ConversationInfo:
        """The conversation's kind and whether it reaches another organisation;
        `PlatformError` when the lookup fails."""

    async def members(self, ref: ConversationRef) -> list[str]:
        """The user ids of the conversation's members; `PlatformError` when the lookup
        fails, or past the most members the adapter reads (`too_many_members`)."""

    async def everyone(self) -> list[Person]:
        """Every person of the workspace, as the platform's directory lists them;
        `PlatformError` when it cannot be read whole, `TOO_MANY_PEOPLE` past the most
        people the adapter reads."""

    def render(self, doc: ir.Document) -> ir.Payload:
        """The platform payload of a document. Only the inventory calls it, and seals what
        it returns."""

    async def plain_mentions(self, text: str) -> str:
        """`text` with the platform's mention syntax in the plain text a thread message
        reads as (`threads`): a person as their name, a broadcast or group as `@` and its
        handle, a conversation as `#name (id C1)`. The renderer escapes what is left, so
        no mention survives."""

    async def post(
        self, target: Target, payload: ir.Rendered, *, metadata: Mapping[str, str]
    ) -> Posted:
        """Post an inventory payload, carrying `metadata` with the post; a `Target.dm`
        post goes to the person's direct conversation with the app. A payload whose entry
        the inventory lacks is refused."""

    async def post_private(self, target: Target, user_id: str, payload: ir.Rendered) -> None:
        """Post an inventory payload that only `user_id` sees, in the target's
        conversation and thread. It carries no metadata and is not kept: a later read of
        the conversation never returns it."""

    async def update(self, posted: Posted, payload: ir.Rendered) -> None:
        """Show an inventory payload in place of a post's, keeping its metadata."""

    async def delete(self, posted: Posted) -> None:
        """Delete a post of the app, or a file it uploaded (`kind` "file")."""

    async def upload(self, png: bytes, *, title: str, alt: str) -> Posted:
        """Upload a PNG image the app drew, shared with no conversation, so it posts no
        message of its own: an `ir.Image` names it by the key `Posted` holds, with
        `conversation` "" and `kind` "file"."""

    async def open_dialog(self, trigger: str, dialog: ir.Dialog) -> None:
        """Open an inventory dialog for the person whose click handed over `trigger`;
        sending it comes back as a `dialog_submit` event."""

    async def is_workspace_admin(self, user_id: str) -> bool:
        """Whether the user administers or owns the workspace, read afresh at each call;
        `PlatformError` when the lookup fails."""

    async def mark(self, ref: MessageRef, mark: str) -> None:
        """Mark the message with the platform mark `mark`, such as a reaction; a mark
        the app already placed is kept."""

    async def unmark(self, ref: MessageRef, mark: str) -> None:
        """Remove the app's mark `mark` from the message."""

    def status_in(self, kind: ConversationKind) -> bool:
        """Whether the platform shows a session status in a conversation of this kind."""

    async def set_status(
        self, ref: ThreadRef, state: SessionState, *, title: str = "", initiator: str = ""
    ) -> None:
        """Set the thread's session status. `title` and `initiator`, the person who
        asked, apply when the call starts the session; '' sends neither."""

    async def find_post(self, target: Target, turn_id: str) -> list[FoundPost]:
        """The app's posts in the target's thread, or at the top of its conversation,
        whose metadata names this turn and the part "answer", in posting order; [] when
        there are none, and for a `Target.dm`, whose conversation nothing names. A
        progress message, a note or a pointer never counts."""

    async def publish_home(self, user_id: str, view: ir.Rendered) -> None:
        """Show an inventory payload of place `home` as the person's Home of the app. A
        view is no message: it carries no metadata, and replaces the Home shown before."""

    async def set_prompts(self, ref: ThreadRef, prompts: Sequence[Prompt]) -> None:
        """Offer `prompts`, at most `PROMPTS_MAX` as the config bounds them, in the new
        conversation's thread."""
