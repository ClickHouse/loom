"""Links computed at read from a namespace's derived rules
(docs/architecture/links.md#derived-rules).

`knowledge.get` with `links.derived` walks each derived rule of the item's namespace from
the item read, one step of the rule's path at a time. Each step reads the links of the
items the step before reached, under the one relation and direction it names, through
the links read's own paged end read and its reach, label and authority checks
(`item_links_read.node_links`), at the time the links read read them: an item the reader
may not read is never reached, so no path continues through it and no answer names it.
The items where a path may end (`derived_rules.end_steps`) become derived edges from the
item read, each with the items its path passed through (`via`) and, for a rule that
projects a facet, the linked item's values of it as they stand. Nothing is stored: each
read computes them again from the links, so a changed or erased input link changes the
next answer.

Rules run in waves of RULES_AT_ONCE, concurrently within a wave, and share the node
budget the links read left: each wave splits what is left evenly and takes back what its
rules did not use, so the node cap holds and the answer does not depend on which read
returns first. The derived links join the read's graph whole (`LinkWalk.derived`): a
graph the reply budget cuts leaves out stored links, and its answer retains the proof of
each mirrored copy a derived path rests on and notes each row it draws on for the run's
record of its reads (`LinkWalk.note`). A rule that warns of a bound or a hub tells that
links exist past those it serves, and a rule whose items a later wave's budget counts
changes what that wave serves, so each notes every row its reads gathered too. A paged
links read walks the rules on its first page alone: a page read with `links.cursor`
carries no derived link.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from itertools import batched
from typing import Final, Literal

from server.core.background import gather_or_cancel
from server.core.ch import plain_reads, query_tag
from server.identity.domain.relations import RelationIndex, fold
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.api.models_links import DerivedWarning, GraphEdge, GraphNode
from server.knowledge.app.item_links_read import (
    Address,
    LinkWalk,
    NodeLinks,
    Resolved,
    Seeded,
    SeedRef,
    ServedRow,
    authority_terms,
    counted_rows,
    disjoint,
    holds_more,
    link_proofs,
    node_links,
    served_rows,
    with_keys,
    with_kinds,
)
from server.knowledge.app.source_access import Admitted
from server.knowledge.domain import derived_rules
from server.knowledge.domain.derived_rules import DerivedRule
from server.knowledge.domain.item_links import AuthorityTerms
from server.knowledge.store import document_facets
from server.observability import label_cap, metrics
from server.observability.budget_shape import note_costlier_budget_shape
from server.settings import settings

log = logging.getLogger(__name__)

# The budget shape of a `knowledge.get` with `links.derived`
# (`OP_SHAPE_BUDGETS_P99_MS["knowledge.get"]`).
DERIVED_SHAPE: Final = "derived"
RULES_PER_READ: Final = 16  # not a setting: rules one read walks when links.relations names none
VALUES_PER_END: Final = 32  # not a setting: projected facet values per linked item
RULES_AT_ONCE: Final = 4  # not a setting: rules one read walks concurrently

WarningReason = Literal["nodes", "seeds", "hub"]


def rules_for(
    ix: RelationIndex, named: Collection[str] | None
) -> tuple[list[DerivedRule], list[DerivedWarning]]:
    """The rules a read walks, by name, and why the others are left out: the accepted
    derived rules of `ix` among `named` (the relations the request names), or with none
    named every one, the first RULES_PER_READ (`rules_capped` for the rest). A rule this
    build cannot read is left out (`rule_unreadable`), and so is one whose path is longer
    than knowledge_derived_rule_max_path allows now, stored before the limit was lowered
    (`rule_too_long`), and one a step of which follows a relation that is no longer an
    accepted stored one (`relation_retired`, naming the first such): it would read
    nothing, so it neither takes a share of the node budget nor makes the read note the
    rows of the links it served (`add`)."""
    entries = sorted(
        (
            d
            for d in ix.relations.values()
            if d.derived and d.status == "accepted" and (named is None or d.name in named)
        ),
        key=lambda d: d.name,
    )
    warnings: list[DerivedWarning] = []
    if named is None and len(entries) > RULES_PER_READ:
        skipped = entries[RULES_PER_READ:]
        warnings += [DerivedWarning(rule=d.name, reason="rules_capped") for d in skipped]
        entries = entries[:RULES_PER_READ]
    max_path = settings.knowledge_derived_rule_max_path
    rules: list[DerivedRule] = []
    unreadable: list[str] = []
    for d in entries:
        rule = derived_rules.from_json(d.name, d.derived)
        if rule is None:
            unreadable.append(d.name)
            warnings.append(DerivedWarning(rule=d.name, reason="rule_unreadable"))
        elif len(rule.path) > max_path:
            warnings.append(DerivedWarning(rule=d.name, reason="rule_too_long"))
        elif retired := _retired(ix, rule):
            metrics.record_derived_evaluation("relation_retired")
            warnings.append(
                DerivedWarning(rule=d.name, reason="relation_retired", relation=retired)
            )
        else:
            rules.append(rule)
    if unreadable:
        log.warning(
            "%d derived rules are stored in a form this build cannot read and are skipped "
            "(first: %s)",
            len(unreadable),
            unreadable[0],
        )
    return rules, warnings


async def add(input: KnowledgeGetInput, walk: LinkWalk) -> LinkWalk:
    """`walk`, the links read of `input`'s item, with the derived links its namespace's
    rules compute from that item when `input.links` asks for them, within the node cap
    the read left (`LinkWalk.derived`). Their warnings are [] when no rule answered fewer
    links than it could, also when the read had no item a link can name to start from
    (`walk.seeded` None) and on a later page of a paged read (`links.cursor`), whose
    first page served the derived links. Those two walk nothing and keep the links
    read's budget shape; any other read is priced as DERIVED_SHAPE, unless the read noted
    a shape priced higher before it (`fresh`), which it keeps. The rules' node budget
    counts every node the links read served, so when a rule runs, the derived links carry
    the rows of every link served, those a reply budget leaves out included, for the
    answer to note (`LinkWalk.note`)."""
    req = input.links
    assert req is not None
    if not req.derived:
        return walk
    seeded = walk.seeded
    if seeded is None or req.cursor is not None:
        return replace(walk, derived=DerivedGraph())
    note_costlier_budget_shape("knowledge.get", DERIVED_SHAPE)
    named = None
    if req.relations is not None:  # every name is registered: the links read refused others
        named = {hit[0] for n in req.relations if (hit := seeded.ix.spellings.get(fold(n)))}
    rules, warnings = rules_for(seeded.ix, named)
    left = seeded.lim.max_nodes - len(walk.seeds) - sum(s.node is not None for s in walk.served)
    with query_tag("knowledge.links.derived"), plain_reads():
        found = await evaluate(seeded, rules, authority=req.authority, nodes_left=left)
    if rules:  # `left` counted every node served
        found.rows += tuple(r for s in walk.served for r in s.rows)
    found.warnings[:0] = warnings
    return replace(walk, derived=found)


@dataclass(slots=True)
class DerivedGraph:
    """What derived rules computed, in rule order: their edges, the nodes they reached
    (each once), why a rule answered fewer links, whether a bound cut one, the
    admissions of the mirrored copies their paths rest on (`item_links_read.link_proofs`)
    and the rows an answer notes for them (`LinkWalk.note`): those each path draws on
    (`item_links_read.served_rows`), those of every link a rule's reads gathered
    (`counted_rows`) for a rule that warns or whose items a later wave's share counts
    (`evaluate`), and, once a rule ran, those of every link the links read served, whose
    nodes the rules' budget counted (`add`)."""

    edges: list[GraphEdge] = field(default_factory=list)
    nodes: list[GraphNode] = field(default_factory=list)
    warnings: list[DerivedWarning] = field(default_factory=list)
    cut: bool = False
    proofs: tuple[Admitted, ...] = ()
    rows: tuple[ServedRow, ...] = ()


async def evaluate(
    seeded: Seeded,
    rules: Sequence[DerivedRule],
    *,
    authority: Literal["strong", "all"],
    nodes_left: int,
) -> DerivedGraph:
    """The derived links of `rules` from the item the read served, under the reader's
    scope and `authority` rule (`seeded`): rules in waves of RULES_AT_ONCE, each wave
    sharing `nodes_left` evenly and handing back what its rules did not use. A walk that
    fails stops the others of its wave before its error escapes. Beside the rows each
    rule's paths draw on, the rows every link its reads gathered draws on (`_walk`) are
    noted for a rule that warns, and for each rule of a wave a later wave follows, whose
    share counts the items that rule charged."""
    terms = authority_terms(seeded.scope, authority)
    out = DerivedGraph()
    shown: set[tuple[str, str]] = set()
    waves = list(batched(rules, RULES_AT_ONCE))
    for i, wave in enumerate(waves, start=1):
        share = max(nodes_left, 0) // len(wave)
        done = await gather_or_cancel(*(_walk(seeded, r, terms, share) for r in wave))
        for r, used, counted in done:
            out.edges += r.edges
            out.nodes += [n for n in r.nodes if (n.namespace, n.address) not in shown]
            shown.update((n.namespace, n.address) for n in r.nodes)
            out.warnings += r.warnings
            out.cut = out.cut or r.cut
            out.proofs += r.proofs
            out.rows += r.rows
            if r.warnings or i < len(waves):
                out.rows += counted
            nodes_left -= used
    return out


@dataclass(frozen=True, slots=True)
class _Path:
    """How a walk reached an item: the items it passed through after the item read,
    whether a link on the way is a lead, the admissions of the mirrored copies its links
    rest on and the rows they draw on."""

    via: tuple[Resolved, ...]
    lead: bool
    proofs: tuple[Admitted, ...] = ()
    rows: tuple[ServedRow, ...] = ()


@dataclass(slots=True)
class _Walk:
    """Where one rule's walk stands: the items the last step reached, each with its path,
    the items where a path ended, every item it charged to the budget, why it answered
    fewer links, and the rows of every link its reads gathered (`counted_rows`), which a
    warning tells exist."""

    seed: SeedRef
    nodes_left: int
    max_seeds: int
    frontier: dict[Address, tuple[Resolved, _Path]] = field(default_factory=dict)
    ends: dict[Address, tuple[Resolved, _Path]] = field(default_factory=dict)
    seen: set[Address] = field(default_factory=set)
    reasons: dict[WarningReason, None] = field(default_factory=dict)
    # the budget ran out inside a step
    spent: bool = False
    counted: list[ServedRow] = field(default_factory=list)

    def bound(self) -> WarningReason | None:
        """The bound that stops the walk before its next step: a frontier past
        `max_seeds` items (`seeds`), or no budget left (`nodes`); None when neither does."""
        if len(self.frontier) > self.max_seeds:
            return "seeds"
        if len(self.seen) >= self.nodes_left:
            return "nodes"
        return None

    def charge(self, stored: Address) -> bool:
        """Charge an item reached once, however many paths reach it; False when the
        budget is spent."""
        if stored in self.seen:
            return True
        if len(self.seen) >= self.nodes_left:
            self.reasons["nodes"] = None
            self.spent = True
            return False
        self.seen.add(stored)
        return True


async def _walk(
    seeded: Seeded, rule: DerivedRule, terms: AuthorityTerms, nodes_left: int
) -> tuple[DerivedGraph, int, tuple[ServedRow, ...]]:
    """One rule's derived links from the item read, the budget it used, one of
    `nodes_left` per distinct item it reaches, and the rows every link its reads gathered
    draws on (`_Walk.counted`). Every relation the rule's steps follow is an accepted
    stored one (`rules_for`). A step from more items than a links read starts from
    (knowledge_links_traverse_max_seeds), or past the node budget, stops the walk and
    cuts it; past the first step an item with more than knowledge_links_hub_degree links
    is a hub that no path continues through, which warns but cuts nothing. Each (end,
    path) keeps the first path that reached it, the shortest, preferring one of strong
    links alone at the same length."""
    started = time.perf_counter()
    seed = seeded.seed
    end_at = derived_rules.end_steps(rule)
    start = Resolved(seed.address, seed.namespace, seed.shown_namespace, seed.source_uri, "live")
    walk = _Walk(
        seed,
        nodes_left,
        seeded.lim.max_seeds,
        {(seed.namespace, seed.source_uri): (start, _Path((), False))},
    )
    for i, step in enumerate(rule.path):
        if not walk.frontier or walk.spent:  # nothing to step from, or the budget ran out
            break
        if (bound := walk.bound()) is not None:
            walk.reasons[bound] = None
            break
        walk.frontier = await _step(seeded, walk, i, step, terms)
        if i in end_at:
            for stored, found in walk.frontier.items():
                walk.ends.setdefault(stored, found)
    out = await _answer(seeded.scope.org, seed, rule, walk.ends)
    out.warnings = [DerivedWarning(rule=rule.name, reason=r) for r in walk.reasons]
    # A hub leaves out the paths through one item; the node and seed bounds stop the walk.
    out.cut = bool(walk.reasons.keys() - {"hub"})
    metrics.record_link_read(
        time.perf_counter() - started,
        depth=len(rule.path),
        rule=label_cap.capped("derived_rule", rule.name),
    )
    metrics.record_derived_evaluation("cut" if out.cut else "ok")
    return out, len(walk.seen), tuple(walk.counted)


async def _step(
    seeded: Seeded, walk: _Walk, i: int, step: derived_rules.Step, terms: AuthorityTerms
) -> dict[Address, tuple[Resolved, _Path]]:
    """The items step `i` reaches from the walk's frontier, each with its path: one links
    read per batch of items that share no key, under the step's one relation and
    direction, at the links read's time. The item read reads up to the budget left; a
    later item reads up to the hub degree, and one with more is a hub no path continues
    through. An entity, a deleted item and an item at an address no link can name are
    never walked through."""
    hub_degree = seeded.lim.hub_degree
    origin = (walk.seed.namespace, walk.seed.source_uri)
    refs = [walk.seed] if i == 0 else await _refs(seeded.scope.org, walk.frontier)
    want = walk.nodes_left - len(walk.seen) if i == 0 else hub_degree
    got: dict[SeedRef, NodeLinks] = {}
    for batch in disjoint(refs):
        got |= await node_links(
            seeded.scope,
            batch,
            [(step.relation, step.direction)],
            terms,
            want,
            hub_degree=hub_degree,
            skip=(),  # the step's relation is a stored one (`_stored`), never a rule
            at=seeded.at,
            valid_at=seeded.valid_at,
        )
    walk.counted += (r for ref in refs for r in counted_rows(ref, got[ref], got[ref].links))
    reached: dict[Address, tuple[Resolved, _Path]] = {}
    for ref in refs:
        nl = got[ref]
        at, path = walk.frontier[(ref.namespace, ref.source_uri)]
        assert nl.degree is not None  # each item is read from its first link
        if i > 0 and (nl.degree > hub_degree or nl.degree_bounded):
            walk.reasons["hub"] = None
            continue
        via = (*path.via, at) if i > 0 else ()
        for link in nl.links:
            end = nl.resolved[link.link]
            if end.state != "live":
                continue
            stored = (end.namespace, end.source_uri)
            if stored in (origin, (at.namespace, at.source_uri)):
                continue
            if not walk.charge(stored):
                return reached
            lead = path.lead or link.authority != "strong"
            held = reached.get(stored)
            if held is None or (held[1].lead and not lead):
                proofs = (*path.proofs, *link_proofs(nl, link))
                rows = (*path.rows, *served_rows(ref, nl, link))
                reached[stored] = (end, _Path(via, lead, proofs, rows))
    # The item read keeps one link more than the budget left, which may be every one the
    # item holds: the budget stops the walk where one more lies past them.
    if i == 0 and "nodes" not in walk.reasons:
        seed = walk.seed
        found = await holds_more(
            seeded.scope,
            [(seed, got[seed])],
            [(step.relation, step.direction)],
            terms,
            hub_degree=hub_degree,
            skip=(),
            at=seeded.at,
            valid_at=seeded.valid_at,
        )
        if (past := found.get(seed)) is not None:
            walk.reasons["nodes"] = None
            walk.counted += counted_rows(seed, past, past.links)
    return reached


def _retired(ix: RelationIndex, rule: DerivedRule) -> str:
    """The first relation a step of `rule` follows that links are no longer read under
    (`_stored`); '' when links are read under every one."""
    return next((s.relation for s in rule.path if not _stored(ix, s.relation)), "")


def _stored(ix: RelationIndex, name: str) -> bool:
    """Whether links are still read under `name`: an accepted relation, not a rule."""
    rel = ix.get(name)
    return rel is not None and rel.status == "accepted" and not rel.derived


async def _refs(org: str, frontier: dict[Address, tuple[Resolved, _Path]]) -> list[SeedRef]:
    """The items a step reads the links of, each with the address keys it is linked by,
    in one alias read (`item_links_read.with_keys`); an item at an address no link can
    name has none and is left out."""
    items = [
        SeedRef(r.namespace, r.source_uri, r.address, r.shown_namespace, (), row=r.row)
        for r, _ in frontier.values()
    ]
    return [ref for ref in await with_keys(org, items) if ref.keys]


async def _answer(
    org: str, seed: SeedRef, rule: DerivedRule, ends: dict[Address, tuple[Resolved, _Path]]
) -> DerivedGraph:
    """The edges from `seed` to each of `ends` and the nodes they pass, each at the first
    hop it is reached, with the rule's facet values read by each end's stored address and
    the nodes' kinds in one read (`item_links_read.with_kinds`)."""
    values: dict[Address, dict[str, list[str]]] = {}
    if rule.project and ends:
        values = await document_facets.items_facets(
            org, list(ends), limit=VALUES_PER_END, field=rule.project
        )
    edges: list[GraphEdge] = []
    hops: dict[Address, tuple[Resolved, int]] = {}
    for stored, (end, path) in ends.items():
        edge = GraphEdge.model_validate(
            {
                "from": seed.address,
                "to": end.address,
                "relation": rule.name,
                "direction": "out",
                "authority": "lead" if path.lead else "strong",
                "basis": "inferred",
                "asserters": [],
                "hop": len(path.via) + 1,
                "derived": True,
                "via": [v.address for v in path.via],
                "projected": (
                    {rule.project: values.get(stored, {}).get(rule.project, [])}
                    if rule.project
                    else None
                ),
            }
        )
        if rule.project:
            # The values are the end's: masked by its classes, not the item read's.
            edge._projected_from = stored
        edges.append(edge)
        for hop, item in enumerate((*path.via, end), start=1):
            at = (item.namespace, item.source_uri)
            if at not in hops or hop < hops[at][1]:
                hops[at] = (item, hop)
    located = [
        (
            GraphNode(
                address=item.address,
                title=item.title,
                kind=item.kind,
                namespace=item.shown_namespace,
                source_class=item.source_class or None,
                state=item.state,
                hop=hop,
                moved_from=item.moved_from,
            ),
            (item.namespace, item.source_uri),
            item.tags,
        )
        for item, hop in hops.values()
    ]
    # A mirrored copy is shown bare: its field-class masking reads where it is stored.
    for node, (namespace, source_uri), _ in located:
        if namespace:
            node._stored_at = (namespace, source_uri)
    await with_kinds(org, located)
    proofs = tuple(p for _, path in ends.values() for p in path.proofs)
    rows = tuple(r for _, path in ends.values() for r in path.rows)
    return DerivedGraph(edges, [node for node, _, _ in located], proofs=proofs, rows=rows)
