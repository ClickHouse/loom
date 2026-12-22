"""An item's links as its reader may read them (docs/architecture/links.md#reading-links).

A links read takes the rows of `item_link_ends` at the address keys of each seed, a page
at a time in each key's order, under the one authority rule (`authority_terms`). It
keeps a row only when the reader reads the item that asserts it and the item at its
other end, which is resolved at read through aliases and document heads (`resolve`,
`visible`), and makes one logical link of the rows left (`collapse`, `merge_forms`).
Nothing counts a dropped row: no degree, remainder, cut or cursor tells that an
unreadable link exists. `knowledge.get` with `links` reads its item's links at depth 1
(`read_links`).
"""

from __future__ import annotations

import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Final, Literal

from server.auth.context import current_auth
from server.auth.fanout import namespaces_to_search
from server.auth.gateway import is_end_user
from server.auth.machines import fleet_at_cached
from server.core import cursor_envelope, cursors, label_scope
from server.core.ch import plain_reads, query_tag
from server.core.errors import CursorInvalidError, ValidationError
from server.core.label_scope import LabelScope
from server.core.read_envelope import Applied, NextCall
from server.identity.app.namespace_ontology import load_relations
from server.identity.domain import relations
from server.identity.domain.relations import RelationIndex
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.api.models_links import (
    Graph,
    GraphCut,
    GraphEdge,
    GraphNode,
    LinksRequest,
    NodeCut,
    NodeState,
)
from server.knowledge.app import link_targets, source_access
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain.addresses import key, parse_entity, strip_mirror
from server.knowledge.domain.document_access import source_id
from server.knowledge.domain.item_links import (
    CHECKS,
    CURSOR_CHARS_MAX,
    LINK_STORE_MIGRATION,
    SEED_ORDER_MAX,
    AliasReason,
    Authority,
    AuthorityTerms,
    CursorMode,
    EndRow,
    LinkPosition,
    LogicalLink,
    RowPosition,
    WalkCursor,
    collapse,
    hub_order,
    merge_forms,
    node_name,
    position_of,
    render,
    walk_digest,
)
from server.knowledge.domain.source_links import document_addresses
from server.knowledge.domain.sources import (
    SOURCE_ID_TAG_PREFIX,
    SOURCE_TAG_PREFIX,
    mirror_uri_suffix,
)
from server.knowledge.store import documents
from server.knowledge.store import item_links as store
from server.knowledge.store import sources as sources_store
from server.knowledge.store.documents import DocumentRow
from server.observability import metrics
from server.settings import settings

Address = tuple[str, str]  # (namespace, stored source_uri)
HeadRow = Mapping[str, Any]
# What a head read of a links read selects; `documents.head_columns` adds the label columns.
_HEAD_COLUMNS: Final = ("title", "tags", "revision")
# An alias wins over another of its key by its reason first: a move names the item now.
_ALIAS_ORDER: Final[Mapping[str, int]] = {
    AliasReason.MOVED: 0,
    AliasReason.LOOKUP_FORM: 1,
    AliasReason.EXTERNAL_KEY: 2,
}


# --- The reader's scope and the one authority rule -----------------------------------


class _Every(Enum):
    EVERY_EXTRACTOR = "every_extractor"


# Every `extractor:` asserter is served as a lead: the extractors' serving state could not
# be read, or holds more pairs than a statement binds.
EVERY_EXTRACTOR: Final = _Every.EVERY_EXTRACTOR


@dataclass(frozen=True, slots=True)
class StrongOnly:
    """Every `extractor:` asserter is served as a lead but these `(owner namespace,
    asserter)` pairs, the extractor versions whose audit lets them serve strong links."""

    pairs: frozenset[tuple[str, str]]


# None: every row is served at its stored authority.
Downgraded = StrongOnly | Literal[_Every.EVERY_EXTRACTOR] | None


@dataclass(frozen=True)
class LinkScope:
    """What one reader's links read may read: the ordinary namespaces it reads, sorted
    (the fan-out past its cap left out and counted in `skipped`), the mirrored sources it
    is admitted to and their mirrors, and its label scope."""

    org: str
    namespaces: tuple[str, ...]
    skipped: int
    plan: ReadPlan
    mirrors: tuple[str, ...]
    labels: LabelScope
    downgraded: Downgraded = None

    def owner_namespaces(self) -> list[str]:
        """The namespaces a link row may be asserted in for this reader to read it."""
        return sorted({*self.namespaces, *self.mirrors, *self.labels.shadows})

    def mirror_sources(self, mirror: str) -> list[str]:
        """The ids of the admitted sources whose copies `mirror` holds."""
        return sorted(sid for m, sid in self.plan.sources if m == mirror)


async def scope_for(org: str, namespace: str) -> LinkScope:
    """The scope of a links read addressed to `namespace`: it and the caller's fan-out,
    as a knowledge search reads them (an end user reads the namespace it names alone)."""
    split = await namespaces_to_search(
        org,
        namespace,
        "this" if is_end_user(current_auth()) else "all_mine",
        cap=settings.knowledge_search_max_namespaces,
        kinds=settings.knowledge_search_fanout_kinds,
    )
    read = sorted({namespace, *split.read})
    plan = await source_access.prepare(org, read)
    labels = await label_scope.scope(org, read)
    mirrors = tuple(sorted({mirror for mirror, _ in plan.sources}))
    return LinkScope(org, tuple(read), len(split.skipped), plan, mirrors, labels)


_EXTRACTOR: Final = "startsWith(asserter, 'extractor:')"


def authority_terms(scope: LinkScope, authority: Literal["strong", "all"]) -> AuthorityTerms:
    """The one authority rule of every link read: with `strong` only rows stored strong
    and not downgraded, with `all` every row, a downgraded one served as a lead. A row is
    downgraded when its asserter is an extractor version the scope does not let serve
    strong links. One of three fixed texts, every value bound."""
    params: dict[str, Any] = {}
    if scope.downgraded is EVERY_EXTRACTOR:
        down = _EXTRACTOR
    elif isinstance(scope.downgraded, StrongOnly):
        down = (
            f"({_EXTRACTOR} AND NOT ((namespace, asserter) IN "
            "{strong:Array(Tuple(String, String))}))"
        )
        params["strong"] = sorted(scope.downgraded.pairs)
    else:
        down = "0"
    served = f"if({down}, 'lead', toString(authority))"
    where = "" if authority == "all" else f"authority = 'strong' AND NOT ({down})"
    return AuthorityTerms(where, served, params)


# --- Seeds and the relations a read follows ------------------------------------------


@dataclass(frozen=True, slots=True)
class SeedRef:
    """An item a read starts from: where it is stored, the address its node shows and
    the address keys it is linked by, its own first."""

    namespace: str
    source_uri: str
    address: str
    shown_namespace: str
    keys: tuple[int, ...]

    @property
    def node_key(self) -> int:
        return self.keys[0]


async def seed_keys(
    scope: LinkScope, namespace: str, source_uri: str, tags: Sequence[str]
) -> dict[int, str]:
    """The keys an item is linked by, each with its address: its own address (a
    mirrored copy's without its suffix), the stored forms of it
    (`source_links.document_addresses`) and the addresses its aliases name it by."""
    address = strip_mirror(source_uri, tags)
    aliases = await store.owned_alias_addresses(scope.org, namespace, source_uri)
    out: dict[int, str] = {}
    for form in (address, *document_addresses(address), *aliases):
        try:
            out.setdefault(key(scope.org, form), form)
        except ValueError:  # not an address a link can name
            continue
    return out


def stored_pairs(
    ix: RelationIndex, names: Sequence[str] | None, direction: Literal["out", "in", "both"]
) -> list[tuple[str, str]]:
    """The stored `(relation, direction)` pairs the requested relation spellings read in
    `direction`: an inverse spelling reads its relation the other way. [] for every
    relation. A name the namespace does not register is refused."""
    if names is None:
        return []
    flip = {"out": "in", "in": "out"}
    wanted = ("out", "in") if direction == "both" else (direction,)
    pairs: set[tuple[str, str]] = set()
    for name in names:
        hit = ix.spellings.get(relations.fold(name))
        if hit is None:
            raise ValidationError(
                "links.relations: " + relations.unknown_text(name, ix),
                reason="relation_unknown",
                field="links.relations",
            )
        stored, inverse = hit
        pairs |= {(stored, flip[d] if inverse else d) for d in wanted}
    return sorted(pairs)


# --- Resolving the other ends ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EndRef:
    """A link's other end as stored, with the namespaces its item is looked for in first:
    the asserting row's and the seed's."""

    address: str
    owner_namespace: str
    seed_namespace: str


@dataclass(frozen=True, slots=True)
class Resolved:
    """What a link's other end names now. `namespace` and `source_uri` are where it is
    stored, a mirror's name and a copy's suffix kept; `address` and `shown_namespace` are
    what its node shows."""

    address: str
    namespace: str
    shown_namespace: str
    source_uri: str
    state: NodeState
    title: str = ""
    kind: str = "document"
    revision: int = 0
    moved_from: str | None = None


def _best_alias(rows: Iterable[Mapping[str, Any]]) -> dict[int, Mapping[str, Any]]:
    """The alias each key resolves by: a move, then a lookup form, then an external key;
    then the newest; then the first by namespace and address."""
    best: dict[int, Mapping[str, Any]] = {}

    def rank(r: Mapping[str, Any]) -> tuple[Any, ...]:
        newest = -r["asserted_at"].timestamp()
        return (
            _ALIAS_ORDER.get(str(r["reason"]), 3),
            newest,
            r["namespace"],
            r["canonical_address"],
        )

    for r in rows:
        k = int(r["alias_key"])
        if k not in best or rank(r) < rank(best[k]):
            best[k] = r
    return best


def _copies(scope: LinkScope, namespace: str, uri: str) -> list[str]:
    """`uri` as `namespace` stores it: in a mirror, the copy of each admitted source."""
    if namespace not in scope.mirrors:
        return [uri]
    suffixes = [mirror_uri_suffix(sid) for sid in scope.mirror_sources(namespace)]
    if any(uri.endswith(s) for s in suffixes):
        return [uri]
    return [uri + s for s in suffixes]


def _candidates(scope: LinkScope, end: EndRef, alias: Mapping[str, Any] | None) -> list[Address]:
    """Where `end`'s item may be stored, most likely first: where its alias names it,
    then each stored form of its address in the asserting row's namespace and in the
    seed's."""
    found: list[Address] = []
    if alias is not None:
        ns = str(alias["namespace"])
        found += [(ns, uri) for uri in _copies(scope, ns, str(alias["canonical_address"]))]
    forms = document_addresses(end.address) or [end.address]
    for ns in dict.fromkeys((end.owner_namespace, end.seed_namespace)):
        found += [(ns, uri) for form in forms for uri in _copies(scope, ns, form)]
    return list(dict.fromkeys(found))


async def _heads(org: str, wanted: Iterable[Address]) -> dict[Address, HeadRow]:
    """The newest head of each of `wanted`, deleted ones too: one read per namespace."""
    found: dict[Address, HeadRow] = {}
    for ns, uris in link_targets.by_namespace(wanted).items():
        got = await documents.head_columns(org, ns, uris, _HEAD_COLUMNS, deleted=True)
        found |= {(ns, uri): row for uri, row in got.items()}
    return found


def _live(row: HeadRow) -> bool:
    return row.get("superseded_at") is None


async def visible(
    org: str, scope: LinkScope, owners: Iterable[HeadRow], ends: Iterable[HeadRow] = ()
) -> set[Address]:
    """The `(namespace, source_uri)` of the head rows the reader may read: a live owner,
    a live end, or a deleted end in an ordinary namespace it reads. An ordinary row needs
    the caller's reach (`link_targets.readable`) and its label scope's admission; a
    mirrored copy needs the plan's check of its access list, which admits nothing when
    the plan could not be read. A deleted copy is never read."""
    rows = [r for r in owners if _live(r)] + [
        r for r in ends if _live(r) or r["namespace"] not in scope.mirrors
    ]
    ordinary = [r for r in rows if r["namespace"] not in scope.mirrors]
    copies = [r for r in rows if r["namespace"] in scope.mirrors]
    out: set[Address] = set()
    if ordinary:
        reach = await link_targets.readable(
            org, {(r["namespace"], r["source_uri"]) for r in ordinary}
        )
        out |= {
            (r["namespace"], r["source_uri"])
            for r in ordinary
            if (r["namespace"], r["source_uri"]) in reach and label_scope.admits(r, scope.labels)
        }
    if copies:
        candidates = [{"namespace": r["namespace"], "source_uri": r["source_uri"]} for r in copies]
        admitted = await scope.plan.check(candidates)
        out |= {(a.candidate["namespace"], a.candidate["source_uri"]) for a in admitted}
    return out


def _shown(scope: LinkScope, namespace: str, uri: str, tags: Sequence[str]) -> str:
    """The namespace a node shows: a copy's registration, never its mirror; a row's
    target, never its shadow."""
    if namespace in scope.mirrors:
        return scope.plan.sources.get((namespace, source_id(uri, tags)), "")
    return label_scope.present(namespace)


async def _kinds(org: str, heads: Iterable[HeadRow]) -> dict[Address, str]:
    """The kind of the source that wrote each head: `document` for one no source wrote."""
    tags = {(r["namespace"], r["source_uri"]): list(r.get("tags") or ()) for r in heads}
    names = {
        (ns, t.removeprefix(SOURCE_TAG_PREFIX))
        for (ns, _), ts in tags.items()
        for t in ts
        if t.startswith(SOURCE_TAG_PREFIX)
    }
    ids = {
        t.removeprefix(SOURCE_ID_TAG_PREFIX)
        for ts in tags.values()
        for t in ts
        if t.startswith(SOURCE_ID_TAG_PREFIX)
    }
    by_name: dict[tuple[str, str], str] = {}
    by_id: dict[str, str] = {}
    for ns, name, sid, kind in await sources_store.source_kinds(org, sorted(names), sorted(ids)):
        by_name[(ns, name)], by_id[sid] = kind, kind
    out: dict[Address, str] = {}
    for (ns, uri), ts in tags.items():
        sid = source_id(uri, ts)
        name = next(
            (t.removeprefix(SOURCE_TAG_PREFIX) for t in ts if t.startswith(SOURCE_TAG_PREFIX)), ""
        )
        out[(ns, uri)] = (by_id.get(sid) if sid else by_name.get((ns, name))) or "document"
    return out


async def _resolve(
    scope: LinkScope, ends: Mapping[int, EndRef], owners: Collection[Address] = ()
) -> tuple[dict[int, Resolved], set[Address]]:
    """`resolve` of `ends` and, in the same head reads, which of `owners` the reader may
    read."""
    org = scope.org
    out: dict[int, Resolved] = {}
    items: dict[int, EndRef] = {}
    for k, end in ends.items():
        if (entity := parse_entity(end.address)) is not None:
            out[k] = Resolved(end.address, "", "", "", "unresolved", kind=entity.kind)
        else:
            items[k] = end
    if not items and not owners:
        return out, set()
    aliases = _best_alias(await store.alias_rows(org, sorted(items), scope.owner_namespaces()))
    candidates = {k: _candidates(scope, end, aliases.get(k)) for k, end in items.items()}
    owners = set(owners)
    heads = await _heads(org, {*owners, *(a for c in candidates.values() for a in c)})
    # Every head is checked as an end; an owner must be live as well.
    seen = await visible(org, scope, (), heads.values())
    chosen: dict[int, HeadRow] = {}
    for k, found in candidates.items():
        rows = [heads[a] for a in found if a in heads and a in seen]
        pick = next((r for r in rows if _live(r)), None) or next(iter(rows), None)
        if pick is not None:
            chosen[k] = pick
    kinds = await _kinds(org, chosen.values())
    for k, row in chosen.items():
        ns, uri, tags = str(row["namespace"]), str(row["source_uri"]), list(row.get("tags") or ())
        alias = aliases.get(k)
        moved = alias is not None and str(alias["reason"]) == AliasReason.MOVED
        out[k] = Resolved(
            strip_mirror(uri, tags),
            ns,
            _shown(scope, ns, uri, tags),
            uri,
            "live" if _live(row) else "gone",
            str(row.get("title") or ""),
            kinds[(ns, uri)],
            int(row.get("revision") or 0),
            items[k].address if moved else None,
        )
    return out, {a for a in owners if a in seen and _live(heads[a])}


async def resolve(scope: LinkScope, ends: Mapping[int, EndRef]) -> dict[int, Resolved]:
    """What each other end names now, by address key: an entity is `unresolved`; an item
    is found through its alias in a namespace the reader reads, then by its stored forms
    in the asserting row's and the seed's namespaces, the first live head the reader may
    read winning, else a deleted one (`gone`). An end no readable head answers is absent,
    as one that names nothing."""
    resolved, _ = await _resolve(scope, ends)
    return resolved


# --- The paged end read ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class NodeLinks:
    """A seed's links one `node_links` call gathered, in served order past its `after`."""

    links: list[LogicalLink]
    # the visible logical links gathered
    degree: int
    # true: the read stopped before the rows ended
    degree_bounded: bool
    # where a key-order tail starts: the last link held, in key order; None when the
    # rows ended
    last_key: tuple[str, int, int] | None
    # other_key -> its node address (`ends="stored"`: the stored address)
    others: Mapping[int, str]
    # other_key -> its resolution; empty with `ends="stored"`
    resolved: Mapping[int, Resolved]


@dataclass
class _Read:
    """One seed's read in progress."""

    seed: SeedRef
    pos: dict[int, LinkPosition | RowPosition] = field(default_factory=dict)
    ended: set[int] = field(default_factory=set)
    carried: list[EndRow] = field(default_factory=list)
    links: list[LogicalLink] = field(default_factory=list)

    def open_keys(self) -> list[int]:
        return [k for k in self.seed.keys if k not in self.ended]

    def whole(self, row: EndRow) -> bool:
        """Whether every key not yet ended has read past the row's logical link."""
        return all(self.pos[k].link > row.link for k in self.open_keys())


async def node_links(
    scope: LinkScope,
    seeds: Sequence[SeedRef],
    pairs: Sequence[tuple[str, str]],
    terms: AuthorityTerms,
    want: int,
    *,
    direction: Literal["out", "in", "both"] = "both",
    after: LinkPosition | None = None,
    ends: Literal["resolved", "stored"] = "resolved",
) -> dict[SeedRef, NodeLinks]:
    """Each seed's visible logical links: pages of `max(want, hub_degree) + 1` rows per
    key, each past the last row the key's page before returned, until the seed holds
    more than `want` whole links, of which it keeps the first `want + 1` in key order, or
    its keys end. A link is whole once every key not yet
    ended has read past it; a link a page leaves partial carries into the next. From the
    start, or after a position in the sorted block (rank 0 or 1), the links come in
    `hub_order` with each position up to `after` dropped; after a rank-2 position they
    come in key order past it. `ends="stored"` keeps the owner check, the authority rule
    and `collapse`, skips resolving the other ends, and leaves checking them to the
    caller."""
    per_end = max(want, settings.knowledge_links_hub_degree) + 1
    owner_namespaces = scope.owner_namespaces()
    reads = {seed: _Read(seed) for seed in seeds}
    if after is not None and after.rank == 2:
        for read in reads.values():
            read.pos = dict.fromkeys(read.seed.keys, after)
    seed_of = {k: s for s in reversed(seeds) for k in s.keys}
    # The seeds were served, so their own rows need no check.
    checked: set[Address] = {(s.namespace, s.source_uri) for s in seeds}
    readable: set[Address] = set(checked)
    tried: set[int] = set()
    resolved: dict[int, Resolved] = {}
    others: dict[int, str] = {}
    nodes = {k: s.address for s in seeds for k in s.keys}
    pending = list(reads.values())
    while pending:
        rows = await store.end_rows(
            scope.org,
            list(dict.fromkeys(k for read in pending for k in read.open_keys())),
            owner_namespaces,
            pairs=pairs,
            direction=direction,
            terms=terms,
            after={k: p for read in pending for k, p in read.pos.items()},
            per_end=per_end,
        )
        by_key: dict[int, list[EndRow]] = {}
        for r in rows:
            by_key.setdefault(r.end_key, []).append(r)
        for read in pending:
            for k in read.open_keys():
                got = by_key.get(k, [])
                if len(got) < per_end:
                    read.ended.add(k)
                else:
                    last = got[-1]
                    read.pos[k] = RowPosition(
                        *last.link, last.namespace, last.owner_uri, last.asserter
                    )
        owners = {(r.namespace, r.owner_uri) for r in rows} - checked
        wanted = {}
        if ends == "resolved":
            wanted = {
                r.other_key: EndRef(r.other_address, r.namespace, seed_of[r.end_key].namespace)
                for r in rows
                if r.other_key not in tried
            }
        found, seen = await _resolve(scope, wanted, owners)
        checked |= owners
        readable |= seen
        tried |= wanted.keys()
        resolved |= found
        if ends == "resolved":
            others |= {k: end.address for k, end in found.items()}
            nodes |= others
        else:
            others |= {r.other_key: r.other_address for r in rows}
        kept = [
            r
            for r in rows
            if (r.namespace, r.owner_uri) in readable
            and (ends == "stored" or r.other_key in resolved)
        ]
        for read in pending:
            mine = read.carried + [r for r in kept if seed_of[r.end_key] is read.seed]
            whole = [r for r in mine if read.whole(r)]
            read.carried = [r for r in mine if not read.whole(r)]
            read.links = [*read.links, *collapse(whole)]
            if ends == "resolved":
                read.links = merge_forms(read.links, nodes)
        pending = [r for r in pending if r.open_keys() and len(r.links) <= want]
    return {seed: _served(read, want, after, others, resolved) for seed, read in reads.items()}


def _served(
    read: _Read,
    want: int,
    after: LinkPosition | None,
    others: Mapping[int, str],
    resolved: Mapping[int, Resolved],
) -> NodeLinks:
    """A seed's gathered links in served order past `after`. A read that stopped before
    its rows ended keeps its first `want + 1` links in key order, so what it holds does
    not move with the size of its pages."""
    bounded = bool(read.open_keys())
    links = read.links
    if bounded:
        links = sorted(links, key=lambda link: link.link)[: want + 1]
    if after is None or after.rank < 2:
        ordered = hub_order(links)
        if after is not None:
            ordered = [link for link in ordered if position_of(link, sorted_block=True) > after]
    else:
        ordered = sorted((link for link in links if link.link > after.link), key=lambda x: x.link)
    last_key = links[-1].link if bounded and links else None
    return NodeLinks(ordered, len(links), bounded, last_key, others, resolved)


# --- A links read and its answer ----------------------------------------------------------


@dataclass(frozen=True)
class LinkWalk:
    """The result of a links read, never serialized: `wire_graph` builds the answer's
    graph of it, and `applied` names the request fields served otherwise than sent."""

    nodes: list[GraphNode]
    edges: list[GraphEdge]
    truncated: bool
    cut: GraphCut | None
    applied: tuple[Applied, ...] = ()


def wire_graph(walk: LinkWalk) -> Graph:
    """The answer's `graph` of `walk`."""
    return Graph(nodes=walk.nodes, edges=walk.edges, truncated=walk.truncated, cut=walk.cut)


def _cursor_scope(org: str, namespace: str) -> tuple[str, ...]:
    """The scope a links cursor is bound to: the op, the org and namespace it read, and
    the caller, so another caller's cursor reads back as not issued."""
    auth = current_auth()
    return ("knowledge.get", org, namespace, (auth.subject or "") if auth is not None else "")


def _digest(seed: SeedRef, req: LinksRequest) -> str:
    return walk_digest(
        [f"{seed.shown_namespace}\n{seed.address}"],
        relations=req.relations,
        authority=req.authority,
        direction=req.direction,
        depth=req.depth,
        limit=req.limit,
    )


def _decode(org: str, seed: SeedRef, req: LinksRequest) -> WalkCursor | None:
    """The cursor `req` sent, once it reads back under this caller and request. One from
    another caller or not issued here is refused, one made for another item or other
    fields is refused as made for other filters, and one naming another hop or node is
    refused as invalid."""
    if req.cursor is None:
        return None
    packed = cursors.decode_bound_key(req.cursor, _cursor_scope(org, seed.shown_namespace))
    fields = cursor_envelope.unpack(
        packed, CHECKS, _digest(seed, req), CURSOR_CHARS_MAX, position="hop, node, after"
    )
    cursor = WalkCursor.of(fields)
    if cursor.hop != 1 or cursor.node != node_name(seed.node_key):
        raise CursorInvalidError(
            "Start again without a cursor. The cursor names a node this read does not continue."
        )
    return cursor


def _next(org: str, seed: SeedRef, req: LinksRequest, cursor: WalkCursor) -> NextCall:
    """The call that serves the links past `cursor`: the same item and links fields."""
    packed = cursor_envelope.pack(cursor.fields(), _digest(seed, req))
    sent = req.model_dump(mode="json", exclude_defaults=True, exclude={"cursor"})
    sent["cursor"] = cursors.encode_bound_key(_cursor_scope(org, seed.shown_namespace), packed)
    return NextCall(
        op="knowledge.get",
        arguments={"namespace": seed.shown_namespace, "source_uri": seed.address, "links": sent},
    )


def _page(links: Sequence[LogicalLink], limit: int | None, max_nodes: int) -> list[LogicalLink]:
    """The links one answer serves: `limit` at most, and none that would make a node past
    `max_nodes`, the seed's included."""
    page: list[LogicalLink] = []
    nodes: set[int] = set()
    for link in links:
        if limit is not None and len(page) == limit:
            break
        if link.other_key not in nodes and len(nodes) + 1 >= max_nodes:
            break
        nodes.add(link.other_key)
        page.append(link)
    return page


def _edge(seed: SeedRef, link: LogicalLink, other: str, ix: RelationIndex) -> GraphEdge:
    """`link` as the seed's node lists it."""
    relation, direction = render(link, ix.inverse_of)
    ends = (seed.address, other) if link.direction == "out" else (other, seed.address)
    return GraphEdge.model_validate(
        {
            "from": ends[0],
            "to": ends[1],
            "relation": relation,
            "direction": direction,
            "authority": "strong" if link.authority == Authority.STRONG else "lead",
            "basis": link.basis,
            "asserters": list(link.asserters),
            "attributes": dict(link.attributes),
            "validity": {"from": link.valid_from, "to": link.valid_to},
            "hop": 1,
        }
    )


def _state(end: Resolved, links: Iterable[LogicalLink]) -> NodeState:
    """`revised` for a live item whose revision is past one a link to it names."""
    if end.state != "live":
        return end.state
    named = [int(r) for link in links if (r := link.attributes.get("revision", "")).isdigit()]
    return "revised" if any(end.revision > n for n in named) else "live"


def _record_unresolved(page: Sequence[LogicalLink], resolved: Mapping[int, Resolved]) -> None:
    """The unresolved share of the served links of each relation."""
    by_relation: dict[str, list[bool]] = {}
    for link in page:
        label = link.relation if relations.seed_entry(link.relation) is not None else "other"
        by_relation.setdefault(label, []).append(resolved[link.other_key].state == "unresolved")
    for label, unresolved in by_relation.items():
        metrics.record_links_unresolved(label, sum(unresolved) / len(unresolved))


async def neighbours(
    scope: LinkScope,
    seed: SeedRef,
    req: LinksRequest,
    pairs: Sequence[tuple[str, str]],
    ix: RelationIndex,
    *,
    seed_node: GraphNode,
) -> LinkWalk:
    """The seed's links at depth 1 as one answer serves them: in served order past the
    cursor's position, `limit` at most (unset: up to the node cap), with a node cut and
    its `next` when a `limit` left links over, or a graph cut when the node cap did."""
    cursor = _decode(scope.org, seed, req)
    after = cursor.after if cursor is not None else None
    block = after is None or after.rank < 2
    max_nodes = settings.knowledge_links_traverse_max_nodes
    want = SEED_ORDER_MAX if block else (req.limit or max_nodes)
    terms = authority_terms(scope, req.authority)
    nl = (
        await node_links(scope, [seed], pairs, terms, want, direction=req.direction, after=after)
    )[seed]
    page = _page(nl.links, req.limit, max_nodes)
    last: LinkPosition | None = None
    if len(page) < len(nl.links):  # more in this order: `limit` and the cap admit one link
        last = position_of(page[-1], sorted_block=block)
    elif (
        nl.degree_bounded and nl.last_key is not None
    ):  # the block ended; the key-order tail follows
        last = LinkPosition(2, 0, *nl.last_key)
    node = seed_node.model_copy(
        update={"degree": nl.degree, "degree_bounded": nl.degree_bounded or None}
    )
    cut: GraphCut | None = None
    if last is not None:
        mode: CursorMode = "limit" if req.limit else "nodes"
        as_of = cursor.as_of if cursor is not None else datetime.now(UTC)
        nxt = _next(
            scope.org, seed, req, WalkCursor(mode, 1, node_name(seed.node_key), last, as_of)
        )
        if req.limit:
            remaining = None if nl.degree_bounded else len(nl.links) - len(page)
            node.cut = NodeCut(reason="limit", remaining=remaining, next=nxt)
            node.truncated = True
        else:
            cut = GraphCut(reason="nodes", next=nxt)
    by_other: dict[int, list[LogicalLink]] = {}
    for link in page:
        by_other.setdefault(link.other_key, []).append(link)
    nodes = [node]
    for other, links in by_other.items():
        end = nl.resolved[other]
        nodes.append(
            GraphNode(
                address=end.address,
                title=end.title,
                kind=end.kind,
                namespace=end.shown_namespace,
                state=_state(end, links),
                hop=1,
                moved_from=end.moved_from,
            )
        )
    edges = [_edge(seed, link, nl.resolved[link.other_key].address, ix) for link in page]
    _record_unresolved(page, nl.resolved)
    applied: tuple[Applied, ...] = ()
    if req.depth > 1:
        applied = (Applied(field="links.depth", requested=req.depth, served=1),)
    return LinkWalk(nodes, edges, last is not None, cut, applied)


async def read_links(
    input: KnowledgeGetInput, seed: DocumentRow
) -> tuple[Graph, list[Applied], int]:
    """The graph of the links of `seed`, the live item `knowledge.get` served for
    `input`, as `input.links` asks; the request fields it served otherwise; and how many
    of the caller's namespaces past the fan-out cap it did not read. Before every live
    replica reads the link tables no row can exist, and the graph is empty."""
    req = input.links
    assert req is not None
    if not await fleet_at_cached(LINK_STORE_MIGRATION):
        return Graph(nodes=[], edges=[]), [], 0
    started = time.perf_counter()
    with query_tag("knowledge.links.read"), plain_reads():
        ix = await load_relations(input.org, input.namespace)
        pairs = stored_pairs(ix, req.relations, req.direction)  # refused before any link read
        scope = await scope_for(input.org, input.namespace)
        keys = await seed_keys(scope, seed.namespace, seed.source_uri, seed.tags)
        address = strip_mirror(seed.source_uri, seed.tags)
        head = {"namespace": seed.namespace, "source_uri": seed.source_uri, "tags": seed.tags}
        kinds = await _kinds(input.org, [head])
        node = GraphNode(
            address=address,
            title=seed.title,
            kind=kinds[(seed.namespace, seed.source_uri)],
            namespace=input.namespace,
            state="live",
            hop=0,
        )
        if not keys:  # an address no link can name
            return Graph(nodes=[node], edges=[]), [], scope.skipped
        ref = SeedRef(seed.namespace, seed.source_uri, address, input.namespace, tuple(keys))
        walk = await neighbours(scope, ref, req, pairs, ix, seed_node=node)
    metrics.record_link_read(time.perf_counter() - started, depth=1)
    return wire_graph(walk), list(walk.applied), scope.skipped
