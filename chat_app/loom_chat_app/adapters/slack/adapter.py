"""The chat app on its first platform: direct messages in, verified answers out."""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Mapping
from typing import Any, Final

from loom_chat_app import inventory
from loom_chat_app.adapters.base import (
    POST_TYPE,
    FoundPost,
    MessageRef,
    Person,
    PlatformEvent,
    Posted,
    Target,
    ThreadMessage,
)
from loom_chat_app.adapters.slack import blocks, scopes
from loom_chat_app.adapters.slack.calls import PlatformError, WebApi
from loom_chat_app.adapters.slack.events import NAME, SocketEvents
from loom_chat_app.renderer import ir

PERSON_TTL_S: Final = 600.0
REPLIES_PAGE: Final = 200
# What `conversations.replies` answers for a message or thread that is gone.
_GONE: Final = frozenset({"thread_not_found", "message_not_found"})
# The person cache's clock, apart from the event loop's so a test can move it alone.
_now = time.monotonic


def _person(user_id: str, user: Mapping[str, Any]) -> Person:
    profile = user.get("profile")
    profile = profile if isinstance(profile, Mapping) else {}
    email = str(profile.get("email") or "")
    return Person(
        user_id=user_id,
        email=email,
        email_verified=user.get("is_email_confirmed") is True and bool(email),
        is_bot=bool(user.get("is_bot") or user.get("is_app_user")),
        bot_id=str(profile.get("bot_id") or ""),
        is_guest=bool(user.get("is_restricted") or user.get("is_ultra_restricted")),
        deactivated=bool(user.get("deleted")),
        external=bool(user.get("is_stranger")),
        display_name=str(profile.get("display_name") or user.get("real_name") or ""),
    )


class SlackAdapter:
    name: Final = NAME

    def __init__(self, web: WebApi) -> None:
        self._web = web
        self._events = SocketEvents(web)
        # (read at, person) by user id, oldest read first.
        self._people: OrderedDict[str, tuple[float, Person]] = OrderedDict()
        self._own_bot_id = ""

    @property
    def connected(self) -> bool:
        return self._events.connected

    def scopes_used(self) -> frozenset[str]:
        return scopes.needed_scopes()

    def events(self) -> AsyncIterator[PlatformEvent]:
        return self._events.events()

    async def ack(self, event: PlatformEvent) -> None:
        await self._events.ack(event.delivery_tag)

    async def person(self, user_id: str) -> Person:
        cached = self._people.get(user_id)
        if cached is not None and _now() - cached[0] < PERSON_TTL_S:
            return cached[1]
        user = (await self._web.call("users.info", user=user_id)).get("user")
        if not isinstance(user, Mapping):
            raise PlatformError("invalid_response")
        found = _person(user_id, user)
        self._remember(user_id, found)
        return found

    def _remember(self, user_id: str, person: Person) -> None:
        """Keep `person` for `PERSON_TTL_S`, dropping every entry that expired: the
        oldest reads come first, so the expired ones are at the front."""
        now = _now()
        people = self._people
        people.pop(user_id, None)
        while people and now - next(iter(people.values()))[0] >= PERSON_TTL_S:
            people.popitem(last=False)
        people[user_id] = (now, person)

    async def message(self, ref: MessageRef) -> ThreadMessage | None:
        # The thread's root always comes first, so the message is picked by its key.
        try:
            resp = await self._web.call(
                "conversations.replies",
                channel=ref.conversation,
                ts=ref.key,
                oldest=ref.key,
                latest=ref.key,
                inclusive="true",
                limit=2,
            )
        except PlatformError as e:
            if e.code in _GONE:
                return None
            raise
        for item in resp.get("messages") or ():
            if isinstance(item, Mapping) and item.get("ts") == ref.key:
                if item.get("subtype") == "tombstone":
                    return None
                bot_id = str(item.get("bot_id") or "")
                return ThreadMessage(
                    ref, str(item.get("user") or bot_id), str(item.get("text") or ""), bool(bot_id)
                )
        return None

    def render(self, doc: ir.Document) -> ir.Payload:
        return blocks.render(doc)

    async def post(
        self, target: Target, payload: ir.Rendered, *, metadata: Mapping[str, str]
    ) -> Posted:
        if not isinstance(payload, ir.Rendered) or payload.entry not in inventory.ids():
            raise TypeError("only an inventory payload is posted")
        if metadata.get("type") != POST_TYPE:
            raise ValueError(f"a post carries {POST_TYPE} metadata")
        body: dict[str, Any] = {**payload.body, "channel": target.conversation}
        if target.thread_key:
            body["thread_ts"] = target.thread_key
        body["metadata"] = {
            "event_type": POST_TYPE,
            "event_payload": {k: v for k, v in metadata.items() if k != "type"},
        }
        resp = await self._web.call("chat.postMessage", **body)
        return Posted(str(resp.get("channel") or target.conversation), str(resp.get("ts") or ""))

    async def find_post(self, target: Target, turn_id: str) -> list[FoundPost]:
        if not target.thread_key:
            return []
        own = await self._bot_id()
        found: list[FoundPost] = []
        cursor = ""
        while True:
            page = {"cursor": cursor} if cursor else {}
            try:
                resp = await self._web.call(
                    "conversations.replies",
                    channel=target.conversation,
                    ts=target.thread_key,
                    include_all_metadata="true",
                    limit=REPLIES_PAGE,
                    **page,
                )
            except PlatformError as e:
                if e.code in _GONE:
                    return found
                raise
            for item in resp.get("messages") or ():
                if (post := _answer_post(item, own, turn_id)) is not None:
                    found.append(FoundPost(Posted(target.conversation, post[0]), post[1]))
            meta = resp.get("response_metadata")
            cursor = str(meta.get("next_cursor") or "") if isinstance(meta, Mapping) else ""
            if not cursor:
                return found

    async def _bot_id(self) -> str:
        """The app's own bot id, read once."""
        if not self._own_bot_id:
            self._own_bot_id = str((await self._web.call("auth.test")).get("bot_id") or "")
            if not self._own_bot_id:
                raise PlatformError("invalid_response")
        return self._own_bot_id


def _answer_post(item: object, own_bot_id: str, turn_id: str) -> tuple[str, str] | None:
    """The key and part number of the app's own answer post for `turn_id`, else None."""
    if not isinstance(item, Mapping) or item.get("bot_id") != own_bot_id:
        return None
    meta = item.get("metadata")
    if not isinstance(meta, Mapping) or meta.get("event_type") != POST_TYPE:
        return None
    payload = meta.get("event_payload")
    if not isinstance(payload, Mapping):
        return None
    if payload.get("turn_id") != turn_id or payload.get("part") != "answer":
        return None
    return str(item.get("ts") or ""), str(payload.get("seq") or "")
