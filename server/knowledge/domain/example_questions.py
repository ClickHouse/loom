"""A card example's answer judged: the hits each read an example may call holds, whether
they show the example's expected property, the card's place among a routing read's
catalogue hits and the share of examples that rank it first (docs/features/knowledge.md,
Example questions). Pure: the probe passes each answer as JSON, and the catalogue hits
as the routing read answers them."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal, Protocol

from server.knowledge.domain.catalog_card import ExpectedProperty, card_uri

Hit = Mapping[str, Any]
# Why hits miss a property: '' when they show it.
PropertyMiss = Literal["", "min_hits", "from_source", "contains"]
# The reason of an example whose read was refused, before the refusal's code.
CALL_REFUSED = "call_refused:"


class CatalogHit(Protocol):
    """What a catalogue hit says of the card it reads."""

    @property
    def namespace(self) -> str: ...
    @property
    def source_uri(self) -> str: ...


def hits_of(op: str, answer: Mapping[str, Any]) -> list[Hit]:
    """The hits an answer of `op` holds: `knowledge.search`'s results; the knowledge
    section's of `search.query`, since its other sections hold no source's documents; the
    one document `knowledge.get` found; the rows of `knowledge.list`. A missing key holds
    none."""
    if op == "search.query":
        found = (answer.get("knowledge") or {}).get("results")
    elif op == "knowledge.get":
        found = [answer] if answer.get("found") else []
    elif op == "knowledge.list":
        found = answer.get("rows")
    else:
        found = answer.get("results")
    return [h for h in found or () if isinstance(h, Mapping)]


def text_of(hit: Hit) -> str:
    """The text a hit shows: its title, content and content preview, each it holds."""
    return " ".join(str(hit[k]) for k in ("title", "content", "content_preview") if hit.get(k))


def check_property(hits: Sequence[Hit], prop: ExpectedProperty, source_tag: str) -> PropertyMiss:
    """The first part of `prop` the hits miss: `min_hits` for fewer hits than it asks,
    `from_source` for enough hits of which too few carry the source's tag, `contains`
    when no counted hit holds its text in any case; '' when they show it."""
    counted = [h for h in hits if not prop.from_source or source_tag in (h.get("tags") or ())]
    if len(counted) < prop.min_hits:
        return "from_source" if len(hits) >= prop.min_hits else "min_hits"
    wanted = (prop.contains or "").casefold()
    if wanted and not any(wanted in text_of(h).casefold() for h in counted):
        return "contains"
    return ""


def card_rank(catalog_hits: Iterable[CatalogHit], namespace: str, source: str) -> int:
    """The 1-based place of the first catalogue hit that reads `source`'s card in
    `namespace`, the source's own hit or one of its items', which are addressed at the
    card; 0 when none does."""
    uri = card_uri(namespace, source)
    return next(
        (
            i
            for i, h in enumerate(catalog_hits, 1)
            if h.namespace == namespace and h.source_uri == uri
        ),
        0,
    )


def hit_at_1(ranks: Iterable[int | None]) -> float | None:
    """The share of the examples a routing read ranked (a rank, not None) whose card it
    ranked first, to three places; None when it ranked none."""
    routed = [r for r in ranks if r is not None]
    return round(sum(r == 1 for r in routed) / len(routed), 3) if routed else None
