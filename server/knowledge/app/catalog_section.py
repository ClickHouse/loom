"""The `catalog` section of `search.query` and the index it ranks (docs/features/knowledge.md,
Catalogue hits).

Each card of a namespace has one line in `loom.knowledge_catalog_index`, with its vector
(`catalog.index_lines`): a source's name, kind, mode, quality tier and the first sentence
of its description, the name and description of each of at most
`catalog.INDEX_ITEMS_PER_SOURCE` items of a source shown to every reader of the namespace,
and the lines a registered provider gives, such as a live source's and its operations'.
A mirrored source's items get no line, nor do the channels of a Slack source that reads
private channels, and past INDEX_LINES_MAX lines the last items and operations of each
card get none either, every card keeping its own. A refresh writes what changed: a line
stored with the same text, model and width is not embedded again, a text another card of the
namespace already embedded reuses that vector, and a card no longer listed gets a
tombstone, purged TOMBSTONE_KEEP_DAYS later. It runs under the namespace's index lease,
after a card's description, item descriptions or contract change and a source is added
or removed, and in the governance passes, which take each due namespace
(`catalog_leg.index_due`) refreshed longest ago first by the marker row each refresh
writes with the second it started (`catalog_store.index_marker`), and turn every line of
an inactive namespace into a tombstone. One that fails or runs out of time keeps the
lines it has and marks itself incomplete, and the next pass goes on. Nothing is written
until every live replica runs the index table's migration, so every build that erases a
namespace deletes its lines.

The section admits a line whose card the query names exactly (its name or key is the
whole query, or a source card's is one of its words) or whose cosine similarity to the
query reaches `mcp_loom_search_catalog_min_similarity`; the words a line shares with the
query only order it. Exact names come first, then the reciprocal rank fusion of
similarity and shared words. A line is served only through the card its reader is shown
(`catalog.cards_for`, or a provider's card): a card, item or operation the reader may not
see is left out and counted nowhere. A query that cannot be embedded gets the cards it
names exactly, and the leg is partial. Under `sources` or `kinds` only the selected
sources' lines are read. A hit whose `next` reads a `catalog://` address the request's
`exclude` names, or whose ref it names, is left out; `dedupe` folds nothing here, since
every line is a distinct card. With `search_catalog_usage_prior_weight` above 0 the cards
the reader is shown are reordered by its own reads of them (`catalog_usage`), and a failed
read of those serves the order without them. A hit a reply budget cuts is parked by its
card and read again on the page (`serve_parked`).
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import re
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from server.auth import audience_label, reach
from server.core import governance_journal, instances, leases, tenant_pool
from server.core.background import detached_task, register_deferred_task
from server.core.ch import query_step_tag, query_tag, sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import error_code, error_kind
from server.core.evidence import MatchedBy, card_ref, ordered_matches
from server.core.hashing import sha256_text
from server.core.ifc import ITEM_ACCESS
from server.core.read_envelope import LegCoverage, NextCall, fanout_leg
from server.embedding import get_embedder
from server.embedding.bound import bounded_embed
from server.embedding.documents import fit_inputs
from server.embedding.embedder import emitted_embedding_dim
from server.knowledge.api.models_catalog import CatalogCard
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import catalog
from server.knowledge.app.knowledge_search import resolve_search
from server.knowledge.app.repo_docs import RepoSearchRequest
from server.knowledge.domain import catalog_usage
from server.knowledge.domain.catalog_card import (
    INDEX_CARD_TYPES,
    INDEX_LINE_MAX,
    INDEX_MARKER_TYPE,
    CardType,
    IndexCardType,
    card_of_key,
    card_uri,
    first_sentence,
    rung_text,
)
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import sources as source_store
from server.knowledge.store.catalog import IndexEntry
from server.llm import customer
from server.llm.embedding_route import Reads
from server.memory.api.models_loom_search import CatalogSearchHit
from server.memory.app import read_receipts
from server.memory.app.loom_search.sections import (
    SearchPlan,
    SectionResult,
    filter_skip,
    order_skip,
    time_skip,
)
from server.memory.app.search import date_window
from server.memory.domain.read_receipts import card_receipt_key
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

ROUTE = "catalog.index.refresh"
SECTION = "catalog"
# Ends the query tag of the read of the caller's own card reads.
USAGE_TAG = "search.catalog.usage"
FETCH_OP = "knowledge.get"
CANDIDATE_MAX = 200  # not a setting: index rows one section read ranks
CARDS_PER_HIT = 3  # not a setting: ranked rows read as cards per hit asked, for those not shown
NAMES_MAX = 32  # not a setting: the query's words matched as source names, and as shared words
TERM_MIN = 3  # not a setting: a shorter word orders no line
INDEX_EMBED_BATCH = 64  # not a setting: lines one embed call takes
RRF_K = 60.0  # not a setting: the k of the fusion of a card's two ranks (`rank`)
# not a setting: lines of one namespace, its cards' own first; past it the rest is not
# indexed, which bounds the vectors one search compares in the namespace
INDEX_LINES_MAX = 2_000
# not a setting: live lines one section read compares, 32 namespaces' worth: the namespaces
# of the knowledge fan-out that hold lines are taken in its order while their lines fit, and
# the leg names the rest as a trim (`namespace_bound`)
SCOPE_LINES_MAX = 32 * INDEX_LINES_MAX
TOMBSTONE_KEEP_DAYS = 30  # not a setting: a removed card's line is purged this long after removal
PURGE_KEYS_MAX = 1_000  # not a setting: keys one purge statement names
INDEX_LEASE_TTL_S = 60  # not a setting: how long the lease of a refresher that died holds on
REFRESH_BOUND_S = 20.0  # not a setting: one refresh's embedding time; the next one goes on
# Per namespace, the refresh after a change this process runs, and the namespaces changed
# again since that refresh started, which it refreshes once more when it ends.
_NOTED: dict[tuple[str, str], asyncio.Task[None]] = {}
_AGAIN: set[tuple[str, str]] = set()
# The type of the card a line is served from: a source's, which `catalog.cards_for` reads,
# for its own line and its items', a live source's registration card, which a provider
# reads, for its own line and its operations', and a composite read's card, which a
# provider reads, for its own line.
_CARD_OF_LINE: dict[IndexCardType, CardType] = {
    "source": "source",
    "item": "source",
    "registration": "registration",
    "operation": "registration",
    "composite": "composite",
}
# Punctuation around a query word, which a name it matches does not hold.
_EDGE = "\"'`.,;:!?()[]{}<>"
_TERM_RE = re.compile(r"\w[\w.-]*\w|\w")


@dataclass(frozen=True, slots=True)
class RankedCard:
    """One index line the query matched, as the section ranks it."""

    namespace: str
    card_type: IndexCardType
    card_key: str
    name: str
    item_key: str = ""
    similarity: float | None = None  # None when the query had no vector
    lexical: int = 0  # the query's words the line holds
    exact: bool = False
    score: float = 0.0

    @property
    def card(self) -> str:
        """The card a hit fetches: an item's source."""
        return card_of_key(self.card_key, self.item_key)

    @property
    def key(self) -> str:
        """The card's key in `rank`'s scores: `<namespace>:<card_type>:<card_key>`. The
        namespace is part of it, since a search over several namespaces can rank a card of
        the same type and key in each."""
        return f"{self.namespace}:{self.card_type}:{self.card_key}"

    @property
    def ref(self) -> str:
        """The ref of the card's hit (`card_ref`)."""
        return card_ref(self.namespace, self.card_type, self.card_key)

    @property
    def matched_by(self) -> list[MatchedBy]:
        """How the query matched the card: `key` for an exact name, else `meaning` (the
        floor admitted it), with `words` when its line holds a word of the query."""
        if self.exact:
            return ["key"]
        return ordered_matches(("meaning", "words") if self.lexical else ("meaning",))


@dataclass(frozen=True, slots=True)
class _Shown:
    """A ranked card its reader is shown, with its hit and the card a read of the hit
    counts under: the namespace and receipt key of the card at its `source_uri`, the one
    its `next` fetches, or for an operation its live source's card."""

    card: RankedCard
    hit: CatalogSearchHit
    read_key: catalog_usage.ReadKey

    @property
    def exact(self) -> bool:
        return self.card.exact

    @property
    def score(self) -> float:
        return self.card.score

    @property
    def place(self) -> tuple[str, str, str]:
        return _place(self.card)


def exact_names(query: str) -> tuple[str, list[str]]:
    """The names a query matches exactly: the lowered query, which names any card, and
    each of its words, the punctuation around a word left out, at most NAMES_MAX, which
    name a source's card alone."""
    whole = " ".join(query.lower().split())
    words = (w.strip(_EDGE) for w in whole.split())
    return whole, list(dict.fromkeys(w for w in words if w))[:NAMES_MAX]


def terms(query: str) -> list[str]:
    """The lowered words of a query that order the lines holding them."""
    found = (t for t in _TERM_RE.findall(query.lower()) if len(t) >= TERM_MIN)
    return list(dict.fromkeys(found))[:NAMES_MAX]


def candidate(row: Mapping[str, Any]) -> RankedCard | None:
    """A candidate row of `search_index` or `search_exact`; None for a card type this
    build does not serve. A row with no `similarity` was matched with no vector, by an
    exact name."""
    card_type = str(row["card_type"])
    if card_type not in INDEX_CARD_TYPES:
        return None
    similarity = row.get("similarity")
    return RankedCard(
        namespace=str(row["namespace"]),
        card_type=card_type,
        card_key=str(row["card_key"]),
        name=str(row["name"]),
        item_key=str(row["item_key"]),
        similarity=None if similarity is None else float(similarity),
        lexical=int(row["lexical"]),
        exact=bool(row.get("exact", True)),
    )


def _place(c: RankedCard) -> tuple[str, str, str]:
    return c.namespace, c.card_type, c.card_key


def rank(cards: Sequence[RankedCard], *, min_similarity: float) -> list[RankedCard]:
    """The admitted `cards`, best first. A card is admitted when it is named exactly or
    its similarity reaches `min_similarity`: shared words alone admit none, or a common
    word would bring every card. Its score is the reciprocal rank fusion of its rank by
    similarity and, when it shares a word with the query, by shared words (`RRF_K`). Exact
    names first, then by score, then by namespace, type and key."""
    kept = [
        c for c in cards if c.exact or (c.similarity is not None and c.similarity >= min_similarity)
    ]
    score = dict.fromkeys((c.key for c in kept), 0.0)
    similar = sorted(
        (c for c in kept if c.similarity is not None),
        key=lambda c: (-(c.similarity or 0.0), _place(c)),
    )
    shared = sorted((c for c in kept if c.lexical > 0), key=lambda c: (-c.lexical, _place(c)))
    for ordered in (similar, shared):
        for position, c in enumerate(ordered, 1):
            score[c.key] += 1.0 / (RRF_K + position)
    ranked = (replace(c, score=score[c.key]) for c in kept)
    return sorted(ranked, key=lambda c: (not c.exact, -c.score, _place(c)))


class CatalogSection:
    """The catalogue cards the query names or means, over the namespaces of the knowledge
    section's scope (`scope`). It needs words, and a request that filters by literal
    text, tags, dates, review or an entity type, or orders by date, is left out: a card
    holds none of them and is ranked by relevance alone. A source filter keeps the
    selected sources' cards. A request at another time is left out too, since a card is
    read as it is now. It runs beside the other sections (`run_sections`), and
    `mcp_loom_search_catalog_enabled` turns it off."""

    name = SECTION

    def applies(self, plan: SearchPlan) -> LegCoverage | None:
        if not settings.mcp_loom_search_catalog_enabled:
            return LegCoverage(leg=self.name, state="skipped", reason="not_configured")
        if (skipped := time_skip(self.name, plan)) is not None:
            return skipped
        asked = plan.input
        if (
            asked.reviewed_only
            or asked.entity_type is not None
            or asked.tags
            or asked.exclude_tags
            or date_window.asked(asked)
        ):
            return LegCoverage(leg=self.name, state="skipped", reason="filtered_out")
        # A filter first, then the words and the order (`order_skip`), as every section
        # checks them: a source filter keeps the selected sources' cards, and cards are
        # ranked by relevance alone.
        return filter_skip(self.name, plan, sources=True) or order_skip(self.name, plan)

    async def run(self, plan: SearchPlan) -> SectionResult:
        read = await scope(plan)
        sources = None
        if plan.selection is not None:
            sources = frozenset(s.source_id for s in plan.selection.sources)
        hits, failed = await search(
            plan.org,
            read.namespaces,
            plan.query,
            top_k=plan.top_k,
            sources=sources,
            seen=plan.exclude.cards,
        )
        if read.unread:  # the knowledge fan-out's own limit, which its leg names too
            leg = fanout_leg(self.name, [*read.trimmed, *read.unread])
        else:  # a bound of this section's, which leaves the answer complete
            leg = LegCoverage(leg=self.name, state="searched")
            if read.trimmed:
                leg.reason, leg.namespaces = "namespace_bound", read.trimmed
        if failed:  # the exact names alone; the namespaces left out stay named
            leg.state, leg.reason = "partial", failed
        return SectionResult(self.name, {"results": hits}, leg)


@dataclass(frozen=True, slots=True)
class Scope:
    namespaces: list[str]  # those the section reads: each holds a live line
    trimmed: list[str]  # those holding lines past SCOPE_LINES_MAX
    unread: list[str]  # those the knowledge fan-out's limit left out


async def scope(plan: SearchPlan) -> Scope:
    """The namespaces the section reads and those it leaves out, of the knowledge
    section's scope (`knowledge_search.resolve_search`: the fan-out of
    `knowledge_search_fanout_kinds`, which reaches the collections a source may be kept
    in, or a collection and the collections inside it under `this`). Those that hold a
    live line are taken in its order while their lines total SCOPE_LINES_MAX at most; the
    rest of them are trimmed, and one with no line is not read. The scope `build_plan`
    resolved for the knowledge section is read as it is, else the one it resolved under
    the request's `sources` and `kinds` (`SearchPlan.source_scope`), which holds the
    namespaces of the selected sources alone. It is resolved here only when the request
    sends neither, and the knowledge section does not run or its resolution failed."""
    known = plan.knowledge[0] if plan.knowledge is not None else None
    request = (
        known.base
        if isinstance(known, RepoSearchRequest)
        else await resolve_search(
            KnowledgeSearchInput(
                org=plan.org,
                namespace=plan.namespace,
                query=plan.query,
                namespace_scope=plan.namespace_scope,
            ),
            scope=plan.source_scope,
        )
    )
    held = await catalog_store.live_lines(plan.org, request.namespaces)
    taken: list[str] = []
    trimmed: list[str] = []
    lines = 0
    for ns in dict.fromkeys(n for n in request.namespaces if held.get(n)):
        if trimmed or lines + held[ns] > SCOPE_LINES_MAX:
            trimmed.append(ns)
        else:
            taken.append(ns)
            lines += held[ns]
    return Scope(taken, trimmed, list(request.skipped))


async def search(
    org: str,
    namespaces: Sequence[str],
    query: str,
    *,
    top_k: int,
    sources: Collection[str] | None = None,
    seen: Collection[str] = frozenset(),
) -> tuple[list[CatalogSearchHit], str | None]:
    """At most `top_k` hits of `query` over `namespaces` as the caller is shown them, only
    of the source ids in `sources` when given and none whose `next` reads an address of
    `seen` (an item's reads its source's card) or whose ref `seen` names, reordered by the
    caller's own reads when `search_catalog_usage_prior_weight` is above 0 (`_by_usage`);
    and the error code of a failed embed, None when it did not fail. No namespace, nothing
    embedded."""
    if not namespaces or (sources is not None and not sources):
        return [], None
    (whole, names), shared = exact_names(query), terms(query)
    floor = float(settings.mcp_loom_search_catalog_min_similarity)
    selected = None if sources is None else sorted(sources)
    embedder = get_embedder()
    failed: str | None = None
    try:
        vector = await bounded_embed(embedder, query, reads=Reads.of(org, namespaces))
    except Exception as e:  # noqa: BLE001 — a query with no vector still finds the cards it names
        failed = error_code(e)
        rows = await catalog_store.search_exact(
            org,
            namespaces,
            whole=whole,
            words=names,
            terms=shared,
            sources=selected,
            cap=CANDIDATE_MAX,
        )
    else:
        rows = await catalog_store.search_index(
            org,
            namespaces,
            vector,
            whole=whole,
            words=names,
            terms=shared,
            model=embedder.model_name,
            floor=floor,
            sources=selected,
            cap=CANDIDATE_MAX,
        )
    found = [c for r in rows if (c := candidate(r)) is not None]
    if seen:  # a card's ref is computed only when `exclude` names any card
        found = [c for c in found if not _excluded(c, seen)]
    ranked = rank(found, min_similarity=floor)
    weight = float(settings.search_catalog_usage_prior_weight)
    if weight > 0 and not read_receipts.card_reads_readable():
        weight = 0.0  # the caller's own reads cannot be read, so none moves a card
    shown_max = top_k
    if weight > 0:
        # The prior can lift a card from past `top_k`: the exact names are shown, then
        # every card it can move.
        shown_max = max(top_k, catalog_usage.PRIOR_TOP + sum(c.exact for c in ranked))
    shown = await _served(org, ranked[: CARDS_PER_HIT * shown_max], shown_max)
    if weight > 0 and shown:
        shown = await _by_usage(org, shown, weight)
    return [s.hit for s in shown[:top_k]], failed


async def _by_usage(org: str, shown: list[_Shown], weight: float) -> list[_Shown]:
    """`shown` reordered by the caller's own reads of the cards it can move
    (`catalog_usage`): only those cards, every one shown to the caller, are asked for.
    A failed read serves `shown` as it is, since the order grants no access."""
    window = catalog_usage.prior_window(shown)
    try:
        with query_step_tag(USAGE_TAG):
            reads = await read_receipts.card_reads(
                org, [s.read_key for s in window], days=catalog_usage.USAGE_WINDOW_DAYS
            )
    except Exception as e:  # noqa: BLE001 — a failed read of the card reads serves the order without them
        degradations.partial("search.query", "catalog_usage_unread", e)
        return shown
    return catalog_usage.apply_prior(shown, catalog_usage.usage_shares(reads), weight=weight)


def _excluded(c: RankedCard, seen: Collection[str]) -> bool:
    """Whether `seen` names the hit of `c`: by its ref, or by the `catalog://` address its
    `next` reads. An item's reads its source's card, a registration's its own, and an
    operation's none, since it calls the operation."""
    if c.ref in seen:
        return True
    if c.card_type == "operation":
        return False
    return card_uri(c.namespace, c.card, _CARD_OF_LINE[c.card_type]) in seen


async def _source_cards(
    org: str, namespaces: Sequence[str], sources: Sequence[str], *, items: bool
) -> list[CatalogCard]:
    """The cards of `sources` as the reader is shown them: with their items when `items`,
    else the parts a hit shows alone, which read no item, count or mirror."""
    if not sources:
        return []
    return await catalog.cards_for(
        org,
        namespaces,
        sources=sources,
        include_items=items,
        parts=frozenset({"items", "mode"} if items else {"mode"}),
    )


async def _provided(org: str, namespaces: Sequence[str], names: Sequence[str]) -> list[CatalogCard]:
    """The providers' cards named in `names`, the only ones they build; none for no name."""
    return await catalog.provided_cards(org, namespaces, sources=names) if names else []


async def _served(org: str, ranked: Sequence[RankedCard], limit: int) -> list[_Shown]:
    """The first `limit` of `ranked` the reader is shown, each with its hit from its card
    and its audience label (`_label`), noted in the request's ref book for a cut to park. A
    hit's card is a source's, or a provider's for a line of another type, found by its type
    as well as its name, since cards of two types may share a name."""
    if not ranked:
        return []
    namespaces = sorted({r.namespace for r in ranked})
    itemed = sorted({r.card for r in ranked if r.card_type == "item"})
    alone = sorted({r.card for r in ranked if r.card_type == "source"} - set(itemed))
    others = sorted({r.card for r in ranked if _CARD_OF_LINE[r.card_type] != "source"})
    with_items, plain, provided = await asyncio.gather(
        _source_cards(org, namespaces, itemed, items=True),
        _source_cards(org, namespaces, alone, items=False),
        _provided(org, namespaces, others),
    )
    cards = {(c.namespace, c.type, c.name): c for c in [*plain, *with_items, *provided]}
    shown: list[_Shown] = []
    for r in ranked:
        card = cards.get((r.namespace, _CARD_OF_LINE[r.card_type], r.card))
        if card is not None and (hit := _hit(r, card)) is not None:
            shown.append(_Shown(r, hit, (card.namespace, card_receipt_key(card.type, card.name))))
            if len(shown) == limit:
                break
    await _label(org, [s.hit for s in shown])
    _note(shown)
    return shown


async def _label(org: str, hits: Sequence[CatalogSearchHit]) -> None:
    """Set each of `hits`' audience label, from one lookup over their namespaces: its
    namespace's as the request reads it (`audience_labels`), but `item_access` for an
    operation's under no audience that narrows the read. Read so, its live source's card
    lists the operations the caller's role and subject admit, which another reader of the
    namespace may not be admitted to, and the hit does not say which. Under an audience
    that narrows the read, the card lists only an operation every reader of the namespace
    may call (`LiveReach.audience_admits`), of a source that reads no person's account
    (`cards._admitted`), so the namespace's label holds for it as for the card."""
    narrowed = reach.narrowed()
    named = {h.namespace for h in hits if narrowed or h.type != "operation"}
    labels = await audience_label.audience_labels(org, named) if named else {}
    for h in hits:
        h.audience_label = (
            ITEM_ACCESS if h.type == "operation" and not narrowed else labels[h.namespace]
        )


def _note(shown: Sequence[_Shown]) -> None:
    """Note each shown card by its hit's ref in the request's ref book, when one is bound:
    a cut parks a dropped hit as its card."""
    # Imported here: `parked` imports the sections, this one among them.
    from server.memory.app.loom_search import parked

    if parked.noting():
        for s in shown:
            c = s.card
            parked.note(
                SECTION,
                s.hit.ref,
                parked.catalog_ref(c.namespace, c.card_type, c.card_key, c.item_key),
            )


async def serve_parked(
    org: str, namespaces: Collection[str], refs: Sequence[tuple[int, Mapping[str, Any]]]
) -> tuple[list[tuple[int, dict[str, Any]]], int]:
    """The hits of the parked card refs `refs`, each `(index, ref)`, as the reader is
    shown the cards now, in parked order, each matched as it was when parked; and how
    many failed: a card gone or no longer shown, one whose ref is malformed, or one of a
    namespace not among `namespaces`, those the caller reads now."""
    # A parked list holds one ref per card, so its place names the ref.
    at: dict[tuple[str, str, str], tuple[int, list[MatchedBy]]] = {}
    ranked: list[RankedCard] = []
    for i, ref in refs:
        parked_card = _parked_card(ref)
        if parked_card is not None and parked_card.namespace in namespaces:
            at[_place(parked_card)] = (i, ordered_matches(ref.get("matched_by") or ()))
            ranked.append(parked_card)
    served: list[tuple[int, dict[str, Any]]] = []
    for s in await _served(org, ranked, len(ranked)):
        i, matched = at[s.place]
        served.append((i, s.hit.model_copy(update={"matched_by": matched}).model_dump()))
    return served, len(refs) - len(served)


def _parked_card(ref: Mapping[str, Any]) -> RankedCard | None:
    """The card a parked ref names, `[type, key, item key]` in its namespace; None for a
    ref of another form or of a card type this build does not serve."""
    card = ref.get("card")
    if not (isinstance(card, list) and len(card) == 3 and all(isinstance(p, str) for p in card)):
        return None
    card_type, key, item_key = card
    if card_type not in INDEX_CARD_TYPES or not key:
        return None
    return RankedCard(str(ref.get("ns") or ""), card_type, key, "", item_key)


def _operation_hit(r: RankedCard, card: CatalogCard) -> CatalogSearchHit | None:
    """The hit of an operation's line from its live source's card, the card its
    `source_uri` names, whose `next` is the card's call of the operation: its golden
    parameters, for the audience the search named. None when the card does not list it,
    as for an operation the reader's role or subject is not admitted to, and under an
    audience that narrows the request for one its spec keeps to a role or a subject
    (`LiveReach.audience_admits`), for every one that reads a person's account, by its own
    credential mode or else its source's, and for every one in a namespace
    `LiveReach.admits` does not admit, such as a bot's working namespace in its delegated
    or strict run that the audience does not read (`cards._admitted`)."""
    ops = card.live.operations if card.live is not None else []
    op = next((o for o in ops if o.id == r.item_key), None)
    if op is None:
        return None
    return CatalogSearchHit(
        type="operation",
        name=op.address,
        namespace=card.namespace,
        kind=op.kind,
        description=first_sentence(op.description or op.title, INDEX_LINE_MAX) or None,
        mode=rung_text(card.mode.computed) if card.mode is not None else None,
        state=card.state,
        source_uri=card_uri(card.namespace, card.name, card.type),
        ref=r.ref,
        matched_by=r.matched_by,
        probe_state=op.probe_state,
        next=op.example,
    )


def _hit(r: RankedCard, card: CatalogCard) -> CatalogSearchHit | None:
    """The hit of `r` from the card its reader is shown; None for an item or an operation
    it is not."""
    if r.card_type == "operation":
        return _operation_hit(r, card)
    name, description, full = card.name, card.description, True
    if r.item_key:
        item = next((i for i in card.items if i.key == r.item_key), None)
        if item is None:
            return None
        name, description, full = item.name, item.description, item.visibility == "full"
    uri = card_uri(card.namespace, card.name, card.type)
    return CatalogSearchHit(
        type=r.card_type,
        name=name,
        namespace=card.namespace,
        kind=card.kind,
        description=first_sentence(description, INDEX_LINE_MAX) if full and description else None,
        mode=rung_text(card.mode.computed) if full and card.mode is not None else None,
        state=card.state,
        source_uri=uri,
        ref=r.ref,
        matched_by=r.matched_by,
        next=NextCall(
            op=FETCH_OP,
            arguments={"source_uri": uri, "namespace": card.namespace, **reach.sent_argument()},
        ),
    )


def index_lease(org: str, namespace: str) -> str:
    return f"catalog-index:{org}:{namespace}"


@asynccontextmanager
async def index_leases(
    org: str, namespaces: Sequence[str], *, wait_s: float
) -> AsyncIterator[None]:
    """Hold every namespace's index lease, waiting up to `wait_s` for each: a refresh that
    read a namespace before its sources went then writes nothing beside the block."""
    names = [index_lease(org, ns) for ns in dict.fromkeys(namespaces)]
    async with leases.cluster_leases(names, ttl_s=INDEX_LEASE_TTL_S, wait_s=wait_s):
        yield


async def refresh_index(
    org: str,
    namespace: str,
    *,
    stop_at: float | None = None,
    retired: bool = False,
    wait_s: float = 0.0,
) -> bool:
    """The namespace's index brought to its cards under its index lease, embedding until
    REFRESH_BOUND_S after the lease is taken or `stop_at` (monotonic), whichever is first:
    a wait for the lease takes none of the embedding's time. A `retired`
    namespace, one whose directory row is inactive, has no card: each of its lines becomes
    a tombstone, with no card read and nothing embedded. Its directory row is read again
    under the lease, and a namespace active again by then is refreshed as one. False, with
    nothing read, until every live replica runs the index table's migration, and while
    another refresh holds the lease past `wait_s`. A read, an embed or a write that fails
    raises, keeping the lines written so far."""
    with query_tag(ROUTE), customer.for_org(org, namespace=namespace):
        if not await instances.fleet_at_cached(catalog_store.INDEX_MIGRATION):
            return False
        try:
            async with leases.cluster_lease(
                index_lease(org, namespace), ttl_s=INDEX_LEASE_TTL_S, wait_s=wait_s
            ):
                bound = time.monotonic() + REFRESH_BOUND_S
                stop = bound if stop_at is None else min(bound, stop_at)
                # The caller read the directory row before the lease: a namespace restored
                # since has its cards again.
                if retired:
                    retired = bool(await source_store.inactive_namespaces([(org, namespace)]))
                await _refresh(org, namespace, stop, retired=retired)
        except leases.LeaseBusy:
            return False
    return True


def _stored(entry: IndexEntry | None, line: catalog.IndexLine, model: str, dim: int) -> bool:
    """Whether `entry` holds `line` as `model` embeds it now."""
    return (
        entry is not None
        and not entry.removed
        and entry.line_sha256 == sha256_text(line.line)
        and entry.model == model
        and entry.dim == dim
        and (entry.name, entry.source_id, entry.item_key)
        == (line.name, line.source_id, line.item_key)
    )


async def _refresh(org: str, namespace: str, stop_at: float, *, retired: bool) -> None:
    """Tombstones first, then the purge of old ones, then each changed line (`_embed`),
    then the namespace's marker (`_mark`): written again whether the lines changed, the
    embedding ran out of time or a read or an embed failed, so the next pass takes the
    namespaces refreshed longest ago first. A refresh that raised, stopped embedding at
    `stop_at` or left tombstones past their keep marks itself incomplete, and the next
    pass takes the namespace again (`catalog_leg.index_due`). Its reads are sequential:
    the refresh a write starts may land on a replica that has not seen that write, and
    would write a finished marker over the state from before it."""
    # The marker's time: when the refresh started, to the second, so a registry write while
    # it reads the cards is no older than the marker and the lane takes the namespace again.
    started = utc_now().replace(microsecond=0)
    # Whether the index keeps a row of the namespace besides its marker, and whether it
    # holds the marker. A failed attempt writes the marker, which records it, so `held`
    # stays true until the refresh knows.
    held, marked, complete = True, False, False
    try:
        with sequential_reads():
            have, marked = await catalog_store.read_index(org, namespace)
            lines = [] if retired else await catalog.index_lines(org, namespace)
        lines = lines[:INDEX_LINES_MAX]
        want = {(line.card_type, line.card_key): line for line in lines}
        gone = [k for k, entry in have.items() if k not in want and not entry.removed]
        await catalog_store.write_index(
            [
                catalog_store.index_row(
                    org, namespace, card_type=t, card_key=k, name="", removed=True
                )
                for t, k in gone
            ]
        )
        cutoff = utc_now() - timedelta(days=TOMBSTONE_KEEP_DAYS)
        old = [k for k, e in have.items() if e.removed and k not in want and e.written_at < cutoff]
        purged = old[:PURGE_KEYS_MAX]
        with governance_journal.not_journalled("knowledge.catalog_index_purge"):
            await catalog_store.purge_index_tombstones(org, namespace, purged, cutoff=cutoff)
        held = bool(want) or bool(have.keys() - set(purged))
        embedded = await _embed(org, namespace, want, have, stop_at)
        complete = embedded and len(old) <= PURGE_KEYS_MAX
    finally:
        await _mark(org, namespace, held=held, marked=marked, at=started, complete=complete)


async def _mark(
    org: str, namespace: str, *, held: bool, marked: bool, at: datetime, complete: bool
) -> None:
    """The namespace's marker written at `at`, `complete` or not, while its index `held` a
    line or a tombstone, or the refresh failed, else purged when it is `marked`: a
    namespace whose index holds no row leaves the lane, unless an active source of it
    lists it there."""
    if held:
        marker = catalog_store.index_marker(org, namespace, at=at, complete=complete)
        await catalog_store.write_index([marker])
        return
    if not marked:
        return
    with governance_journal.not_journalled("knowledge.catalog_index_purge"):
        await catalog_store.purge_index_tombstones(
            org, namespace, [(INDEX_MARKER_TYPE, "")], cutoff=utc_now()
        )


async def _embed(
    org: str,
    namespace: str,
    want: Mapping[tuple[IndexCardType, str], catalog.IndexLine],
    have: Mapping[tuple[str, str], IndexEntry],
    stop_at: float,
) -> bool:
    """Each changed line of `want`: those whose text has a stored vector, then the rest,
    one embed call and one write per INDEX_EMBED_BATCH texts, none started past
    `stop_at`. A line is bounded in characters, so one past the embedder's limit is
    embedded cut (`fit_inputs`) and stored whole. False when it stopped there with lines
    left."""
    if not want:
        return True
    embedder = get_embedder()
    # The width the model emits, probed once in a process that did not at boot: the
    # configured one may be stale, and a line stored at another width is embedded again.
    model, dim = embedder.model_name, await emitted_embedding_dim()
    by_text: dict[str, list[catalog.IndexLine]] = defaultdict(list)
    for key, line in want.items():
        if not _stored(have.get(key), line, model, dim):
            by_text[line.line].append(line)
    if not by_text:
        return True
    shas = {text: sha256_text(text) for text in by_text}
    stored = await catalog_store.vectors_by_line(
        org, namespace, model=model, dim=dim, shas=list(shas.values())
    )
    reused = {text: stored[sha] for text, sha in shas.items() if sha in stored}
    await _write(org, namespace, by_text, reused, model)
    for batch in itertools.batched([t for t in by_text if t not in reused], INDEX_EMBED_BATCH):
        if time.monotonic() >= stop_at:
            return False
        vectors = await embedder.embed_many(await fit_inputs(embedder, batch, path="catalog"))
        await _write(org, namespace, by_text, dict(zip(batch, vectors, strict=True)), model)
    return True


async def _write(
    org: str,
    namespace: str,
    by_text: Mapping[str, Sequence[catalog.IndexLine]],
    vectors: Mapping[str, Sequence[float]],
    model: str,
) -> None:
    """The rows of every line whose text `vectors` holds."""
    await catalog_store.write_index(
        [
            catalog_store.index_row(
                org,
                namespace,
                card_type=line.card_type,
                card_key=line.card_key,
                name=line.name,
                source_id=line.source_id,
                item_key=line.item_key,
                line=line.line,
                model=model,
                embedding=vector,
            )
            for text, vector in vectors.items()
            for line in by_text[text]
        ]
    )


async def _refresh_noted(org: str, namespace: str) -> None:
    # The org's work, which no request holds: its key in the pools' tenant reserve.
    # `refresh_index` names the org (`customer.for_org`), so under the Postgres authority
    # every statement of it carries the org's quota key.
    tenant_pool.set_key(org)
    key = (org, namespace)
    while True:
        try:
            # A governance refresh holding the lease read the cards before the change: this
            # one waits for it, or the change would wait a whole lane round.
            await refresh_index(org, namespace, wait_s=INDEX_LEASE_TTL_S)
        except Exception as e:  # noqa: BLE001 — a failed refresh keeps the old lines; the governance pass refreshes again
            log.warning("catalogue index: not refreshed after a change: %s", error_kind(e))
        if key not in _AGAIN:
            _NOTED.pop(key, None)
            return
        _AGAIN.discard(key)


def start_refresh(org: str, namespace: str) -> None:
    """The namespace's index refreshed beside the call that changed a card, which does not
    wait. A refresh that holds the lease may have read the lines before the change, so this
    one waits for it up to INDEX_LEASE_TTL_S and then reads them again: two changes in a row
    both reach the index. A process runs one such refresh per namespace: the changes that
    come while it waits or runs cost one more refresh between them, when it ends. The
    refresh belongs to no request: it counts under the org's key in the pools' tenant
    reserve."""
    key = (org, namespace)
    running = _NOTED.get(key)
    if running is not None and not running.done():
        _AGAIN.add(key)
        return
    _AGAIN.discard(key)
    _NOTED[key] = register_deferred_task(
        detached_task(_refresh_noted(org, namespace), name="catalog-index")
    )
