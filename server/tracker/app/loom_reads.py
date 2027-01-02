"""The edges of a tracker binding's bound items over Loom's store, read by the items' own
address keys.

A reader that follows the links of items it names (`edges_from`, the duplicate, fix and
release blocker reads) takes them here, never from the `edges` projection, which joins
every strong link of the binding: the keyed read of `item_link_ends` scales with the
items' own links. Each link's far end is resolved as a links read resolves it (aliases,
the reader's reach and label scope), and an end the caller cannot read is dropped with its
link and never counted. Only strong links of a relation the binding's spec maps, between
items of the spec's families in the namespace's containers, are edges. An item stored in
a restricted read namespace or its shadow is private: as the item reads' scope clause
admits its row (`scope.scope_sql`), it is a seed or an end only on a restricted tracker
namespace whose audience holds its container.

The ops that answer about an item's document answer from Loom's own reads: an item's
evidence and a subject's links from `knowledge.get` (`fetch`, `graph_edges`), similar items
from `search.query`'s knowledge section (`similar`), each called in-process under the
caller's reach and in its own copy of the request's context. Each call is addressed to a
read namespace the caller reads, as the binding's read scope checked it. knowledge.get
checks every item's namespace but the addressed one as a namespace a call names
(`fetch_items.authorize_items`), which leaves the audit row of a restricted one, so the
addressed one is checked the same way before the call. search.query checks each name it
is sent as a read, which leaves no audit row, so its addressed namespace leaves none
either, as the binding's own item reads leave none. None is addressed to the tracker
namespace: a reader of a repository linked to a standard tracker namespace reaches it
with no role on it (`binding.authorized_tracker_namespace`), and a call addressed there
would read it as authorized. A context variable the called op sets, such as its budget
shape, stays its own, and `knowledge.get` records its own read receipts. What the
variables hold is shared: the degradations, the namespaces served and the handler checks
the called op notes join this op's, whose reply is labelled from them. A binding's health
(`health`) counts what it holds under the caller's reach, one bounded statement per
figure.
"""

from __future__ import annotations

import asyncio
import bisect
import functools
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from server.core import naming
from server.core.datetimes import as_aware_utc, to_naive_utc, utc_now
from server.core.read_envelope import SERVED_STATES
from server.knowledge.api.models_docset import URI_PREFIXES_MAX
from server.knowledge.api.models_knowledge import (
    NAMED_NAMESPACES_MAX,
    FetchItem,
    KnowledgeGetInput,
    KnowledgeGetOutput,
)
from server.knowledge.api.models_links import GraphEdge, LinksRequest
from server.knowledge.app import fetch_items, item_links_read
from server.knowledge.app.item_links_read import NodeLinks, SeedRef
from server.knowledge.domain.search_order import recent_words
from server.memory.api.models_loom_search import SearchInput, SearchOutput
from server.observability import degradations
from server.settings import settings
from server.tracker.api.models import StoreHealth, TrackerSimilarInput
from server.tracker.app import loom_gate
from server.tracker.domain import sources, store_loom
from server.tracker.domain.columns import COLUMNS_READ
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.domain.namespaces import TrackerNamespace, split_source_id
from server.tracker.domain.scope import ReadScope
from server.tracker.domain.similar import RRF_K
from server.tracker.domain.sources import DbSource
from server.tracker.domain.store_loom import EDGE_TYPE, ITEM_TABLE, Family, StoreSpec
from server.tracker.store.source.base import require_live_serve

logger = logging.getLogger(__name__)

# Refs one link read starts from.
REFS_PER_READ: Final = 64
# The edges a reader call answers at most.
# not a setting: an external binding's `edges_from` answers at most as many (its
# statement's LIMIT), and a binding on Loom's store serves the same contract
EDGES_MAX: Final = 2000
# The characters of the query a similar search sends: the item's title and body, the
# caller's text and frames. Not a setting: the delegation's own bound.
SIMILAR_QUERY_CHARS: Final = 4000
# The fields of an item's evidence, beside the `source_uri` and `namespace` every
# knowledge.get item carries: no text is read.
EVIDENCE_FIELDS: Final = ("title", "source_link", "created_at", "authority", "synced_from")
# The family of each kind tracker.similar takes; an incident is in none.
FAMILY_OF_KIND: Final[Mapping[str, Family]] = {"issue": "issue", "pr": "change"}
_KIND_OF_FAMILY: Final[Mapping[Family, str]] = {f: k for k, f in FAMILY_OF_KIND.items()}


def _container(ref: str) -> str:
    return ref.partition("#")[0]


@dataclass(frozen=True)
class ItemReach:
    """Which items a binding's reader sees, as its item reads see them: stored in a read
    namespace the caller reads or its shadow (never a mirrored copy), in one of the
    binding's containers, and of those stored in a `private` read namespace only the ones
    in an `audience` container."""

    namespaces: frozenset[str]
    containers: frozenset[str]
    private: frozenset[str] = frozenset()
    audience: frozenset[str] = frozenset()

    def admits(self, namespace: str, ref: str) -> bool:
        target, container = naming.target_of(namespace), _container(ref)
        if target not in self.namespaces or container not in self.containers:
            return False
        return target not in self.private or container in self.audience


def edges_of(
    links: NodeLinks,
    seed: SeedRef,
    spec: StoreSpec,
    relations: Mapping[str, str],
    reach: ItemReach,
) -> list[dict[str, Any]]:
    """`seed`'s links in `edges_from`'s shape (src_kind, src_ref, rel_type, dst_kind,
    dst_ref, direction, observed_at): each of a relation `relations` maps to an edge type,
    whose far end is a live item a family template of `spec` parses that `reach` admits.
    An entity end, an item of another kind and an end gone, unread or out of reach are
    dropped with their link; a seed out of reach has no edges."""
    subject = store_loom.ref_of_address(spec, seed.address)
    if subject is None or not reach.admits(seed.namespace, subject[1]):
        return []
    family, ref = subject
    out: list[dict[str, Any]] = []
    for link in links.links:
        rel_type = relations.get(link.relation)
        end = links.resolved.get(link.link)
        if rel_type is None or end is None or end.state != "live":
            continue
        far = store_loom.ref_of_address(spec, end.address)
        if far is None or not reach.admits(end.namespace, far[1]):
            continue
        out.append(
            {
                "src_kind": EDGE_TYPE[family],
                "src_ref": ref,
                "rel_type": rel_type,
                "dst_kind": EDGE_TYPE[far[0]],
                "dst_ref": far[1],
                "direction": link.direction,
                "observed_at": _observed(link.asserted_at),
            }
        )
    return out


def _observed(at: datetime | None) -> datetime | None:
    return to_naive_utc(at) if at is not None else None


def _reach(cfg: TrackerNamespace, scope: ReadScope) -> ItemReach:
    """The items `scope`'s caller reads of `cfg`'s binding, as its item reads admit them."""
    return ItemReach(
        frozenset(scope.namespaces),
        frozenset(cfg.repos),
        frozenset(scope.restricted),
        frozenset(cfg.aud_containers) if cfg.restricted else frozenset(),
    )


async def edges_for(
    source: Any, refs: Sequence[str], rel_types: Sequence[str] | None
) -> list[dict[str, Any]]:
    """The edges of the items `refs` (`container#number`, read as the spec's addresses
    spell it) names on `source`, a binding on Loom's store, of the edge types `rel_types`
    (every type the spec maps for None), in `edges_from`'s shape: one per (edge type, ends,
    direction), the newest kept, at most `EDGES_MAX`. One link read per `REFS_PER_READ`
    refs, at depth 1, both directions, strong links only, links that hold now, none stored
    under a derived rule's name of a read namespace (`ReadScope.rule_names`)."""
    cfg = source.cfg
    spec: StoreSpec | None = cfg.store_spec if cfg is not None else None
    if spec is None:
        return []
    mapped = spec.relations or {}
    names = [r for r in (rel_types if rel_types is not None else sorted(mapped)) if r in mapped]
    spelled = {store_loom.spelled(spec, r) for r in refs if r}
    wanted = sorted(r for r in spelled if _container(r) in cfg.repos)
    scope = await source.read_scope()
    if not names or not wanted or not scope.namespaces:
        return []
    relations: dict[str, str] = {}
    for name in names:
        relations.setdefault(mapped[name], name)
    reach = _reach(cfg, scope)
    link_scope = await item_links_read.scope_over(cfg.org, scope.namespaces)
    chunks = [wanted[i : i + REFS_PER_READ] for i in range(0, len(wanted), REFS_PER_READ)]
    found = await asyncio.gather(
        *(_edges(link_scope, chunk, spec, relations, reach, scope.rule_names) for chunk in chunks)
    )
    out: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for edge in (e for part in found for e in part):
        key = (edge["rel_type"], edge["src_ref"], edge["dst_ref"], edge["direction"])
        kept = out.get(key)
        if kept is None or (edge["observed_at"] or datetime.min) > (
            kept["observed_at"] or datetime.min
        ):
            out[key] = edge
    ordered = sorted(out.values(), key=lambda x: (x["rel_type"], x["dst_ref"], x["direction"]))
    return ordered[:EDGES_MAX]


async def _edges(
    link_scope: item_links_read.LinkScope,
    refs: Sequence[str],
    spec: StoreSpec,
    relations: Mapping[str, str],
    reach: ItemReach,
    skip: Sequence[str],
) -> list[dict[str, Any]]:
    """The edges of one chunk of refs: their items found in the read namespaces the
    caller reads, or in their derived shadows where the caller's label scope reads the
    item's label set (`seed_refs`), then one link read of all of them. A labelled item's
    link is an edge, from either end, only for a caller whose label scope admits the
    item's row, which the links read judges through the item's target; the gate's scope
    notes every shadow it reads on the run's record (`loom_gate`)."""
    items = [
        (ns, address)
        for ref in refs
        for fs in (spec.kinds or {}).values()
        if (address := store_loom.address_of(fs.address, ref)) is not None
        for ns in link_scope.namespaces
    ]
    seeds, _ = await item_links_read.seed_refs(link_scope, items)
    if not seeds:
        return []
    pairs = sorted({(r, d) for r in relations for d in ("out", "in")})
    terms = item_links_read.authority_terms(link_scope, "strong")
    limits = item_links_read.walk_limits()
    found = await item_links_read.node_links(
        link_scope,
        seeds,
        pairs,
        terms,
        EDGES_MAX,
        hub_degree=limits.hub_degree,
        skip=skip,
        direction="both",
        valid_at=utc_now(),
    )
    return [
        edge
        for seed, links in found.items()
        for edge in edges_of(links, seed, spec, relations, reach)
    ]


# --- an item's document: located, fetched, its links ----------------------------------


async def _in_own_context[T](call: Awaitable[T]) -> T:
    """`call` run as a task, in a copy of the request's context: a context variable the op
    it calls sets, its budget shape among them, is not this op's. The degradations, served
    namespaces and handler checks it notes are held in shared objects, so they join this
    op's; a tracker op records no read receipts, so a receipted op it calls records its
    own."""
    return await asyncio.ensure_future(call)


async def item_documents(
    source: Any, wanted: Mapping[int, Iterable[tuple[Family, str]]]
) -> dict[int, tuple[str, str]]:
    """The document of each number `wanted` names on `source`, a binding on Loom's store,
    as (namespace, address): of its candidates, (family, ref) pairs, the first live one the
    caller reads in a read namespace. One keyed read of the documents by address, under the
    caller's label condition and item reach. A copy in a derived shadow is never located:
    knowledge.get, which reads the located documents, opens no derived namespace."""
    cfg = source.cfg
    spec: StoreSpec | None = cfg.store_spec if cfg is not None else None
    if spec is None:
        return {}
    families = spec.kinds or {}
    order: dict[str, tuple[int, int]] = {}
    for number, candidates in wanted.items():
        for rank, (family, ref) in enumerate(candidates):
            fs = families.get(family)
            address = store_loom.address_of(fs.address, ref) if fs is not None else None
            if address is not None and _container(ref) in cfg.repos:
                order.setdefault(address, (number, rank))
    scope = await source.read_scope()
    if not order or not scope.namespaces:
        return {}
    rows = await source.located(sorted(order))
    reach = _reach(cfg, scope)
    best: dict[int, tuple[tuple[int, str], tuple[str, str]]] = {}
    for row in rows:
        namespace, address = str(row["namespace"]), str(row["source_uri"])
        parsed = store_loom.ref_of_address(spec, address)
        if (
            address not in order
            or naming.is_shadow(namespace)
            or parsed is None
            or not reach.admits(namespace, parsed[1])
        ):
            continue
        number, rank = order[address]
        key = (rank, namespace)
        if number not in best or key < best[number][0]:
            best[number] = (key, (namespace, address))
    return {number: found for number, (_, found) in best.items()}


async def _knowledge_get(
    org: str, items: Sequence[tuple[str, str]], **kw: Any
) -> KnowledgeGetOutput | None:
    """knowledge.get of `items`, (namespace, address) pairs each in a read namespace the
    caller reads, in-process and in its own context, addressed to the first one's
    namespace. The op checks every other item's namespace as one a call names
    (`fetch_items.authorize_items`); the addressed one is checked the same way here, before
    the call, so a restricted one leaves its audit row too. None, with nothing read, when
    that check refuses it."""
    from server.knowledge.app.read_receipts import receipted_knowledge_get  # it imports this plane

    namespace = items[0][0]
    if namespace not in await fetch_items.authorize_items(org, [namespace]):
        return None
    request = KnowledgeGetInput(
        org=org,
        namespace=namespace,
        items=[FetchItem(source_uri=address, namespace=ns) for ns, address in items],
        **kw,
    )
    return await _in_own_context(receipted_knowledge_get(request))


async def fetch(source: Any, located: Mapping[int, tuple[str, str]]) -> dict[int, dict[str, Any]]:
    """The evidence of each located item, by number: its document as one in-process
    knowledge.get serves it, its `EVIDENCE_FIELDS` with its address and namespace. An item
    the read did not find or deferred has none, nor has one located outside the read
    namespaces the caller reads; past the first `knowledge_fetch_max_items` numbers none is
    read, and none is when the check of the namespace the read is addressed to refuses it
    (`_knowledge_get`)."""
    scope = await source.read_scope()
    readable = [n for n in sorted(located) if located[n][0] in scope.namespaces]
    numbers = readable[: int(settings.knowledge_fetch_max_items)]
    if not numbers:
        return {}
    fields = list(EVIDENCE_FIELDS)
    answer = await _knowledge_get(source.cfg.org, [located[n] for n in numbers], fields=fields)
    if answer is None:
        return {}
    number_of = {located[n]: n for n in numbers}
    out: dict[int, dict[str, Any]] = {}
    for item in answer.items or []:
        number = number_of.get((str(item.namespace or ""), item.source_uri))
        if number is not None and item.found and not item.deferred:
            data = item.model_dump(mode="json")
            out[number] = {k: data.get(k) for k in ("source_uri", "namespace", *EVIDENCE_FIELDS)}
    return out


async def graph_edges(source: Any, located: tuple[str, str]) -> list[GraphEdge] | None:
    """The links of one located item's document, as knowledge.get with `links` (strong
    links, both directions, one hop) serves its graph alone, in-process: an answer with no
    items, found when the document is a live item the caller reads. The read is addressed
    to the item's own namespace, as the caller's own read of the document is, so its link
    scope is a links read's there (`item_links_read.scope_for`): that namespace and the
    caller's search fan-out from it (none for an end user), with the relations named as
    its registry names them. A far end outside the binding is served; but a link to a
    private item, one stored in a restricted read namespace or its shadow that the binding
    withholds (`ItemReach`), is dropped, as every item read of the binding drops it. None
    for an item located outside the read namespaces the caller reads, when the check of its
    namespace refuses it (`_knowledge_get`), and when the read did not find the document or
    cut its graph: the answer then says nothing of its links."""
    cfg = source.cfg
    scope = await source.read_scope()
    if located[0] not in scope.namespaces or cfg.store_spec is None:
        return None
    answer = await _knowledge_get(cfg.org, [located], links=LinksRequest(), fields=["source_uri"])
    graph = answer.graph if answer is not None and answer.found else None
    if graph is None or graph.truncated or graph.cut is not None:
        return None
    reach = _reach(cfg, scope)
    withheld = {
        node.address
        for node in graph.nodes
        if _withheld(reach, cfg.store_spec, node.namespace, node.address)
    }
    return [e for e in graph.edges if e.from_ not in withheld and e.to not in withheld]


def _withheld(reach: ItemReach, spec: StoreSpec, namespace: str, address: str) -> bool:
    """Whether the document at `address` in `namespace` is private to the binding and out
    of `reach`: stored in a restricted read namespace or its shadow, and no item of an
    audience container (any other document there is withheld too)."""
    if naming.target_of(namespace) not in reach.private:
        return False
    parsed = store_loom.ref_of_address(spec, address)
    return parsed is None or _container(parsed[1]) not in reach.audience


# --- similar items: Loom's search ----------------------------------------------------


def similar_scope(cfg: TrackerNamespace, scope: ReadScope) -> tuple[ItemReach, list[str]]:
    """What a similar read of `cfg`'s binding reaches for `scope`'s caller, built once per
    call: the items it may serve (`_reach`) and the read namespaces the caller reads whose
    items it may serve. None of those when the binding binds no container, and a
    restricted one only when the tracker namespace is restricted with an audience that
    holds one of its containers, as `ItemReach.admits` serves no item stored there
    otherwise, so none of its hits takes a place in the search's page."""
    reach = _reach(cfg, scope)
    if not reach.containers:
        return reach, []
    return reach, [
        ns
        for ns in scope.namespaces
        if ns not in reach.private or reach.audience & reach.containers
    ]


def _item_prefixes(
    repos: Sequence[str],
    spec: StoreSpec,
    reach: ItemReach,
    searched: Sequence[str],
    families: Sequence[Family],
) -> list[str]:
    """The address prefixes of the items of `families` that `reach` admits from the
    namespaces `searched`, when they fit a search's `uri_prefix` (`URI_PREFIXES_MAX`):
    those of the binding's containers `repos`, and of only its audience's when each of
    those namespaces is restricted, as `ItemReach.admits` serves no other item stored
    there. No prefix when they do not fit, and the search keeps documents of every
    address."""
    private = all(ns in reach.private for ns in searched)
    containers = [c for c in repos if not private or c in reach.audience]
    kinds = spec.kinds or {}
    prefixes = [
        p for f in families for p in store_loom.address_prefixes(kinds[f].address, containers)
    ]
    return prefixes if len(prefixes) <= URI_PREFIXES_MAX else []


def similar_request(
    cfg: TrackerNamespace,
    spec: StoreSpec,
    reach: ItemReach,
    searched: Sequence[str],
    item: Mapping[str, Any] | None,
    *,
    text: str,
    frames: Sequence[str],
    families: Iterable[Family],
    top_k: int,
) -> SearchInput:
    """The search.query a similar read sends: naming the read namespaces `searched`, those
    the caller reads whose items the binding may serve (`similar_scope`, a non-empty set),
    and addressed to the first of them, the search checking each other one as a name it is
    sent; the item's title and body, the caller's text and frames as the query, cut at
    `SIMILAR_QUERY_CHARS`; the knowledge section alone, so the search never reads the
    tracker back and runs neither the memory nor the tracker section, which ask models; the
    families' source kinds and, where they fit, the address prefixes of the families' items
    the binding may serve (`_item_prefixes`), so no other document takes a place in the
    page; with an item, only documents created no later than it; the query rewrite off and
    no reranker, the knowledge section's model calls, so the search asks no model (it still
    embeds the query); no literal pass or preference; no similarity floor, as the tracker's
    own legs keep a candidate at any similarity; copies folded and one hit per document;
    twice the items asked for and one, within `search_top_k_max`."""
    head = [str(item.get("title") or ""), str(item.get("body") or "")] if item else []
    query = "\n".join(p for p in (*head, text, *frames) if p.strip())[:SIMILAR_QUERY_CHARS]
    kinds = spec.kinds or {}
    wanted = sorted(f for f in families if f in kinds)
    until = as_aware_utc(item.get("created_at")) if item else None
    return SearchInput(
        org=cfg.org,
        namespace=searched[0],
        namespaces=list(searched[:NAMED_NAMESPACES_MAX]),
        query=query,
        sections=["knowledge"],
        kinds=sorted({kinds[f].kind for f in wanted}),
        uri_prefix=_item_prefixes(cfg.repos, spec, reach, searched, wanted),
        until=until,
        date="created" if until is not None else None,
        order="relevance",
        literal="off",
        rewrite="off",
        rerank="none",
        prefer=[],
        min_similarity=0.0,
        dedupe=True,
        collapse_documents=True,
        bodies="none",
        top_k=min(int(settings.search_top_k_max), 2 * int(top_k) + 1),
    )


@dataclass(frozen=True)
class Similar:
    """A similar read's answer: the items in tracker.similar's candidate shape, best
    first, each scored by its rank as a tracker leg scores its candidates and carrying the
    search hit's own score (`search_score`); the search leg's status; what was asked; the
    relation the tracker graph records between the query item and each candidate, by
    `source_id`."""

    rows: list[dict[str, Any]]
    status: str
    query: dict[str, Any]
    relations: dict[str, str] = field(default_factory=dict)


async def similar(source: Any, input: TrackerSimilarInput) -> Similar:
    """tracker.similar on `source`, a binding on Loom's store: an in-process search.query
    (`similar_request`), its knowledge hits kept in order when the address is an item of a
    family asked for that the binding serves the caller (`ItemReach.admits`), other than
    the query item, and each read through the item projection as the tracker's own legs'
    candidates are (`similar._hydrate`). A read namespace none of whose items the binding
    serves is not searched (`similar_scope`), the search keeps to the binding's item
    addresses where they fit its prefixes (`_item_prefixes`), and when hits that added no
    item took places among too few kept ones the search is read on once, wider by those
    places (`_read_on`). The k-th kept hit scores `1 / (RRF_K + k)`, as the k-th candidate of one
    tracker leg scores, so a repository's fan-out over several trackers ranks it among a
    single leg's candidates. Beside the search, an issue's record is read as on any binding
    (`similar._similar_record`): `query.record` is its status. A binding with no
    container, a caller who reads no read namespace the binding serves from, a query with
    no word or no family asked for searches nothing; past `NAMED_NAMESPACES_MAX` such
    namespaces the rest are not searched, and `query.namespaces_unsearched` counts them.
    Raises `TrackerUnavailable` when the item cannot be read or a search's knowledge
    section did not run to its end (failed, cut by the deadline or skipped)."""
    from server.memory.app.loom_search.handler import handle_search  # it imports this plane
    from server.tracker.app import similar as tracker_similar  # it imports this module

    cfg = source.cfg
    spec: StoreSpec | None = cfg.store_spec if cfg is not None else None
    if spec is None:
        raise TrackerUnavailable("the binding's stored spec does not parse")
    kinds = list(dict.fromkeys(input.kinds)) or ["issue", "pr"]
    families = sorted({f for k in kinds if (f := FAMILY_OF_KIND.get(k)) in (spec.kinds or {})})
    number = input.issue_number
    query: dict[str, Any] = {
        "store": "loom",
        "number": number,
        "known": False,
        "kinds": kinds,
        "families": families,
        "record": "skipped",
    }
    if "incident" in kinds:
        query["not_served"] = ["incident"]
    reach, searched = similar_scope(cfg, await source.read_scope())
    if not searched or not families:
        return Similar([], "empty", query)
    if (unsearched := len(searched) - NAMED_NAMESPACES_MAX) > 0:
        query["namespaces_unsearched"] = unsearched
    item = await source.similar_item(cfg.org, source.namespace, number) if number > 0 else None
    request = similar_request(
        cfg,
        spec,
        reach,
        searched,
        item,
        text=input.text,
        frames=input.frames,
        families=families,
        top_k=input.top_k,
    )
    query.update(known=item is not None, text_chars=len(request.query))
    if request.until is not None:
        query["before"] = request.until.isoformat()
    if not recent_words(request.query):
        # a query with no word would list the documents by date
        return Similar([], "skipped", query)
    # both run to their end before either's failure answers: neither reads on past the answer
    answer, record = await asyncio.gather(
        _in_own_context(handle_search(request)),
        tracker_similar._similar_record(source, input, number, item),
        return_exceptions=True,
    )
    if isinstance(answer, BaseException):
        raise answer
    if isinstance(record, BaseException):
        raise record
    query["record"] = record["status"]
    keep = functools.partial(_kept, spec, reach, _own_address(spec, item), frozenset(families))
    kept = await _read_on(answer, request, keep, int(input.top_k))
    head: list[dict[str, Any]] = []
    for rank, ((family, ref), score) in enumerate(list(kept.items())[: int(input.top_k)], start=1):
        repo, hit_number = split_source_id(ref)
        head.append(
            {
                "kind": _KIND_OF_FAMILY[family],
                "repo": repo,
                "number": hit_number,
                "source_id": ref,
                "score": 1.0 / (RRF_K + rank),
                "search_score": score,
                "why": ["search"],
            }
        )
    status = {"search": "served"}
    rows = await tracker_similar._hydrate(source, input, head, status, by_ref=True)
    if status["search"] == "tracker_unavailable":
        return Similar([], "tracker_unavailable", query)
    return Similar(rows, "served" if rows else "empty", query, record["relations"])


# The items a similar search's hits name that the binding serves, in the hits' order, each
# with its hit's score.
type Kept = dict[tuple[Family, str], float]


def _kept(
    spec: StoreSpec, reach: ItemReach, own: str, wanted: frozenset[Family], answer: SearchOutput
) -> tuple[Kept, int]:
    """The items of `answer`'s knowledge hits that are of a family in `wanted`, other than
    the query item at `own`, that `reach` admits, first hit first; and how many hits, the
    query item's aside, added no item: a document that is no item, an item of another
    family, one `reach` refuses or one an earlier hit named. Raises `TrackerUnavailable`
    when the search's knowledge section did not run to its end."""
    if (unserved := _knowledge_unserved(answer)) is not None:
        raise TrackerUnavailable(f"the search's knowledge section did not finish: {unserved}")
    kept: Kept = {}
    lost = 0
    for hit in (answer.knowledge or {}).get("results") or []:
        address = str(hit.get("source_uri") or "")
        if own and address == own:
            continue
        parsed = store_loom.ref_of_address(spec, address)
        if (
            parsed is None
            or parsed[0] not in wanted
            or parsed in kept
            or not reach.admits(str(hit.get("namespace") or ""), parsed[1])
        ):
            lost += 1
            continue
        score = hit.get("score")
        kept[parsed] = float(score) if isinstance(score, int | float) else 0.0
    return kept, lost


def _graph_width(request: SearchInput, cap: int) -> int:
    """The widest `top_k`, at most `cap`, at which each leg of `request`'s search asks a
    vector index for no more candidates than `vector_index_candidate_ceiling`, so a
    namespace read through its graph is not ranked by its scan for the page's size
    (`vector_index_read._graph_count`); 0 when none does. The candidates are the search's
    own (`plan.knowledge_input`, `knowledge_search.index_candidates`), with no reranker's
    head, as `similar_request` asks for none."""
    from server.knowledge.app.knowledge_search import index_candidates
    from server.memory.app.loom_search.plan import knowledge_input  # it imports this plane

    per_row = settings.vector_hnsw_rescore_multiplier

    def candidates(top_k: int) -> int:
        asked = knowledge_input(
            request.model_copy(update={"top_k": top_k}), "this", order="relevance"
        )
        return index_candidates(asked, 0, per_row)

    widths = range(1, cap + 1)
    fit = bisect.bisect_right(widths, settings.vector_index_candidate_ceiling, key=candidates)
    return widths[fit - 1] if fit else 0


def _read_on_width(request: SearchInput, lost: int) -> int:
    """The `top_k` a read-on past the page of `request` asks for: that page's and as many
    more as it gave to hits that added no item, within `_graph_width` when the page was
    within it, so the read-on ranks no namespace by its scan that the page read through its
    graph, else within `search_top_k_max`."""
    cap = int(settings.search_top_k_max)
    graph = _graph_width(request, cap)
    return min(request.top_k + lost, graph if request.top_k <= graph else cap)


async def _read_on(
    answer: SearchOutput,
    request: SearchInput,
    keep: Callable[[SearchOutput], tuple[Kept, int]],
    top_k: int,
) -> Kept:
    """The items `keep` keeps of `answer`, the reply to `request`. When it kept fewer than
    `top_k` and some hits added no item, the search is sent again once, wider by those
    places (`_read_on_width`), and the items of that reply that the first did not keep
    follow the first reply's, in the wider reply's order. The first reply's items keep
    their order and scores, so no item's place depends on whether the read-on ran."""
    from server.memory.app.loom_search.handler import handle_search  # it imports this plane

    kept, lost = keep(answer)
    if len(kept) >= top_k or not lost or (width := _read_on_width(request, lost)) <= request.top_k:
        return kept
    wider = request.model_copy(update={"top_k": width})
    more, _ = keep(await _in_own_context(handle_search(wider)))
    return kept | {item: score for item, score in more.items() if item not in kept}


def _knowledge_unserved(answer: SearchOutput) -> str | None:
    """Why the search's knowledge section served no complete search: `failed`, `cut_off`
    or `skipped`, from the section and its coverage leg; None when it ran to its end."""
    section = answer.knowledge or {}
    if section.get("error"):
        return "failed"
    if section.get("cut_off"):
        return "cut_off"
    if section.get("skipped"):
        return "skipped"
    coverage = answer.coverage
    for leg in coverage.legs if coverage is not None else []:
        if leg.leg == "knowledge" and leg.state not in SERVED_STATES:
            return str(leg.state)
    return None


def _own_address(spec: StoreSpec, item: Mapping[str, Any] | None) -> str:
    """The query item's own address, which is never a candidate; '' for no item."""
    if item is None:
        return ""
    fs = (spec.kinds or {}).get(FAMILY_OF_KIND.get(str(item.get("kind") or ""), "issue"))
    ref = str(item.get("source_id") or "")
    return (store_loom.address_of(fs.address, ref) or "") if fs is not None else ""


# --- a binding's health --------------------------------------------------------------


async def _binding_scope(src: DbSource, spec: StoreSpec) -> ReadScope:
    """The caller's reach over the whole binding `src` read with `spec`, which it may not
    store yet (a switch from an external database): one scope over the union of its
    namespaces' repositories, as `loom_gate.read_scope` builds every read's. The scope is
    asked for counts: the health statements and the address count select no value, so a
    request a field class is hidden from reads them. Refused while `tracker_live_serve` is
    off, as every tracker read is; what is read under it follows the caller's reach, so the
    unit keeps none of it (`degradations.unkeepable`)."""
    require_live_serve()
    repos = sorted({str(r) for e in src.namespaces.values() for r in e.get("repos") or ()})
    cfg = TrackerNamespace(
        org=src.org,
        namespace=min(src.namespaces, default=""),
        repos=tuple(repos),
        source=sources.registry_key(src.org, src.name),
        store="loom",
        store_spec=spec,
    )
    scope = await loom_gate.read_scope(cfg, counts=True)
    degradations.unkeepable()
    return scope


async def _counted(
    sql: str | None, scope: ReadScope, figure: str, **params: Any
) -> list[dict[str, Any]]:
    """The rows of the statement of one health `figure` under `scope`, tagged
    `health_<figure>`; none for no statement. Each reads every item of the binding, so it
    runs under the check's own bound, `tracker_source_check_timeout_s`, not a keyed item
    read's."""
    if sql is None:
        return []
    return await loom_gate.query_rows(
        sql,
        params,
        scope=scope,
        tag=f"health_{figure}",
        max_execution_s=float(settings.tracker_source_check_timeout_s),
        query_settings=None,
    )


async def _figure(
    sql: str | None, scope: ReadScope, figure: str, **params: Any
) -> list[dict[str, Any]] | None:
    """`_counted`, or None when the statement failed, noted as `loom_health_unread`: one
    figure past its budget leaves the others read."""
    try:
        return await _counted(sql, scope, figure, **params)
    except Exception as e:  # noqa: BLE001 — one figure unread must not drop the others
        logger.warning("tracker loom store health %s failed: %s", figure, type(e).__name__)
        degradations.partial("tracker", "loom_health_unread", e)
        return None


async def ids_following_addresses(src: DbSource, spec: StoreSpec) -> int:
    """How many items of the binding `src` read with `spec` the caller reads whose id
    follows their address, for their document holds no host document id: the items
    figure's one read of both families' documents. A caller who reads no read namespace
    counts 0."""
    scope = await _binding_scope(src, spec)
    if not scope.namespaces:
        return 0
    rows = await _counted(store_loom.items_sql(spec, scope), scope, "items")
    return sum(int(r["unkeyed"]) for r in rows)


async def health(src: DbSource, spec: StoreSpec) -> StoreHealth:
    """What the binding `src` holds, counted under the caller's reach, each figure read by
    one bounded statement: the items per family with those whose id follows their address,
    the share of the items holding each mapped column's facet, the strong links between
    two of the items per mapped edge type, and how many read namespaces the caller cannot
    read (a count, never a name). The figures are the whole binding's, not one tracker
    namespace's: they count the private items, those of a restricted read namespace or its
    shadow that the caller reads, whatever audience a tracker namespace of the binding
    serves. The statements run side by side and each stands alone: a figure whose
    statement failed is null, and so are the columns' shares without the items' counts. A
    caller who reads no read namespace reads no statement, and every family, column and
    edge type counts 0."""
    scope = await _binding_scope(src, spec)
    readable = bool(scope.namespaces)
    columns = dict(spec.columns or {})
    relations = dict(spec.relations or {})
    items, facets, links = await asyncio.gather(
        _figure(store_loom.items_sql(spec, scope) if readable else None, scope, "items"),
        _figure(
            store_loom.facet_counts_sql(spec, scope) if readable and columns else None,
            scope,
            "columns",
            lg_fields=sorted(set(columns.values())),
        ),
        _figure(
            store_loom.edge_counts_sql(spec, scope) if readable and relations else None,
            scope,
            "links",
        ),
    )
    counted = None if items is None else {str(r["family"]): int(r["n"]) for r in items}
    holding = (
        None
        if facets is None
        else {(str(r["family"]), str(r["field"])): int(r["n"]) for r in facets}
    )
    served = None if links is None else {str(r["rel_type"]): int(r["n"]) for r in links}
    return StoreHealth(
        items=None if counted is None else {f: counted.get(f, 0) for f in sorted(spec.kinds or {})},
        ids_follow_addresses=None if items is None else sum(int(r["unkeyed"]) for r in items),
        columns=(
            None
            if counted is None or holding is None
            else {c: _share(spec, c, f, counted, holding) for c, f in sorted(columns.items())}
        ),
        links=None if served is None else {rel: served.get(rel, 0) for rel in sorted(relations)},
        unreadable_namespaces=len(spec.read_namespaces) - len(scope.namespaces),
    )


def _share(
    spec: StoreSpec,
    column: str,
    facet: str,
    items: Mapping[str, int],
    holding: Mapping[tuple[str, str], int],
) -> float:
    """The share of the items of the families whose table holds `column` that hold its
    facet field `facet`; 0 with no such item."""
    families = [f for f in (spec.kinds or {}) if column in COLUMNS_READ[ITEM_TABLE[f]]]
    total = sum(items.get(f, 0) for f in families)
    held = sum(holding.get((f, facet), 0) for f in families)
    return round(held / total, 4) if total else 0.0


__all__ = [
    "EDGES_MAX",
    "EVIDENCE_FIELDS",
    "FAMILY_OF_KIND",
    "REFS_PER_READ",
    "SIMILAR_QUERY_CHARS",
    "ItemReach",
    "Similar",
    "edges_for",
    "edges_of",
    "fetch",
    "graph_edges",
    "health",
    "ids_following_addresses",
    "item_documents",
    "similar",
    "similar_request",
    "similar_scope",
]
