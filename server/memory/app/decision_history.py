"""A decision's history (docs/architecture/decision-lineage.md, A decision's history).

`versions` answers `memory.history`'s `decision_versions`: every version of a decision key
by said time, each with the sources that said it, who wrote it and whether it is the one
the decision serves now. It answers beside the page's rows and under the page's checks: a
key whose current row the page does not list, because the head check, the erasure fence
or the retention window hides it or the caller's history does not read its writer, has
none; a key deleted and written again lists the versions of its current life alone; a
version an expiry anonymized, or whose statement matches a deletion, serves no statement.
A source's title, address and link are served only to a caller who reads its namespace.

`chain_ends` answers `memory.chain`'s decision leg: the decisions of other scopes a
decision restates or revises, the versions it supersedes, and those that restate, revise
or supersede it, each kept only as a links read keeps a link, so an end the caller cannot
read is left out and counted nowhere. `current_across` names the version said latest
among them.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final, Literal, NamedTuple

from server.core.ch import decision_reads, plain_reads, query_step_tag
from server.core.datetimes import as_aware_utc
from server.core.instances import fleet_at_cached
from server.core.past_time import bound_time
from server.knowledge.app import item_links_read
from server.knowledge.app.item_links_read import EndRef, LinkScope, Resolved, SeedRef
from server.knowledge.domain import addresses
from server.knowledge.domain.addresses import (
    DecisionRef,
    canonical,
    decision_address,
    parse_decision_address,
)
from server.knowledge.domain.item_links import LINK_STORE_MIGRATION
from server.memory.api.models_temporal import DecisionVersionOut, LineageOut
from server.memory.app import decision_versions_read, past_time
from server.memory.app.decision_trust import CitedDocs, cited_documents
from server.memory.domain.decision_schema import DECISION_TAG
from server.memory.domain.decision_versions import (
    EdgeRead,
    VersionRead,
    VersionStamp,
    oldest_first,
    stamp_of,
)
from server.memory.domain.lineage import EXTRACTOR_WRITER, Quote
from server.memory.domain.quote_turns import quote_link
from server.memory.store import active_decision_records, decision_record_versions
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
) -> DecisionHistory:
    """The versions of the decision at `key`, oldest said first, when the newest of the
    rows `listed` holds of the writer whose records they are is a decision row; `listed` is
    a `memory.history` first page's rows past its `guard`, newest first. A key several
    writers hold a decision at answers the decision of the newest such row. `NO_HISTORY`
    otherwise, and when the versions cannot be read (`decision_history: versions_unread`).
    A key deleted and written again has a new memory id and keeps the closed records of its
    earlier lives, which no version of its current life is: only the records written since
    its head's life began are listed, so a life a delete ended, or the retention window
    removed, lists none."""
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
    began = guard.life_began.get((agent, user_id, session_id, key))
    if began is None:
        return NO_HISTORY
    read = [v for v in read if as_aware_utc(v.ingested_at) >= began]
    if not read:
        return NO_HISTORY
    statements = [v.statement for v in read]
    refused, docs = await asyncio.gather(
        past_time.refused_texts(org, namespace, user_id, statements, erasure_only=False),
        _cited(org, namespace, read),
    )
    mark = guard.anonymized.get((agent, user_id, session_id, key))
    through = mark[0] if mark is not None else None
    served = [
        (v, "" if at in refused or _anonymized(v, through) else v.statement)
        for at, v in enumerate(read)
    ]
    return DecisionHistory(
        str(shown[writer]),
        tuple(_version_out(v, statement, docs) for v, statement in served),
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


async def _cited(org: str, namespace: str, read: Iterable[VersionRead]) -> CitedDocs:
    """The documents the versions' served sources cite that the caller may read, with their
    facts; a folded source is never served, so it is not read. A failed facts read of a
    namespace leaves its sources their address and chat link, with no title or document
    link (`decision_trust: item_facts_unread`). Unread is unreadable: a failed read of the
    namespaces the caller reads serves no title, address or link for any source
    (`decision_history: source_reach_unread`)."""
    cited: dict[str, set[str]] = {}
    for v in read:
        for e in v.edges:
            if e.stance != "folded":
                cited.setdefault(e.doc_namespace, set()).add(e.source_uri)
    if not cited:
        return CitedDocs(set(), {}, set())
    try:
        return await cited_documents(org, cited, {namespace}, with_facts=True, for_emails=False)
    except Exception as e:  # noqa: BLE001 — source titles degrade, never fail the history
        degradations.partial("decision_history", "source_reach_unread", e)
        return CitedDocs(set(), {}, set(cited))


def _version_out(v: VersionRead, statement: str, docs: CitedDocs) -> DecisionVersionOut:
    """A version as `memory.history` serves it, with its sources by said time; a source
    folded past the lineage limit is left out, as the decision's `lineage_folded` counts
    it. A version that holds no memory version names no writer: its record stores none."""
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
        lineage=[_lineage_out(e, v, docs) for e in edges],
        memory_versions=[str(m) for m in v.memory_versions],
        source_gone=v.source_gone,
    )


def _lineage_out(e: EdgeRead, v: VersionRead, docs: CitedDocs) -> LineageOut:
    """One source of `v`. Its title, address and link are served only when the caller
    reads its namespace; the speaker of a version a person erasure scrubbed is left out."""
    readable = e.doc_namespace in docs.readable
    facts = docs.facts.get((e.doc_namespace, e.source_uri)) if readable else None
    quote = _quote_of(e, v.version_id)
    link, _kind = quote_link(
        e.origin,
        permalink=quote.permalink if quote is not None and readable else "",
        recording_link=facts.recording_link if facts is not None else "",
        source_link=facts.source_link if facts is not None else "",
    )
    speaker = "" if v.scrubbed else (quote.speaker if quote is not None else "") or e.speaker
    return LineageOut(
        origin=e.origin,
        source_title=facts.title if facts is not None else "",
        speaker=speaker,
        said_at=e.said_at,
        link=link,
        offset_ms=quote.offset_start_ms if quote is not None else None,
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

# The decision links a chain follows, each from the decision or version said later to the
# one said earlier: `restates` and `revises` between the decisions of two scopes,
# `supersedes` between two versions of one decision.
CHAIN_RELATIONS: Final = ("restates", "revises", "supersedes")
Side = Literal["why", "impact"]
# A chain node: (namespace, memory key, the record id of a version, '' for the decision).
NodeId = tuple[str, str, str]
# Why follows a link toward the end said earlier, out of the node; impact into it.
_LINK_DIRECTION: Final[Mapping[Side, Literal["out", "in"]]] = {"why": "out", "impact": "in"}


@dataclass(frozen=True, slots=True)
class ChainEnd:
    """A decision or one of its versions that a chain reaches over decision links: the
    namespace that shows it, its key and a version's record id; its hop (its start's plus
    the links from there) and the side it was reached on; its title and class as the links
    read resolves it (`decision_ends`); and the stamp of the version it names, the current
    one for a decision (None when its record could not be read again)."""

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
    starts: Mapping[DecisionRef, int],
    *,
    depth: int,
    limit: int,
    sides: Sequence[Side] = ("why",),
) -> DecisionChain:
    """The decisions and versions the decision links reach from `starts` (each decision
    with the hop it is at), breadth first up to hop `depth`, on each of `sides`. A link is
    kept as a links read keeps it (`item_links_read.node_links`, over the scope a links
    read of the starts' namespace reads): the reader reads the decision that owns it, and
    its other end resolves for the reader through the decision resolver, a version only
    while the decision holds it. So an end left out is counted nowhere. On the why side
    each start's current version, resolved the same way, is an end one hop past it, which
    walks on to the versions said before it, and is kept only beside a version it
    replaces: alone it would repeat its decision. Each side places `limit` ends at most
    and says it was cut past that, or past a node with more links than one read takes; a
    node both sides reach keeps its smaller hop, the why side's at a tie. A start whose
    key no decision address can hold has no link, and before every live replica reads the
    link tables there is none."""
    nodes = {
        node: hop
        for ref, hop in starts.items()
        if hop < depth and _address_of(*(node := _node(ref))) is not None
    }
    if not nodes or not await fleet_at_cached(LINK_STORE_MIGRATION):
        return NO_CHAIN
    with query_step_tag("decision_links"), plain_reads():
        home = sorted({namespace for namespace, _, _ in nodes})
        scope = await item_links_read.scope_for(org, home[0], also=home[1:])
        current = await _current_versions(scope, nodes) if "why" in sides else {}
        walks = await asyncio.gather(
            *(_walk(scope, nodes, current, side, depth=depth, limit=limit) for side in sides)
        )
    ends: dict[NodeId, ChainEnd] = {}
    for walked in walks:
        for end in walked.ends:
            if end.node not in ends or end.hop < ends[end.node].hop:
                ends[end.node] = end
    links = {(x.from_node, x.to_node, x.relation): x for walked in walks for x in walked.links}
    return DecisionChain(
        await _said(org, sorted(ends.values(), key=_placed_order)),
        [links[k] for k in sorted(links)],
        any(walked.cut for walked in walks),
    )


def current_across(ends: Iterable[ChainEnd]) -> ChainEnd | None:
    """Of `ends`, the one whose version was said latest (ingest time breaking a tie, as
    `decision_versions.oldest_first` orders versions), the first of `ends` that names it;
    None when no end holds a stamp. A decision end holds its current version's stamp, so
    of decisions that restate or revise one another it names the one said last."""
    stamped = [end for end in ends if end.said is not None]
    if not stamped:
        return None
    latest = oldest_first([end.said for end in stamped if end.said is not None])[-1]
    return next(end for end in stamped if end.said == latest)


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


async def _current_versions(
    scope: LinkScope, starts: Mapping[NodeId, int]
) -> dict[NodeId, ChainEnd]:
    """Each start's current version as an end one hop past it, by the start: the active
    record of the mined decision at its key, kept only when its version address resolves
    for the reader as a link end does (`item_links_read.resolve`)."""
    keys: dict[str, list[str]] = defaultdict(list)
    for namespace, key, _ in starts:
        keys[namespace].append(key)
    with decision_reads():
        read = await asyncio.gather(
            *(active_decision_records(scope.org, ns, sorted(of_ns)) for ns, of_ns in keys.items())
        )
    records = {
        (ns, r.memory_key, ""): r
        for ns, of_ns in zip(keys, read, strict=True)
        for r in of_ns
        if r.identity == EXTRACTOR_WRITER
    }
    wanted = {
        start: address
        for start, r in records.items()
        if start in starts and (address := _address_of(start[0], start[1], r.record_id))
    }
    found, _ = await item_links_read.resolve(
        scope,
        {
            start: EndRef(addresses.key(scope.org, address), address, (), start[0])
            for start, address in wanted.items()
        },
    )
    return {
        start: ChainEnd(
            start[0],
            start[1],
            records[start].record_id,
            starts[start] + 1,
            "why",
            end.title,
            end.source_class,
            stamp_of(records[start]),
        )
        for start, end in found.items()
    }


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
    `limit`. A start's current version (`current`) is placed before the ends its links
    reach, and left out at the end when no link joins it to a version shown."""
    direction = _LINK_DIRECTION[side]
    pairs = [(relation, direction) for relation in CHAIN_RELATIONS]
    terms = item_links_read.authority_terms(scope, "strong")
    hub_degree = item_links_read.walk_limits().hub_degree
    frontiers: dict[int, list[NodeId]] = defaultdict(list)
    for node, hop in starts.items():
        frontiers[hop].append(node)
    seen: set[NodeId] = set(starts)
    placed: dict[NodeId, ChainEnd] = {}
    found: dict[tuple[NodeId, NodeId, str], ChainLink] = {}
    cut = False
    for hop in range(min(frontiers, default=depth), depth):
        nodes = sorted(frontiers.pop(hop, []))
        reached: dict[NodeId, ChainEnd] = {}
        if side == "why":
            reached |= {current[n].node: current[n] for n in nodes if n in current}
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
        for ref, links in read.items():
            node = refs[ref]
            # A read that stopped before its rows ended may hold more ends than it served.
            cut = cut or links.degree_bounded
            for link in links.links:
                end = links.resolved.get(link.link)
                other = None if end is None else _node_of(end)
                if end is None or other is None:
                    continue
                pair = (node, other) if link.direction == "out" else (other, node)
                at = as_aware_utc(link.asserted_at)
                found.setdefault((*pair, link.relation), ChainLink(*pair, link.relation, at))
                if other not in reached:
                    reached[other] = ChainEnd(*other, hop + 1, side, end.title, end.source_class)
        for node in sorted(reached):
            if node in seen:
                continue
            seen.add(node)
            if len(placed) >= limit:
                cut = True
                continue
            placed[node] = reached[node]
            frontiers[hop + 1].append(node)
    shown = {*starts, *placed}
    kept = [x for x in found.values() if x.from_node in shown and x.to_node in shown]
    joined = {n for x in kept for n in (x.from_node, x.to_node)}
    for version in current.values():
        if version.node not in joined:
            placed.pop(version.node, None)
    return DecisionChain(sorted(placed.values(), key=_placed_order), kept, cut)


async def _said(org: str, ends: Sequence[ChainEnd]) -> list[ChainEnd]:
    """`ends`, each with the stamp of the version it names that its own record holds: one
    read of the mined decisions' active records and one of the versions named, a namespace
    at a time and the namespaces at once; an end whose record is gone keeps none."""
    keys: dict[str, set[str]] = defaultdict(set)
    versions: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for end in ends:
        if end.said is not None:
            continue
        if end.version_id:
            versions[end.namespace].add((end.memory_key, end.version_id))
        else:
            keys[end.namespace].add(end.memory_key)
    namespaces = sorted({*keys, *versions})
    if not namespaces:
        return list(ends)
    with decision_reads():
        read = await asyncio.gather(
            *(_stamps(org, ns, sorted(keys[ns]), sorted(versions[ns])) for ns in namespaces)
        )
    stamps = {node: stamp for of_ns in read for node, stamp in of_ns.items()}
    return [
        end if end.said is not None else replace(end, said=stamps.get(end.node)) for end in ends
    ]


async def _stamps(
    org: str, namespace: str, keys: list[str], versions: list[tuple[str, str]]
) -> dict[NodeId, VersionStamp]:
    """The stamp of each mined decision of `keys` (its active record's) and of each version
    `versions` names, `(memory key, record id)`, in `namespace`, by node."""
    out: dict[NodeId, VersionStamp] = {}
    if keys:
        for r in await active_decision_records(org, namespace, keys):
            if r.identity == EXTRACTOR_WRITER:
                out[(namespace, r.memory_key, "")] = stamp_of(r)
    if versions:
        for r in await decision_record_versions(org, namespace, versions):
            if r.identity == EXTRACTOR_WRITER:
                out[(namespace, r.memory_key, r.record_id)] = stamp_of(r)
    return out
