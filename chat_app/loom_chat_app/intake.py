"""Platform events into turns: a turn row commits before its event is acked.

A mention, a direct message or a follow-up in a thread starts a turn. So does an edit in
a direct conversation that adds a mention of the app within `ui.edit_window_s` of the
message; its turn is the message's own, so a message that already has a turn gets no
second one. Where every message of a direct conversation is a question, as the first
platform's adapter delivers them, an edit asks only for a message whose own event never
arrived. A bot's post starts one only when `identity.automations` lists the bot, as
an `automation` turn. A Stop, a click on the Stop button or the platform's stop of a
session, goes to its handler once acked, and so do a click on another of the app's
buttons, a sent dialog, and a person opening the app's Home or starting a conversation
in the agent view (`home`): none is a turn.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from datetime import UTC, datetime
from typing import Final, cast

from loom_chat_app import logs, metrics
from loom_chat_app.adapters.base import HOME_EVENTS, Adapter, PlatformEvent
from loom_chat_app.config import EDIT_WINDOW_S
from loom_chat_app.store.base import EventKind, NewTurn, Store, StoreUnavailable, turn_id


class IntakeEnded(Exception):
    """The adapter's events ended: the platform connection is gone, and the replica stops
    as on an intake error, not as on a stop signal."""


OnStop = Callable[[PlatformEvent], None]
OnHome = Callable[[PlatformEvent], None]
OnAction = Callable[[PlatformEvent], None]

# The subtypes of a message that asks, in the neutral names an adapter maps its
# platform's to: a plain message, one with a file, and a thread reply also sent to the
# conversation. Any other subtype is a system message.
KEPT_SUBTYPES: Final = frozenset({"", "file", "broadcast_reply"})


def _asks(e: PlatformEvent, edit_window_s: float) -> bool:
    if e.kind == "edit":
        age = (datetime.now(UTC) - e.posted_at).total_seconds()
        return e.mention_added and age <= edit_window_s
    return e.kind in ("mention", "direct", "follow_up")


def skipped(
    e: PlatformEvent, automations: Collection[str] = (), *, edit_window_s: float = EDIT_WINDOW_S
) -> bool:
    """Events that start no turn: anything but a question or an edit that adds a
    mention of the app within `edit_window_s` of its message, a system message, and a
    bot's post unless `automations` lists the bot."""
    return (
        not _asks(e, edit_window_s)
        or e.subtype not in KEPT_SUBTYPES
        or (e.from_bot and not (e.bot_id and e.bot_id in automations))
    )


async def take(
    e: PlatformEvent,
    store: Store,
    adapter: Adapter,
    wake: Callable[[], None],
    *,
    automations: Collection[str] = (),
    edit_window_s: float = EDIT_WINDOW_S,
    on_stop: OnStop | None = None,
    on_home: OnHome | None = None,
    on_action: OnAction | None = None,
) -> None:
    """Store the event's turn, then ack it. A store failure raises before the ack, so the
    platform redelivers the event, and the turn id absorbs the redelivery. A Stop is
    acked, then handed to `on_stop`; another click or a sent dialog to `on_action`; a
    Home open or a new conversation to `on_home`."""
    if skipped(e, automations, edit_window_s=edit_window_s):
        await adapter.ack(e)
        stop = e.kind == "stop" or (e.kind, e.action) == ("action", "stop")
        if stop and on_stop is not None:
            on_stop(e)
        elif on_home is not None and e.kind in HOME_EVENTS:
            on_home(e)
        elif not stop and e.kind in ("action", "dialog_submit") and on_action is not None:
            on_action(e)
        return
    if e.platform != adapter.name:
        # Every row carries the adapter's name, which `chat-app forget` deletes by: a row
        # under another name could not be forgotten. Redelivery cannot change the name.
        logs.error("event_refused", reason="platform_mismatch")
        await adapter.ack(e)
        return
    # skipped() let only the turn kinds through, and a bot's post only from a listed bot.
    kind: EventKind = "automation" if e.from_bot else cast(EventKind, e.kind)
    new = NewTurn(
        turn_id(e.platform, e.workspace, e.conversation, e.key),
        e.platform,
        e.workspace,
        e.conversation,
        e.thread_key,
        e.key,
        e.requester,
        kind,
        e.posted_at,
    )
    stored = await store.put(new)
    await adapter.ack(e)
    metrics.TURNS.add(1, {"event": "stored" if stored else "duplicate"})
    if stored:
        wake()


async def run(
    adapter: Adapter,
    store: Store,
    wake: Callable[[], None],
    *,
    automations: Collection[str] = (),
    edit_window_s: float = EDIT_WINDOW_S,
    on_stop: OnStop | None = None,
    on_home: OnHome | None = None,
    on_action: OnAction | None = None,
) -> None:
    """Take each event until cancelled; an event the store could not take is not acked.
    Raises `IntakeEnded` when the adapter's events end."""
    async for e in adapter.events():
        try:
            await take(
                e,
                store,
                adapter,
                wake,
                automations=automations,
                edit_window_s=edit_window_s,
                on_stop=on_stop,
                on_home=on_home,
                on_action=on_action,
            )
        except StoreUnavailable as error:
            logs.warning("event_not_stored", error=str(error))
    raise IntakeEnded(f"the {adapter.name} adapter's events ended")
