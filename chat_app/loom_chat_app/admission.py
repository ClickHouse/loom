"""Whether the app answers in a conversation, decided before any Loom call.

The app answers in a direct conversation with it and in a channel of its own
organisation. It refuses a direct conversation of several people, a conversation shared
with another organisation, and any conversation it could not look up: a failed lookup
never admits. A channel's members are read so a later step can tell whether a guest
would see the answer. What a lookup answered is kept for a while
(`CONVERSATION_TTL_S`, `GUEST_TTL_S`), so a turn's second pass repeats the checks with
no new call.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

from loom_chat_app.adapters.base import (
    Adapter,
    ConversationInfo,
    ConversationKind,
    ConversationRef,
    PlatformError,
)
from loom_chat_app.ttl_cache import TtlCache

CONVERSATION_TTL_S: Final = 600.0
# A person's guest flag changes far less often than a conversation's members.
GUEST_TTL_S: Final = 3600.0
CACHE_MAX: Final = 10_000


@dataclass(frozen=True)
class Refused:
    """The turn is refused: the asker reads `entry`, and it settles `failed` with
    `outcome` and `reason`."""

    entry: str
    outcome: str
    reason: str


@dataclass(frozen=True)
class ConversationFacts:
    ref: ConversationRef
    kind: ConversationKind
    external: bool
    has_guests: bool  # a member of the conversation is a guest of the workspace


@dataclass
class Caches:
    """What admission's lookups answered, per process."""

    conversations: TtlCache[ConversationRef, ConversationInfo] = field(
        default_factory=lambda: TtlCache(CONVERSATION_TTL_S, CACHE_MAX)
    )
    members: TtlCache[ConversationRef, tuple[str, ...]] = field(
        default_factory=lambda: TtlCache(CONVERSATION_TTL_S, CACHE_MAX)
    )
    guests: TtlCache[str, bool] = field(default_factory=lambda: TtlCache(GUEST_TTL_S, CACHE_MAX))


_LOOKUP_FAILED: Final = Refused("check_failed", "refused", "conversation_lookup")


async def admit(
    adapter: Adapter, ref: ConversationRef, *, caches: Caches
) -> ConversationFacts | Refused:
    """The conversation's facts, or the refusal of its first rule that fails:

    1. the conversation is looked up; a failed lookup refuses (`check_failed`);
    2. a direct conversation of several people refuses (`group_dm`);
    3. one shared with, or pending to, another organisation refuses
       (`shared_conversation`);
    4. a channel's members are read, and whether any is a guest; a failed lookup refuses
       as in rule 1. A direct conversation reads no members: its other party is the
       asker, whom the identity check reads."""
    info = caches.conversations.get(ref)
    if info is None:
        try:
            info = await adapter.conversation(ref)
        except PlatformError:
            return _LOOKUP_FAILED
        caches.conversations.put(ref, info)
    if info.kind == "group_direct":
        return Refused("group_dm", "refused", "group_dm")
    if info.external:
        return Refused("shared_conversation", "refused", "external")
    if info.kind == "direct":
        return ConversationFacts(ref, info.kind, external=False, has_guests=False)
    try:
        has_guests = await _has_guests(adapter, ref, caches)
    except PlatformError:
        return _LOOKUP_FAILED
    return ConversationFacts(ref, info.kind, external=False, has_guests=has_guests)


async def _has_guests(adapter: Adapter, ref: ConversationRef, caches: Caches) -> bool:
    """Whether a member of the conversation is a guest, reading each member's flag once
    an hour at most and stopping at the first guest."""
    members = caches.members.get(ref)
    if members is None:
        members = tuple(await adapter.members(ref))
        caches.members.put(ref, members)
    for user_id in members:
        guest = caches.guests.get(user_id)
        if guest is None:
            guest = (await adapter.person(user_id)).is_guest
            caches.guests.put(user_id, guest)
        if guest:
            return True
    return False
