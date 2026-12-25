"""A search's citation prior: the served document hits reordered by the distinct citers
of each hit's document, the one reader of citation credits.

`knowledge.search` applies it to its results and `search.query` to its knowledge section,
each after every step that drops hits, so the prior reorders only the hits the reader
receives. A hit another step placed keeps its slot: a glossary passage, a noise section,
and a hit `hit_marks.apply` moved below its fresh peers (an open mark ranked it lower, or
a live document replaces it). A prior of 0 reads nothing and returns the very list it was
given. The count is read for the request's org, within the receipts' retention, and no
answer carries it: a credited hit only gains the match reason `citation_prior`. A credit
store that cannot be read, or not within the time the caller has left, keeps the served
order, noted in `degraded` (docs/features/knowledge.md, "Citation prior").
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Collection, Sequence
from typing import Any

from server.core.ch import stops_when_cut
from server.core.evidence import ordered_matches
from server.knowledge.api.models_knowledge import _SearchHit
from server.knowledge.domain import citation_prior
from server.knowledge.domain.citation_prior import REASON, Key
from server.knowledge.store import citation_credits as credits_store
from server.observability import degradations
from server.observability.budgets import request_time_left_s
from server.settings import settings

# One served field of a hit, by name: a search model's attribute or a dumped hit's key.
_Field = Callable[[Any, str], Any]

# not a setting: what `knowledge.search` keeps of its budget for the reply after the
# credit read, and the least time the read gets, so a search that spent its budget before
# the read still applies the prior from a store that answers at once
_REPLY_RESERVE_S = 0.05
_MIN_READ_S = 0.1


async def _counts(org: str, keys: Sequence[Key], within_s: float) -> dict[Key, int] | None:
    """The distinct citers of each document of `keys`; None when the store is unread or
    has not answered within `within_s` seconds (`math.inf`: no bound), a read ClickHouse
    then stops too."""
    try:
        async with asyncio.timeout(None if math.isinf(within_s) else within_s):
            with stops_when_cut():
                return await credits_store.credit_counts(
                    org, sorted(set(keys)), days=int(settings.retention_read_receipts_days)
                )
    except Exception as e:  # noqa: BLE001 — an unread or late credit store keeps the served order
        degradations.partial("citation_prior", "order_kept", e)
        return None


async def _ranked[H](
    org: str,
    hits: Sequence[H],
    prior: float,
    field: _Field,
    lowered: Callable[[H], bool],
    within_s: float,
) -> list[tuple[H, bool]] | None:
    """`hits` reordered by the prior, each with whether it carries the reason; None when
    no hit's document has a credit or the store is unread within `within_s` seconds, so
    the order stands."""

    def key(hit: H) -> Key:
        return ("document", field(hit, "namespace"), field(hit, "source_uri"))

    def level(hit: H) -> tuple[str, float] | None:
        # What ordered the hit and its value there: the reranker's score, else the fused
        # one; None for a hit a reranker ordered without a score (`builtin:openai`).
        by, rerank = field(hit, "ranked_by") or "", field(hit, "rerank_score")
        if rerank is None and by.startswith("rerank:"):
            return None
        return by, float(field(hit, "score") if rerank is None else rerank)

    def pinned(hit: H) -> bool:
        placed = field(hit, "glossary_name") or field(hit, "noise")
        return bool(placed) or field(hit, "replaced_by") is not None or lowered(hit)

    def literal(hit: H) -> bool:
        return "literal" in (field(hit, "matched_by") or ())

    counts = await _counts(org, [key(h) for h in hits], within_s)
    if not counts:
        return None
    return citation_prior.reorder(
        hits, counts, prior, key=key, level=level, pinned=pinned, literal=literal
    )


async def apply_to_models(org: str, hits: list[_SearchHit], prior: float) -> list[_SearchHit]:
    """`knowledge.search`'s results under the prior. At 0, or with no hit, the very list
    given, read and copied by nothing. The credits are read within what is left of the
    op's budget less `_REPLY_RESERVE_S`, and never less than `_MIN_READ_S`."""
    if prior <= 0 or not hits:
        return hits
    within_s = max(request_time_left_s("knowledge.search") - _REPLY_RESERVE_S, _MIN_READ_S)
    ranked = await _ranked(org, hits, prior, getattr, lambda h: h._lowered_by is not None, within_s)
    if ranked is None:
        return hits
    return [
        h.model_copy(update={"matched_by": ordered_matches([*h.matched_by, REASON])})
        if credited
        else h
        for h, credited in ranked
    ]


async def apply_to_dicts(
    org: str,
    hits: list[dict[str, Any]],
    prior: float,
    *,
    lowered: Collection[tuple[str, str, int]] = (),
    within_s: float = math.inf,
) -> list[dict[str, Any]]:
    """The same for `search.query`'s dumped knowledge hits, each keeping its keys' order.
    A dump drops the mark that ranked a hit lower: `lowered` names those hits by
    (namespace, source_uri, chunk_idx). The credits are read within `within_s` seconds,
    what is left of the search's deadline."""
    if prior <= 0 or not hits:
        return hits

    def was_lowered(hit: dict[str, Any]) -> bool:
        return (hit.get("namespace"), hit.get("source_uri"), hit.get("chunk_idx")) in lowered

    ranked = await _ranked(org, hits, prior, dict.get, was_lowered, within_s)
    if ranked is None:
        return hits
    return [
        {**h, "matched_by": ordered_matches([*(h.get("matched_by") or ()), REASON])}
        if credited
        else h
        for h, credited in ranked
    ]
