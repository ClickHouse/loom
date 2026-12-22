"""An item's links as its reader may read them (docs/architecture/links.md#reading-links).

A links read takes the rows of `item_link_ends` at the address keys of each seed, a page
at a time in each key's order, under the one authority rule (`authority_terms`). It
keeps a row only when the reader reads the item that asserts it and the item at its
other end, which is resolved at read through aliases and document heads (`resolve`,
`visible`), and makes one logical link of the rows left (`collapse`, `merge_forms`).
Nothing counts a dropped row: no degree, remainder, cut or cursor tells that an
unreadable link exists. `knowledge.get` with `links` reads its item's links at depth 1
(`read_links`), cut to what its reply budget leaves (`Room`).
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Collection, Container, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from itertools import batched
from typing import Any, Final, Literal

from server.auth.context import current_auth
from server.auth.fanout import namespaces_to_search
from server.auth.gateway import is_end_user
from server.auth.machines import fleet_at_cached
from server.core import ch_params, cursor_envelope, cursors, label_scope
from server.core.background import bounded_gather
from server.core.ch import plain_reads, query_tag
from server.core.errors import CursorInvalidError, ValidationError
from server.core.label_scope import LabelScope
from server.core.read_envelope import Applied, BudgetCutReason, NextCall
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
# What a head read of a links read selects beside the address, version and deletion: what
# a node shows, and the label columns `label_scope.admits` reads.
_HEAD_COLUMNS: Final = ("namespace", "title", "tags", "revision", "label_set_id", "reach_removed")
_HEAD_READS_AT_ONCE: Final = 4  # not a setting: the head reads one page runs at once
# not a setting: the copies one access-list check reads, as other callers of
# `ReadPlan.check` batch them
_CHECK_BATCH: Final = 64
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


def _keys(org: str, forms: Iterable[str]) -> dict[int, str]:
    """The address key of each of `forms` a link can name, in order, each key once."""
    out: dict[int, str] = {}
    for form in forms:
        try:
            out.setdefault(key(org, form), form)
        except ValueError:  # not an address a link can name
            continue
    return out


async def seed_keys(
    org: str, namespace: str, source_uri: str, own: Iterable[int]
) -> tuple[int, ...]:
    """The keys an item is linked by: `own`, those of its address and of the stored forms
    of it, then those of the addresses its aliases name it by."""
    aliases = await store.owned_alias_addresses(org, namespace, source_uri)
    return tuple(dict.fromkeys([*own, *_keys(org, aliases)]))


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
    """A link's other end as stored, with the items whose rows assert a link to it, in
    row order: its item is looked for by its own address in the namespace of each of
    them the reader may read, then in the seed's."""

    address: str
    owners: tuple[Address, ...]
    seed_namespace: str

    def namespaces(self, readable: Container[Address] | None = None) -> list[str]:
        """The namespace of each owner (each one in `readable`, when given), then the
        seed's, each once."""
        owned = [ns for ns, uri in self.owners if readable is None or (ns, uri) in readable]
        return list(dict.fromkeys([*owned, self.seed_namespace]))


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


def _alias_rank(r: Mapping[str, Any]) -> tuple[Any, ...]:
    """An alias's place among those of its key: a move, then a lookup form, then an
    external key; then the newest; then the first by namespace and address."""
    return (
        _ALIAS_ORDER.get(str(r["reason"]), 3),
        -r["asserted_at"].timestamp(),
        r["namespace"],
        r["canonical_address"],
    )


def _alias_owner(r: Mapping[str, Any]) -> Address | None:
    """The item that asserts the alias `r`; None for a source's own mapping."""
    return (str(r["namespace"]), str(r["owner_uri"])) if r["owner_uri"] else None


def _copies(scope: LinkScope, namespace: str, uri: str) -> list[str]:
    """`uri` as `namespace` stores it: in a mirror, the copy of each admitted source."""
    if namespace not in scope.mirrors:
        return [uri]
    suffixes = [mirror_uri_suffix(sid) for sid in scope.mirror_sources(namespace)]
    if any(uri.endswith(s) for s in suffixes):
        return [uri]
    return [uri + s for s in suffixes]


def _named(scope: LinkScope, alias: Mapping[str, Any]) -> list[Address]:
    """Where `alias` names its item: its canonical address in its namespace."""
    ns = str(alias["namespace"])
    return [(ns, uri) for uri in _copies(scope, ns, str(alias["canonical_address"]))]


def _forms(
    scope: LinkScope, end: EndRef, readable: Container[Address] | None = None
) -> list[Address]:
    """Where `end`'s item may be stored by its own address: each stored form of it in the
    namespace of each item asserting it (each `readable` one, when given), then in the
    seed's."""
    forms = document_addresses(end.address) or [end.address]
    return [
        (ns, uri)
        for ns in end.namespaces(readable)
        for form in forms
        for uri in _copies(scope, ns, form)
    ]


async def _heads(org: str, wanted: Iterable[Address]) -> dict[Address, HeadRow]:
    """The newest head of each of `wanted`, deleted ones too: a read per namespace and per
    form field's worth of its addresses, `_HEAD_READS_AT_ONCE` at a time."""
    reads = [
        (ns, part)
        for ns, uris in link_targets.by_namespace(wanted).items()
        for part in ch_params.chunks(uris)
    ]
    got = await bounded_gather(
        _HEAD_READS_AT_ONCE,
        (documents.head_columns(org, ns, part, _HEAD_COLUMNS, deleted=True) for ns, part in reads),
    )
    return {
        (ns, uri): row
        for (ns, _), rows in zip(reads, got, strict=True)
        for uri, row in rows.items()
    }


def _live(row: HeadRow) -> bool:
    return row.get("superseded_at") is None


def _address(row: HeadRow) -> Address:
    return (str(row["namespace"]), str(row["source_uri"]))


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
    copies = [_address(r) for r in rows if r["namespace"] in scope.mirrors]
    out: set[Address] = set()
    if ordinary:
        reach = await link_targets.readable(org, {_address(r) for r in ordinary})
        out |= {
            _address(r)
            for r in ordinary
            if _address(r) in reach and label_scope.admits(r, scope.labels)
        }
    for part in batched(copies, _CHECK_BATCH):
        candidates = [{"namespace": ns, "source_uri": uri} for ns, uri in part]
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
    tags = {_address(r): list(r.get("tags") or ()) for r in heads}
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


async def resolve(
    scope: LinkScope,
    ends: Mapping[int, EndRef],
    owners: Collection[Address] = (),
    *,
    readable: Collection[Address] = (),
) -> tuple[dict[int, Resolved], set[Address]]:
    """What each of `ends` names now, by address key, and which of `owners` the reader
    may read, in the same head reads. An entity is `unresolved`. An item is found through
    its alias, then by its stored forms in the namespace of each item asserting it that
    the reader may read (one of `readable`, or of `owners` once checked) and in the
    seed's, the first live head the reader may read winning, else a deleted one (`gone`);
    an end no readable head answers is absent, as one that names nothing. So an item the
    reader cannot read never decides where an end is found. An alias counts only when
    the reader may read the item that asserts it (a mirror holds no mapping of a source's
    own, whose access list could be checked), and a move names the end's own address in
    `moved_from` only when its item is the one found."""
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
    aliases: dict[int, list[Mapping[str, Any]]] = {}
    for r in await store.alias_rows(org, sorted(items), scope.owner_namespaces()):
        if r["owner_uri"] or r["namespace"] not in scope.mirrors:
            aliases.setdefault(int(r["alias_key"]), []).append(r)
    wanted = {*owners}
    for k, end in items.items():
        found = aliases.get(k, ())
        wanted.update(_forms(scope, end), *(_named(scope, r) for r in found))
        wanted.update(o for r in found if (o := _alias_owner(r)) is not None)
    heads = await _heads(org, wanted)
    seen = await visible(org, scope, (), heads.values())
    live = {a for a in seen if _live(heads[a])}
    asserting = {*readable, *(a for a in owners if a in live)}
    chosen: dict[int, tuple[HeadRow, bool]] = {}
    for k, end in items.items():
        alias = min(
            (r for r in aliases.get(k, ()) if _alias_owner(r) in (None, *live)),
            key=_alias_rank,
            default=None,
        )
        named = _named(scope, alias) if alias is not None else []
        candidates = dict.fromkeys([*named, *_forms(scope, end, asserting)])
        rows = [heads[a] for a in candidates if a in seen]
        pick = next((r for r in rows if _live(r)), None) or next(iter(rows), None)
        if pick is not None:
            moved = alias is not None and str(alias["reason"]) == AliasReason.MOVED
            chosen[k] = (pick, moved and _address(pick) in named)
    kinds = await _kinds(org, [row for row, _ in chosen.values()])
    for k, (row, moved) in chosen.items():
        (ns, uri), tags = _address(row), list(row.get("tags") or ())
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
    return out, {a for a in owners if a in live}


# --- The paged end read ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class NodeLinks:
    """A seed's links one `node_links` call gathered, in served order past its `after`."""

    links: list[LogicalLink]
    # the visible logical links counted from the node's first; None past a key-order
    # position, where the count starts at that position
    degree: int | None
    # true: the read stopped before the rows ended
    degree_bounded: bool
    # where a key-order tail starts: the last link held, in key order; None when the
    # rows ended
    last_key: tuple[str, int, int] | None
    # other_key -> its resolution
    resolved: Mapping[int, Resolved]


async def node_links(
    scope: LinkScope,
    seed: SeedRef,
    pairs: Sequence[tuple[str, str]],
    terms: AuthorityTerms,
    want: int,
    *,
    direction: Literal["out", "in", "both"] = "both",
    after: LinkPosition | None = None,
) -> NodeLinks:
    """The seed's visible logical links: pages of `max(want, hub_degree) + 1` rows per
    key, each past the last row the key's page before returned, until the seed holds
    more than `want` whole links, of which it keeps the first `want + 1` in key order, or
    its keys end. A link is whole once every key not yet ended has read past it; a link a
    page leaves partial carries into the next, and its rows are checked once it is whole,
    every row of it at hand. From the start, or after a position in the sorted block
    (rank 0 or 1), the links come in `hub_order` with each position up to `after`
    dropped; after a rank-2 position they come in key order past it."""
    per_end = max(want, settings.knowledge_links_hub_degree) + 1
    owner_namespaces = scope.owner_namespaces()
    pos: dict[int, LinkPosition | RowPosition] = {}
    if after is not None and after.rank == 2:
        pos = dict.fromkeys(seed.keys, after)
    unended = list(seed.keys)
    # The seed was served, so its own rows need no check.
    checked: set[Address] = {(seed.namespace, seed.source_uri)}
    readable = set(checked)
    resolved: dict[int, Resolved] = {}
    nodes = dict.fromkeys(seed.keys, seed.address)
    carried: list[EndRow] = []
    links: list[LogicalLink] = []
    while unended and len(links) <= want:
        rows = await store.end_rows(
            scope.org,
            unended,
            owner_namespaces,
            pairs=pairs,
            direction=direction,
            terms=terms,
            after={k: pos[k] for k in unended if k in pos},
            per_end=per_end,
        )
        last: dict[int, EndRow] = {}
        read = Counter(r.end_key for r in rows)
        for r in rows:
            last[r.end_key] = r
        unended = [k for k in unended if read[k] >= per_end]
        for k in unended:
            r = last[k]
            pos[k] = RowPosition(*r.link, r.namespace, r.owner_uri, r.asserter)
        # Whole: before the least position a key not yet ended has read to.
        bound = min((pos[k].link for k in unended), default=None)
        rows = carried + rows
        whole = rows if bound is None else [r for r in rows if r.link < bound]
        carried = [] if bound is None else [r for r in rows if r.link >= bound]
        owners = {(r.namespace, r.owner_uri) for r in whole} - checked
        ends = _ends(whole, seed.namespace, nodes)
        found, seen = await resolve(scope, ends, owners, readable=readable)
        checked |= owners
        readable |= seen
        resolved |= found
        nodes |= {k: end.address for k, end in found.items()}
        kept = [
            r for r in whole if (r.namespace, r.owner_uri) in readable and r.other_key in resolved
        ]
        links = merge_forms([*links, *collapse(kept)], nodes)
    return _served(links, bool(unended), want, after, resolved)


def _ends(rows: Iterable[EndRow], seed_namespace: str, known: Container[int]) -> dict[int, EndRef]:
    """The other end of each of `rows` that is not `known`, with the items whose rows
    assert a link to it, in row order."""
    owners: dict[int, dict[Address, None]] = {}
    addresses: dict[int, str] = {}
    for r in rows:
        if r.other_key not in known:
            owners.setdefault(r.other_key, {})[(r.namespace, r.owner_uri)] = None
            addresses.setdefault(r.other_key, r.other_address)
    return {k: EndRef(addresses[k], tuple(o), seed_namespace) for k, o in owners.items()}


def _served(
    links: list[LogicalLink],
    bounded: bool,
    want: int,
    after: LinkPosition | None,
    resolved: Mapping[int, Resolved],
) -> NodeLinks:
    """A seed's gathered links in served order past `after`. A read that stopped before
    its rows ended keeps its first `want + 1` links in key order, so what it holds does
    not move with the size of its pages."""
    if bounded:
        links = sorted(links, key=lambda link: link.link)[: want + 1]
    last_key = links[-1].link if bounded and links else None
    if after is not None and after.rank == 2:
        tail = sorted((link for link in links if link.link > after.link), key=lambda x: x.link)
        return NodeLinks(tail, None, bounded, last_key, resolved)
    ordered = hub_order(links)
    if after is not None:
        ordered = [link for link in ordered if position_of(link, sorted_block=True) > after]
    return NodeLinks(ordered, len(links), bounded, last_key, resolved)


# --- A links read and its answer ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Room:
    """What the reply budget leaves an answer's graph: whether a graph fits beside the
    rest of the answer, and the reason a graph cut to fit names."""

    fits: Callable[[Graph], bool]
    reason: BudgetCutReason


# The room an answer leaves its graph once the read knows how many of the caller's
# namespaces it leaves unread; None with no budget.
RoomFor = Callable[[int], Room | None]


def applied(req: LinksRequest) -> list[Applied]:
    """The fields of `req` this build serves otherwise than sent: a depth past 1 is
    served as 1. Known from the request alone, so an answer is measured with them before
    its graph is read."""
    if req.depth > 1:
        return [Applied(field="links.depth", requested=req.depth, served=1)]
    return []


def _cursor_scope(org: str, namespace: str) -> tuple[str, ...]:
    """The scope a links cursor is bound to: the op, the org and namespace it read, and
    the caller, so another caller's cursor reads back as not issued."""
    auth = current_auth()
    return ("knowledge.get", org, namespace, (auth.subject or "") if auth is not None else "")


def _digest(namespace: str, address: str, req: LinksRequest) -> str:
    return walk_digest(
        [f"{namespace}\n{address}"],
        relations=req.relations,
        authority=req.authority,
        direction=req.direction,
        depth=req.depth,
        limit=req.limit,
    )


def _decode(
    org: str, namespace: str, address: str, node_key: int | None, req: LinksRequest
) -> WalkCursor | None:
    """The cursor `req` sent for the item at `address`, whose node is `node_key` (None
    for an address no link can name), once it reads back under this caller and request.
    One from another caller or not issued here reads as not issued, one made for another
    item or other fields is refused as made for other filters, and one naming another hop
    or node is refused as invalid."""
    if req.cursor is None:
        return None
    packed = cursors.decode_bound_key(req.cursor, _cursor_scope(org, namespace))
    fields = cursor_envelope.unpack(
        packed,
        CHECKS,
        _digest(namespace, address, req),
        CURSOR_CHARS_MAX,
        position="hop, node, after",
    )
    cursor = WalkCursor.of(fields)
    if cursor.hop != 1 or node_key is None or cursor.node != node_name(node_key):
        raise CursorInvalidError(
            "Start again without a cursor. The cursor names a node this read does not continue."
        )
    return cursor


def _next(
    org: str, seed: SeedRef, req: LinksRequest, cursor: WalkCursor, call: Mapping[str, Any]
) -> NextCall:
    """The call that serves the links past `cursor`: the same item, the fields of the
    call that select its text and its reply budget (`call`), and the same links fields."""
    packed = cursor_envelope.pack(cursor.fields(), _digest(seed.shown_namespace, seed.address, req))
    sent = req.model_dump(mode="json", exclude_defaults=True, exclude={"cursor"})
    sent["cursor"] = cursors.encode_bound_key(_cursor_scope(org, seed.shown_namespace), packed)
    return NextCall(
        op="knowledge.get",
        arguments={
            "namespace": seed.shown_namespace,
            "source_uri": seed.address,
            **call,
            "links": sent,
        },
    )


def _page(
    links: Sequence[LogicalLink],
    resolved: Mapping[int, Resolved],
    limit: int | None,
    max_nodes: int,
) -> list[LogicalLink]:
    """The links one answer serves: `limit` at most, and none that would make a node past
    `max_nodes`, the seed's included. A node is an item, however many of its addresses
    the links name."""
    page: list[LogicalLink] = []
    nodes: set[str] = set()
    for link in links:
        if limit is not None and len(page) == limit:
            break
        node = resolved[link.other_key].address
        if node not in nodes and len(nodes) + 1 >= max_nodes:
            break
        nodes.add(node)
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


def _nodes(
    seed_node: GraphNode, page: Sequence[LogicalLink], resolved: Mapping[int, Resolved]
) -> list[GraphNode]:
    """The seed's node, then each item `page` links it to, once however many links and
    addresses reach it."""
    by_node: dict[str, list[LogicalLink]] = {}
    for link in page:
        by_node.setdefault(resolved[link.other_key].address, []).append(link)
    nodes = [seed_node]
    for links in by_node.values():
        end = resolved[links[0].other_key]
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
    return nodes


def _most_that_fit(count: int, fits: Callable[[int], bool]) -> int:
    """The most of `count` links, fewer than all and one at least, whose graph `fits`:
    one link is served whatever the budget, so a continuation always moves on."""
    low, high = 1, count - 1
    while low < high:
        mid = (low + high + 1) // 2
        if fits(mid):
            low = mid
        else:
            high = mid - 1
    return low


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
    cursor: WalkCursor | None,
    pairs: Sequence[tuple[str, str]],
    ix: RelationIndex,
    *,
    seed_node: GraphNode,
    call: Mapping[str, Any],
    room: Room | None = None,
) -> Graph:
    """The seed's links at depth 1 as one answer serves them: in served order past the
    cursor's position, `limit` at most (unset: up to the node cap), with a node cut and
    its `next` when a `limit` left links over, or a graph cut when the node cap did. A
    graph past `room` is cut at the last link that fits, with a graph cut that names the
    budget and a `next` past that link. Each `next` repeats `call`, the fields of the
    call that select its text and its reply budget."""
    after = cursor.after if cursor is not None else None
    block = after is None or after.rank < 2
    max_nodes = settings.knowledge_links_traverse_max_nodes
    want = SEED_ORDER_MAX if block else (req.limit or max_nodes)
    terms = authority_terms(scope, req.authority)
    nl = await node_links(scope, seed, pairs, terms, want, direction=req.direction, after=after)
    page = _page(nl.links, nl.resolved, req.limit, max_nodes)
    last: LinkPosition | None = None
    if len(page) < len(nl.links):  # more in this order: `limit` or the cap stopped the page
        last = position_of(page[-1], sorted_block=block)
    elif nl.last_key is not None:  # the block ended; the key-order tail follows
        last = LinkPosition(2, 0, *nl.last_key)
    as_of = cursor.as_of if cursor is not None else datetime.now(UTC)

    def next_after(position: LinkPosition, mode: CursorMode) -> NextCall:
        at = WalkCursor(mode, 1, node_name(seed.node_key), position, as_of)
        return _next(scope.org, seed, req, at, call)

    node = seed_node
    if nl.degree is not None:  # a key-order page counts from its position, not the node's
        node = node.model_copy(
            update={"degree": nl.degree, "degree_bounded": nl.degree_bounded or None}
        )
    edges = [_edge(seed, link, nl.resolved[link.other_key].address, ix) for link in page]
    cut: GraphCut | None = None
    if last is not None and req.limit:
        remaining = None if nl.degree_bounded else len(nl.links) - len(page)
        node_cut = NodeCut(reason="limit", remaining=remaining, next=next_after(last, "limit"))
        node = node.model_copy(update={"truncated": True, "cut": node_cut})
    elif last is not None:
        cut = GraphCut(reason="nodes", next=next_after(last, "nodes"))
    graph = Graph(
        nodes=_nodes(node, page, nl.resolved), edges=edges, truncated=last is not None, cut=cut
    )
    if room is not None and len(page) > 1 and not room.fits(graph):
        fits, reason = room.fits, room.reason
        short = node.model_copy(update={"truncated": True, "cut": None})

        def cut_to(n: int) -> Graph:
            nxt = next_after(position_of(page[n - 1], sorted_block=block), "reply")
            return Graph(
                nodes=_nodes(short, page[:n], nl.resolved),
                edges=edges[:n],
                truncated=True,
                cut=GraphCut(reason=reason, next=nxt),
            )

        n = _most_that_fit(len(page), lambda n: fits(cut_to(n)))
        page, graph = page[:n], cut_to(n)
    _record_unresolved(page, nl.resolved)
    return graph


async def read_links(
    input: KnowledgeGetInput,
    seed: DocumentRow,
    room: RoomFor | None = None,
    *,
    call: Mapping[str, Any],
) -> tuple[Graph, int]:
    """The graph of the links of `seed`, the live item `knowledge.get` served for
    `input`, as `input.links` asks, cut to the room the reply budget leaves it (`room`,
    asked once the read knows how many namespaces it leaves unread), each `next`
    repeating `call`; and how many of the caller's namespaces past the fan-out cap it did
    not read. The relations and the cursor are checked before anything else, so every
    build refuses the same requests. Before every live replica reads the link tables no
    row can exist, and the graph is empty."""
    req = input.links
    assert req is not None
    started = time.perf_counter()
    with query_tag("knowledge.links.read"), plain_reads():
        ix = await load_relations(input.org, input.namespace)
        pairs = stored_pairs(ix, req.relations, req.direction)
        address = strip_mirror(seed.source_uri, seed.tags)
        own = _keys(input.org, (address, *document_addresses(address)))
        cursor = _decode(input.org, input.namespace, address, next(iter(own), None), req)
        if not await fleet_at_cached(LINK_STORE_MIGRATION):
            return Graph(nodes=[], edges=[]), 0
        scope = await scope_for(input.org, input.namespace)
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
        if not own:  # an address no link can name
            return Graph(nodes=[node], edges=[]), scope.skipped
        keys = await seed_keys(input.org, seed.namespace, seed.source_uri, own)
        ref = SeedRef(seed.namespace, seed.source_uri, address, input.namespace, keys)
        fit = room(scope.skipped) if room is not None else None
        graph = await neighbours(
            scope, ref, req, cursor, pairs, ix, seed_node=node, call=call, room=fit
        )
    metrics.record_link_read(time.perf_counter() - started, depth=1)
    return graph, scope.skipped
