"""Whether a conversation passes admission, decided before any Loom call.

Admission passes a direct conversation with the app and a channel of its own
organisation, whose audience the runner then resolves (`audience.resolve`). It refuses a
direct conversation of several people, a conversation shared with another organisation,
and any conversation it could not look up: a failed lookup never admits, and is logged
with the platform's error code. What a lookup answered is kept for `CONVERSATION_TTL_S`,
so a turn's second pass repeats the checks with no new call.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from loom_chat_app import logs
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
    kind: ConversationKind
    # Whether a member of the channel is a guest of the workspace; then its answers go to
    # the asker alone. A direct conversation's other party is the asker, checked as a
    # person.
    has_guests: bool = False


class ConversationCache(TtlCache[ConversationRef, ConversationInfo]):
    """What conversation lookups answered, per process, each for `CONVERSATION_TTL_S`; a
    failed lookup is never put."""

    def __init__(self) -> None:
        super().__init__(CONVERSATION_TTL_S, CONVERSATION_CACHE_MAX)


# A conversation, or its members, the platform did not answer for.
LOOKUP_FAILED: Final = Refused("check_failed", "refused", "conversation_lookup")


async def lookup(
    adapter: Adapter, ref: ConversationRef, *, cache: ConversationCache, fresh: bool = False
) -> ConversationInfo | None:
    """The conversation as the cache holds it, else, or when `fresh`, as the platform
    answers it, which the cache then holds; None when the lookup failed. The failure's
    code is logged: `missing_scope` names an app installed without a scope its build
    uses."""
    info = None if fresh else cache.get(ref)
    if info is None:
        try:
            info = await adapter.conversation(ref)
        except PlatformError as e:
            logs.warning("conversation_lookup_failed", error=e.code)
            return None
        cache.put(ref, info)
    return info


def admit(info: ConversationInfo | None) -> ConversationFacts | Refused:
    """The facts of the conversation `lookup` answered, or the refusal of its first rule
    that fails:

    1. a conversation the lookup could not read (None) refuses (`check_failed`);
    2. a direct conversation of several people refuses (`group_dm`);
    3. one shared with, or pending to, another organisation refuses
       (`shared_conversation`)."""
    if info is None:
        return LOOKUP_FAILED
    if info.kind == "group_direct":
        return Refused("group_dm", "refused", "group_dm")
    if info.external:
        return Refused("shared_conversation", "refused", "external")
    return ConversationFacts(info.kind)
