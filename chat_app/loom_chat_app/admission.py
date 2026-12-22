"""Whether the app answers in a conversation, decided before any Loom call.

The app answers in a direct conversation with it and in a channel of its own
organisation. It refuses a direct conversation of several people, a conversation shared
with another organisation, and any conversation it could not look up: a failed lookup
never admits. What a lookup answered is kept for `CONVERSATION_TTL_S`, so a turn's
second pass repeats the checks with no new call.
"""

from __future__ import annotations

from dataclasses import dataclass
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
CONVERSATION_CACHE_MAX: Final = 10_000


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


class ConversationCache(TtlCache[ConversationRef, ConversationInfo]):
    """What conversation lookups answered, per process, each for `CONVERSATION_TTL_S`; a
    failed lookup is never put."""

    def __init__(self) -> None:
        super().__init__(CONVERSATION_TTL_S, CONVERSATION_CACHE_MAX)


_LOOKUP_FAILED: Final = Refused("check_failed", "refused", "conversation_lookup")


async def lookup(
    adapter: Adapter, ref: ConversationRef, *, cache: ConversationCache
) -> ConversationInfo | None:
    """The conversation as the cache holds it, else as the platform answers it; None
    when the lookup failed."""
    info = cache.get(ref)
    if info is None:
        try:
            info = await adapter.conversation(ref)
        except PlatformError:
            return None
        cache.put(ref, info)
    return info


async def admit(
    adapter: Adapter, ref: ConversationRef, *, cache: ConversationCache
) -> ConversationFacts | Refused:
    """The conversation's facts, or the refusal of its first rule that fails:

    1. the conversation is looked up; a failed lookup refuses (`check_failed`);
    2. a direct conversation of several people refuses (`group_dm`);
    3. one shared with, or pending to, another organisation refuses
       (`shared_conversation`)."""
    info = await lookup(adapter, ref, cache=cache)
    if info is None:
        return _LOOKUP_FAILED
    if info.kind == "group_direct":
        return Refused("group_dm", "refused", "group_dm")
    if info.external:
        return Refused("shared_conversation", "refused", "external")
    return ConversationFacts(ref, info.kind)
