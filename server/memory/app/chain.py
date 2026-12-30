"""`memory.chain`: the typed path behind a memory (why) and in front of it (impact).

`walk` goes breadth first from a seed over every relation, each key once at its shortest
hop. Each relation names which end of an edge is upstream: why follows an edge from its
downstream end in the frontier to its upstream end, impact the other way, and a relation
that names neither (`contradicts`, `related_to`, an unmapped verb) is followed from both
ends. After each hop one read keeps the keys with a live row in the caller's read scope;
only those expand, and the rest, deleted keys included, are counted and never named.

`handle_memory_chain` then reads, over the shown nodes, who wrote each row's claim and who
refuted it or set it aside (the version ladder), a hypothesis's assessments (its evidence
edges from experiments that count for it, and its writer's stated statuses), the seed's
decision record and the pending suggestions about the nodes, which stay apart from the
path. Each edge between two shown nodes is served as a sentence (`chain_text`). A row
copied from outside Loom names its class, so the MCP fence fences its excerpt and type, and
a sentence leaves a copied from node's text out and names a copied node of no kind
`memory` (`chain_text.COPIED_TYPE`), not by the type its writer chose.

A decision leg then starts from each shown node that holds the extractor's mined decision
(`decision_history.chain_ends`), on the side the walk placed it and the seed on each:
on the why side the decisions of other scopes it restates or revises, its current version
and the versions that version replaces; on the impact side the decisions that restate or
revise it. Each is a node of its own keyed by namespace, key and version, at its start's
hop plus its distance. An end the caller cannot read is no node, no edge and no count, and
the leg's room on each side is what the walks left.

Each row the answer serves goes to the run's record under the namespace it is stored in, a
derived shadow's with its label set (`_note_rows`): a node's rows, a decision end's, the
decision row a version is shown on, each version a row's facts are read from, the older
version of its id under the other name that cuts it, and each writer record a stated status
is served from, which carries the removals its writer's row had when it was written. An
experiment an assessment counts is noted too, though the row's own label covers it
(`record_kinds.assesses`). Each is noted once every node is built, so a leg that fails
notes nothing. A key's rows are read under both names, and a person's kept version stored
under the shared row's identity keeps that row's `memory_id`: a node shows the one of the
two the reader is served (`_served_order`). A row's versions and kind states are read by
the name it is stored under and its id, each name's list judged, cut and timed apart
(`upstream_reads.ladder_versions_by_name`), so a version the reader cannot read under one
name changes nothing of a row under the other. A row reads as cut, naming no first writer,
when its own list was cut or its id holds an older version the reader can read under the
other name (`_cut_rows`). What the chain reads without label columns is noted as a row of
the namespace it is stored in (`request_work.note_served`), which records what any row
stored there could carry: the seed's decision, read from its record and its writer's row,
and a version's own statement and stamp, read from the decision's closed record. A
decision's records and its writer's row are kept in the namespace itself, never in its
derived shadow, and carry removals alone, so each records its target's removal summary and
no label set. A suggestion's ends are noted once its answer is built (`link_suggestions`).
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final, Literal, NamedTuple, Protocol

from server.core import naming, request_work
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters
from server.knowledge.domain.addresses import DecisionRef
from server.memory.api.models_chain import (
    ChainEdge,
    ChainNode,
    ChainRow,
    ChainSuggestion,
    MemoryChainInput,
    MemoryChainOutput,
)
from server.memory.api.models_decision import DecisionRow
from server.memory.api.models_kinds import KindAssessment, kind_state
from server.memory.api.models_suggestions import Suggestion
from server.memory.app import decision_history, link_suggestions
from server.memory.app.decision import read_class, seed_decision
from server.memory.app.decision_history import ChainEnd, ChainLink, NodeId, StartSide
from server.memory.app.kind_records import no_live_row
from server.memory.app.kind_status import assessing_experiments, edge_assessment
from server.memory.app.serve_line import person_label
from server.memory.domain import chain_text, memory_stage, record_kinds, served_label
from server.memory.domain.lineage import EXTRACTOR_WRITER
from server.memory.domain.provenance import copied_of
from server.memory.domain.record_kinds import KINDS, Assessment, KindHead, assesses
from server.memory.domain.upstream import (
    Edge,
    SameClaims,
    Version,
    content_run,
    event_times,
    state_run_start,
)
from server.memory.store import KindRecord, kind_record_history, operator_edges
from server.memory.store.operator_edges import ChainEdgeRead
from server.memory.store.reads import kind_heads
from server.memory.store.upstream_reads import (
    NamedLadder,
    OldestVersion,
    ladder_versions_by_name,
    version_states,
)
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape

log = logging.getLogger(__name__)

# The relations whose upstream is the edge's to_key: its from_key rests on it, comes from
# it, replaces it, refines it, implements it or fixes it.
UPSTREAM_AT_TO: Final = frozenset(
    {"depends_on", "derived_from", "supersedes", "refines", "implements", "fixes"}
)
# The relations whose upstream is the edge's from_key: evidence for the to_key, or what came
# before it, caused it, influenced it or blocks it.
UPSTREAM_AT_FROM: Final = frozenset(
    {"supports", "validates", "refutes", "tests", "caused", "influenced", "blocks", "precedes"}
)
MAX_CHAIN_NODES: Final = 200  # not a setting: the keys one walk shows past its seed
ROWS_SHOWN: Final = 5  # not a setting: the rows of one node an answer shows
EXCERPT_CHARS: Final = 200  # not a setting: the characters of a row's text an answer shows

Direction = Literal["why", "impact"]


@dataclass(frozen=True, slots=True)
class Hop:
    """A key a walk reached, `hop` edges from the seed on its `direction` side, over an edge
    of `relation` from the key `via`."""

    key: str
    hop: int
    direction: Direction
    relation: str
    via: str


class Walk(NamedTuple):
    hops: list[Hop]  # each shown key once, at its shortest hop, by hop then key
    edges: list[Edge]  # every edge read, once each
    hidden: set[str]  # keys reached that `shown` kept out, never expanded
    cut: bool  # stopped at `max_nodes`, or a hop's read came back full


class Fetch(Protocol):
    """One hop's edges: out of `keys` but `from_skip`'s relations, into them but
    `to_skip`'s (`operator_edges.chain_edges` with its org and namespace bound)."""

    def __call__(
        self, keys: Sequence[str], *, from_skip: Collection[str], to_skip: Collection[str]
    ) -> Awaitable[ChainEdgeRead]: ...


# The keys of a list that a walk may show and expand.
Shown = Callable[[list[str]], Awaitable[Collection[str]]]


async def walk(
    seed: str,
    *,
    fetch: Fetch,
    shown: Shown,
    direction: Direction,
    depth: int,
    max_nodes: int = MAX_CHAIN_NODES,
) -> Walk:
    """Breadth first from `seed`, up to `depth` hops, each key once at its shortest hop;
    only the keys `shown` keeps expand, and `shown` is called once a hop with at most
    `max_nodes` keys. Why reads a frontier's edges out but the UPSTREAM_AT_FROM relations
    and its edges in but the UPSTREAM_AT_TO ones; impact swaps the two lists. An edge read
    out of a key reaches its to_key, one read into a key its from_key. The walk stops at
    the hop where the keys it has shown and the new keys the hop reaches number more than
    `max_nodes` (a key `shown` leaves out uses none of the room after its hop), or where a
    read came back full, and says it was cut."""
    from_skip, to_skip = (
        (UPSTREAM_AT_FROM, UPSTREAM_AT_TO)
        if direction == "why"
        else (UPSTREAM_AT_TO, UPSTREAM_AT_FROM)
    )
    seen = {seed}
    hops: list[Hop] = []
    edges: dict[tuple[str, str, str], Edge] = {}
    hidden: set[str] = set()
    cut = False
    frontier = [seed]
    for hop in range(1, depth + 1):
        read = await fetch(frontier, from_skip=from_skip, to_skip=to_skip)
        cut = read.cut
        reached: dict[str, Hop] = {}
        # In key order, so which edge reaches a key first does not depend on the read.
        for leg, e in sorted(read.edges, key=lambda le: (*_triple(le[1]), le[0])):
            edges.setdefault(_triple(e), e)
            via, key = (e.from_key, e.to_key) if leg == "from" else (e.to_key, e.from_key)
            if key not in seen and key not in reached:
                reached[key] = Hop(key, hop, direction, e.relation, via)
        found = sorted(reached)
        room = max_nodes - len(hops)
        if len(found) > room:
            cut, found = True, found[:room]
        kept = set(await shown(found)) if found else set()
        seen.update(found)
        hidden.update(k for k in found if k not in kept)
        frontier = [k for k in found if k in kept]
        hops += [reached[k] for k in frontier]
        if cut or not frontier:
            break
    return Walk(hops, list(edges.values()), hidden, cut)


def _triple(e: Edge) -> tuple[str, str, str]:
    return (e.from_key, e.to_key, e.relation)


async def handle_memory_chain(input: MemoryChainInput) -> MemoryChainOutput:
    if input.depth == 4:
        note_budget_shape("depth_4")
    org, namespace, seed = input.org, input.namespace, input.memory_key
    scope = request_scope()
    # The live rows read in the caller's scope, by key and id, each the one of an id the
    # reader is served: each hop's, kept for the answer, so no row is read twice.
    heads: dict[str, dict[str, KindHead]] = {}

    async def shown(keys: list[str]) -> set[str]:
        for h in _served(await kind_heads(org, namespace, keys, scope=scope)):
            heads.setdefault(h.memory_key, {})[h.memory_id] = h
        return {k for k in keys if k in heads}

    if not await shown([seed]):
        raise no_live_row(seed)
    directions: list[Direction] = (
        ["why", "impact"] if input.direction == "both" else [input.direction]
    )
    fetch = functools.partial(operator_edges.chain_edges, org, namespace)
    walks = await asyncio.gather(
        *(walk(seed, fetch=fetch, shown=shown, direction=d, depth=input.depth) for d in directions)
    )
    placed: dict[str, Hop] = {}
    for w in walks:
        for h in w.hops:
            # A key both walks reach keeps its smaller hop, the first walk's at a tie.
            if h.key not in placed or h.hop < placed[h.key].hop:
                placed[h.key] = h
    keys = [seed, *sorted(placed, key=lambda k: (placed[k].hop, k))]
    rows = {k: _shown_rows(heads[k].values()) for k in keys}

    async def decision() -> DecisionRow | None:
        if not any(h.memory_type == "decision" for h in rows[seed]):
            return None
        found = await seed_decision(org, namespace, seed)
        if found is not None:
            # Its record and its writer's row are kept in the namespace itself, never in
            # its derived shadow, and are read without label columns.
            request_work.note_served(namespace)
        return found

    # Only the extractor's mined decision holds lineage links. A node the walks placed is
    # followed on its own side, the seed on each.
    starts: dict[DecisionRef, tuple[int, StartSide]] = {
        DecisionRef(namespace, k): (
            (placed[k].hop, placed[k].direction) if k in placed else (0, "seed")
        )
        for k in keys
        if any(_mined(h) and h.memory_type == "decision" for h in heads[k].values())
    }
    facts, decided, suggested, leg = await asyncio.gather(
        _facts(org, namespace, rows, scope),
        decision(),
        _suggested(org, namespace, keys),
        _read_leg(
            org,
            namespace,
            starts,
            heads,
            scope,
            depth=input.depth,
            # The leg's room on each side: MAX_CHAIN_NODES less the nodes both walks placed.
            limit=MAX_CHAIN_NODES - len(placed),
            sides=directions,
        ),
    )
    walked = [
        ChainNode(
            memory_key=k,
            hop=placed[k].hop if k in placed else 0,
            direction=placed[k].direction if k in placed else "seed",
            rows=[_row(org, h, facts) for h in rows[k]],
        )
        for k in keys
    ]
    _note_rows([*(h for of_key in rows.values() for h in of_key), *facts.drawn])
    return MemoryChainOutput(
        seed=seed,
        seed_decision=decided,
        nodes=[walked[0], *sorted([*walked[1:], *leg.nodes.values()], key=_node_order)],
        edges=sorted(
            [*_edges(walks, rows), *_leg_edges(namespace, leg, heads)],
            key=_edge_order,
            reverse=True,
        ),
        suggested=suggested,
        # The leg counts nothing: an end the caller cannot read is never seen.
        not_shown=len(set().union(*(w.hidden for w in walks)) - placed.keys()),
        cut=any(w.cut for w in walks) or leg.cut,
    )


def _node_order(node: ChainNode) -> tuple[int, str, str, str]:
    return (node.hop, node.memory_key, node.namespace, node.version_id)


def _edge_order(edge: ChainEdge) -> tuple[datetime, str, str, str, str, str, str, str]:
    return (
        edge.at,
        edge.from_key,
        edge.to_key,
        edge.relation,
        edge.from_namespace,
        edge.to_namespace,
        edge.from_version,
        edge.to_version,
    )


class _Leg(NamedTuple):
    """What the decision leg adds: each end it shows as a node and as a sentence names it,
    by node; the decision links it read; and whether it stopped at its room."""

    nodes: Mapping[NodeId, ChainNode]
    names: Mapping[NodeId, chain_text.NodeFacts]
    links: Sequence[ChainLink]
    cut: bool


_NO_LEG: Final = _Leg({}, {}, [], False)


async def _read_leg(
    org: str,
    namespace: str,
    starts: Mapping[DecisionRef, tuple[int, StartSide]],
    heads: Mapping[str, Mapping[str, KindHead]],
    scope: ReadFilters,
    *,
    depth: int,
    limit: int,
    sides: Sequence[Direction],
) -> _Leg:
    """`_decision_leg`, or none, noted as partial, when its reads fail: the chain then
    serves the walk alone."""
    try:
        return await _decision_leg(
            org, namespace, starts, heads, scope, depth=depth, limit=limit, sides=sides
        )
    except Exception as e:  # noqa: BLE001 — the decision links never fail the walk's chain
        log.warning("memory.chain: decision links not read: %s", e)
        degradations.partial("memory.chain", "decision_links_unread", e)
        return _NO_LEG


async def _decision_leg(
    org: str,
    namespace: str,
    starts: Mapping[DecisionRef, tuple[int, StartSide]],
    heads: Mapping[str, Mapping[str, KindHead]],
    scope: ReadFilters,
    *,
    depth: int,
    limit: int,
    sides: Sequence[Direction],
) -> _Leg:
    """The decisions and versions the decision links reach from `starts` (each with its
    hop and side), each at its start's hop plus its distance, up to `depth`, `limit` at
    most a side (`decision_history.chain_ends`), less those the walk shows (`heads`, its
    live rows in the request's namespace by key and id). A decision end serves its live
    rows in its namespace, read and labelled as the walk's are; a version serves the
    decision's mined row with that version's outcome as its text (`_version_row`). An end
    with no such row is dropped. Each row an end serves is noted for the run's record
    (`_note_rows`), with what their facts draw on (`_Facts.drawn`), and a version's
    statement or stamp, read without label columns from the closed record kept beside the
    decision's row, as a row of that row's namespace (`request_work.note_served`). Each is
    noted once every node is built, so a leg that fails notes nothing."""
    if not starts:
        return _NO_LEG
    chain = await decision_history.chain_ends(
        org, starts, depth=depth, limit=max(limit, 0), sides=sides
    )
    # A decision of the request's namespace the walk shows is the walk's node.
    walked = {(namespace, k, "") for k in heads}
    ends = [e for e in chain.ends if e.node not in walked]
    wanted: dict[str, set[str]] = defaultdict(set)
    for e in ends:
        if e.namespace != namespace or e.memory_key not in heads:
            wanted[e.namespace].add(e.memory_key)
    read = await asyncio.gather(
        *(kind_heads(org, ns, sorted(of_ns), scope=scope) for ns, of_ns in wanted.items())
    )
    at: dict[tuple[str, str], list[KindHead]] = {
        (namespace, k): list(of_key.values()) for k, of_key in heads.items()
    }
    for ns, of_ns in zip(wanted, read, strict=True):
        for h in _served(of_ns):
            at.setdefault((ns, h.memory_key), []).append(h)
    decided = {e.node: _shown_rows(at.get((e.namespace, e.memory_key), ())) for e in ends}
    by_ns: dict[str, dict[str, list[KindHead]]] = defaultdict(dict)
    for e in ends:
        if not e.version_id and decided[e.node]:
            by_ns[e.namespace][e.memory_key] = decided[e.node]
    facts = dict(
        zip(
            by_ns,
            await asyncio.gather(*(_facts(org, ns, of_ns, scope) for ns, of_ns in by_ns.items())),
            strict=True,
        )
    )
    nodes: dict[NodeId, ChainNode] = {}
    names: dict[NodeId, chain_text.NodeFacts] = {}
    # Every node of `by_ns` is built below, with what their facts draw on.
    noted: list[_Labelled] = [x for of_ns in facts.values() for x in of_ns.drawn]
    unlabelled: set[str] = set()
    for e in ends:
        shown = "" if e.namespace == namespace else e.namespace
        if e.version_id:
            head = next((h for h in at.get((e.namespace, e.memory_key), ()) if _mined(h)), None)
            if head is None:
                continue
            served, name = [_version_row(head, e)], _version_name(head, e, shown)
            noted.append(head)
            if e.title or e.said is not None:
                # Read without label columns from the closed record kept beside the row.
                unlabelled.add(head.namespace)
        else:
            if not decided[e.node]:
                continue
            served = [_row(org, h, facts[e.namespace]) for h in decided[e.node]]
            name = _linked(
                chain_text.node_name(e.memory_key, namespace=shown),
                at[(e.namespace, e.memory_key)],
            )
            noted += decided[e.node]
        nodes[e.node] = ChainNode(
            memory_key=e.memory_key,
            hop=e.hop,
            direction=e.side,
            rows=served,
            namespace=shown,
            version_id=e.version_id,
        )
        names[e.node] = name
    _note_rows(noted)
    for ns in sorted(unlabelled):
        request_work.note_served(ns)
    return _Leg(nodes, names, chain.links, chain.cut)


class _Labelled(Protocol):
    """A row or record the answer serves, with the label columns it was read with."""

    @property
    def namespace(self) -> str: ...
    @property
    def label_set_id(self) -> int: ...
    @property
    def reach_removed(self) -> Sequence[str]: ...


def _note_rows(heads: Iterable[_Labelled]) -> None:
    """Note each of `heads`, rows or records the answer serves, for the run's record under
    the namespace it is stored in with its label columns (`request_work.note_served_row`):
    one under a derived shadow adds its label set, and each its removal entries."""
    for h in heads:
        request_work.note_served_row(
            h.namespace, label_set_id=h.label_set_id, reach_removed=h.reach_removed
        )


def _served(rows: Iterable[KindHead]) -> list[KindHead]:
    """Of `rows`, read at a namespace's keys, the one of each `memory_id` the reader is
    served (`_served_order`)."""
    by_id: dict[str, KindHead] = {}
    for h in rows:
        by_id[h.memory_id] = max(by_id.get(h.memory_id, h), h, key=_served_order)
    return list(by_id.values())


def _served_order(h: KindHead) -> tuple[int, datetime, bool]:
    """How a read serves one of a key's rows that share a `memory_id`, a person's kept
    version stored under the shared row's identity and that row, which it keeps: the newer
    version, as `labels.pair_of` serves it, then the newer row, and a tie to the target."""
    return (h.version, h.created_at, not naming.is_shadow(h.namespace))


def _mined(h: KindHead) -> bool:
    """Whether `h` is the decision row the extractor writes, whose versions are records."""
    return (h.agent, h.user_id, h.session_id) == EXTRACTOR_WRITER


def _linked(name: str, rows: Collection[KindHead]) -> chain_text.NodeFacts:
    """`_named` of a decision a lineage link joins: its mined row, which holds the link,
    else its newest row."""
    mined = next((h for h in rows if _mined(h)), None)
    return _named(name, mined or _shown_rows(rows)[0])


def _version_row(head: KindHead, end: ChainEnd) -> ChainRow:
    """A version of a decision as a row: the decision's mined row, with that version's
    outcome as its text ('' when the row reads high, when the key is `high` in any version
    (`KeyLife.high`), or when `memory.history` serves no statement of the version), the
    copied class the version is read by, its record's and that row's (`read_class`), and
    its said time (its ingest time when it states none) as when its claim was written."""
    said = (end.said.said_at or end.said.ingested_at) if end.said else None
    return ChainRow(
        memory_id=head.memory_id,
        agent=head.agent,
        user_id=head.user_id,
        session_id=head.session_id,
        memory_type=head.memory_type,
        excerpt="" if head.sensitivity == "high" else _one_line(end.title),
        # The end's class is never '': the links read names `imported` for a record that
        # stores none (`decision_ends`), so here such a version is not read by its row
        # alone, and neither is it in `_version_name`.
        source_class=read_class(end.source_class, head),
        written_at=said,
    )


def _version_name(head: KindHead, end: ChainEnd, namespace: str) -> chain_text.NodeFacts:
    """What a sentence names of a version: `<key> as said <day>` by its kind alone, with
    its outcome unless the row reads high, the key is `high` in any version
    (`KeyLife.high`), `memory.history` serves no statement of it or it is read as copied
    from outside Loom (`read_class`)."""
    name = chain_text.node_name(
        end.memory_key,
        namespace=namespace,
        version=end.version_id,
        said=end.said.said_at if end.said else None,
    )
    if read_class(end.source_class, head):
        return chain_text.NodeFacts(name, chain_text.COPIED_TYPE, None, "")
    excerpt = "" if head.sensitivity == "high" else _one_line(end.title)
    return chain_text.NodeFacts(name, head.memory_type, None, excerpt)


def _one_line(text: str) -> str:
    return " ".join(text.split())[:EXCERPT_CHARS]


def _leg_edges(
    namespace: str, leg: _Leg, heads: Mapping[str, Mapping[str, KindHead]]
) -> list[ChainEdge]:
    """The decision links whose two ends are shown, each end named by the node it is: an
    end of the walk by its key (`heads`, its live rows by key and id), one of the leg by
    its key, its namespace when it is not the request's and its version; a decision by
    its mined row (`_linked`)."""

    def named(node: NodeId) -> chain_text.NodeFacts | None:
        if node in leg.names:
            return leg.names[node]
        ns, key, version = node
        if ns == namespace and not version and key in heads:
            return _linked(key, heads[key].values())
        return None

    out: list[ChainEdge] = []
    for x in leg.links:
        from_node, to_node = named(x.from_node), named(x.to_node)
        if from_node is None or to_node is None:
            continue
        edge = Edge(x.from_node[1], x.to_node[1], x.relation, written_at=x.at, declared=x.at)
        out.append(
            ChainEdge(
                from_key=x.from_node[1],
                to_key=x.to_node[1],
                relation=x.relation,
                from_namespace="" if x.from_node[0] == namespace else x.from_node[0],
                to_namespace="" if x.to_node[0] == namespace else x.to_node[0],
                from_version=x.from_node[2],
                to_version=x.to_node[2],
                at=x.at,
                sentence=chain_text.sentence(edge, from_node, to_node),
            )
        )
    return out


def _shown_rows(heads: Iterable[KindHead]) -> list[KindHead]:
    """A node's rows as an answer shows them: newest first, at most ROWS_SHOWN. A mined
    row older than those takes the last place, since a decision link's sentence names its
    end by that row (`_linked`) and must name a row its node shows."""
    ordered = sorted(heads, key=lambda h: (h.created_at, h.memory_id), reverse=True)
    mined = next((h for h in ordered[ROWS_SHOWN:] if _mined(h)), None)
    return ordered[:ROWS_SHOWN] if mined is None else [*ordered[: ROWS_SHOWN - 1], mined]


# A row as its facts name it: the namespace it is stored in and its id.
RowId = tuple[str, str]


class _Facts(NamedTuple):
    """What the answer reads beside the rows, each fact by the row it is of: each row's
    versions in version order with their event times and kind states; the rows whose list
    of versions may miss an older one; each hypothesis row's assessments; and what the
    facts draw on, noted once every node is built: the writer records each stated status is
    served from, the experiment rows each assessment counts, each version a shown row's
    facts are read from, and the version under the other name that cuts a shown row."""

    versions: Mapping[RowId, list[Version]]
    cut: Collection[RowId]
    assessments: Mapping[RowId, list[KindAssessment]]
    drawn: Sequence[_Labelled]


async def _facts(
    org: str, namespace: str, rows: Mapping[str, list[KindHead]], scope: ReadFilters
) -> _Facts:
    """The versions of every shown row, the kind states of those refuted or set aside, and
    each shown hypothesis row's assessments, read at once. Each version a shown row's
    facts are read from is noted with its label columns, which an older version may hold
    beyond the row's own: a share drops the kept entry, `governance.declassify` narrows."""
    keys = list(rows)
    shown = [h for at_key in rows.values() for h in at_key]
    # A state counts only in a run reaching a row's newest version (`state_run_start`), so
    # only the keys of rows that hold one are read, beside the ladder rather than after it.
    held = sorted({h.memory_key for h in shown if record_kinds.state_value(h.memory_type, h.tags)})
    hypotheses = [h for h in shown if h.memory_type == "hypothesis"]
    ladder, states, (assessed, drawn) = await asyncio.gather(
        ladder_versions_by_name(org, namespace, keys, scope=scope),
        version_states(org, namespace, held, scope=scope),
        _assessments(org, namespace, hypotheses, scope),
    )
    listed = [v for at_key in ladder.versions.values() for v in at_key]
    # Event times per name: a running time over one name's versions alone, so a version
    # under the other name, a kept one or its redaction, moves no time of this one's.
    timed = [
        t
        for name in sorted({v.namespace for v in listed})
        for t in event_times([v for v in listed if v.namespace == name])[0]
    ]
    by_row: dict[RowId, list[Version]] = {}
    # Each row's states in version order; a refuted or set-aside version carries its state.
    # A version number is its write's nanosecond, so no two rows of an id share one.
    for v in timed:
        kind_state = states.get((v.memory_id, v.version))
        by_row.setdefault((v.namespace, v.memory_id), []).append(
            replace(v, state=kind_state.state) if kind_state else v
        )
    shown_ids = [(h.namespace, h.memory_id) for h in shown]
    versions = [v for row in shown_ids for v in by_row.get(row, ())]
    cut, older = _cut_rows(by_row, ladder)
    # A row cut by a version under the other name reads as cut because that version
    # exists, so the version is noted too, though no node shows it.
    cutting = [older[row] for row in shown_ids if row in older]
    return _Facts(by_row, cut, assessed, [*drawn, *versions, *cutting])


def _cut_rows(
    by_row: Mapping[RowId, list[Version]], ladder: NamedLadder
) -> tuple[set[RowId], dict[RowId, OldestVersion]]:
    """The rows of `by_row` whose list may miss an older version: the ladder cut their
    identity's list under their name short, or their id holds an admitted version under
    the other name older than their own (`ladder.oldest`, read whole): a shared version a
    kept one revised, or the row before it moved there, which is no version of the row's
    own name and is not read as its history. With them, that older version of each row
    it cuts."""
    cut: set[RowId] = set()
    older: dict[RowId, OldestVersion] = {}
    for (name, mid), versions in by_row.items():
        other = naming.target_of(name) if naming.is_shadow(name) else naming.shadow_of(name)
        before = ladder.oldest.get((other, mid))
        if before is not None and before.version < versions[0].version:
            older[(name, mid)] = before
        if (name, versions[0].identity) in ladder.cut or (name, mid) in older:
            cut.add((name, mid))
    return cut, older


async def _assessments(
    org: str, namespace: str, hypotheses: Sequence[KindHead], scope: ReadFilters
) -> tuple[dict[RowId, list[KindAssessment]], list[_Labelled]]:
    """Each hypothesis row's assessments, newest first, by row: the evidence edges into it
    from an experiment the caller can read that counts for it (`kind_status`: done, and
    readable by every reader of the row, `record_kinds.assesses`), and each status its
    writer stated, once a statement (a record restated without a status carries the last
    one forward); with what they draw on: the record each stated status is read from and
    each experiment row an assessment counts."""
    if not hypotheses:
        return {}, []
    keys = sorted({h.memory_key for h in hypotheses})
    evidence, history = await asyncio.gather(
        operator_edges.evidence_into(org, namespace, keys),
        kind_record_history(
            org,
            namespace,
            KINDS["hypothesis"].schema,
            [(h.memory_key, h.agent, h.user_id, h.session_id) for h in hypotheses],
        ),
    )
    sources = await kind_heads(org, namespace, sorted({e.from_key for e in evidence}), scope=scope)
    experiments = assessing_experiments(sources)
    records: dict[tuple[str, str, str, str], list[KindRecord]] = {}
    for r in history:
        records.setdefault((*r.identity, r.memory_key), []).append(r)
    out: dict[RowId, list[KindAssessment]] = {}
    drawn: list[_Labelled] = []
    for h in hypotheses:
        found: list[Assessment] = []
        for e in evidence:
            if e.to_key != h.memory_key:
                continue
            counts = [x for x in experiments.get(e.from_key, ()) if assesses(x, h)]
            if counts:
                found.append(edge_assessment(e))
                # Noted though the row's own label covers theirs (`assesses`).
                drawn += counts
        # A record carries the removals its writer's row had when it was written, which
        # the shown row may not: a kept version's, current then, or one declassified since.
        stated = {
            a.at: (a, r)
            for r in records.get(h.identity, ())
            if (a := record_kinds.writer_assessment(r.record_json, r.created_at))
        }
        drawn += [r for _, r in stated.values()]
        said = [a for a, _ in stated.values()]
        out[(h.namespace, h.memory_id)] = [
            _assessment(a) for a in sorted([*found, *said], key=_at, reverse=True)
        ]
    return out, drawn


def _at(a: Assessment) -> datetime:
    return a.at


# An assessment's outcome as served: `tests` says none.
_OUTCOME: Final[Mapping[str, Literal["supported", "refuted", "open", "none"]]] = {
    "supported": "supported",
    "refuted": "refuted",
    "open": "open",
    "": "none",
}


def _assessment(a: Assessment) -> KindAssessment:
    return KindAssessment(
        source=a.source,
        memory_key=a.key,
        relation=a.relation,
        outcome=_OUTCOME[a.outcome],
        by=a.by,
        at=a.at,
    )


def _row(org: str, h: KindHead, facts: _Facts) -> ChainRow:
    """A shown row with its label: a refuted or set-aside row's, else its stage's words and
    a person row's owner, as an explicit read labels it (`serve_line.person_label`)."""
    state = record_kinds.state_of(h.memory_type, h.tags)
    versions = facts.versions.get((h.namespace, h.memory_id), [])
    head = versions[-1] if versions else None
    stage = memory_stage.stage_of(
        h.memory_type,
        h.tags,
        person_attested=head is not None
        and memory_stage.person_attested(
            head.verified_by, head.verified_sha256, head.content_sha256
        ),
        pinned=head is not None and head.pinned,
    )
    # The run compares hashes only: the chain reads no stored value, so a rewrite that
    # changes only whitespace names its rewriter. A run reaching the oldest version of a
    # list cut short names no writer: an older version may start it.
    cut = (h.namespace, h.memory_id) in facts.cut
    run = content_run(versions, SameClaims(), dependent=False, cut=cut)
    written = run[-1] if run else None
    since = state_run_start(versions, cut=cut)
    return ChainRow(
        memory_id=h.memory_id,
        agent=h.agent,
        user_id=h.user_id,
        session_id=h.session_id,
        memory_type=h.memory_type,
        label=served_label.line_label(
            stage,
            memory_stage.said_by_of(h.tags),
            None,
            not_current=served_label.kind_label(state),
            scope=person_label(org, h.tags, h.actor),
        ),
        excerpt=_excerpt(h),
        source_class=copied_of(h.source_class),
        written_by=written.actor if written else "",
        written_at=written.at if written else None,
        state_by=since.actor if since else "",
        # The stamp, as an upstream note dates the state: a redaction of an older version
        # moves every later event time.
        state_at=since.stamped_at if since else None,
        assessments=facts.assessments.get((h.namespace, h.memory_id), []),
        kind_state=kind_state(h.memory_type, h.tags),
    )


def _excerpt(h: KindHead) -> str:
    """The start of a row's text on one line; '' for a high row."""
    return "" if h.sensitivity == "high" else _one_line(h.text)


def _node(key: str, rows: Mapping[str, list[KindHead]]) -> chain_text.NodeFacts:
    """What a sentence names of a node: its newest row's type, state and excerpt, with no
    excerpt for a high row. A copied row, and one that stores no class or one Loom does
    not know (`fenced_class`), serves its text and type on its row, fenced, so its node
    names a neutral type (`chain_text.COPIED_TYPE`) and no excerpt."""
    return _named(key, rows[key][0])


def _named(name: str, h: KindHead) -> chain_text.NodeFacts:
    """`_node`'s facts of the newest row `h`, under the name a sentence gives its node."""
    state = record_kinds.state_of(h.memory_type, h.tags)
    if copied_of(h.source_class):
        return chain_text.NodeFacts(name, chain_text.COPIED_TYPE, state, "")
    return chain_text.NodeFacts(name, h.memory_type, state, _excerpt(h))


def _edges(walks: Iterable[Walk], rows: Mapping[str, list[KindHead]]) -> list[ChainEdge]:
    """The edges the walks read whose two ends are shown, once each, newest first."""
    found = {
        _triple(e): e for w in walks for e in w.edges if e.from_key in rows and e.to_key in rows
    }
    return [
        ChainEdge(
            from_key=e.from_key,
            to_key=e.to_key,
            relation=e.relation,
            author=e.author,
            at=chain_text.edge_at(e),
            sentence=chain_text.sentence(e, _node(e.from_key, rows), _node(e.to_key, rows)),
        )
        for e in sorted(
            found.values(), key=lambda e: (chain_text.edge_at(e), _triple(e)), reverse=True
        )
    ]


async def _suggested(org: str, namespace: str, keys: Sequence[str]) -> list[ChainSuggestion]:
    """The pending suggestions naming a shown key that the caller may be shown, newest
    first; none, noted as partial, when they cannot be read."""
    try:
        found = await link_suggestions.pending_for_keys(org, namespace, keys)
    except Exception as e:  # noqa: BLE001 — suggestions never fail the chain
        log.warning("memory.chain: suggestions not read: %s", e)
        degradations.partial("memory.chain", "suggestions_unread", e)
        return []
    return [_suggestion(s) for s in found]


def _suggestion(s: Suggestion) -> ChainSuggestion:
    if s.type == "link" and s.direction == "in":
        from_key, to_key = s.target_key, s.memory_key
    else:
        from_key, to_key = s.memory_key, s.target_key
    person = s.said_by_person
    said_by = (
        f"{person} and the assistant"
        if s.said_by == "mixed" and person
        else person or "the assistant"
    )
    return ChainSuggestion(
        suggestion_id=s.id,
        what=s.type,
        from_key=from_key,
        to_key=to_key,
        relation=s.relation,
        suggested_kind=s.suggested_kind,
        said_by=said_by,
        sentence=chain_text.suggestion_sentence(
            chain_text.SuggestionFacts(
                s.type,
                from_key,
                to_key,
                s.relation,
                s.suggested_kind,
                s.suggested_status,
                said_by,
            )
        ),
    )
