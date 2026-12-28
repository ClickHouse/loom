"""The chat app on its first platform: direct messages and mentions in, verified answers
out."""

from __future__ import annotations

import asyncio
import calendar
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar, Final

from loom_chat_app import inventory
from loom_chat_app.adapters.base import (
    POST_TYPE,
    THREAD_MAX,
    TOO_MANY_PEOPLE,
    ConversationInfo,
    ConversationKind,
    ConversationRef,
    FoundPost,
    MessageRef,
    Person,
    PlatformEvent,
    Posted,
    Prompt,
    SessionState,
    Target,
    ThreadMessage,
    ThreadRef,
)
from loom_chat_app.adapters.slack import blocks, scopes, text
from loom_chat_app.adapters.slack.calls import PlatformError, WebApi
from loom_chat_app.adapters.slack.events import NAME, SocketEvents
from loom_chat_app.renderer import ir
from loom_chat_app.renderer.split import Limits
from loom_chat_app.ttl_cache import TtlCache

PERSON_TTL_S: Final = 600.0
PEOPLE_MAX: Final = 10_000
# Conversation names, which references in a message's text show, are kept as long, and
# so is a lookup the platform refused, as "".
CONVERSATION_NAMES_MAX: Final = 5_000
REPLIES_PAGE: Final = 200
# A conversation's members are read in pages of `MEMBERS_PAGE`, at most `MEMBERS_PAGES`
# of them; a larger one fails its lookup (`too_many_members`).
MEMBERS_PAGE: Final = 1000
MEMBERS_PAGES: Final = 20
# The directory is read in pages of `DIRECTORY_PAGE`, at most `DIRECTORY_PAGES` of them;
# a larger one fails its read (`TOO_MANY_PEOPLE`). `users.list` allows about 20 calls a
# minute for the app in a workspace, which every replica's read shares, so a page is the
# largest the platform serves.
DIRECTORY_PAGE: Final = 1000
DIRECTORY_PAGES: Final = 200
# The newest messages at the top of a direct conversation that `find_post` reads: a
# resumed turn is minutes old, and the per-person limit bounds what the app posts to
# one person in that time.
HISTORY_PAGE: Final = 100
# What `conversations.replies` answers for a message or thread that is gone.
_GONE: Final = frozenset({"thread_not_found", "message_not_found"})
# The session states the platform takes for the neutral ones.
_SESSION_STATES: Final[Mapping[SessionState, str]] = {"processing": "processing", "idle": "active"}
# The platform caps a session title at this many characters.
TITLE_MAX: Final = 200
# A post naming an uploaded file may be refused while the platform still processes the
# file: it is sent again this many times, this far apart.
IMAGE_RETRIES: Final = 2
IMAGE_RETRY_S: Final = 1.0
# The platform's longest alt text of an uploaded file.
FILE_ALT_MAX: Final = 1000
# What a dialog sent is acknowledged with: it closes.
_DIALOG_CLOSE: Final = {"response_action": "clear"}
# The conversations whose threads show a session status.
_SESSION_KINDS: Final[frozenset[ConversationKind]] = frozenset({"direct", "public", "private"})
# The person cache's clock, apart from the event loop's so a test can move it alone.
_now = time.monotonic


def _person(user_id: str, user: Mapping[str, Any]) -> Person:
    profile = user.get("profile")
    profile = profile if isinstance(profile, Mapping) else {}
    enterprise = user.get("enterprise_user")
    enterprise = enterprise if isinstance(enterprise, Mapping) else {}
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
        display_name=str(
            profile.get("display_name") or user.get("real_name") or user.get("name") or ""
        ),
        workspace=str(user.get("team_id") or ""),
        organisation=str(enterprise.get("enterprise_id") or ""),
    )


def _kind(channel: Mapping[str, Any]) -> ConversationKind:
    if channel.get("is_im"):
        return "direct"
    if channel.get("is_mpim"):
        return "group_direct"
    return "private" if channel.get("is_private") else "public"


def _shared(channel: Mapping[str, Any]) -> bool:
    """Shared with, or pending to, another organisation: a share within the
    organisation's own workspaces is not."""
    return bool(
        channel.get("is_ext_shared")
        or channel.get("is_pending_ext_shared")
        or (channel.get("is_shared") and not channel.get("is_org_shared"))
    )


@dataclass(frozen=True)
class _Install:
    """What `auth.test` says of the app's install: its bot and user ids, the organisation
    of several workspaces it is installed in ('' outside one), and the workspace's URL."""

    bot_id: str
    user_id: str
    organisation: str
    url: str


class SlackAdapter:
    name: Final = NAME
    # A clearing call that finds the post, the file, the reaction or the thread gone, or
    # the reaction already there, left things as wanted.
    SETTLED: ClassVar[frozenset[str]] = frozenset(
        {
            "message_not_found",
            "no_reaction",
            "already_reacted",
            "thread_not_found",
            "file_not_found",
            "file_deleted",
        }
    )
    # The conversation is gone, the app is not in it, or it is archived.
    GONE: ClassVar[frozenset[str]] = frozenset(
        {"channel_not_found", "not_in_channel", "is_archived"}
    )

    limits: ClassVar[Limits] = blocks.LIMITS

    def __init__(self, web: WebApi) -> None:
        self._web = web
        self._events = SocketEvents(web, own_user=self._own_user)
        self._people: TtlCache[str, Person] = TtlCache(PERSON_TTL_S, PEOPLE_MAX, clock=_now)
        self._conversation_names: TtlCache[str, str] = TtlCache(
            PERSON_TTL_S, CONVERSATION_NAMES_MAX, clock=_now
        )
        # The people whose lookup the platform refused: a rendering shows the label a
        # mention carries, and asks again only once the entry ends.
        self._nameless: TtlCache[str, bool] = TtlCache(PERSON_TTL_S, PEOPLE_MAX, clock=_now)
        self._own: _Install | None = None
        self._names: text.Names | None = None

    def down_for(self) -> float:
        return self._events.down_for()

    def scopes_used(self) -> frozenset[str]:
        return scopes.needed_scopes()

    async def granted_scopes(self) -> frozenset[str]:
        return await self._web.granted_scopes()

    def events(self) -> AsyncIterator[PlatformEvent]:
        return self._events.events()

    async def ack(self, event: PlatformEvent) -> None:
        answer = _DIALOG_CLOSE if event.kind == "dialog_submit" else None
        await self._events.ack(event.delivery_tag, answer)

    async def person(self, user_id: str) -> Person:
        found = self._people.get(user_id)
        if found is not None:
            return found
        user = (await self._web.call("users.info", user=user_id)).get("user")
        if not isinstance(user, Mapping):
            raise PlatformError("invalid_response")
        found = _person(user_id, user)
        self._people.put(user_id, found)
        return found

    async def conversation(self, ref: ConversationRef) -> ConversationInfo:
        channel = (await self._web.call("conversations.info", channel=ref.conversation)).get(
            "channel"
        )
        if not isinstance(channel, Mapping):
            raise PlatformError("invalid_response")
        kind = _kind(channel)
        external = _shared(channel)
        if kind == "direct" and not external:
            # The other party of a direct conversation with the app is the asker.
            other = await self.person(str(channel.get("user") or ""))
            external = other.external or not await self._same_organisation(other, ref.workspace)
        return ConversationInfo(kind, external)

    async def _same_organisation(self, person: Person, workspace: str) -> bool:
        """Whether `person` belongs to the event's workspace, or to the organisation of
        several workspaces the app is installed in, within which a channel is not shared
        either (`_shared`). A record that names no workspace belongs to neither: what
        cannot be read never admits."""
        if not person.workspace:
            return False
        if person.workspace == workspace:
            return True
        organisation = (await self._install()).organisation
        return bool(organisation) and person.organisation == organisation

    async def members(self, ref: ConversationRef) -> list[str]:
        found: list[str] = []
        cursor = ""
        for _ in range(MEMBERS_PAGES):
            page = {"cursor": cursor} if cursor else {}
            resp = await self._web.call(
                "conversations.members", channel=ref.conversation, limit=MEMBERS_PAGE, **page
            )
            found += [str(m) for m in resp.get("members") or () if isinstance(m, str)]
            if not (cursor := _next_cursor(resp)):
                return found
        raise PlatformError("too_many_members")

    async def everyone(self) -> list[Person]:
        found: list[Person] = []
        cursor = ""
        for _ in range(DIRECTORY_PAGES):
            page = {"cursor": cursor} if cursor else {}
            resp = await self._web.call("users.list", limit=DIRECTORY_PAGE, **page)
            found += [
                _person(str(user["id"]), user)
                for user in resp.get("members") or ()
                if isinstance(user, Mapping) and user.get("id")
            ]
            if not (cursor := _next_cursor(resp)):
                return found
        raise PlatformError(TOO_MANY_PEOPLE)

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
                include_all_metadata="true",
                limit=2,
            )
        except PlatformError as e:
            if e.code in _GONE:
                return None
            raise
        for item in resp.get("messages") or ():
            if isinstance(item, Mapping) and item.get("ts") == ref.key:
                return await text.render(ref.conversation, item, await self._text_names())
        return None

    async def thread(self, ref: ThreadRef, *, before: datetime, keep: int) -> list[ThreadMessage]:
        names = await self._text_names()
        found: list[ThreadMessage] = []
        named = 0  # how many of the others' messages before `before` were read whole
        for message, item in reversed(await self._replies(ref, names.own_bot)):
            earlier = not message.is_self and message.sent_at < before
            # A name is looked up only where the history may keep the message.
            if message.is_self or (earlier and named < keep):
                message = await text.whole(message, item, names)
                if earlier and message.text.strip():
                    named += 1
            found.append(message)
        return found[::-1]

    async def _replies(
        self, ref: ThreadRef, own_bot: str
    ) -> list[tuple[ThreadMessage, Mapping[str, Any]]]:
        """The thread's messages, oldest first, each once and at most `THREAD_MAX`: each
        message's bare reading (`text.bare`) with the item it was read from; once the
        thread is gone, those of the pages read before it went."""
        found: dict[str, tuple[ThreadMessage, Mapping[str, Any]]] = {}  # by key
        cursor = ""
        while len(found) < THREAD_MAX:
            page = {"cursor": cursor} if cursor else {}
            try:
                resp = await self._web.call(
                    "conversations.replies",
                    channel=ref.conversation,
                    ts=ref.thread_key,
                    include_all_metadata="true",
                    limit=REPLIES_PAGE,
                    **page,
                )
            except PlatformError as e:
                if e.code in _GONE:
                    break
                raise
            for item in resp.get("messages") or ():  # every page repeats the root
                if isinstance(item, Mapping):
                    message = text.bare(ref.conversation, item, own_bot)
                    if message is not None:
                        found.setdefault(message.ref.key, (message, item))
            if not (cursor := _next_cursor(resp)):
                break
        return list(found.values())[:THREAD_MAX]

    async def count_since(
        self, conversation: str, thread_key: str, after: datetime, *, limit: int
    ) -> tuple[int, bool]:
        own = (await self._install()).bot_id
        oldest = _ts(after)
        n, cursor = 0, ""
        # At most `THREAD_MAX` messages, the most `thread` reads: past them, there were more.
        for _ in range(max(THREAD_MAX // limit, 1)):
            page = {"cursor": cursor} if cursor else {}
            window = {
                "channel": conversation,
                "oldest": oldest,
                "inclusive": "false",
                "limit": limit,
                **page,
            }
            try:
                # The thread's replies, or the conversation's messages at its top, each
                # method named as written so the scope check reads it.
                resp = await (
                    self._web.call("conversations.replies", ts=thread_key, **window)
                    if thread_key
                    else self._web.call("conversations.history", **window)
                )
            except PlatformError as e:
                if e.code in _GONE:
                    return n, False
                raise
            # Every page of a thread starts with its root, whatever `oldest` says.
            n += sum(
                1
                for item in resp.get("messages") or ()
                if _by_others(item, own) and item.get("ts") != thread_key
            )
            if n > limit:
                return limit, True
            if not (cursor := _next_cursor(resp)):
                return n, False
        return n, True

    async def permalink(self, ref: MessageRef, thread_key: str = "") -> str:
        url = (await self._install()).url
        if not url:
            raise PlatformError("invalid_response")
        link = f"{url.rstrip('/')}/archives/{ref.conversation}/p{ref.key.replace('.', '')}"
        return f"{link}?thread_ts={thread_key}&cid={ref.conversation}" if thread_key else link

    def render(self, doc: ir.Document) -> ir.Payload:
        return blocks.render(doc)

    async def plain_mentions(self, message: str) -> str:
        return await text.mentions(message, await self._text_names())

    async def post(
        self, target: Target, payload: ir.Rendered, *, metadata: Mapping[str, str]
    ) -> Posted:
        inventory.check_payload(payload)
        if metadata.get("type") != POST_TYPE:
            raise ValueError(f"a post carries {POST_TYPE} metadata")
        # A post to a user id lands in their direct conversation with the app, which the
        # answer names.
        body: dict[str, Any] = {**payload.body, "channel": target.dm_user or target.conversation}
        if target.thread_key:
            body["thread_ts"] = target.thread_key
        body["metadata"] = {
            "event_type": POST_TYPE,
            "event_payload": {k: v for k, v in metadata.items() if k != "type"},
        }
        if metadata.get("part") == "progress":
            # A signal: its post never waits out a rate limit.
            resp = await self._web.call_now("chat.postMessage", **body)
        else:
            resp = await self._post_message(body)
        return Posted(str(resp.get("channel") or body["channel"]), str(resp.get("ts") or ""))

    async def _post_message(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """`chat.postMessage`; a message naming an uploaded file is sent again while the
        platform refuses it as `invalid_blocks`, which it does until the file is
        processed."""
        image = any(b.get("type") == "image" for b in body.get("blocks") or ())
        for _ in range(IMAGE_RETRIES if image else 0):
            try:
                return await self._web.call("chat.postMessage", **body)
            except PlatformError as e:
                if e.code != "invalid_blocks":
                    raise
            await asyncio.sleep(IMAGE_RETRY_S)
        return await self._web.call("chat.postMessage", **body)

    async def post_private(self, target: Target, user_id: str, payload: ir.Rendered) -> None:
        inventory.check_payload(payload)
        body: dict[str, Any] = {**payload.body, "channel": target.conversation, "user": user_id}
        if target.thread_key:
            body["thread_ts"] = target.thread_key
        await self._web.call("chat.postEphemeral", **body)

    async def publish_home(self, user_id: str, view: ir.Rendered) -> None:
        inventory.check_payload(view)
        if view.place != "home":
            raise ValueError("a Home view is an entry rendered for home")
        await self._web.call("views.publish", user_id=user_id, view=dict(view.body))

    async def set_prompts(self, ref: ThreadRef, prompts: Sequence[Prompt]) -> None:
        offered = [{"title": p.title, "message": p.message} for p in prompts]
        await self._web.call(
            "assistant.threads.setSuggestedPrompts",
            channel_id=ref.conversation,
            thread_ts=ref.thread_key,
            prompts=offered,
        )

    async def update(self, posted: Posted, payload: ir.Rendered) -> None:
        inventory.check_payload(payload)
        # The metadata a post carries is kept when an update names none.
        await self._web.call(
            "chat.update", **payload.body, channel=posted.conversation, ts=posted.key
        )

    async def delete(self, posted: Posted) -> None:
        if posted.kind == "file":
            await self._web.call("files.delete", file=posted.key)
            return
        await self._web.call("chat.delete", channel=posted.conversation, ts=posted.key)

    async def upload(self, png: bytes, *, title: str, alt: str) -> Posted:
        # Completed with no channel, the file is shared nowhere and posts no message.
        ticket = await self._web.call(
            "files.getUploadURLExternal",
            filename="chart.png",
            length=len(png),
            alt_txt=alt[:FILE_ALT_MAX],
        )
        file_id, url = str(ticket.get("file_id") or ""), str(ticket.get("upload_url") or "")
        if not file_id or not url:
            raise PlatformError("invalid_response")
        await self._web.send_file(url, png)
        await self._web.call(
            "files.completeUploadExternal",
            files=[{"id": file_id, "title": title[: blocks.IMAGE_TITLE_MAX]}],
        )
        return Posted("", file_id, "file")

    async def open_dialog(self, trigger: str, dialog: ir.Dialog) -> None:
        inventory.check_dialog(dialog)
        await self._web.call("views.open", trigger_id=trigger, view=blocks.view(dialog))

    async def is_workspace_admin(self, user_id: str) -> bool:
        # Never the person cache: a right taken away holds no longer than this call.
        user = (await self._web.call("users.info", user=user_id)).get("user")
        if not isinstance(user, Mapping):
            raise PlatformError("invalid_response")
        return any(user.get(flag) is True for flag in ("is_admin", "is_owner", "is_primary_owner"))

    async def mark(self, ref: MessageRef, mark: str) -> None:
        try:
            await self._web.call(
                "reactions.add", channel=ref.conversation, timestamp=ref.key, name=mark
            )
        except PlatformError as e:
            if e.code != "already_reacted":
                raise

    async def unmark(self, ref: MessageRef, mark: str) -> None:
        await self._web.call(
            "reactions.remove", channel=ref.conversation, timestamp=ref.key, name=mark
        )

    def status_in(self, kind: ConversationKind) -> bool:
        return kind in _SESSION_KINDS

    async def set_status(
        self, ref: ThreadRef, state: SessionState, *, title: str = "", initiator: str = ""
    ) -> None:
        args = {"channel_id": ref.conversation, "thread_ts": ref.thread_key}
        args["status"] = _SESSION_STATES[state]
        if title:
            args["title"] = title[:TITLE_MAX]
        if initiator:
            args["initiator_user_id"] = initiator
        await self._web.call("agents.sessions.setStatus", **args)

    async def find_post(self, target: Target, turn_id: str) -> list[FoundPost]:
        if not target.conversation:
            return []
        own = (await self._install()).bot_id
        if not target.thread_key:
            return await self._top_post(target.conversation, own, turn_id)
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
            if not (cursor := _next_cursor(resp)):
                return found

    async def _top_post(self, conversation: str, own: str, turn_id: str) -> list[FoundPost]:
        """The answer posts at the top of a direct conversation, among its newest
        messages, oldest first."""
        resp = await self._web.call(
            "conversations.history",
            channel=conversation,
            include_all_metadata="true",
            limit=HISTORY_PAGE,
        )
        newest_first = [_answer_post(item, own, turn_id) for item in resp.get("messages") or ()]
        return [
            FoundPost(Posted(conversation, post[0]), post[1])
            for post in reversed(newest_first)
            if post is not None
        ]

    async def _install(self) -> _Install:
        """What `auth.test` says of the app's install, read once."""
        if self._own is None:
            resp = await self._web.call("auth.test")
            bot_id = str(resp.get("bot_id") or "")
            if not bot_id:
                raise PlatformError("invalid_response")
            self._own = _Install(
                bot_id,
                str(resp.get("user_id") or ""),
                str(resp.get("enterprise_id") or ""),
                str(resp.get("url") or ""),
            )
        return self._own

    async def _own_user(self) -> str:
        return (await self._install()).user_id

    async def _text_names(self) -> text.Names:
        if self._names is None:
            own = await self._install()
            self._names = text.Names(
                own.user_id, own.bot_id, self._display_name, self._conversation_name
            )
        return self._names

    async def _display_name(self, user_id: str) -> str:
        if self._nameless.get(user_id):
            return ""
        try:
            return (await self.person(user_id)).display_name
        except PlatformError as e:
            if not e.retryable:
                self._nameless.put(user_id, True)
            return ""

    async def _conversation_name(self, conversation: str) -> str:
        """The conversation's name, "" when it is not public: the platform shows any
        other conversation to people outside it without its name."""
        found = self._conversation_names.get(conversation)
        if found is not None:
            return found
        try:
            resp = await self._web.call("conversations.info", channel=conversation)
        except PlatformError as e:
            if not e.retryable:
                self._conversation_names.put(conversation, "")
            return ""
        channel = resp.get("channel")
        name = ""
        if isinstance(channel, Mapping) and _kind(channel) == "public":
            name = str(channel.get("name") or "")
        self._conversation_names.put(conversation, name)
        return name


def _next_cursor(resp: Mapping[str, Any]) -> str:
    meta = resp.get("response_metadata")
    return str(meta.get("next_cursor") or "") if isinstance(meta, Mapping) else ""


def _ts(when: datetime) -> str:
    """`when` as the platform writes a message's time, to the microsecond."""
    return f"{calendar.timegm(when.utctimetuple())}.{when.microsecond:06d}"


def _by_others(item: object, own_bot_id: str) -> bool:
    """Whether `item` is a message anyone but the app posted."""
    return isinstance(item, Mapping) and item.get("bot_id") != own_bot_id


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
