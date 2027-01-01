"""A decision's history (docs/architecture/decision-lineage.md, A decision's history).

`versions` answers `memory.history`'s `decision_versions`: every version of a decision key
by said time, each with the sources that said it, who wrote it and whether it is the one
the decision serves now. It answers beside the page's rows and under the page's checks: a
key whose current row the page does not list, because the head check, the erasure fence
or the retention window hides it or the caller's history does not read its writer, has
none; a key deleted and written again lists the versions of its current life alone; a
version an expiry anonymized, or whose statement matches a deletion, serves no statement.
A source's title, address and link are served only to a caller who reads its namespace,
and of a per-item decision only for a source in the item it governs from, whose speaker
and place in a recording are served there alone (`decision_mirror.said_in_item`).

`chain_ends` answers `memory.chain`'s decision leg: on the why side the decisions of
other scopes a decision restates or revises, its current version and the versions that
version replaces; on the impact side the decisions that restate or revise it, each
decision followed on the side of the seed it was reached on alone. Each is kept only as a
links read keeps a link, so an end the caller cannot read is left out and counted
nowhere, a link kept notes the row of each item asserting it that is no decision on the
run's record of the caller's reads, and a version serves its outcome only where
`memory.history` would serve its statement without an audit. `current_across` names the
version said latest among them.
"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final, Literal, NamedTuple

from server.core.ch import decision_reads, plain_reads, query_step_tag
from server.core.datetimes import as_aware_utc
from server.core.instances import fleet_at_cached
from server.core.past_time import bound_time
from server.knowledge.app import item_links_read
from server.knowledge.app.item_links_read import EndRef, LinkScope, NodeLinks, Resolved, SeedRef
from server.knowledge.domain import addresses
from server.knowledge.domain.addresses import (
    DecisionRef,
    canonical,
    decision_address,
    parse_decision_address,
)
from server.knowledge.domain.item_links import LINK_STORE_MIGRATION, LogicalLink
from server.memory.api.models_temporal import DecisionVersionOut, LineageOut
from server.memory.app import decision_mirror, decision_versions_read, past_time
from server.memory.app.decision_trust import CitedDocs, cited_documents
from server.memory.domain.decision_lineage_links import CHAIN_RELATIONS
from server.memory.domain.decision_schema import DECISION_TAG
from server.memory.domain.decision_versions import (
    EdgeRead,
    VersionRead,
    VersionStamp,
    oldest_first,
    stamp_of,
)
from server.memory.domain.lineage import EXTRACTOR_WRITER, MemoryKey, Quote
from server.memory.domain.quote_turns import quote_link
from server.memory.store import DecisionRecord, active_decision_records, decision_rederivations
from server.memory.store.history import HistoryVersion
from server.observability import degradations

_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


class DecisionHistory(NamedTuple):
    """A decision's versions as `memory.history` serves them, the memory id of the current
    life of its writer's key ('' with no version), and the record id and memory versions of
    each version whose statement is served: what a `high` decision audits."""

    memory_id: str
    versions: tuple[DecisionVersionOut, ...]
    stated: tuple[tuple[str, tuple[int, ...]], ...] = ()


NO_HISTORY: Final = DecisionHistory("", ())


async def versions(
    org: str,
    namespace: str,
    key: str,
    listed: Sequence[HistoryVersion],
    guard: past_time.HistoryGuard,
    *,
    item: str = "",
) -> DecisionHistory:
    """The versions of the decision at `key`, oldest said first, when the newest of the
    rows `listed` holds of the writer whose records they are is a decision row; `listed` is
    a `memory.history` first page's rows past its `guard`, newest first. A key several
    writers hold a decision at answers the decision of the newest such row. `NO_HISTORY`
    otherwise, and when the versions cannot be read (`decision_history: versions_unread`).
    A key deleted and written again has a new memory id and keeps the closed records of its
    earlier lives, which no version of its current life is: only the records written since
    its head's life began are listed, so a life a delete ended, or the retention window
    removed, lists none. `item`: the item of `namespace`, a mirror, a per-item decision
    governs from, the one document it names its sources by (`_Sources`)."""
    # Newest first, so a writer's first row is of its key's current life and names its id.
    newest: dict[tuple[str, str, str], HistoryVersion] = {}
    for r in listed:
        newest.setdefault((r.agent, r.user_id, r.session_id), r)
    shown = {writer: r.memory_id for writer, r in newest.items() if DECISION_TAG in r.tags}
    if not shown:
        return NO_HISTORY
    try:
        found = await decision_versions_read.versions(org, namespace, [key])
    except Exception as e:  # noqa: BLE001 — the versions degrade, never fail the history's rows
        degradations.partial("decision_history", "versions_unread", e)
        return NO_HISTORY
    # `shown` keeps the order of `listed`: the first writer holding versions wrote last.
    writer = next((w for w in shown if (namespace, *w, key) in found), None)
    if writer is None:
        return NO_HISTORY
    agent, user_id, session_id = writer
    read = found[(namespace, agent, user_id, session_id, key)]
    # The row's life under the name it is stored under, which `memory.history` judges
    # apart from a row of the writer's under the other name.
    row_key = (newest[writer].namespace, (agent, user_id, session_id, key))
    began = guard.life_began.get(row_key)
    if began is None:
        return NO_HISTORY
    read = [v for v in read if as_aware_utc(v.ingested_at) >= began]
    if not read:
        return NO_HISTORY
    statements = [v.statement for v in read]
    named = _Sources(namespace, item)
    refused, docs, rederiving = await asyncio.gather(
        past_time.refused_texts(org, namespace, user_id, statements, erasure_only=False),
        _cited(org, namespace, read, named),
        _rederiving(org, (namespace, *writer, key)),
    )
    mark = guard.anonymized.get(row_key)
    through = mark[0] if mark is not None else None
    served = [
        (v, "" if at in refused or _anonymized(v, through) else v.statement)
        for at, v in enumerate(read)
    ]
    return DecisionHistory(
        str(shown[writer]),
        tuple(
            _version_out(v, statement, docs, named, rederiving=v.version_id in rederiving)
            for v, statement in served
        ),
        tuple((v.version_id, v.memory_versions) for v, statement in served if statement),
    )


def audit_subjects(
    key: str, history: DecisionHistory, audited: Collection[int]
) -> list[dict[str, Any]]:
    """The `memory.sensitive_read` subjects of the statements `history` serves beyond the
    row versions the page audited (`audited`): each memory version that holds a served
    statement, once, and a version that holds none by its record id."""
    named = {"memory_key": key, "memory_id": history.memory_id}
    seen = set(audited)
    out: list[dict[str, Any]] = []
    for version_id, memory_versions in history.stated:
        if not memory_versions:
            out.append({**named, "version_id": version_id})
        for m in memory_versions:
            if m not in seen:
                seen.add(m)
                out.append({**named, "version": m})
    return out


def _anonymized(v: VersionRead, through: int | None) -> bool:
    """Whether an expiry anonymized the version: every memory version holding its text is
    at or below the newest one anonymized, or, holding none, it was written before that."""
    if through is None:
        return False
    if v.memory_versions:
        return max(v.memory_versions) <= through
    return as_aware_utc(v.ingested_at) <= bound_time(through)


class _Sources(NamedTuple):
    """Which sources of a decision of `namespace` are named: every one, or of a per-item
    decision only those in `item`, the item of that mirror it governs from, whose list
    admitted the caller (`decision_mirror.said_in_item`)."""

    namespace: str
    item: str = ""

    def names(self, e: EdgeRead) -> bool:
        """Whether the source `e` is named."""
        return not self.item or decision_mirror.said_in_item(
            (e.doc_namespace, e.source_uri), self.namespace, self.item
        )


async def _cited(
    org: str, namespace: str, read: Iterable[VersionRead], named: _Sources
) -> CitedDocs:
    """The documents the versions' served sources cite that the caller may read, with their
    facts; a folded source is never served, and one `named` leaves out is named by no
    title or link, so neither is read. A failed facts read of a
    namespace leaves its sources their address and chat link, with no title or document
    link (`decision_trust: item_facts_unread`). Unread is unreadable: a failed read of the
    namespaces the caller reads serves no title, address or link for any source
    (`decision_history: source_reach_unread`)."""
    cited: dict[str, set[str]] = {}
    for v in read:
        for e in v.edges:
            if e.stance != "folded" and named.names(e):
                cited.setdefault(e.doc_namespace, set()).add(e.source_uri)
    if not cited:
        return CitedDocs(set(), {}, set())
    try:
        return await cited_documents(org, cited, {namespace}, with_facts=True, for_emails=False)
    except Exception as e:  # noqa: BLE001 — source titles degrade, never fail the history
        degradations.partial("decision_history", "source_reach_unread", e)
        return CitedDocs(set(), {}, set(cited))


async def _rederiving(org: str, key: MemoryKey) -> set[str]:
    """The record ids of the decision `key` its remaining sources are stating again; none
    when the read fails, since a stripped version states nothing either way."""
    try:
        return (await decision_rederivations.pending_of(org, [key])).get(key, set())
    except Exception as e:  # noqa: BLE001 — the flag degrades, never the history
        degradations.partial("decision_history", "rederiving_unread", e)
        return set()


def _version_out(
    v: VersionRead,
    statement: str,
    docs: CitedDocs,
    named: _Sources,
    *,
    rederiving: bool = False,
) -> DecisionVersionOut:
    """A version as `memory.history` serves it, with its sources by said time, each named
    as `named` names it; a source folded past the lineage limit is left out, as the
    decision's `lineage_folded` counts it. A version that holds no memory version names no
    writer: its record stores none. `rederiving`: its remaining sources are stating it
    again."""
    edges = sorted(
        (e for e in v.edges if e.stance != "folded"),
        key=lambda e: (
            as_aware_utc(e.said_at) if e.said_at else _EPOCH,
            e.doc_namespace,
            e.source_uri,
        ),
    )
    return DecisionVersionOut(
        version_id=v.version_id,
        said_at=v.said_at,
        current=v.current,
        superseded=v.status == "superseded",
        statement=statement,
        changed_by=v.changed_by,
        lineage=[_lineage_out(e, v, docs, named.names(e)) for e in edges],
        memory_versions=[str(m) for m in v.memory_versions],
        source_gone=v.source_gone,
        rederiving=rederiving,
    )


def _lineage_out(e: EdgeRead, v: VersionRead, docs: CitedDocs, named: bool) -> LineageOut:
    """One source of `v`. Its title, address and link are served only when the caller
    reads its namespace; the speaker of a version a person erasure scrubbed is left out.
    A source not `named` (`_Sources.names`) serves its origin, said time and stance
    alone."""
    readable = named and e.doc_namespace in docs.readable
    facts = docs.facts.get((e.doc_namespace, e.source_uri)) if readable else None
    quote = _quote_of(e, v.version_id) if named else None
    link, _kind = quote_link(
        e.origin,
        permalink=quote.permalink if quote is not None and readable else "",
        recording_link=facts.recording_link if facts is not None else "",
        source_link=facts.source_link if facts is not None else "",
    )
    spoken = (quote.speaker if quote is not None else "") or e.speaker
    speaker = "" if v.scrubbed or not named else spoken
    return LineageOut(
        origin=e.origin,
        source_title=facts.title if facts is not None else "",
        speaker=speaker,
        said_at=e.said_at,
        link=link,
        offset_ms=quote.offset_start_ms if quote is not None else None,
        recording_file=quote.recording_file if quote is not None else 0,
        address=_address(e.source_uri) if readable else "",
        stance=e.stance,
    )


def _quote_of(e: EdgeRead, version_id: str) -> Quote | None:
    """The quote of `e` that says the version: the first tagged with it, else the first
    that names no version; None when the edge holds neither."""
    return next((q for q in e.quotes if q.record_id == version_id), None) or next(
        (q for q in e.quotes if not q.record_id), None
    )


def _address(source_uri: str) -> str:
    """A source's address as a link names it: a mirrored copy's without its suffix."""
    try:
        return canonical(source_uri)
    except ValueError:
        return source_uri


# --- The chain's decision links ----------------------------------------------------------

Side = Literal["why", "impact"]
# The side of the seed a chain's start was reached on; `seed` for the seed, followed on each.
StartSide = Literal["why", "impact", "seed"]
# A chain node: (namespace, memory key, the record id of a version, '' for the decision).
NodeId = tuple[str, str, str]
# Why follows a link toward the end said earlier, out of the node; impact into it.
_LINK_DIRECTION: Final[Mapping[Side, Literal["out", "in"]]] = {"why": "out", "impact": "in"}


@dataclass(frozen=True, slots=True)
class ChainEnd:
    """A decision or one of its versions that a chain reaches over decision links: the
    namespace that shows it, its key and a version's record id; its hop (its start's plus
    the links from there) and the side it was reached on; its title and class as the links
    read resolves it (`decision_ends`), a version's title '' where `memory.history` serves
    no statement of it or the key is `high` in any version (`KeyLife.high`); and a
    version's stamp (None for a decision, whose current version `current_across` reads,
    and for a version `memory.history` does not list)."""

    namespace: str
    memory_key: str
    version_id: str
    hop: int
    side: Side
    title: str
    source_class: str
    said: VersionStamp | None = None

    @property
    def node(self) -> NodeId:
        return (self.namespace, self.memory_key, self.version_id)


@dataclass(frozen=True, slots=True)
class ChainLink:
    """A decision link between two nodes of a chain, from the end said later, and when it
    was last asserted."""

    from_node: NodeId
    to_node: NodeId
    relation: str
    at: datetime


class DecisionChain(NamedTuple):
    ends: list[ChainEnd]  # each node once, by hop and node
    links: list[ChainLink]  # each link between two nodes of the chain once
    cut: bool  # a side stopped at its `limit`


NO_CHAIN: Final = DecisionChain([], [], False)


async def chain_ends(
    org: str,
    starts: Mapping[DecisionRef, tuple[int, StartSide]],
    *,
    depth: int,
    limit: int,
    sides: Sequence[Side] = ("why",),
) -> DecisionChain:
    """The decisions and versions the decision links reach from `starts` (each decision
    with the hop it is at and the side it was reached on), breadth first up to hop `depth`,
    on each of `sides`: the seed on each, any other start on its own side alone, since
    what rests on a decision the seed rests on does not rest on the seed. A start is
    followed only when it resolves for the reader as a link end does, and a link is kept as
    a links read keeps it (`item_links_read.node_links`, over the scope a links read of the
    starts' namespace reads): the reader reads the decision that owns it, and its other end
    resolves for the reader through the decision resolver, a version only while the
    decision holds it. So an end left out is counted nowhere. The current version of each
    start the why side follows, resolved the same way, is an end one hop past it, which
    walks on to the versions said before it, and is placed only beside a version it
    replaces: alone it would repeat its decision. A version serves its outcome only where
    `memory.history` serves its statement without an audit, and its stamp only where it
    lists it (`_served_versions`). Each side places `limit` ends at most and says it was
    cut past that, or past a node with more links than one read takes; a node both sides
    reach keeps its smaller hop, the why side's at a tie. A start whose key no decision
    address can hold has no link, and before every live replica reads the link tables
    there is none."""
    nodes: dict[NodeId, tuple[int, StartSide]] = {}
    for ref, (hop, side) in starts.items():
        node = _node(ref)
        if hop < depth and _address_of(*node) is not None:
            nodes[node] = (hop, side)
    if not nodes or not await fleet_at_cached(LINK_STORE_MIGRATION):
        return NO_CHAIN
    started_s = int(time.time())
    with query_step_tag("decision_links"), plain_reads():
        home = sorted({namespace for namespace, _, _ in nodes})
        scope = await item_links_read.scope_for(org, home[0], also=home[1:])
        nodes, current = await _read_starts(scope, nodes, with_current="why" in sides)
        if not nodes:
            return NO_CHAIN
        walks = await asyncio.gather(
            *(
                _walk(scope, _of_side(nodes, side), current, side, depth=depth, limit=limit)
                for side in sides
            )
        )
    ends: dict[NodeId, ChainEnd] = {}
    for walked in walks:
        for end in walked.ends:
            if end.node not in ends or end.hop < ends[end.node].hop:
                ends[end.node] = end
    served = await _served_versions(org, sorted(ends.values(), key=_placed_order), started_s)
    links = {(x.from_node, x.to_node, x.relation): x for walked in walks for x in walked.links}
    return DecisionChain(
        served, [links[k] for k in sorted(links)], any(walked.cut for walked in walks)
    )


async def current_across(org: str, ends: Sequence[ChainEnd]) -> ChainEnd | None:
    """Of `ends`, the one whose version was said latest (ingest time breaking a tie, as
    `decision_versions.oldest_first` orders versions), the first of `ends` that names it;
    None when none can be stamped. A version end holds its own stamp; a decision end is
    stamped here with its current version's, one read of the mined decisions' active
    records a namespace, so of decisions that restate or revise one another it names the
    one said last."""
    keys: dict[str, set[str]] = defaultdict(set)
    for end in ends:
        if end.said is None and not end.version_id:
            keys[end.namespace].add(end.memory_key)
    current = await _active_records(org, keys)
    stamped = [
        (end, stamp)
        for end in ends
        if (stamp := end.said or _stamp_of(current.get(end.node))) is not None
    ]
    if not stamped:
        return None
    latest = oldest_first([stamp for _, stamp in stamped])[-1]
    return next(end for end, stamp in stamped if stamp == latest)


def _stamp_of(record: DecisionRecord | None) -> VersionStamp | None:
    return None if record is None else stamp_of(record)


def _node(ref: DecisionRef) -> NodeId:
    return (ref.namespace, ref.memory_key, ref.version)


def _node_of(end: Resolved) -> NodeId | None:
    """The node of a resolved link end; None for an end that is no decision."""
    ref = parse_decision_address(end.address)
    return None if ref is None else _node(ref)


def _address_of(namespace: str, memory_key: str, version: str = "") -> str | None:
    """The decision address of a node; None for a key too long for one."""
    try:
        return decision_address(namespace, memory_key, version)
    except ValueError:
        return None


def _seed(node: NodeId) -> SeedRef:
    """A node as a links read walks it: stored and shown under its own namespace, at its
    decision address (every node placed has one), its keys still to read
    (`item_links_read.with_keys`)."""
    address = decision_address(*node)
    return SeedRef(node[0], address, address, node[0], ())


def _placed_order(end: ChainEnd) -> tuple[int, NodeId]:
    return (end.hop, end.node)


def _of_side(starts: Mapping[NodeId, tuple[int, StartSide]], side: Side) -> dict[NodeId, int]:
    """The starts followed on `side`, with their hops: the seed and those reached on it."""
    return {node: hop for node, (hop, of) in starts.items() if of in (side, "seed")}


async def _active_records(
    org: str, keys: Mapping[str, Collection[str]]
) -> dict[NodeId, DecisionRecord]:
    """The active record of the mined decision at each key of `keys` (by namespace), by
    the decision's node: one read a namespace, the namespaces at once."""
    if not keys:
        return {}
    with decision_reads():
        read = await asyncio.gather(
            *(active_decision_records(org, ns, sorted(of_ns)) for ns, of_ns in keys.items())
        )
    return {
        (ns, r.memory_key, ""): r
        for ns, of_ns in zip(keys, read, strict=True)
        for r in of_ns
        if r.identity == EXTRACTOR_WRITER
    }


async def _read_starts(
    scope: LinkScope, starts: Mapping[NodeId, tuple[int, StartSide]], *, with_current: bool
) -> tuple[dict[NodeId, tuple[int, StartSide]], dict[NodeId, ChainEnd]]:
    """The starts the reader reads as decisions, each resolved as a link end is
    (`item_links_read.resolve`), with their hops and sides: a link a start owns is kept
    only when the reader reads it. With `with_current`, each such start the why side
    follows (the seed, and one reached on that side) has its current version too, as an
    end one hop past it, by the start: the active record of the mined decision at its key,
    kept when its version address resolves the same way. One active-record read a
    namespace, then one resolve. The resolver reads those records again, but answers no
    record id, and a version's address is built from one."""
    keys: dict[str, set[str]] = defaultdict(set)
    for (namespace, key, _), (_, side) in starts.items():
        if with_current and side != "impact":
            keys[namespace].add(key)
    records = await _active_records(scope.org, keys)
    wanted: dict[tuple[NodeId, str], str] = {}
    for start in starts:
        wanted[(start, "")] = decision_address(*start)
        r = records.get(start)
        if r is not None and (address := _address_of(start[0], start[1], r.record_id)):
            wanted[(start, r.record_id)] = address
    found, _ = await item_links_read.resolve(
        scope,
        {
            (start, version): EndRef(addresses.key(scope.org, address), address, (), start[0])
            for (start, version), address in wanted.items()
        },
    )
    read = {start: at for start, at in starts.items() if (start, "") in found}
    current = {
        start: ChainEnd(
            start[0],
            start[1],
            version,
            read[start][0] + 1,
            "why",
            end.title,
            end.source_class,
            stamp_of(records[start]),
        )
        for (start, version), end in found.items()
        if version and start in read
    }
    return read, current


async def _walk(
    scope: LinkScope,
    starts: Mapping[NodeId, int],
    current: Mapping[NodeId, ChainEnd],
    side: Side,
    *,
    depth: int,
    limit: int,
) -> DecisionChain:
    """One side of `chain_ends`: each hop reads the decision links of the nodes at that
    hop in one `node_links` call and places the ends it reaches, in node order, up to
    `limit`. On the why side a start's current version (`current`) joins the hop past its
    start unplaced, so its links are read there, and is placed, taking its room, with the
    first end it reaches; with none it is left out. A version is reached only from the one
    that replaces it, so that end is one no other node reached first. The side is cut
    where an end finds no room or a node holds a decision link past those its read kept
    (`item_links_read.holds_more`, one read for every such node), never for a read that
    held every one. Each link kept notes the row of each item asserting it that is no
    decision, or a per-item one (`_asserting_items`), and of its end when that is a
    per-item one (`_item_rows`), on the run's record of the reader's reads, so a write
    drawn from the chain carries a labelled row's label set. A cut side tells that links
    exist past those it serves: it notes those rows of every link it read and of each
    link found past a node's read, and the row of each such link's end that is no
    decision, or a per-item one (`_counted_rows`, `_item_rows`)."""
    direction = _LINK_DIRECTION[side]
    pairs = [(relation, direction) for relation in CHAIN_RELATIONS]
    terms = item_links_read.authority_terms(scope, "strong")
    hub_degree = item_links_read.walk_limits().hub_degree
    frontiers: dict[int, list[NodeId]] = defaultdict(list)
    for node, hop in starts.items():
        frontiers[hop].append(node)
    seen: set[NodeId] = set(starts)
    placed: dict[NodeId, ChainEnd] = {}
    waiting: dict[NodeId, ChainEnd] = {}  # current versions read and not yet placed
    taken = _SideLinks()
    cut = False
    # Hop by hop up to `depth`, while a node is left to read: a hop with none reads nothing.
    while frontiers and (hop := min(frontiers)) < depth:
        nodes = sorted(frontiers.pop(hop))
        if side == "why":
            for version in (current[n] for n in nodes if n in current):
                if version.node not in seen:
                    seen.add(version.node)
                    waiting[version.node] = version
                    frontiers[hop + 1].append(version.node)
        keyed = await item_links_read.with_keys(scope.org, [_seed(n) for n in nodes])
        refs = {ref: node for node, ref in zip(nodes, keyed, strict=True) if ref.keys}
        read = (
            await item_links_read.node_links(
                scope,
                list(refs),
                pairs,
                terms,
                max(limit - len(placed), 1),
                hub_degree=hub_degree,
                # Only the decision relations are read, which no derived rule may take.
                skip=(),
                direction=direction,
            )
            if refs
            else {}
        )
        reached, reached_from = taken.take(read, refs, hop + 1, side)
        for node in sorted(reached):
            if node in seen:
                continue
            seen.add(node)
            # The end takes its room and that of each waiting version it is reached from.
            joined = sorted(reached_from[node] & waiting.keys())
            if len(placed) + 1 + len(joined) > limit:
                cut = True
                continue
            placed |= {version: waiting.pop(version) for version in joined}
            placed[node] = reached[node]
            frontiers[hop + 1].append(node)
    # A bounded read keeps one link more than it wants, which may be every one its node
    # holds: the chain is cut where one more lies past them.
    if not cut and taken.bounded:
        more = await item_links_read.holds_more(
            scope, taken.bounded, pairs, terms, hub_degree=hub_degree, skip=(), direction=direction
        )
        cut = bool(more)
        taken.counted += (r for nl in more.values() for x in nl.links for r in _counted_rows(nl, x))
    shown = {*starts, *placed}
    kept = {k: x for k, x in taken.found.items() if x.from_node in shown and x.to_node in shown}
    item_links_read.note_served(taken.counted if cut else (r for k in kept for r in taken.drawn[k]))
    return DecisionChain(sorted(placed.values(), key=_placed_order), list(kept.values()), cut)


@dataclass(slots=True)
class _SideLinks:
    """The decision links one side of a chain reads: each by its pair and relation as first
    found (`found`), with the rows a kept link notes (`drawn`, `_asserting_items`); the
    rows a cut side notes for every link read (`counted`, `_counted_rows`); and each read
    that kept fewer links than its node may hold (`bounded`)."""

    found: dict[tuple[NodeId, NodeId, str], ChainLink] = field(default_factory=dict)
    drawn: dict[tuple[NodeId, NodeId, str], tuple[item_links_read.ServedRow, ...]] = field(
        default_factory=dict
    )
    counted: list[item_links_read.ServedRow] = field(default_factory=list)
    bounded: list[tuple[SeedRef, NodeLinks]] = field(default_factory=list)

    def take(
        self,
        read: Mapping[SeedRef, NodeLinks],
        refs: Mapping[SeedRef, NodeId],
        hop: int,
        side: Side,
    ) -> tuple[dict[NodeId, ChainEnd], dict[NodeId, set[NodeId]]]:
        """Record the links of one hop's reads (`read`, each of the node `refs` names) and
        answer each end they reach, at `hop` and as the first link to it names it, with
        the nodes it is reached from. An end that is no decision is no end."""
        reached: dict[NodeId, ChainEnd] = {}
        reached_from: dict[NodeId, set[NodeId]] = defaultdict(set)
        for ref, links in read.items():
            node = refs[ref]
            if links.degree_bounded:  # its node may hold links past the ones it kept
                self.bounded.append((ref, links))
            for link in links.links:
                self.counted += _counted_rows(links, link)
                end = links.resolved.get(link.link)
                other = None if end is None else _node_of(end)
                if end is None or other is None:
                    continue
                pair = (node, other) if link.direction == "out" else (other, node)
                key = (*pair, link.relation)
                if key not in self.found:
                    self.found[key] = ChainLink(*key, as_aware_utc(link.asserted_at))
                    self.drawn[key] = (*_asserting_items(links, link), *_item_rows(end))
                reached_from[other].add(node)
                if other not in reached:
                    reached[other] = ChainEnd(*other, hop, side, end.title, end.source_class)
        return reached, reached_from


def _counted_rows(nl: NodeLinks, link: LogicalLink) -> tuple[item_links_read.ServedRow, ...]:
    """The rows a cut side notes for `link`, read from a node that `nl` read: those of the
    items asserting it that are no decision or a per-item one (`_asserting_items`), and
    its other end's where that end is no decision, such as a document a link toward it
    names, or a per-item one (`_item_rows`), as a links answer notes what its counts draw
    on (`item_links_read.counted_rows`)."""
    end = nl.resolved.get(link.link)
    row = None if end is None or _node_of(end) is not None else end.row
    return (*_asserting_items(nl, link), *((row,) if row is not None else ()), *_item_rows(end))


def _asserting_items(nl: NodeLinks, link: LogicalLink) -> tuple[item_links_read.ServedRow, ...]:
    """The row of each item asserting `link` that its read checked and that is no decision
    or a per-item one (`item_links_read.asserting_rows`), as the run's record of the
    reader's reads takes it. A decision, as an end or as the owner of its lineage, is a
    node of the chain, read only in a namespace the reader's label scope leaves nothing
    out of (`decision_ends`): the leg that serves it notes it (`chain._decision_leg`). A
    per-item one is stored in its collection's mirror, where no leg reads it: its node
    names the collection that shows it, which holds no row of it unless a widening has
    moved it there, so the handler drops it with its links (`chain.handle_memory_chain`).
    It still takes a place, its room or a count when the side is cut, so the chain notes
    its row, which carries the item it governs from, wherever it takes one
    (`_item_rows`)."""
    return tuple(
        row
        for owner in link.owners
        if (row := nl.owner_rows.get(owner)) is not None
        and (parse_decision_address(owner[1]) is None or row.item is not None)
    )


def _item_rows(end: Resolved | None) -> tuple[item_links_read.ServedRow, ...]:
    """The row of `end` when it is a per-item decision, whose row carries the item of its
    mirror it governs from (`item_links_read.ServedRow.item`): a node of the chain that
    takes its room, or its count when the side is cut, as a read of that item; none for any
    other end."""
    if end is None or _node_of(end) is None or end.row is None or end.row.item is None:
        return ()
    return (end.row,)


async def _served_versions(org: str, ends: Sequence[ChainEnd], started_s: int) -> list[ChainEnd]:
    """`ends`, each version with its outcome only where `memory.history` serves the
    version's statement without an audit, and its stamp only where it lists it
    (`_served_in`); a decision end is left as it is. One read of the versions, of the
    keys' current lives and of the refusal policy a namespace that holds a version end,
    the namespaces at once; `started_s` is when the chain's read started, which the
    erasure fence is judged from."""
    by_ns: dict[str, list[ChainEnd]] = defaultdict(list)
    for end in ends:
        if end.version_id:
            by_ns[end.namespace].append(end)
    if not by_ns:
        return list(ends)
    read = await asyncio.gather(
        *(_served_in(org, ns, of_ns, started_s) for ns, of_ns in by_ns.items())
    )
    served = {end.node: end for of_ns in read for end in of_ns}
    return [served.get(end.node, end) for end in ends]


async def _served_in(
    org: str, namespace: str, ends: Sequence[ChainEnd], started_s: int
) -> list[ChainEnd]:
    """`_served_versions` of the version ends of one namespace, each a version of the
    mined decision at its key. A version `memory.history` does not list serves neither
    its outcome nor its stamp: its key's history is hidden (the erasure fence, the head
    check), it was written before its key's current life began, or it cannot be read
    again. A version it lists keeps its stamp and serves no outcome where the key is
    `high` in any version (the history audits each statement it serves of such a key,
    and the chain audits no read), an expiry anonymized it (`_anonymized`) or the refusal
    policy matches its statement or outcome, probed under the decision's user as
    `versions` probes. The mined decision's versions are read without their sources: the
    rest of the version read is what states a version's text as the history states it."""
    _agent, user_id, _session = EXTRACTOR_WRITER
    ids = {end.memory_key: (*EXTRACTOR_WRITER, end.memory_key) for end in ends}
    found, lives = await asyncio.gather(
        decision_versions_read.versions(
            org, namespace, sorted(ids), with_edges=False, writer=EXTRACTOR_WRITER
        ),
        past_time.served_lives(org, namespace, sorted(ids.values()), started_s),
    )
    held = {
        (namespace, key, v.version_id): v
        for key, writer in ids.items()
        for v in found.get((namespace, *writer), ())
    }
    out: list[ChainEnd] = []
    probed: list[tuple[ChainEnd, VersionRead]] = []
    for end in ends:
        v, life = held.get(end.node), lives.get(ids[end.memory_key])
        if v is None or life is None or as_aware_utc(v.ingested_at) < life.began:
            out.append(replace(end, title="", said=None))
            continue
        listed = replace(end, said=VersionStamp(v.version_id, v.said_at, v.ingested_at))
        if life.high or _anonymized(v, life.anonymized_through):
            out.append(replace(listed, title=""))
        else:
            probed.append((listed, v))
    texts = [(end.node, text) for end, v in probed for text in (v.statement, end.title) if text]
    refused = await past_time.refused_texts(
        org, namespace, user_id, [text for _, text in texts], erasure_only=False
    )
    matched = {texts[at][0] for at in refused}
    out += [replace(end, title="") if end.node in matched else end for end, _ in probed]
    return out
