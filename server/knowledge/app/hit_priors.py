"""The ranking preferences of a document search (`prefer`), applied to the hits its legs
ranked, before the reranker: `recent` adds a recency term to each hit's fused score, a
term of the fusion's own size that halves with every `search_prior_recent_half_life_days`
of the passage's age; `current` and `authoritative` add bounded priors, which share a
bound of `search_prior_max_boost` times the top score of the hits ranked.

A preference only reorders the hits the legs admitted: it never removes one, and a search
ordered by date applies none. `recent` is one more leg of the fusion, so it does not
apply to a ranking of one leg, whose scores are a similarity or a BM25 value. The values
come from what the ranking's head already read (`hit_documents.fill`, the lifecycles and
the replaced documents): no statement of its own. A hit whose date is unknown gets no
recency term, and one whose lifecycle was not read gets no `current` prior.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from types import MappingProxyType
from typing import Final

from server.core.evidence import Authority
from server.core.read_envelope import Applied
from server.knowledge.api.models_knowledge import KnowledgeSearchInput, _SearchHit
from server.knowledge.app import lifecycle
from server.knowledge.app.hit_copies import fresh_at
from server.knowledge.app.hit_documents import stored_at
from server.knowledge.app.hit_evidence import authority_of
from server.knowledge.domain.hit_folding import Document
from server.knowledge.domain.lifecycle import LifecycleMap
from server.knowledge.domain.search_order import relevance_key

# The share of the bound an `authoritative` prior adds, by the source's grade.
AUTHORITY_SHARE: Final[Mapping[Authority, float]] = MappingProxyType(
    {"primary": 1.0, "authoritative": 0.75, "corroborating": 0.25, "unrated": 0.0}
)
# The bounded priors, which share the bound alike when both are asked.
_PRIORS: Final = ("current", "authoritative")
_DAY_S: Final = 86_400.0  # not a setting: the seconds of a day


def served(input: KnowledgeSearchInput, *, fused: bool) -> list[str]:
    """The preferences of `input` that reorder its hits: none in an order by date, and
    `recent` only in a ranking that `fused` its legs."""
    if input.order == "recent":
        return []
    return [p for p in input.prefer if fused or p != "recent"]


def unapplied(
    input: KnowledgeSearchInput, preferred: Sequence[str], *, documents: bool = True
) -> list[Applied]:
    """`prefer` as served otherwise than sent, `preferred` being what the search serves
    (`served`): none in an order by date, whose order no preference moves
    (`order_recent`), or in a search that reads no document (`documents` off), whose
    hits carry no date or grade to weigh (`documents_unread`); without `recent` in a
    ranking of one leg (`unfused`)."""
    if list(preferred) == input.prefer:
        return []
    if input.order == "recent":
        reason = "order_recent"
    elif not documents:
        reason = "documents_unread"
    else:
        reason = "unfused"
    return [Applied(field="prefer", requested=input.prefer, served=list(preferred), reason=reason)]


def recency_term(age_days: float, *, weight: float, k: float, half_life_days: float) -> float:
    """The recency leg's term for a passage `age_days` old: what the first hit of a leg
    of `weight` adds (`weight / (k + 1)`), halved for every `half_life_days` of age."""
    return weight * math.exp2(-age_days / half_life_days) / (k + 1)


def apply_priors(
    hits: list[_SearchHit],
    prefer: Collection[str],
    *,
    lifecycles: LifecycleMap | None,
    superseded: Collection[Document],
    weights: Mapping[str, float],
    k: float,
    half_life_days: float,
    max_boost: float,
    now: datetime,
) -> None:
    """Add to each of `hits`' score the recency term (`recent`, a fused ranking's
    alone: `served`), from the date its source last changed the passage, else when it
    was written, then the priors, which share a bound of `max_boost` times the top
    score: each prior asked takes an equal part of it, the whole bound when asked alone.
    `current` adds its part for a hit whose document is neither replaced (its stored
    document in `superseded`) nor archived (by `lifecycles`, None when they were not
    read), `authoritative` its part times `AUTHORITY_SHARE` of the source's grade, so
    with both asked the grade still orders the current hits. Then sort `hits` again in
    relevance order (`relevance_key`). No hits, no change."""
    top = max((h.score for h in hits), default=0.0)
    asked = [p for p in _PRIORS if p in prefer]
    part = max_boost * max(top, 0.0) / max(len(asked), 1)
    for hit in hits:
        if "recent" in prefer and (fresh := fresh_at(hit)) is not None:
            age = max((now - fresh).total_seconds(), 0.0) / _DAY_S
            hit.score += recency_term(
                age, weight=weights["recency"], k=k, half_life_days=half_life_days
            )
        if "current" in asked and _current(hit, lifecycles, superseded):
            hit.score += part
        if "authoritative" in asked:
            hit.score += part * AUTHORITY_SHARE[authority_of(hit, lifecycles)]
    hits.sort(key=relevance_key, reverse=True)


def _current(
    hit: _SearchHit, lifecycles: LifecycleMap | None, superseded: Collection[Document]
) -> bool:
    """Whether the hit's document is known to be current: its lifecycle was read and
    holds it under no archive, and no live document replaces it."""
    if lifecycles is None or stored_at(hit) in superseded:
        return False
    return lifecycle.archive_for(hit, lifecycles) is None


__all__ = ["AUTHORITY_SHARE", "apply_priors", "recency_term", "served", "unapplied"]
