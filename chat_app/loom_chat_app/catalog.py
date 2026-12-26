"""A person's catalogue as the sources command and the Home show it.

One `knowledge.catalog` read, acting for the person (as the app for an automation, and
naming an unmapped person), lists the sources of the answer set they may search, with
the first sentence of each description, and the channels waiting for confirmation before
Loom reads them. A waiting channel is listed only when it is public and the person is a
member: its membership is looked up on the platform, kept as long as a conversation's
members are (`audience.Directory`), and a lookup that fails leaves the channel out. One
whose wait has no recorded start shows no age. The read never follows the answer's
cursor: it shows the first page and how many more.

The view is kept per person for `CATALOG_CACHE_S` in this process, never shared between
people: two platform people who map to one Loom subject keep one each. A failed read is
not kept.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from loom_chat_app import inventory, logs
from loom_chat_app.adapters.base import ConversationRef, PlatformError
from loom_chat_app.audience import Directory
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.loom_client import Asker, LoomClient, LoomFailure
from loom_chat_app.ttl_cache import TtlCache

# How long a person's view is shown before it is read again: the bound on how stale the
# sources command and the Home may be.
CATALOG_CACHE_S: Final = 600.0
CACHE_MAX_ENTRIES: Final = 10_000
CARDS_SHOWN: Final = 20
# The waiting channels, oldest first, whose membership one view looks up.
WAITING_LOOKUPS: Final = 10
SENTENCE_CHARS: Final = 160
# The most namespaces past the home one that one `knowledge.catalog` read takes.
CATALOG_NAMESPACES_MAX: Final = 20
_DAY_S: Final = 86_400
# Where a wait with no recorded start sorts: after every dated one.
_UNDATED: Final = datetime.max.replace(tzinfo=UTC)
_SENTENCE_END: Final = re.compile(r"[.!?](?=\s|$)")


@dataclass(frozen=True)
class Card:
    namespace: str
    name: str
    sentence: str  # the description's first sentence; "" for none


@dataclass(frozen=True)
class Waiting:
    channel_id: str
    name: str
    pending_since: datetime | None  # None when Loom recorded no start of the wait


@dataclass(frozen=True)
class CatalogView:
    cards: tuple[Card, ...]  # the first `CARDS_SHOWN`, in the order Loom lists them
    more: int  # the cards past them on the page Loom answered
    namespaces: tuple[str, ...]  # the answer set's namespaces a card is of, in its order
    waiting: tuple[Waiting, ...]  # public, the person a member, the oldest first


@dataclass(frozen=True)
class Reader:
    """Whom a view is read for: the platform person, and the asker Loom reads as."""

    workspace: str
    user_id: str
    asker: Asker


def first_sentence(text: str) -> str:
    """The first sentence of `text`, on one line and at most `SENTENCE_CHARS`."""
    line = " ".join(text.split())
    if (end := _SENTENCE_END.search(line)) is not None:
        line = line[: end.end()]
    return line if len(line) <= SENTENCE_CHARS else line[: SENTENCE_CHARS - 1].rstrip() + "…"


def _since(value: object) -> datetime | None:
    try:
        when = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return when if when is None or when.tzinfo else when.replace(tzinfo=UTC)


def _pending(card: Mapping[str, Any]) -> Iterator[Waiting]:
    """The card's public channels waiting for confirmation. One whose `private` is not
    false, its field missing included, is left out."""
    for item in card.get("pending_notice") or ():
        if not isinstance(item, Mapping) or item.get("private") is not False:
            continue
        kind, _, channel = str(item.get("item_key") or "").partition(":")
        if kind == "channel" and channel:
            name = str(item.get("name") or channel).removeprefix("#")
            yield Waiting(channel, name, _since(item.get("pending_since")))


class Catalog:
    """Each person's view, read from Loom and kept for `CATALOG_CACHE_S`."""

    def __init__(
        self,
        cfg: ChatAppConfig,
        loom: LoomClient,
        directory: Directory,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = cfg
        self._loom = loom
        self._directory = directory
        self._now = now  # what a waiting channel's age is measured by
        self._answer_set = cfg.loom.answer_set
        self._body = {
            "org": cfg.loom.org,
            "namespace": cfg.loom.namespace,
            "namespaces": list(self._answer_set[1 : CATALOG_NAMESPACES_MAX + 1]),
            "include_items": False,
            "fields": ["pending_notice"],
        }
        # One process reads one answer set, so whom a view is read for keys it. A view
        # ends by `clock`, which a step of the wall clock never moves.
        self._views: TtlCache[Reader, CatalogView] = TtlCache(
            CATALOG_CACHE_S, CACHE_MAX_ENTRIES, clock=clock
        )

    async def view(self, reader: Reader, *, request_id: str) -> CatalogView | None:
        """The reader's view, as kept or read now; None when Loom did not answer."""
        if (kept := self._views.get(reader)) is not None:
            return kept
        asker = reader.asker
        try:
            body = await self._loom.call(
                "knowledge.catalog",
                self._body,
                request_id=request_id,
                on_behalf_of=asker.subject if asker.kind == "person" else None,
                unmapped_person=asker.platform_user if asker.kind == "unmapped" else "",
            )
        except LoomFailure as f:
            logs.warning("catalog_read_failed", request_id=request_id, error=f.code)
            return None
        sources = [card for card in body.get("sources") or () if isinstance(card, Mapping)]
        cards = tuple(
            Card(
                str(card.get("namespace") or ""),
                str(card.get("name") or ""),
                first_sentence(str(card.get("description") or "")),
            )
            for card in sources
        )
        listed = {card.namespace for card in cards}
        view = CatalogView(
            cards[:CARDS_SHOWN],
            max(len(cards) - CARDS_SHOWN, 0),
            tuple(ns for ns in self._answer_set if ns in listed),
            await self._waiting(sources, reader),
        )
        self._views.put(reader, view)
        return view

    async def _waiting(
        self, sources: Sequence[Mapping[str, Any]], reader: Reader
    ) -> tuple[Waiting, ...]:
        """The oldest `WAITING_LOOKUPS` public waiting channels, each once, the undated
        last, kept when the reader is a member. An automation is no platform person, so
        it has none."""
        if reader.asker.kind == "automation":
            return ()
        by_channel = {w.channel_id: w for card in sources for w in _pending(card)}
        oldest = sorted(by_channel.values(), key=lambda w: w.pending_since or _UNDATED)
        oldest = oldest[:WAITING_LOOKUPS]
        members = await asyncio.gather(*(self._member(reader, w) for w in oldest))
        return tuple(w for w, member in zip(oldest, members, strict=True) if member)

    async def _member(self, reader: Reader, waiting: Waiting) -> bool:
        ref = ConversationRef(reader.workspace, waiting.channel_id)
        try:
            return reader.user_id in await self._directory.member_ids(ref)
        except PlatformError as e:
            logs.warning("members_lookup_failed", error=e.code)
            return False

    def sources_vars(self, view: CatalogView) -> dict[str, str]:
        """The vars of a sources list: a line per card, its namespace named when the
        cards span several; how many more, linked under `ui.dashboard_url`; and the
        waiting channels with how many whole days each has waited, when Loom recorded
        when the wait began."""
        spans = len({card.namespace for card in view.cards}) > 1
        lines = [
            inventory.text(
                "sources_card",
                {
                    "name": card.name,
                    "sentence": f" — {card.sentence}" if card.sentence else "",
                    "namespace": f" ({card.namespace})" if spans else "",
                },
            )
            for card in view.cards
        ]
        more, url = "", self._cfg.ui.dashboard_url
        if view.more and url:
            more = inventory.text("sources_more", {"n": str(view.more), "url": url})
        elif view.more:
            more = inventory.text("sources_more_nolink", {"n": str(view.more)})
        waiting = ""
        if view.waiting:
            now = self._now()
            channels = [_channel_line(w, now) for w in view.waiting]
            waiting = "\n".join([inventory.text("sources_waiting", {}), *channels])
        return {"sources": "\n".join(lines), "more": more, "waiting": waiting}


def _channel_line(waiting: Waiting, now: datetime) -> str:
    """A waiting channel's line, with its age when Loom recorded when the wait began."""
    if waiting.pending_since is None:
        return inventory.text("sources_waiting_channel_undated", {"name": waiting.name})
    age = _age(waiting.pending_since, now)
    return inventory.text("sources_waiting_channel", {"name": waiting.name, "age": age})


def _age(since: datetime, now: datetime) -> str:
    days = int((now - since).total_seconds() // _DAY_S)
    words = inventory.words("sources_waiting_channel")
    if days <= 0:
        return words["today"]
    return words["one_day"] if days == 1 else f"{days} {words['days']}"
