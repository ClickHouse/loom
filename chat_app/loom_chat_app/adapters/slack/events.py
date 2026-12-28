"""The platform's events over its socket-mode connection.

The connection is outbound only, so the app takes no inbound traffic. Each event
envelope is acknowledged on the connection it came on, once intake stored its turn; an
envelope the app does not answer is acknowledged at once. The platform delivers an
unacknowledged envelope again, and the turn id absorbs the repeat. A dialog sent is
acknowledged with the answer that closes it.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Final, Literal

import websockets
from websockets.asyncio.client import ClientConnection

from loom_chat_app import logs
from loom_chat_app.adapters.base import PlatformEvent
from loom_chat_app.adapters.slack.blocks import ACTION_PREFIX
from loom_chat_app.adapters.slack.calls import PlatformError, WebApi

NAME: Final = "slack"
FRAME_MAX: Final = 2**20
RECONNECT_MAX_S: Final = 30.0
# The message subtypes that are not a new message, by the event kind they map to.
_SUBTYPE_KINDS: Final[Mapping[str, Literal["edit", "deleted"]]] = {
    "message_changed": "edit",
    "message_deleted": "deleted",
}
# The platform's subtypes of a message that asks, by the neutral names intake keeps
# (`intake.KEPT_SUBTYPES`); any other subtype keeps its own name, a system message.
_NEUTRAL_SUBTYPES: Final[Mapping[str, str]] = {
    "file_share": "file",
    "thread_broadcast": "broadcast_reply",
}


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _field(parent: Mapping[str, Any], name: str, key: str) -> str:
    """`parent[name][key]` when it is text, else ''."""
    child = parent.get(name)
    return _text(child.get(key)) if isinstance(child, Mapping) else ""


def _mentions(message: object, user_id: str) -> bool:
    """Whether the message's text mentions the user."""
    if not user_id or not isinstance(message, Mapping):
        return False
    return re.search(rf"<@{re.escape(user_id)}[|>]", _text(message.get("text"))) is not None


def to_event(
    payload: Mapping[str, Any], envelope_id: str, own_user: str = ""
) -> PlatformEvent | None:
    """A message event in a direct conversation with the app, a mention of the app in
    any conversation, a person stopping the app's session, opening the app's Home tab or
    starting a conversation in the agent view; None for anything else. An edit says
    whether it added a mention of `own_user`, the app's own user id."""
    event = payload.get("event")
    if not isinstance(event, Mapping):
        return None
    if event.get("type") == "app_mention":
        return _mention(payload, event, envelope_id)
    if event.get("type") == "agent_session_stopped":
        return _session_stopped(payload, event, envelope_id)
    if event.get("type") == "app_home_opened":
        return _home_opened(payload, event, envelope_id)
    if event.get("type") == "assistant_thread_started":
        return _thread_started(payload, event, envelope_id)
    if event.get("type") != "message" or event.get("channel_type") != "im":
        return None
    subtype = str(event.get("subtype") or "")
    kind: Literal["direct", "edit", "deleted"] = _SUBTYPE_KINDS.get(subtype, "direct")
    # An edit carries the message as it now reads, a deletion the message as it was.
    inner = {"edit": "message", "deleted": "previous_message"}.get(kind)
    message = event.get(inner) if inner else event
    if not isinstance(message, Mapping):
        return None
    key = str(message.get("ts") or "")
    try:
        posted_at = datetime.fromtimestamp(float(key), UTC)
    except ValueError:
        return None
    bot_id = str(message.get("bot_id") or "")
    thread_ts = str(message.get("thread_ts") or "")
    if inner:
        subtype = str(message.get("subtype") or "")  # the edited message's own
    added = kind == "edit" and (
        _mentions(message, own_user) and not _mentions(event.get("previous_message"), own_user)
    )
    return PlatformEvent(
        kind,
        NAME,
        str(payload.get("team_id") or event.get("team") or ""),
        str(event.get("channel") or ""),
        key,
        thread_ts if thread_ts != key else "",
        str(message.get("user") or bot_id),
        posted_at,
        bool(bot_id) or subtype == "bot_message",
        _NEUTRAL_SUBTYPES.get(subtype, subtype),
        envelope_id,
        bot_id,
        mention_added=added,
    )


def _mention(
    payload: Mapping[str, Any], event: Mapping[str, Any], envelope_id: str
) -> PlatformEvent | None:
    """A mention of the app. The event names no kind of conversation: a mention in a
    direct conversation of several people reads as one in a channel, and the admission
    check tells them apart. A top-level mention starts its own thread."""
    key = str(event.get("ts") or "")
    try:
        posted_at = datetime.fromtimestamp(float(key), UTC)
    except ValueError:
        return None
    bot_id = str(event.get("bot_id") or "")
    subtype = str(event.get("subtype") or "")
    return PlatformEvent(
        "mention",
        NAME,
        str(payload.get("team_id") or event.get("team") or ""),
        str(event.get("channel") or ""),
        key,
        str(event.get("thread_ts") or key),
        str(event.get("user") or bot_id),
        posted_at,
        bool(bot_id),
        _NEUTRAL_SUBTYPES.get(subtype, subtype),
        envelope_id,
        bot_id,
    )


def _session_stopped(
    payload: Mapping[str, Any], event: Mapping[str, Any], envelope_id: str
) -> PlatformEvent:
    """A person stopped the app's session in a thread: `thread_key` is the session's
    thread and `requester` who stopped it, '' when the event names nobody."""
    return PlatformEvent(
        "stop",
        NAME,
        _text(payload.get("team_id")) or _text(event.get("team")),
        _text(event.get("channel")),
        "",
        _text(event.get("thread_ts")),
        _text(event.get("user")),
        datetime.now(UTC),
        False,
        "",
        envelope_id,
    )


def _home_opened(
    payload: Mapping[str, Any], event: Mapping[str, Any], envelope_id: str
) -> PlatformEvent | None:
    """A person opened the app's Home tab; None for its other tabs."""
    if event.get("tab") != "home" or not _text(event.get("user")):
        return None
    return PlatformEvent(
        "home_opened",
        NAME,
        _text(payload.get("team_id")) or _text(event.get("team")),
        "",
        "",
        "",
        _text(event.get("user")),
        datetime.now(UTC),
        False,
        "",
        envelope_id,
    )


def _thread_started(
    payload: Mapping[str, Any], event: Mapping[str, Any], envelope_id: str
) -> PlatformEvent | None:
    """A person started a conversation with the app in the agent view: its conversation
    and thread, and who started it."""
    channel = _field(event, "assistant_thread", "channel_id")
    thread = _field(event, "assistant_thread", "thread_ts")
    if not channel or not thread:
        return None
    return PlatformEvent(
        "conversation_started",
        NAME,
        _text(payload.get("team_id")) or _text(event.get("team")),
        channel,
        "",
        thread,
        _field(event, "assistant_thread", "user_id"),
        datetime.now(UTC),
        False,
        "",
        envelope_id,
    )


def to_action(payload: Mapping[str, Any], envelope_id: str) -> PlatformEvent | None:
    """A click on one of the app's buttons, the action named without its prefix; None
    for any other interaction."""
    if payload.get("type") != "block_actions":
        return None
    actions = payload.get("actions")
    first = actions[0] if isinstance(actions, list) and actions else None
    if not isinstance(first, Mapping):
        return None
    action_id = _text(first.get("action_id"))
    if not action_id.startswith(ACTION_PREFIX):
        return None
    container = payload.get("container")
    container = container if isinstance(container, Mapping) else {}
    message = payload.get("message")
    message = message if isinstance(message, Mapping) else {}
    return PlatformEvent(
        "action",
        NAME,
        _field(payload, "team", "id") or _field(payload, "user", "team_id"),
        _text(container.get("channel_id")) or _field(payload, "channel", "id"),
        _text(container.get("message_ts")),
        _text(container.get("thread_ts")) or _text(message.get("thread_ts")),
        _field(payload, "user", "id"),
        datetime.now(UTC),
        False,
        "",
        envelope_id,
        action=action_id.removeprefix(ACTION_PREFIX),
        value=_text(first.get("value")),
        trigger=_text(payload.get("trigger_id")),
    )


def _submitted(state: object) -> dict[str, str]:
    """What a modal's fields hold, by block id: a choice's value or an input's text; a
    field left empty is left out."""
    blocks = state.get("values") if isinstance(state, Mapping) else None
    found: dict[str, str] = {}
    if not isinstance(blocks, Mapping):
        return found
    for block_id, fields in blocks.items():
        field = next(iter(fields.values()), None) if isinstance(fields, Mapping) else None
        if not isinstance(field, Mapping):
            continue
        chosen = field.get("selected_option")
        value = _text(chosen.get("value")) if isinstance(chosen, Mapping) else ""
        if value := value or _text(field.get("value")):
            found[str(block_id)] = value
    return found


def to_dialog(payload: Mapping[str, Any], envelope_id: str) -> PlatformEvent | None:
    """A person sent one of the app's dialogs; None for any other view."""
    view = payload.get("view")
    if payload.get("type") != "view_submission" or not isinstance(view, Mapping):
        return None
    callback_id = _text(view.get("callback_id"))
    if not callback_id.startswith(ACTION_PREFIX):
        return None
    return PlatformEvent(
        "dialog_submit",
        NAME,
        _field(payload, "team", "id") or _field(payload, "user", "team_id"),
        "",
        "",
        "",
        _field(payload, "user", "id"),
        datetime.now(UTC),
        False,
        "",
        envelope_id,
        action=callback_id.removeprefix(ACTION_PREFIX),
        values=_submitted(view.get("state")),
        private=_text(view.get("private_metadata")),
    )


def _read(kind: object, payload: object, envelope_id: str, own_user: str) -> PlatformEvent | None:
    """The event an envelope of a type the app reads carries; None for any other."""
    if not isinstance(payload, dict):
        return None
    if kind == "events_api":
        return to_event(payload, envelope_id, own_user)
    if kind == "interactive":
        return to_action(payload, envelope_id) or to_dialog(payload, envelope_id)
    return None


class SocketEvents:
    def __init__(
        self,
        web: WebApi,
        *,
        own_user: Callable[[], Awaitable[str]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._web = web
        self._own_user = own_user  # the app's own user id, which edits are read against
        self._clock = clock
        self._ws: ClientConnection | None = None
        self._greeted = self._replaced = False
        # When the connection went down: the start of `events()`, or the close of one
        # that said hello. None while an open one has said hello, and before `events()`.
        self._down_at: float | None = None

    def down_for(self) -> float:
        return 0.0 if self._down_at is None else self._clock() - self._down_at

    async def events(self) -> AsyncIterator[PlatformEvent]:
        """The events of one connection after another, until cancelled. When the
        platform asks for a new connection it is opened at once; after any other end,
        after 2, 4, 8 … seconds, at most 30, jittered, counted from the last connection
        that said hello."""
        self._down_at = self._clock()
        failures = 0
        while True:
            try:
                async for event in self._connection():
                    yield event
            except (PlatformError, websockets.WebSocketException, OSError, ValueError) as e:
                logs.warning("events_disconnected", error=type(e).__name__)
            else:
                if self._replaced:
                    continue
            failures = 1 if self._greeted else failures + 1
            wait = min(2.0**failures, RECONNECT_MAX_S)
            await asyncio.sleep(wait * random.uniform(0.5, 1.0))

    async def _connection(self) -> AsyncIterator[PlatformEvent]:
        """One connection's events, until it closes or the platform asks for a new one."""
        self._greeted = self._replaced = False
        own_user = await self._own_user() if self._own_user is not None else ""
        url = (await self._web.call("apps.connections.open"))["url"]
        async with websockets.connect(url, max_size=FRAME_MAX) as ws:
            self._ws = ws
            try:
                async for raw in ws:
                    frame = json.loads(raw)
                    if not isinstance(frame, dict):
                        continue
                    if frame.get("type") == "hello":
                        self._greeted = True
                        self._down_at = None
                    elif frame.get("type") == "disconnect":
                        self._replaced = True
                        return
                    elif envelope_id := str(frame.get("envelope_id") or ""):
                        event = _read(
                            frame.get("type"), frame.get("payload"), envelope_id, own_user
                        )
                        if event is None:
                            await self.ack(envelope_id)
                        else:
                            yield event
            finally:
                self._ws = None
                if self._down_at is None:
                    self._down_at = self._clock()

    async def ack(self, envelope_id: str, payload: Mapping[str, Any] | None = None) -> None:
        """Acknowledge an envelope, with `payload` as the answer when one is given; a
        connection that closed since leaves it to come again."""
        ws = self._ws
        if ws is not None:
            frame = {"envelope_id": envelope_id} | ({"payload": payload} if payload else {})
            try:
                await ws.send(json.dumps(frame))
            except websockets.ConnectionClosed:
                return
