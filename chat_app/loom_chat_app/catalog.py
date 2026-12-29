"""A person's catalogue as the sources command and the Home show it.

`knowledge.catalog` reads, acting for the person (as the app for an automation, and
naming an unmapped person), list the sources of the answer set they may search, with the
first sentence of each description, and the channels waiting for confirmation before
Loom reads them. A read names the home namespace, which the op checks the caller reads,
and up to `CATALOG_NAMESPACES_MAX` more, so a larger answer set takes a read per that
many, all at once, and one that fails stops the rest. A read never follows the answer's
cursor: the view shows the first page of each and how many more. A person Loom refuses
the home namespace to reads no source here, which asking again does not change: their
view lists none. A person Loom refuses to act for, revoked or deprovisioned, gets the
refusal a question of theirs gets, and no view.

A waiting channel is listed only when it is public and the person is a member: its
membership is looked up on the platform, kept as long as a conversation's members are
(`audience.Directory`), and a lookup that fails leaves the channel out. One whose wait
has no recorded start shows no age.

The view is kept per person for `CATALOG_CACHE_S` in this process, never shared between
people: two platform people who map to one Loom subject keep one each. Callers asking for
a person's view while it is read, such as a Home open and a command, share that read. A
failed read is not kept, nor is a view a membership lookup left a channel out of by a
failure that can pass, so the channel shows once the platform answers again.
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
from loom_chat_app.admission import Refused
from loom_chat_app.audience import Directory
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.loom_client import SUBJECT_REFUSED, Asker, LoomClient, LoomFailure
from loom_chat_app.sources import utc_time
from loom_chat_app.ttl_cache import TtlCache

# How long a person's view is shown before it is read again: the bound on how stale the
# sources command and the Home may be.
CATALOG_CACHE_S: Final = 600.0
CACHE_MAX_ENTRIES: Final = 10_000
CARDS_SHOWN: Final = 20
# The waiting channels, oldest first, whose membership one view looks up.
WAITING_LOOKUPS: Final = 10
SENTENCE_CHARS: Final = 160
# The most namespaces past the home one that one `knowledge.catalog` read takes: the op's
# bound.
CATALOG_NAMESPACES_MAX: Final = 20
# The code Loom refuses a read with when whom it reads for may not read the home
# namespace, or refuses to act for the person (`LoomFailure.subject_refused`).
_REFUSED: Final = "AUTH_INSUFFICIENT"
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
    more: int  # the cards past them on the pages Loom answered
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


def _pending(card: Mapping[str, Any]) -> Iterator[Waiting]:
    """The card's public channels waiting for confirmation. One whose `private` is not
    false, its field missing included, is left out."""
    for item in card.get("pending_notice") or ():
        if not isinstance(item, Mapping) or item.get("private") is not False:
            continue
        kind, _, channel = str(item.get("item_key") or "").partition(":")
        if kind == "channel" and channel:
            name = str(item.get("name") or channel).removeprefix("#")
            since = item.get("pending_since")
            yield Waiting(channel, name, utc_time(since) if isinstance(since, str) else None)


class Catalog:
    """Each person's view, read from Loom and kept for `CATALOG_CACHE_S`."""

    def __init__(
        self,
        cfg: ChatAppConfig,
        loom: LoomClient,
        directory: Directory,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = cfg
        self._loom = loom
        self._directory = directory
        self._clock = clock  # what a waiting channel's age is measured by
        self._answer_set = cfg.loom.answer_set
        self._home, *extra = self._answer_set
        # One body per `CATALOG_NAMESPACES_MAX` namespaces past the home one, in answer-set
        # order, so one read's cards come before the next read's; within a read Loom lists
        # them in namespace and name order.
        self._bodies = [
            {
                "org": cfg.loom.org,
                "namespace": self._home,
                "namespaces": extra[start : start + CATALOG_NAMESPACES_MAX],
                "include_items": False,
                "fields": ["pending_notice"],
            }
            for start in range(0, max(len(extra), 1), CATALOG_NAMESPACES_MAX)
        ]
        # One process reads one answer set, so whom a view is read for keys it. A view
        # ends by `monotonic`, which a step of the wall clock never moves.
        self._views: TtlCache[Reader, CatalogView] = TtlCache(
            CATALOG_CACHE_S, CACHE_MAX_ENTRIES, clock=monotonic
        )
        # The view being read for each reader, which a second caller waits for, and the
        # request id it went out with, which a caller that joins it logs.
        self._reading: dict[Reader, tuple[asyncio.Task[CatalogView | Refused | None], str]] = {}

    async def view(self, reader: Reader, *, request_id: str) -> CatalogView | Refused | None:
        """The reader's view, as kept or read now, one read at a time for each reader; the
        refusal when Loom refuses to act for the person; None when Loom did not answer.
        Neither of the last two is kept. A failed read is logged under the request it went
        out with, and again under each other caller's, which that caller's reply names."""
        if (kept := self._views.get(reader)) is not None:
            return kept
        if (shared := self._reading.get(reader)) is None:
            task = asyncio.create_task(self._read(reader, request_id))
            shared = self._reading[reader] = (task, request_id)
            task.add_done_callback(lambda _: self._reading.pop(reader, None))
        reading, read_id = shared
        # A caller that stops waiting leaves the read to the others.
        view = await asyncio.shield(reading)
        if view is None and read_id != request_id:
            logs.warning("catalog_read_failed", request_id=request_id, read_request_id=read_id)
        return view

    async def _read(self, reader: Reader, request_id: str) -> CatalogView | Refused | None:
        try:
            sources = await self._sources(reader.asker, request_id)
        except LoomFailure as f:
            if f.subject_refused:
                return SUBJECT_REFUSED
            if f.code != _REFUSED:
                logs.warning("catalog_read_failed", request_id=request_id, error=f.code)
                return None
            sources = []  # the reader may not read the home namespace: no source here
        cards = tuple(
            Card(
                str(card.get("namespace") or ""),
                str(card.get("name") or ""),
                first_sentence(str(card.get("description") or "")),
            )
            for card in sources
        )
        listed = {card.namespace for card in cards}
        waiting, complete = await self._waiting(sources, reader)
        view = CatalogView(
            cards[:CARDS_SHOWN],
            max(len(cards) - CARDS_SHOWN, 0),
            tuple(ns for ns in self._answer_set if ns in listed),
            waiting,
        )
        if complete:
            self._views.put(reader, view)
        return view

    async def _sources(self, asker: Asker, request_id: str) -> list[Mapping[str, Any]]:
        """The source cards of every read's first page, the reads made at once; one that
        fails stops the others. A read after the first names the home namespace again, and
        its cards of it are left out: the first listed them."""
        reads = [
            asyncio.create_task(
                self._loom.call(
                    "knowledge.catalog",
                    body,
                    request_id=request_id,
                    on_behalf_of=asker.on_behalf_of,
                    unmapped_person=asker.unmapped_person,
                )
            )
            for body in self._bodies
        ]
        try:
            answers = await asyncio.gather(*reads)
        finally:
            for read in reads:
                read.cancel()  # still running only once another failed
        return [
            card
            for n, answer in enumerate(answers)
            for card in answer.get("sources") or ()
            if isinstance(card, Mapping) and (n == 0 or card.get("namespace") != self._home)
        ]

    async def _waiting(
        self, sources: Sequence[Mapping[str, Any]], reader: Reader
    ) -> tuple[tuple[Waiting, ...], bool]:
        """The oldest `WAITING_LOOKUPS` public waiting channels, each once, the undated
        last, kept when the reader is a member; and whether every membership lookup
        answered or failed for good. An automation is no platform person, so it has
        none."""
        if reader.asker.kind == "automation":
            return (), True
        by_channel = {w.channel_id: w for card in sources for w in _pending(card)}
        oldest = sorted(by_channel.values(), key=lambda w: w.pending_since or _UNDATED)
        oldest = oldest[:WAITING_LOOKUPS]
        members = await asyncio.gather(*(self._member(reader, w) for w in oldest))
        kept = tuple(w for w, member in zip(oldest, members, strict=True) if member)
        return kept, None not in members

    async def _member(self, reader: Reader, waiting: Waiting) -> bool | None:
        """Whether the reader is a member of the waiting channel. A lookup the platform
        refuses for good, such as of a channel it cannot find or of more members than the
        adapter reads, says no; None when the same lookup can succeed later."""
        ref = ConversationRef(reader.workspace, waiting.channel_id)
        try:
            return reader.user_id in await self._directory.member_ids(ref)
        except PlatformError as e:
            logs.warning("members_lookup_failed", error=e.code)
            return None if e.retryable else False

    def sources_vars(self, view: CatalogView) -> dict[str, str]:
        """The vars of a sources list: a line per card, its namespace named when the
        cards span several; how many more, with the address under `ui.dashboard_url`
        when set; and the waiting channels with how many whole days each has waited,
        when Loom recorded when the wait began."""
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
            now = self._clock()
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
    days = (now - since).days
    if days > 1:
        return inventory.text("sources_waiting_days", {"n": str(days)})
    return inventory.words("sources_waiting_channel")["one_day" if days == 1 else "today"]
