"""One page of `knowledge.catalog` (docs/features/knowledge.md, Catalogue): the entries an
answer's cards, summary lines and pushed sets make (`catalog_fill`), what each adds to a
reply as the transport measures it, and the page the entries one fill kept make.

A kept card goes in `sources`, or in `repository_sets` for a repository's document set,
with no item yet; each kept item and waiting channel goes in its card's `items` or
`pending_notice`. An entry whose card the page does not serve brings a copy of the card,
marked `continued`, placed where its first entry is: the same fields as the first time,
so a client merges pages by card.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from server.code.domain import units
from server.core.datetimes import UNIX_EPOCH, as_aware_utc
from server.knowledge.api.models_catalog import CatalogCard, PushedSet
from server.knowledge.domain.catalog_fill import (
    TYPE_RANK,
    CardId,
    Entry,
    Measure,
    Phase,
    Place,
    card_key,
    entry_cost,
    item_key,
    pending_key,
    pushed_key,
    summary_key,
)

_MS = timedelta(milliseconds=1)


def epoch_ms(at: datetime | None) -> int | None:
    """`at` in whole milliseconds since the epoch, the stats table's precision."""
    return None if at is None else (as_aware_utc(at) - UNIX_EPOCH) // _MS


def at_ms(ms: int) -> datetime:
    return UNIX_EPOCH + ms * _MS


@dataclass(frozen=True, slots=True)
class Line:
    """A source's summary line: its items counted, not listed one by one."""

    namespace: str
    source: str
    text: str


def _bare(card: CatalogCard, *, continued: bool = False) -> CatalogCard:
    """`card` with no item and no waiting channel, the lists its entries fill."""
    return card.model_copy(update={"items": [], "pending_notice": [], "continued": continued})


def entries(
    cards: Sequence[CatalogCard],
    lines: Sequence[Line],
    pushed: Sequence[PushedSet],
    ranks: Mapping[str, int],
) -> list[Entry]:
    """Every entry of an answer: each card bare, its waiting channels and its items, then
    the summary lines and the pushed sets. `ranks` orders the namespaces read; a card of
    another namespace is none of the answer's."""
    out: list[Entry] = []
    for card in cards:
        if (rank := ranks.get(card.namespace)) is None:
            continue
        kind = TYPE_RANK[card.type]
        cid: CardId = (card.namespace, card.type, card.name)
        out.append(Entry("cards", card_key(rank, card.type, card.name), _bare(card), cid))
        for waiting in card.pending_notice:
            since = epoch_ms(waiting.pending_since)
            key = pending_key(since, rank, kind, card.name, waiting.item_key)
            out.append(Entry("pending", key, waiting, cid))
        for item in card.items:
            phase: Phase = "described" if item.description else "undescribed"
            key = item_key(item.documents or 0, rank, kind, card.name, item.key)
            out.append(Entry(phase, key, item, cid))
    for line in lines:
        out.append(Entry("summary", summary_key(ranks[line.namespace], line.source), line.text))
    for pushed_set in pushed:
        rank = ranks[pushed_set.namespace]
        key = pushed_key(rank, pushed_set.documents, epoch_ms(pushed_set.newest_at), pushed_set.tag)
        out.append(Entry("pushed", key, pushed_set))
    return out


def measure() -> Measure:
    """The characters an entry adds to a reply, as `units.reply_chars` measures the MCP
    text block, each entry measured once."""
    held: dict[Place, int] = {}

    def chars(entry: Entry) -> int:
        if (cost := held.get(entry.place)) is None:
            value = entry.value
            dumped = value if isinstance(value, str) else value.model_dump(mode="json")
            cost = held[entry.place] = entry_cost(units.reply_chars(dumped))
        return cost

    return chars


@dataclass(slots=True)
class Page:
    sources: list[CatalogCard] = field(default_factory=list)
    repository_sets: list[CatalogCard] = field(default_factory=list)
    summary: list[str] = field(default_factory=list)
    pushed_sets: list[PushedSet] = field(default_factory=list)

    def place(self, card: CatalogCard) -> None:
        (self.repository_sets if card.type == "repository_set" else self.sources).append(card)


def page_of(kept: Sequence[Entry], every: Sequence[Entry]) -> Page:
    """The page of the entries `kept`, in their order; `every` holds their cards."""
    bare: dict[CardId, CatalogCard] = {
        e.card: e.value for e in every if e.phase == "cards" and e.card is not None
    }
    page = Page()
    placed: dict[CardId, CatalogCard] = {}

    def add(cid: CardId) -> CatalogCard:
        if (card := placed.get(cid)) is None:
            card = placed[cid] = _bare(bare[cid], continued=True)
            page.place(card)
        return card

    for e in kept:
        if e.phase == "cards" and e.card is not None:
            placed[e.card] = card = _bare(e.value)
            page.place(card)
        elif e.phase == "summary":
            page.summary.append(e.value)
        elif e.phase == "pushed":
            page.pushed_sets.append(e.value)
        elif e.card is not None:
            held = add(e.card)
            (held.pending_notice if e.phase == "pending" else held.items).append(e.value)
    return page
