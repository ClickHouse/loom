"""Links computed at read from a namespace's derived rules
(docs/architecture/links.md#derived-rules).

`knowledge.get` with `links.derived` walks each derived rule of the item's namespace from
the item read, one step of the rule's path at a time. Each step reads the links of the
items the step before reached, under the one relation and direction it names, through
the links read's own paged end read and its reach, label and authority checks
(`item_links_read.node_links`): an item the reader may not read is never reached, so no
path continues through it and no answer names it. The items where a path may end
(`derived_rules.end_steps`) become derived edges from the item read, each with the items
its path passed through (`via`) and, for a rule that projects a facet, the linked item's
values of it. Nothing is stored: each read computes them again from the links as they
then stand, so a changed or erased input link changes the next answer.

Rules run in waves of RULES_AT_ONCE, concurrently within a wave, and share the node
budget the links read left: each wave splits what is left evenly and takes back what its
rules did not use, so the node cap holds and the answer does not depend on which read
returns first. A paged links read walks the rules on its first page alone: a page read
with `links.cursor` carries no derived link.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from itertools import batched
from typing import Final, Literal

from server.core.background import gather_or_cancel
from server.core.ch import plain_reads, query_tag
from server.identity.domain.relations import RelationIndex, fold
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.api.models_links import DerivedWarning, Graph, GraphEdge, GraphNode
from server.knowledge.app import facet_reads
from server.knowledge.app.item_links_read import (
    Address,
    LinkScope,
    NodeLinks,
    Resolved,
    Seeded,
    SeedRef,
    authority_terms,
    disjoint,
    node_links,
    seed_keys,
)
from server.knowledge.domain import derived_rules
from server.knowledge.domain.derived_rules import DerivedRule
from server.knowledge.domain.item_links import AuthorityTerms
from server.observability import label_cap, metrics
from server.observability.budget_shape import note_budget_shape
from server.settings import settings

log = logging.getLogger(__name__)

# The budget shape of a `knowledge.get` with `links.derived`
# (`OP_SHAPE_BUDGETS_P99_MS["knowledge.get"]`).
DERIVED_SHAPE: Final = "derived"
RULES_PER_READ: Final = 16  # not a setting: rules one read walks when links.relations names none
VALUES_PER_END: Final = 32  # not a setting: projected facet values per linked item
RULES_AT_ONCE: Final = 4  # not a setting: rules one read walks concurrently
FRONTIER_MAX: Final = 50  # not a setting: the items one step of a rule reads the links of

WarningReason = Literal["nodes", "seeds", "hub"]


def rules_for(
    ix: RelationIndex, named: Collection[str] | None
) -> tuple[list[DerivedRule], list[DerivedWarning]]:
    """The rules a read walks, by name, and why the others are left out: the accepted
    derived rules of `ix` among `named` (the relations the request names), or with none
    named every one, the first RULES_PER_READ (`rules_capped` for the rest). A rule this
    build cannot read is left out (`rule_unreadable`), and so is one whose path is longer
    than knowledge_derived_rule_max_path allows now, stored before the limit was lowered
    (`rule_too_long`)."""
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


async def add(input: KnowledgeGetInput, graph: Graph, seeded: Seeded | None) -> None:
    """Add to `graph`, the links read of `input`'s item, the derived links its namespace's
    rules compute from that item, as `input.links` asks, within the node cap the read
    left. `graph.derived_warnings` is set, [] when no rule answered fewer links than it
    could, also when the read had no item to start from (`seeded` None) and on a later
    page of a paged read (`links.cursor`), whose first page served the derived links.
    Those two walk nothing and keep the op's budget; any other read is priced as
    DERIVED_SHAPE."""
    req = input.links
    assert req is not None
    graph.derived_warnings = []
    if seeded is None or req.cursor is not None:
        return
    note_budget_shape(DERIVED_SHAPE)
    named = None
    if req.relations is not None:  # every name is registered: the links read refused others
        named = {hit[0] for n in req.relations if (hit := seeded.ix.spellings.get(fold(n)))}
    rules, warnings = rules_for(seeded.ix, named)
    left = settings.knowledge_links_traverse_max_nodes - len(graph.nodes)
    with query_tag("knowledge.links.derived"), plain_reads():
        found = await evaluate(
            seeded.scope, seeded.seed, rules, authority=req.authority, ix=seeded.ix, nodes_left=left
        )
    shown = {(n.namespace, n.address) for n in graph.nodes}
    graph.edges += found.edges
    graph.nodes += [n for n in found.nodes if (n.namespace, n.address) not in shown]
    graph.derived_warnings = warnings + found.warnings
    graph.truncated = graph.truncated or found.cut


@dataclass(slots=True)
class DerivedGraph:
    """What derived rules computed, in rule order: their edges, the nodes they reached
    (each once), why a rule answered fewer links, and whether a bound cut one."""

    edges: list[GraphEdge] = field(default_factory=list)
    nodes: list[GraphNode] = field(default_factory=list)
    warnings: list[DerivedWarning] = field(default_factory=list)
    cut: bool = False


async def evaluate(
    scope: LinkScope,
    seed: SeedRef,
    rules: Sequence[DerivedRule],
    *,
    authority: Literal["strong", "all"],
    ix: RelationIndex,
    nodes_left: int,
) -> DerivedGraph:
    """The derived links of `rules` from `seed`, the item the read served, under the
    reader's `scope` and `authority` rule: rules in waves of RULES_AT_ONCE, each wave
    sharing `nodes_left` evenly and handing back what its rules did not use. A walk that
    fails stops the others of its wave before its error escapes."""
    terms = authority_terms(scope, authority)
    out = DerivedGraph()
    shown: set[tuple[str, str]] = set()
    for wave in batched(rules, RULES_AT_ONCE):
        share = max(nodes_left, 0) // len(wave)
        done = await gather_or_cancel(*(_walk(scope, seed, r, terms, ix, share) for r in wave))
        for r, used in done:
            out.edges += r.edges
            out.nodes += [n for n in r.nodes if (n.namespace, n.address) not in shown]
            shown.update((n.namespace, n.address) for n in r.nodes)
            out.warnings += r.warnings
            out.cut = out.cut or r.cut
            nodes_left -= used
    return out


@dataclass(frozen=True, slots=True)
class _Path:
    """How a walk reached an item: the items it passed through after the item read, and
    whether a link on the way is a lead."""

    via: tuple[Resolved, ...]
    lead: bool


@dataclass(slots=True)
class _Walk:
    """Where one rule's walk stands: the items the last step reached, each with its path,
    the items where a path ended, every item it charged to the budget, and why it
    answered fewer links."""

    seed: SeedRef
    nodes_left: int
    frontier: dict[Address, tuple[Resolved, _Path]] = field(default_factory=dict)
    ends: dict[Address, tuple[Resolved, _Path]] = field(default_factory=dict)
    seen: set[Address] = field(default_factory=set)
    reasons: dict[WarningReason, None] = field(default_factory=dict)
    # the budget ran out inside a step
    spent: bool = False

    def bound(self) -> WarningReason | None:
        """The bound that stops the walk before its next step: a frontier past
        FRONTIER_MAX (`seeds`), or no budget left (`nodes`); None when neither does."""
        if len(self.frontier) > FRONTIER_MAX:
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
    scope: LinkScope,
    seed: SeedRef,
    rule: DerivedRule,
    terms: AuthorityTerms,
    ix: RelationIndex,
    nodes_left: int,
) -> tuple[DerivedGraph, int]:
    """One rule's derived links from `seed`, and the budget it used: one of `nodes_left`
    per distinct item it reaches. A rule over a relation that is no longer an accepted
    stored relation reads nothing. A step past FRONTIER_MAX items, or past the node
    budget, stops the walk; past the first step an item with more than
    knowledge_links_hub_degree links is a hub that no path continues through. Each (end,
    path) keeps the first path that reached it, the shortest, preferring one of strong
    links alone at the same length."""
    started = time.perf_counter()
    retired = next((s.relation for s in rule.path if not _stored(ix, s.relation)), None)
    if retired is not None:
        metrics.record_derived_evaluation("relation_retired")
        warning = DerivedWarning(rule=rule.name, reason="relation_retired", relation=retired)
        return DerivedGraph(warnings=[warning]), 0
    end_at = derived_rules.end_steps(rule)
    start = Resolved(seed.address, seed.namespace, seed.shown_namespace, seed.source_uri, "live")
    walk = _Walk(seed, nodes_left, {(seed.namespace, seed.source_uri): (start, _Path((), False))})
    for i, step in enumerate(rule.path):
        if not walk.frontier or walk.spent:  # nothing to step from, or the budget ran out
            break
        if (bound := walk.bound()) is not None:
            walk.reasons[bound] = None
            break
        walk.frontier = await _step(scope, walk, i, step, terms)
        if i in end_at:
            for stored, found in walk.frontier.items():
                walk.ends.setdefault(stored, found)
    out = await _answer(scope.org, seed, rule, walk.ends)
    out.warnings = [DerivedWarning(rule=rule.name, reason=r) for r in walk.reasons]
    out.cut = bool(walk.reasons.keys() - {"hub"})
    metrics.record_link_read(
        time.perf_counter() - started,
        depth=len(rule.path),
        rule=label_cap.capped("derived_rule", rule.name),
    )
    metrics.record_derived_evaluation("cut" if out.cut else "ok")
    return out, len(walk.seen)


async def _step(
    scope: LinkScope, walk: _Walk, i: int, step: derived_rules.Step, terms: AuthorityTerms
) -> dict[Address, tuple[Resolved, _Path]]:
    """The items step `i` reaches from the walk's frontier, each with its path: one links
    read per batch of items that share no key, under the step's one relation and
    direction. The item read reads up to the budget left; a later item reads up to the
    hub degree, and one with more is a hub no path continues through."""
    hub_degree = settings.knowledge_links_hub_degree
    origin = (walk.seed.namespace, walk.seed.source_uri)
    refs = [walk.seed] if i == 0 else await _refs(scope, walk.frontier)
    want = walk.nodes_left - len(walk.seen) if i == 0 else hub_degree
    got: dict[SeedRef, NodeLinks] = {}
    for batch in disjoint(refs):
        got |= await node_links(scope, batch, [(step.relation, step.direction)], terms, want)
    reached: dict[Address, tuple[Resolved, _Path]] = {}
    for ref in refs:
        nl = got[ref]
        at, path = walk.frontier[(ref.namespace, ref.source_uri)]
        if i == 0 and nl.degree_bounded:  # the item read has links past the budget
            walk.reasons["nodes"] = None
        if i > 0 and (nl.degree > hub_degree or nl.degree_bounded):
            walk.reasons["hub"] = None
            continue
        via = (*path.via, at) if i > 0 else ()
        for link in nl.links:
            end = nl.resolved.get(link.other_key)
            if end is None or end.state != "live":
                continue
            stored = (end.namespace, end.source_uri)
            if stored in (origin, (at.namespace, at.source_uri)):
                continue
            if not walk.charge(stored):
                return reached
            lead = path.lead or link.authority != "strong"
            held = reached.get(stored)
            if held is None or (held[1].lead and not lead):
                reached[stored] = (end, _Path(via, lead))
    return reached


def _stored(ix: RelationIndex, name: str) -> bool:
    """Whether links are still read under `name`: an accepted relation, not a rule."""
    rel = ix.get(name)
    return rel is not None and rel.status == "accepted" and not rel.derived


async def _refs(scope: LinkScope, frontier: dict[Address, tuple[Resolved, _Path]]) -> list[SeedRef]:
    """The items a step reads the links of, each with the address keys it is linked by,
    in one alias read; an item at an address no link can name has none and is left out."""
    items = [item for item, _ in frontier.values()]
    keys = await seed_keys(scope, [((r.namespace, r.source_uri), r.address) for r in items])
    return [
        SeedRef(r.namespace, r.source_uri, r.address, r.shown_namespace, tuple(k))
        for r, k in zip(items, keys, strict=True)
        if k
    ]


async def _answer(
    org: str, seed: SeedRef, rule: DerivedRule, ends: dict[Address, tuple[Resolved, _Path]]
) -> DerivedGraph:
    """The edges from `seed` to each of `ends` and the nodes they pass, each at the first
    hop it is reached, with the rule's facet values read by each end's stored address."""
    values: dict[Address, list[str]] = {}
    if rule.project and ends:
        values = await facet_reads.values_of(org, list(ends), rule.project, per=VALUES_PER_END)
    edges: list[GraphEdge] = []
    hops: dict[Address, tuple[Resolved, int]] = {}
    for stored, (end, path) in ends.items():
        edges.append(
            GraphEdge.model_validate(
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
                    "projected": {rule.project: values.get(stored, [])} if rule.project else None,
                }
            )
        )
        for hop, item in enumerate((*path.via, end), start=1):
            at = (item.namespace, item.source_uri)
            if at not in hops or hop < hops[at][1]:
                hops[at] = (item, hop)
    nodes = [
        GraphNode(
            address=item.address,
            title=item.title,
            kind=item.kind,
            namespace=item.shown_namespace,
            state=item.state,
            hop=hop,
            moved_from=item.moved_from,
        )
        for item, hop in hops.values()
    ]
    return DerivedGraph(edges, nodes)
