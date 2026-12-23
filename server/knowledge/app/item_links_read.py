"""An item's links as its reader may read them (docs/architecture/links.md#reading-links).

A links read takes the rows of `item_link_ends` at the address keys of each seed, a page
at a time in each key's order, under the one authority rule (`authority_terms`). It
keeps a row only when the reader reads the item that asserts it and the item at its
other end, which is resolved at read through aliases and document heads (`resolve`,
`visible`), and makes one logical link of the rows left (`collapse`, `merge_forms`).
Nothing counts a dropped row: no degree, remainder, cut or cursor tells that an
unreadable link exists. `knowledge.get` with `links` reads its item's links at depth 1
(`read_links`), cut to what its reply budget leaves (`Room`), and retains the proof of
each mirrored copy its answer serves, so access that ends before it is sent refuses it. A
search with `expand` reads those of every hit it serves at once (`expand`).
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import (
    Callable,
    Collection,
    Container,
    Hashable,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from itertools import batched
from typing import Any, Final, Literal

from server.auth.context import current_auth
from server.auth.fanout import Split, namespaces_to_search
from server.auth.gateway import is_end_user
from server.auth.machines import fleet_at_cached
from server.core import ch_params, cursor_envelope, cursors, label_scope, naming
from server.core.background import bounded_gather
from server.core.ch import plain_reads, query_tag
from server.core.datetimes import as_aware_utc
from server.core.errors import CursorInvalidError, ValidationError
from server.core.label_scope import LabelScope
from server.core.read_envelope import Applied, BudgetCutReason, NextCall
from server.identity.app.namespace_ontology import load_relations
from server.identity.domain import relations
from server.identity.domain.relations import RelationIndex
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.api.models_links import (
    ExpandLinks,
    Graph,
    GraphCut,
    GraphEdge,
    GraphNode,
    LinkedItem,
    LinksRequest,
    NodeCut,
    NodeState,
)
from server.knowledge.app import link_targets, source_access, source_publication
from server.knowledge.app.source_access import Admitted, ReadPlan
from server.knowledge.app.source_corpus import Proofs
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
    SYNC_WORKER_ACTOR,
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
LinkKey = tuple[str, int, int]  # a link at its end: (relation, direction code, other_key)
# The budget shape of a `knowledge.get` that reads links (OP_SHAPE_BUDGETS_P99_MS).
LINKS_SHAPE: Final = "links"
# What a head read of a links read selects beside the address, version and deletion: what
# a node shows, its writer, which decides whether its tags name a source (`_source_tags`),
# and the label columns `label_scope.admits` reads.
_HEAD_COLUMNS: Final = (
    "namespace",
    "title",
    "tags",
    "revision",
    "source_class",
    "actor",
    *label_scope.DEPENDENT_COLUMNS,
)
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


async def read_namespaces(org: str, namespace: str) -> Split:
    """The ordinary namespaces a links read addressed to `namespace` reads: it and the
    caller's fan-out, as a knowledge search reads them (an end user reads the namespace
    it names alone), memoised for the request."""
    return await namespaces_to_search(
        org,
        namespace,
        "this" if is_end_user(current_auth()) else "all_mine",
        cap=settings.knowledge_search_max_namespaces,
        kinds=settings.knowledge_search_fanout_kinds,
    )


async def scope_for(org: str, namespace: str, *, also: Iterable[str] = ()) -> LinkScope:
    """The scope of a links read addressed to `namespace` (`read_namespaces`), with
    `also`, the namespaces of the items a search served the caller."""
    split = await read_namespaces(org, namespace)
    read = sorted({namespace, *split.read, *also})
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
    """An item a read starts from: where it is stored, the address its node shows, the
    address keys it is linked by, its own first, its title, the tags that name the source
    that wrote it (`_source_tags`) and its source class."""

    namespace: str
    source_uri: str
    address: str
    shown_namespace: str
    keys: tuple[int, ...]
    title: str = ""
    tags: tuple[str, ...] = ()
    source_class: str = ""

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
    org: str, items: Sequence[tuple[Address, str, Iterable[int]]]
) -> list[tuple[int, ...]]:
    """The keys each item is linked by, for items given by where they are stored, the
    address they show and `own`, the keys of that address and of the stored forms of it:
    `own`, then those of the addresses its aliases name it by: the aliases it asserts
    whose canonical address is its stored one or, for a mirrored copy, its address
    without the suffix. One alias read serves every item."""
    names = {stored: sorted({stored[1], address}) for stored, address, _ in items}
    aliases = await store.owned_alias_addresses(org, names)
    return [
        tuple(dict.fromkeys([*own, *_keys(org, aliases.get(stored, ()))]))
        for stored, _, own in items
    ]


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
    """A link's other end as stored, by its address key, with the items whose rows assert
    that link, by namespace and address: its item is looked for by its own address in
    the namespace of each of them the reader may read, in that order, then in the
    seed's."""

    key: int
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
    what its node shows. `copies` are the plan's admissions of the mirrored copies it
    rests on, the proof an answer that serves it retains: the copy found, the copy whose
    alias named it, and those of the end it stands in for (`_one_item_per_address`)."""

    address: str
    namespace: str
    shown_namespace: str
    source_uri: str
    state: NodeState
    title: str = ""
    # the tags that name the source that wrote it (`_source_tags`)
    tags: tuple[str, ...] = ()
    # an entity's kind; '' for an item, whose kind its served node reads (`_kinds`)
    kind: str = ""
    revision: int = 0
    source_class: str = ""
    moved_from: str | None = None
    copies: tuple[Admitted, ...] = ()
    # true when it stands in for another item at the same address, the one the link's
    # own end found, whose revision the link's `revision` attribute names
    stands_in: bool = False


def _alias_rank(r: Mapping[str, Any]) -> tuple[Any, ...]:
    """An alias's place among those of its key: a move, then a lookup form, then an
    external key; then the newest; then the first by namespace, address and asserting
    item, the whole key of its row, so the order its rows arrive in never decides."""
    return (
        _ALIAS_ORDER.get(str(r["reason"]), 3),
        -as_aware_utc(r["asserted_at"]).timestamp(),
        r["namespace"],
        r["canonical_address"],
        r["owner_uri"],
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
) -> dict[Address, Admitted | None]:
    """The head rows the reader may read, by `(namespace, source_uri)`: a live owner, a
    live end, or a deleted end in an ordinary namespace it reads. An ordinary row needs
    the caller's reach (`link_targets.readable`) and its label scope's admission, and
    maps to None; a mirrored copy needs the plan's check of its access list, which admits
    nothing when the plan could not be read, and maps to its admission, the proof an
    answer that serves the copy retains. A deleted copy is never read."""
    rows = [r for r in owners if _live(r)] + [
        r for r in ends if _live(r) or r["namespace"] not in scope.mirrors
    ]
    ordinary = [r for r in rows if r["namespace"] not in scope.mirrors]
    copies = [_address(r) for r in rows if r["namespace"] in scope.mirrors]
    out: dict[Address, Admitted | None] = {}
    if ordinary:
        reach = await link_targets.readable(org, {_address(r) for r in ordinary})
        out |= {
            _address(r): None
            for r in ordinary
            if _address(r) in reach and label_scope.admits(r, scope.labels)
        }
    for part in batched(copies, _CHECK_BATCH):
        candidates = [{"namespace": ns, "source_uri": uri} for ns, uri in part]
        admitted = await scope.plan.check(candidates)
        out |= {(a.candidate["namespace"], a.candidate["source_uri"]): a for a in admitted}
    return out


def _shown(scope: LinkScope, namespace: str, uri: str, tags: Sequence[str]) -> str:
    """The namespace a node shows: a copy's registration, never its mirror; a row's
    target, never its shadow."""
    if namespace in scope.mirrors:
        return scope.plan.sources.get((namespace, source_id(uri, tags)), "")
    return label_scope.present(namespace)


def _source_tags(tags: Sequence[str], actor: str) -> tuple[str, ...]:
    """The tags of an item, written by `actor`, that name the source that wrote it: a
    mirrored copy's `source-id:` tag (`source_id` holds it only where its address agrees),
    and a `source:<name>` tag the sync worker wrote. A caller tags its own documents
    freely, and such a document is never a source's."""
    synced = actor == SYNC_WORKER_ACTOR
    return tuple(
        t
        for t in tags
        if t.startswith(SOURCE_ID_TAG_PREFIX) or (synced and t.startswith(SOURCE_TAG_PREFIX))
    )


async def _kinds(org: str, tags: Mapping[Address, Sequence[str]]) -> dict[Address, str]:
    """The kind of the source that wrote each item of `tags`, by the tags that name it
    (`_source_tags`): `document` for one no source wrote. One read, none when no source
    wrote any."""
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


async def resolve[K: Hashable](
    scope: LinkScope,
    ends: Mapping[K, EndRef],
    owners: Collection[Address] = (),
    *,
    readable: Collection[Address] = (),
) -> tuple[dict[K, Resolved], dict[Address, Admitted | None]]:
    """What each of `ends` names now, and which of `owners` the reader may read, each with
    its admission when it is a mirrored copy (`visible`), in the same head reads. An
    entity is `unresolved`. An item is found through its alias, then by its stored forms
    in the namespace of each item asserting its link that the reader may read (one of
    `readable`, or of `owners` once checked) and in the seed's, the first live head the
    reader may read winning, else a deleted one (`gone`); an end no readable head answers
    is absent, as one that names nothing. So an item the reader cannot read never decides
    where an end is found. An alias counts only when the reader may read the item that
    asserts it (a mirror holds no mapping of a source's own, whose access list could be
    checked)."""
    org = scope.org
    out: dict[K, Resolved] = {}
    items: dict[K, EndRef] = {}
    for k, end in ends.items():
        if (entity := parse_entity(end.address)) is not None:
            out[k] = Resolved(end.address, "", "", "", "unresolved", kind=entity.kind)
        else:
            items[k] = end
    if not items and not owners:
        return out, {}
    aliases: dict[int, list[Mapping[str, Any]]] = {}
    keys = sorted({end.key for end in items.values()})
    for r in await store.alias_rows(org, keys, scope.owner_namespaces()):
        if r["owner_uri"] or r["namespace"] not in scope.mirrors:
            aliases.setdefault(int(r["alias_key"]), []).append(r)
    wanted = {*owners}
    for end in items.values():
        wanted.update(_forms(scope, end))
    for of_key in aliases.values():
        for alias in of_key:
            wanted.update(_named(scope, alias))
            if (owner := _alias_owner(alias)) is not None:
                wanted.add(owner)
    heads = await _heads(org, wanted)
    seen = await visible(org, scope, (), heads.values())
    live = {a for a in seen if _live(heads[a])}
    asserting = {*readable, *(a for a in owners if a in live)}
    # Each key's alias: its first by rank whose asserter the reader may read.
    alias_of = {
        k: min(counted, key=_alias_rank)
        for k, of_key in aliases.items()
        if (counted := [a for a in of_key if (o := _alias_owner(a)) is None or o in live])
    }
    for k, end in items.items():
        if (hit := _found(scope, end, alias_of.get(end.key), heads, seen, asserting)) is not None:
            out[k] = hit
    return out, {a: seen[a] for a in owners if a in live}


def _found(
    scope: LinkScope,
    end: EndRef,
    alias: Mapping[str, Any] | None,
    heads: Mapping[Address, HeadRow],
    seen: Mapping[Address, Admitted | None],
    asserting: Container[Address],
) -> Resolved | None:
    """What `end` names: the first live head the reader may read (one in `seen`) where
    `alias` names its item, then by its stored forms in the namespace of each of its
    `asserting` items and in the seed's, else a deleted one; None when none answers. A
    move names the end's own address in `moved_from` only when its item is the one found,
    and the copy whose alias named the item found is one the item rests on."""
    named = _named(scope, alias) if alias is not None else []
    candidates = dict.fromkeys([*named, *_forms(scope, end, asserting)])
    rows = [heads[a] for a in candidates if a in seen]
    pick = next((r for r in rows if _live(r)), None) or next(iter(rows), None)
    if pick is None:
        return None
    (ns, uri), tags = _address(pick), tuple(pick.get("tags") or ())
    moved, copies = False, [seen[(ns, uri)]]
    if alias is not None and (ns, uri) in named:  # the alias named the item found
        moved = str(alias["reason"]) == AliasReason.MOVED
        if (owner := _alias_owner(alias)) is not None:
            copies.append(seen[owner])
    return Resolved(
        strip_mirror(uri, tags),
        ns,
        _shown(scope, ns, uri, tags),
        uri,
        "live" if _live(pick) else "gone",
        str(pick.get("title") or ""),
        _source_tags(tags, str(pick.get("actor") or "")),
        revision=int(pick.get("revision") or 0),
        source_class=str(pick.get("source_class") or ""),
        moved_from=end.address if moved else None,
        copies=tuple(c for c in copies if c is not None),
    )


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
    last_key: LinkKey | None
    # what each link's other end names, by the link (`LogicalLink.link`): one item per
    # address (`_one_item_per_address`)
    resolved: Mapping[LinkKey, Resolved]
    # the items asserting its links the reader may read, each mirrored copy with its
    # admission (`visible`)
    owners: Mapping[Address, Admitted | None]


@dataclass(eq=False)
class _SeedRead:
    """One seed's read in progress (`node_links`)."""

    seed: SeedRef
    unended: list[int]
    pos: dict[int, LinkPosition | RowPosition] = field(default_factory=dict)
    carried: list[EndRow] = field(default_factory=list)
    links: list[LogicalLink] = field(default_factory=list)
    resolved: dict[LinkKey, Resolved] = field(default_factory=dict)

    def advance(self, rows: Sequence[EndRow], per_end: int) -> list[EndRow]:
        """The rows of the links `rows`, the seed's page, makes whole, with those an
        earlier page carried; the rest are carried into the next. A key that returned
        fewer than `per_end` rows has ended, and the next page of every other one starts
        past the furthest row it returned, whatever order the statements' arms sent their
        rows in. A link is whole before the least position a key not yet ended has read
        to."""
        read = Counter(r.end_key for r in rows)
        self.unended = [k for k in self.unended if read[k] >= per_end]
        furthest: dict[int, RowPosition] = {}
        for r in rows:
            if read[r.end_key] >= per_end:
                at = RowPosition(*r.link, r.namespace, r.owner_uri, r.asserter)
                furthest[r.end_key] = max(at, furthest.get(r.end_key, at))
        self.pos |= furthest
        bound = min((self.pos[k].link for k in self.unended), default=None)
        held = [*self.carried, *rows]
        self.carried = [] if bound is None else [r for r in held if r.link >= bound]
        return held if bound is None else [r for r in held if r.link < bound]

    def nodes(self, link: LogicalLink) -> tuple[str, str]:
        return self.seed.address, self.resolved[link.link].address


async def node_links(
    scope: LinkScope,
    seeds: Sequence[SeedRef],
    pairs: Sequence[tuple[str, str]],
    terms: AuthorityTerms,
    want: int,
    *,
    direction: Literal["out", "in", "both"] = "both",
    after: LinkPosition | None = None,
) -> dict[SeedRef, NodeLinks]:
    """Each seed's visible logical links: pages of `max(want, hub_degree) + 1` rows per
    key, each past the furthest row the key's page before returned, until the seed holds
    more than `want` whole links, of which it keeps the first `want + 1` in key order, or
    its keys end. A link is whole once every key not yet ended has read past it; a link a
    page leaves partial carries into the next, and its rows are checked once it is whole,
    every row of it at hand, its other end resolved from the items asserting it alone,
    so no link is served or dropped by the size of a page. An address names one item:
    among the links kept, the first live one a link toward it finds in key order, else
    the first deleted one (`_one_item_per_address`). From the start, or after a position
    in the sorted block (rank 0 or 1), the links come in `hub_order` with each position up
    to `after` dropped; after a rank-2 position they come in key order past it. The seeds
    share each page's statements and its checks, so no two may share a key: a row is the
    one seed's of its key (`_disjoint`)."""
    per_end = max(want, settings.knowledge_links_hub_degree) + 1
    owner_namespaces = scope.owner_namespaces()
    reads = [_SeedRead(seed, list(seed.keys)) for seed in seeds]
    if after is not None and after.rank == 2:
        for read in reads:
            read.pos = dict.fromkeys(read.seed.keys, after)
    read_of = {k: read for read in reads for k in read.seed.keys}
    # Each seed is an item the reader may read, so its own rows need no check, and its
    # reader keeps its proof.
    readable: dict[Address, Admitted | None] = {(s.namespace, s.source_uri): None for s in seeds}
    checked = set(readable)
    pending = reads
    while pending:
        rows = await store.end_rows(
            scope.org,
            [k for read in pending for k in read.unended],
            owner_namespaces,
            pairs=pairs,
            direction=direction,
            terms=terms,
            after={k: read.pos[k] for read in pending for k in read.unended if k in read.pos},
            per_end=per_end,
        )
        pages: dict[_SeedRead, list[EndRow]] = {read: [] for read in pending}
        for r in rows:
            pages[read_of[r.end_key]].append(r)
        wholes = {read: read.advance(page, per_end) for read, page in pages.items()}
        owners = {(r.namespace, r.owner_uri) for whole in wholes.values() for r in whole}
        owners -= checked
        ends = {
            (read, link): end
            for read, whole in wholes.items()
            for link, end in _ends(whole, read.seed).items()
        }
        found, seen = await resolve(scope, ends, owners, readable=readable)
        checked |= owners
        readable |= seen
        for read, whole in wholes.items():
            kept = [
                r
                for r in whole
                if (r.namespace, r.owner_uri) in readable and (read, r.link) in found
            ]
            read.resolved |= {r.link: found[(read, r.link)] for r in kept}
            read.links = merge_forms([*read.links, *collapse(kept)], read.nodes)
        pending = [read for read in pending if read.unended and len(read.links) <= want]
    return {
        read.seed: _served(read.links, bool(read.unended), want, after, read.resolved, readable)
        for read in reads
    }


def _ends(rows: Iterable[EndRow], seed: SeedRef) -> dict[LinkKey, EndRef]:
    """The other end of each link of `rows` that does not name the seed, with the items
    whose rows assert that link by namespace and address, as one key's rows hold them. A
    link's rows are all at hand once it is whole, so its end is looked for in the same
    namespaces in the same order whatever shares its page, and whichever key or
    statement its rows came from first."""
    own = frozenset(seed.keys)
    owners: dict[LinkKey, set[Address]] = {}
    addresses: dict[LinkKey, str] = {}
    for r in rows:
        if r.other_key not in own:
            owners.setdefault(r.link, set()).add((r.namespace, r.owner_uri))
            addresses.setdefault(r.link, r.other_address)
    return {
        link: EndRef(link[2], addresses[link], tuple(sorted(o)), seed.namespace)
        for link, o in owners.items()
    }


def _one_item_per_address(
    found: Mapping[LinkKey, Resolved], through: LinkKey | None
) -> dict[LinkKey, Resolved]:
    """What each link of `found` up to `through` (every one, when None) names. An edge
    names its ends by address alone, so an address names one item in a read: the first
    live item a link toward it found in key order, else the first deleted one. Every
    other link toward that address names that item too, its own proofs kept beside the
    item's; when its own end found another item there, what it names stands in for that
    one (`Resolved.stands_in`)."""
    held = sorted(link for link in found if through is None or link <= through)
    items: dict[str, Resolved] = {}
    for link in held:
        end = found[link]
        if items.setdefault(end.address, end).state != "live" and end.state == "live":
            items[end.address] = end
    out: dict[LinkKey, Resolved] = {}
    for link in held:
        end = found[link]
        if end != (item := items[end.address]):
            other = (end.namespace, end.source_uri) != (item.namespace, item.source_uri)
            end = replace(item, copies=item.copies + end.copies, stands_in=other)
        out[link] = end
    return out


def _served(
    links: list[LogicalLink],
    bounded: bool,
    want: int,
    after: LinkPosition | None,
    resolved: Mapping[LinkKey, Resolved],
    owners: Mapping[Address, Admitted | None],
) -> NodeLinks:
    """A seed's gathered links in served order past `after`, each naming what its other
    end's address names among them (`_one_item_per_address`). A read that stopped before
    its rows ended keeps its first `want + 1` links in key order, so what it holds, and
    what an address names, does not move with the size of its pages."""
    if bounded:
        links = sorted(links, key=lambda link: link.link)[: want + 1]
    last_key = links[-1].link if bounded and links else None
    resolved = _one_item_per_address(resolved, last_key)
    if after is not None and after.rank == 2:
        tail = sorted((link for link in links if link.link > after.link), key=lambda x: x.link)
        return NodeLinks(tail, None, bounded, last_key, resolved, owners)
    ordered = hub_order(links)
    if after is not None:
        ordered = [link for link in ordered if position_of(link, sorted_block=True) > after]
    return NodeLinks(ordered, len(links), bounded, last_key, resolved, owners)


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
    """The call that serves the links past `cursor`: the same item, the arguments every
    continuation of the call sends again (`call`), and the same links fields."""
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
    resolved: Mapping[LinkKey, Resolved],
    limit: int | None,
    max_nodes: int,
) -> tuple[list[LogicalLink], Literal["limit", "nodes"] | None]:
    """The links one answer serves, and the bound that stopped it before `links` ended,
    if one did: `limit` links at most, and none that would make a node past `max_nodes`,
    the seed's included. A node is an item, however many of its addresses the links
    name."""
    page: list[LogicalLink] = []
    nodes: set[str] = set()
    for link in links:
        if limit is not None and len(page) == limit:
            return page, "limit"
        node = resolved[link.link].address
        if node not in nodes and len(nodes) + 1 >= max_nodes:
            return page, "nodes"
        nodes.add(node)
        page.append(link)
    return page, None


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
    """`revised` for a live item whose revision is past one a link that found it names."""
    if end.state != "live":
        return end.state
    named = [int(r) for link in links if (r := link.attributes.get("revision", "")).isdigit()]
    return "revised" if any(end.revision > n for n in named) else "live"


def _seed_node(seed: SeedRef, kinds: Mapping[Address, str]) -> GraphNode:
    """The item read, at hop 0, by the address and namespace it was read by."""
    return GraphNode(
        address=seed.address,
        title=seed.title,
        kind=kinds[(seed.namespace, seed.source_uri)],
        namespace=seed.shown_namespace,
        source_class=seed.source_class or None,
        state="live",
        hop=0,
    )


async def _node_kinds(
    org: str, seed: SeedRef, page: Iterable[LogicalLink], resolved: Mapping[LinkKey, Resolved]
) -> dict[Address, str]:
    """The kinds of the seed and of each item `page` links it to, in one read."""
    tags = {(seed.namespace, seed.source_uri): seed.tags}
    for link in page:
        end = resolved[link.link]
        if not end.kind:  # an item; an entity's kind is its own
            tags[(end.namespace, end.source_uri)] = end.tags
    return await _kinds(org, tags)


def _nodes(
    seed_node: GraphNode,
    page: Sequence[LogicalLink],
    resolved: Mapping[LinkKey, Resolved],
    kinds: Mapping[Address, str],
) -> list[GraphNode]:
    """The seed's node, then each item `page` links it to (`_end_nodes`)."""
    return [seed_node, *_end_nodes(page, resolved, kinds).values()]


def _end_nodes(
    links: Iterable[LogicalLink],
    resolved: Mapping[LinkKey, Resolved],
    kinds: Mapping[Address, str],
) -> dict[str, GraphNode]:
    """The node of each item `links` link a seed to, by its address, in the order they
    first reach it: once however many links and addresses reach it, its state read over
    those links."""
    by_node: dict[str, list[LogicalLink]] = {}
    for link in links:
        by_node.setdefault(resolved[link.link].address, []).append(link)
    nodes: dict[str, GraphNode] = {}
    for address, reaching in by_node.items():
        end = resolved[reaching[0].link]
        found = [link for link in reaching if not resolved[link.link].stands_in]
        nodes[address] = GraphNode(
            address=end.address,
            title=end.title,
            kind=end.kind or kinds[(end.namespace, end.source_uri)],
            namespace=end.shown_namespace,
            source_class=end.source_class or None,
            state=_state(end, found),
            hop=1,
            moved_from=end.moved_from,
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


def _record_unresolved(page: Sequence[LogicalLink], resolved: Mapping[LinkKey, Resolved]) -> None:
    """The unresolved share of the served links of each relation."""
    by_relation: dict[str, list[bool]] = {}
    for link in page:
        label = link.relation if relations.seed_entry(link.relation) is not None else "other"
        by_relation.setdefault(label, []).append(resolved[link.link].state == "unresolved")
    for label, unresolved in by_relation.items():
        metrics.record_links_unresolved(label, sum(unresolved) / len(unresolved))


def _proofs(plan: ReadPlan, page: Iterable[LogicalLink], nl: NodeLinks) -> Proofs:
    """The proof of the mirrored copies `page` serves (`_admitted`). An answer that
    retains it is refused when access to any of them ends before it is sent."""
    return Proofs(plan, tuple(_admitted(page, nl).values()))


def _admitted(page: Iterable[LogicalLink], nl: NodeLinks) -> dict[Address, Admitted]:
    """The admission of each mirrored copy `page` serves: those its nodes rest on
    (`Resolved.copies`) and each copy asserting one of its links."""
    admitted: dict[Address, Admitted] = {}
    for link in page:
        for item in nl.resolved[link.link].copies:
            admitted[(item.candidate["namespace"], item.candidate["source_uri"])] = item
        for owner in link.owners:
            if (asserting := nl.owners.get(owner)) is not None:
                admitted[owner] = asserting
    return admitted


async def neighbours(
    scope: LinkScope,
    seed: SeedRef,
    req: LinksRequest,
    cursor: WalkCursor | None,
    pairs: Sequence[tuple[str, str]],
    ix: RelationIndex,
    *,
    call: Mapping[str, Any],
    room: Room | None = None,
) -> Graph:
    """The seed's links at depth 1 as one answer serves them: in served order past the
    cursor's position, `limit` at most (unset: up to the node cap), with a node cut and
    its `next` when a `limit` left links over, or a graph cut when the node cap did. A
    graph past `room` is cut at the last link that fits, with a graph cut that names the
    budget and a `next` past that link. Each `next` repeats `call`, the fields of the
    call that select its text and its reply budget. The answer retains the proof of the
    mirrored copies it serves (`_proofs`)."""
    after = cursor.after if cursor is not None else None
    block = after is None or after.rank < 2
    max_nodes = settings.knowledge_links_traverse_max_nodes
    want = SEED_ORDER_MAX if block else (req.limit or max_nodes)
    terms = authority_terms(scope, req.authority)
    read = await node_links(scope, [seed], pairs, terms, want, direction=req.direction, after=after)
    nl = read[seed]
    page, stop = _page(nl.links, nl.resolved, req.limit, max_nodes)
    last: LinkPosition | None = None
    if stop is not None:  # more in this order
        last = position_of(page[-1], sorted_block=block)
    elif nl.last_key is not None:  # the block ended; the key-order tail follows
        last = LinkPosition(2, 0, *nl.last_key)
    as_of = cursor.as_of if cursor is not None else datetime.now(UTC)

    def next_after(position: LinkPosition, mode: CursorMode) -> NextCall:
        at = WalkCursor(mode, 1, node_name(seed.node_key), position, as_of)
        return _next(scope.org, seed, req, at, call)

    kinds = await _node_kinds(scope.org, seed, page, nl.resolved)
    node = _seed_node(seed, kinds)
    if nl.degree is not None:  # a key-order page counts from its position, not the node's
        node = node.model_copy(
            update={"degree": nl.degree, "degree_bounded": nl.degree_bounded or None}
        )
    edges = [_edge(seed, link, nl.resolved[link.link].address, ix) for link in page]
    cut: GraphCut | None = None
    if last is not None and req.limit and stop != "nodes":
        remaining = None if nl.degree_bounded else len(nl.links) - len(page)
        node_cut = NodeCut(reason="limit", remaining=remaining, next=next_after(last, "limit"))
        node = node.model_copy(update={"truncated": True, "cut": node_cut})
    elif last is not None:  # the node cap stopped the page, or `limit` is unset
        cut = GraphCut(reason="nodes", next=next_after(last, "nodes"))
    graph = Graph(
        nodes=_nodes(node, page, nl.resolved, kinds),
        edges=edges,
        truncated=last is not None,
        cut=cut,
    )
    if room is not None and len(page) > 1 and not room.fits(graph):
        fits, reason = room.fits, room.reason
        short = node.model_copy(update={"truncated": True, "cut": None})

        def cut_to(n: int) -> Graph:
            nxt = next_after(position_of(page[n - 1], sorted_block=block), "reply")
            return Graph(
                nodes=_nodes(short, page[:n], nl.resolved, kinds),
                edges=edges[:n],
                truncated=True,
                cut=GraphCut(reason=reason, next=nxt),
            )

        n = _most_that_fit(len(page), lambda n: fits(cut_to(n)))
        page, graph = page[:n], cut_to(n)
    _record_unresolved(page, nl.resolved)
    source_publication.retain(_proofs(scope.plan, page, nl))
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
    row can exist, and the graph is empty; past that check every read is timed."""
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
        try:
            scope = await scope_for(input.org, input.namespace)
            keys: tuple[int, ...] = ()
            if own:
                [keys] = await seed_keys(
                    input.org, [((seed.namespace, seed.source_uri), address, own)]
                )
            ref = SeedRef(
                seed.namespace,
                seed.source_uri,
                address,
                input.namespace,
                keys,
                seed.title,
                _source_tags(seed.tags, seed.actor),
                seed.source_class,
            )
            if not keys:  # an address no link can name
                kinds = await _kinds(input.org, {(ref.namespace, ref.source_uri): ref.tags})
                return Graph(nodes=[_seed_node(ref, kinds)], edges=[]), scope.skipped
            fit = room(scope.skipped) if room is not None else None
            graph = await neighbours(scope, ref, req, cursor, pairs, ix, call=call, room=fit)
            return graph, scope.skipped
        finally:
            metrics.record_link_read(time.perf_counter() - started, depth=1)


# --- Expanding search hits ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HitAt:
    """The item a served search hit names: the namespace and address the hit shows, and
    where the item is stored when the hit knows it (a mirrored copy's mirror and
    suffixed address)."""

    namespace: str
    source_uri: str
    stored: Address | None = None


@dataclass(frozen=True, slots=True)
class Following:
    """The links the items shown in one namespace follow, as `knowledge.get` there reads
    them: the namespace's relation registry, which renders each edge, and the stored
    pairs the requested relations read in it ([] for every relation)."""

    ix: RelationIndex
    pairs: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class Expansion:
    """A hit's linked items as a search answer serves them, and the cut of the rest."""

    linked: list[LinkedItem]
    cut: NodeCut | None = None


_UNEXPANDED: Final = Expansion([])


def _hit_candidates(scope: LinkScope, hit: HitAt) -> list[Address]:
    """Where a hit's item may be stored: where the hit says, else the namespace's own
    document, then its readable shadow's, then the copy of each admitted source
    registered there, the order `knowledge.get` of its address reads them in."""
    if hit.stored is not None:
        return [hit.stored]
    shadow = naming.shadow_of(hit.namespace)
    shadows = [(shadow, hit.source_uri)] if shadow in scope.labels.shadows else []
    copies = [
        (mirror, hit.source_uri + mirror_uri_suffix(sid))
        for (mirror, sid), registered in sorted(scope.plan.sources.items())
        if registered == hit.namespace
    ]
    return [(hit.namespace, hit.source_uri), *shadows, *copies]


async def _placed(
    scope: LinkScope, hits: Sequence[HitAt]
) -> tuple[list[Address | None], dict[Address, Admitted | None]]:
    """Where each hit's item is stored: the first of its candidates with a live head the
    reader may read, in one head read per namespace, with the admission of each such
    head (`visible`). A seed's own rows are read unchecked, so an item the reader may not
    read is never one, whatever item the search served at its address. None for a hit
    placed nowhere."""
    candidates = [_hit_candidates(scope, hit) for hit in hits]
    heads = await _heads(scope.org, {at for found in candidates for at in found})
    seen = await visible(scope.org, scope, heads.values())
    return [next((at for at in found if at in seen), None) for found in candidates], seen


def _disjoint(seeds: Iterable[SeedRef]) -> list[list[SeedRef]]:
    """`seeds` in batches in which no two share a key, each seed in the first batch it
    fits: a read gives each row to the one seed of its key, and items of one address in
    two namespaces share their keys."""
    batches: list[tuple[list[SeedRef], set[int]]] = []
    for seed in seeds:
        batch = next((b for b in batches if b[1].isdisjoint(seed.keys)), None)
        if batch is None:
            batch = ([], set())
            batches.append(batch)
        batch[0].append(seed)
        batch[1].update(seed.keys)
    return [batch for batch, _ in batches]


def rest_call(namespace: str | None, address: str, req: ExpandLinks) -> NextCall:
    """The `knowledge.get` that serves every link of the item at `address` under `req`,
    in the fetch's own order from its first; with no namespace, in the caller's default
    one."""
    links = LinksRequest(relations=req.relations, authority=req.authority)
    arguments = {
        "source_uri": address,
        "links": links.model_dump(mode="json", exclude_defaults=True),
    }
    return NextCall(
        op="knowledge.get",
        arguments={"namespace": namespace, **arguments} if namespace else arguments,
    )


def _expansion(
    seed: SeedRef,
    nl: NodeLinks,
    req: ExpandLinks,
    limit: int,
    ix: RelationIndex,
    kinds: Mapping[Address, str],
) -> Expansion:
    """The first `limit` of the seed's links, each with the node at its other end as the
    fetch builds them: a node's state is read over every link the read gathered to it,
    as the fetch's page holds them. A cut follows when more are left, with their count
    unless the read stopped before counting them all."""
    page = nl.links[:limit]
    addresses = [nl.resolved[link.link].address for link in page]
    served = set(addresses)
    reaching = [link for link in nl.links if nl.resolved[link.link].address in served]
    nodes = _end_nodes(reaching, nl.resolved, kinds)
    linked = [
        LinkedItem(edge=_edge(seed, link, at, ix), node=nodes[at])
        for link, at in zip(page, addresses, strict=True)
    ]
    if len(nl.links) <= limit:
        return Expansion(linked)
    remaining = None if nl.degree_bounded else len(nl.links) - limit
    rest = rest_call(seed.shown_namespace, seed.address, req)
    return Expansion(linked, NodeCut(reason="limit", remaining=remaining, next=rest))


async def expand(
    scope: LinkScope,
    hits: Sequence[HitAt],
    req: ExpandLinks,
    limit: int,
    follows: Mapping[str, Following],
) -> list[Expansion]:
    """Each hit's readable links at depth 1 as a search answer serves them, aligned with
    `hits`: the first `limit` in served order over what the read gathered, and a cut
    with the fetch that reads the rest. A hit follows its shown namespace's `follows`,
    and one shown in a namespace that has none is not expanded. The read stops past
    `max(limit, knowledge_links_hub_degree)` links, so for an item with at most that many
    they are the first page `knowledge.get` serves, and a busier item reads pages of that
    many rows plus one until it holds more. As `knowledge.get`, it sets no cap on its
    pages: rows the reader may not read fill no seed, and a cap would cut off just the
    items whose rows are out of reach. One paged end read serves the items of every hit,
    a second only items sharing a key with one already read or following other
    relations. Hits of one item share its expansion; a hit placed nowhere, or whose
    address no link can name, has none. The answer retains the proof of every mirrored
    copy the expansion rests on: each seed's and those its served links rest on
    (`_admitted`)."""
    placed, seen = await _placed(scope, hits)
    shown: dict[Address, HitAt] = {}
    for at, hit in zip(placed, hits, strict=True):
        if at is not None and hit.namespace in follows:
            shown.setdefault(at, hit)
    owned = (
        (
            at,
            hit.source_uri,
            _keys(scope.org, (hit.source_uri, *document_addresses(hit.source_uri))),
        )
        for at, hit in shown.items()
    )
    items = [item for item in owned if item[2]]
    seeds = {
        at: SeedRef(at[0], at[1], address, shown[at].namespace, keys)
        for (at, address, _), keys in zip(items, await seed_keys(scope.org, items), strict=True)
    }
    if not seeds:
        return [_UNEXPANDED] * len(hits)
    by_pairs: dict[tuple[tuple[str, str], ...], list[SeedRef]] = {}
    for seed in seeds.values():
        by_pairs.setdefault(follows[seed.shown_namespace].pairs, []).append(seed)
    want = max(limit, settings.knowledge_links_hub_degree)
    terms = authority_terms(scope, req.authority)
    read: dict[SeedRef, NodeLinks] = {}
    for pairs, group in by_pairs.items():
        for batch in _disjoint(group):
            read |= await node_links(scope, batch, pairs, terms, want)
    ends = [nl.resolved[link.link] for nl in read.values() for link in nl.links[:limit]]
    kinds = await _kinds(
        scope.org, {(e.namespace, e.source_uri): e.tags for e in ends if not e.kind}
    )
    admitted = {at: a for at in seeds if (a := seen[at]) is not None}
    for nl in read.values():
        admitted |= _admitted(nl.links[:limit], nl)
    source_publication.retain(Proofs(scope.plan, tuple(admitted.values())))
    built = {
        at: _expansion(seed, read[seed], req, limit, follows[seed.shown_namespace].ix, kinds)
        for at, seed in seeds.items()
    }
    return [built.get(at, _UNEXPANDED) if at is not None else _UNEXPANDED for at in placed]
