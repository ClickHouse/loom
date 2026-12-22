"""Platform events into turns: a turn row commits before its event is acked."""

from __future__ import annotations

from collections.abc import Callable
from typing import Final, cast

from loom_chat_app import logs, metrics
from loom_chat_app.adapters.base import Adapter, PlatformEvent
from loom_chat_app.store.base import EventKind, NewTurn, Store, StoreUnavailable, turn_id

# A plain message, one with a file, and a thread reply also sent to the channel.
KEPT_SUBTYPES: Final = frozenset({"", "file_share", "thread_broadcast"})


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
    """Take each event until cancelled; an event the store could not take is not acked."""
    async for e in adapter.events():
        try:
            await take(e, store, adapter, wake)
        except StoreUnavailable as error:
            logs.warning("event_not_stored", error=str(error))
