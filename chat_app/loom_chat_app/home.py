"""A person's Home, and the welcome of a new conversation in the agent view.

Neither is a turn: intake acks the event first, then hands it here, and each runs as a
task of its own, `HOME_CONCURRENCY` at a time per replica. A replica that stops after the
ack loses one Home refresh or one welcome; the next Home open publishes again.

Opening Home publishes the person's view: the welcome text, then their sources as the
sources command lists them (`catalog`), after the checks a question passes before it is
asked: a ready replica, the identity decision and, for a mapped person, Loom's
confirmation that it acts for them. A person refused there, or by Loom's catalogue read,
reads the refusal's sentence in place of the sources, a replica that is not ready says
answers are unavailable, and a catalogue Loom did not answer says the sources could not
be listed. A view is no message: it carries no metadata and is never part of a
conversation's history.

A new conversation gets the configured suggested prompts and the welcome, once per
conversation within `WELCOME_SEEN_S` on this replica, with no Loom call. A redelivery
that reaches another replica may post a second welcome: no row is stored for a message
that holds no question.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Callable
from typing import Final, Literal

from loom_chat_app import identity, inventory, logs, metrics
from loom_chat_app.adapters.base import Adapter, PlatformError, PlatformEvent, Target, ThreadRef
from loom_chat_app.admission import Refused
from loom_chat_app.catalog import Catalog, Reader
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.loom_client import LoomClient, Retry
from loom_chat_app.readiness import State
from loom_chat_app.ttl_cache import TtlCache

HOME_CONCURRENCY: Final = 8
WELCOME_SEEN_S: Final = 3600.0
WELCOME_SEEN_MAX: Final = 10_000

HomeResult = Literal["published", "refused", "unavailable", "failed"]


class Home:
    """The Home and welcome handlers of one replica."""

    def __init__(
        self,
        cfg: ChatAppConfig,
        adapter: Adapter,
        loom: LoomClient,
        readiness: Callable[[], State],
        catalog: Catalog,
        grants: identity.GrantCache,
    ) -> None:
        self._cfg = cfg
        self._adapter = adapter
        self._loom = loom
        self._readiness = readiness
        self._catalog = catalog
        self._grants = grants
        self._room = asyncio.Semaphore(HOME_CONCURRENCY)
        self._running: set[asyncio.Task[None]] = set()
        # The conversations welcomed, by (workspace, conversation, thread).
        self._welcomed: TtlCache[tuple[str, str, str], bool] = TtlCache(
            WELCOME_SEEN_S, WELCOME_SEEN_MAX
        )

    def on_event(self, ev: PlatformEvent) -> None:
        """Handle a Home open or a new conversation, after its ack, in a task of its own:
        intake reads the next event while its platform calls run."""
        task = asyncio.create_task(self.handle(ev))
        self._running.add(task)
        task.add_done_callback(self._running.discard)

    async def handle(self, ev: PlatformEvent) -> None:
        async with self._room:
            try:
                if ev.kind == "home_opened":
                    await self.home_opened(ev)
                elif ev.kind == "conversation_started":
                    await self.conversation_started(ev)
            except Exception as e:  # noqa: BLE001 — a failed Home or welcome must not end intake
                logs.warning("home_event_failed", kind=ev.kind, error=type(e).__name__)

    async def home_opened(self, ev: PlatformEvent) -> None:
        try:
            result = await self._home(ev)
        except PlatformError as e:  # the person's lookup: nothing was published
            logs.warning("home_failed", error=e.code)
            result = "failed"
        metrics.HOME_VIEWS.add(1, {"result": result})

    async def _home(self, ev: PlatformEvent) -> HomeResult:
        """Publish the person's Home, and how it went. A bot, an automation the config
        lists included, has no Home to see: it gets none, and counts refused."""
        request_id = "home-" + secrets.token_hex(6)
        limited = inventory.words("home_limited")
        if not self._readiness().ready:
            note = {"note": limited["unavailable"]}
            return await self._publish(ev, "home_limited", note, "unavailable")
        person = await self._adapter.person(ev.requester)
        who: identity.Decision | Retry = identity.decide(person, self._cfg.identity)
        if isinstance(who, identity.Skip | identity.Automation):
            return "refused"
        if isinstance(who, identity.Mapped):
            who = await identity.confirm_grant(
                who,
                self._loom,
                self._grants,
                request_id=request_id,
                required=self._cfg.identity.required_grant,
            )
        if isinstance(who, Retry) or (isinstance(who, Refused) and who.entry == "unavailable"):
            # A warning when Loom could not confirm the person, which only a Home logs, as
            # it is not tried again as a question is; an error, as a question's grant check
            # logs it, when Loom refused the app's own setup.
            log = logs.warning if isinstance(who, Retry) else logs.error
            log("grant_check_failed", request_id=request_id, reason=who.reason)
            return await self._publish(ev, "home_limited", {"note": limited["unread"]}, "failed")
        if isinstance(who, Refused):
            return await self._refused(ev, who, request_id)
        reader = Reader(ev.workspace, ev.requester, identity.asker(who))
        view = await self._catalog.view(reader, request_id=request_id)
        if view is None:
            return await self._publish(ev, "home_limited", {"note": limited["unread"]}, "failed")
        if isinstance(view, Refused):  # Loom refuses to act for the person
            return await self._refused(ev, view, request_id)
        if not view.cards:
            return await self._publish(ev, "home_limited", {"note": limited["none"]}, "published")
        return await self._publish(ev, "home", self._catalog.sources_vars(view), "published")

    async def _refused(self, ev: PlatformEvent, refused: Refused, request_id: str) -> HomeResult:
        """Publish the refusal's sentence in place of the sources, as a question of the
        person reads it."""
        vars = inventory.note_vars(refused.entry, self._cfg.ui.help_pointer, request_id)
        note = {"note": inventory.text(refused.entry, vars)}
        return await self._publish(ev, "home_limited", note, "refused")

    async def _publish(
        self, ev: PlatformEvent, entry: str, vars: dict[str, str], result: HomeResult
    ) -> HomeResult:
        """Publish `entry`, the welcome first, as the person's Home view; `result`, or
        failed when the platform refused the view."""
        vars = {"welcome": self._cfg.ui.welcome_text, **vars}
        try:
            await self._adapter.publish_home(
                ev.requester, inventory.render(self._adapter, entry, vars)
            )
        except PlatformError as e:
            logs.warning("home_publish_failed", error=e.code)
            return "failed"
        return result

    async def conversation_started(self, ev: PlatformEvent) -> None:
        """The suggested prompts and the welcome of a new conversation, once."""
        key = (ev.workspace, ev.conversation, ev.thread_key)
        if self._welcomed.get(key) is not None:
            return
        self._welcomed.put(key, True)
        if prompts := self._cfg.ui.suggested_prompts:
            try:
                await self._adapter.set_prompts(ThreadRef(ev.conversation, ev.thread_key), prompts)
            except PlatformError as e:
                logs.warning("prompts_failed", error=e.code)
        target = Target(ev.conversation, ev.thread_key)
        vars = {"welcome": self._cfg.ui.welcome_text}
        await inventory.post_untracked(self._adapter, target, "welcome", vars, part="note")
