"""Platform events into turns: a turn row commits before its event is acked."""

from __future__ import annotations

from collections.abc import Callable
from typing import Final, cast

from loom_chat_app import logs, metrics
from loom_chat_app.adapters.base import Adapter, PlatformEvent
from loom_chat_app.store.base import EventKind, NewTurn, Store, StoreUnavailable, turn_id


class IntakeEnded(Exception):
    """The adapter's events ended: the platform connection is gone, and the replica stops
    as on an intake error, not as on a stop signal."""


# The subtypes of a message that asks, in the neutral names an adapter maps its
# platform's to: a plain message, one with a file, and a thread reply also sent to the
# conversation. Any other subtype is a system message.
KEPT_SUBTYPES: Final = frozenset({"", "file", "broadcast_reply"})


def skipped(e: PlatformEvent) -> bool:
    """Events that start no turn: anything but a question, a bot's post, a system
    message. Edits wait for an edit rule and automations for an allowlist."""
    return (
        e.kind not in ("mention", "direct", "follow_up")
        or e.from_bot
        or e.subtype not in KEPT_SUBTYPES
    )


async def take(e: PlatformEvent, store: Store, adapter: Adapter, wake: Callable[[], None]) -> None:
    """Store the event's turn, then ack it. A store failure raises before the ack, so the
    platform redelivers the event, and the turn id absorbs the redelivery."""
    if skipped(e):
        await adapter.ack(e)
        return
    if e.platform != adapter.name:
        # Every row carries the adapter's name, which `chat-app forget` deletes by: a row
        # under another name could not be forgotten. Redelivery cannot change the name.
        logs.error("event_refused", reason="platform_mismatch")
        await adapter.ack(e)
        return
    new = NewTurn(
        turn_id(e.platform, e.workspace, e.conversation, e.key),
        e.platform,
        e.workspace,
        e.conversation,
        e.thread_key,
        e.key,
        e.requester,
        cast(EventKind, e.kind),  # skipped() let only the turn kinds through
        e.posted_at,
    )
    stored = await store.put(new)
    await adapter.ack(e)
    metrics.TURNS.add(1, {"event": "stored" if stored else "duplicate"})
    if stored:
        wake()


async def run(adapter: Adapter, store: Store, wake: Callable[[], None]) -> None:
    """Take each event until cancelled; an event the store could not take is not acked.
    Raises `IntakeEnded` when the adapter's events end."""
    async for e in adapter.events():
        try:
            await take(e, store, adapter, wake)
        except StoreUnavailable as error:
            logs.warning("event_not_stored", error=str(error))
    raise IntakeEnded(f"the {adapter.name} adapter's events ended")
