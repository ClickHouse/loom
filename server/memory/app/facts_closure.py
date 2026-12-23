"""facts.traverse with `closure`: what one transitive relation reaches from a seed, in one
direction, with the chain of stored facts behind each node.

The relation must name an accepted relation verb of the namespace marked transitive, by
its name, an alias or its inverse (`require_transitive`); a refusal names why it is not
and the command that changes it. Each hop is one statement
per frontier chunk that returns each name not yet reached once, through its strongest
edge (`fact_graph._traverse_hop_sql` with `closure`), and `graph_closure.ClosureWalk`
decides what the walk keeps. There is no per-parent top-K and no hub stop: `max_nodes`
bounds the walk, and `truncated` says when it did.
"""

from __future__ import annotations

import asyncio
import shlex
from dataclasses import dataclass
from typing import Any, Final, Literal

from server.core.ch import query_step_tag
from server.core.ch_params import chunks, fitting
from server.core.datetimes import iso_utc_ms
from server.core.errors import ValidationError
from server.identity.app import namespace_ontology
from server.identity.domain.relation_map import stored_form
from server.identity.domain.relations import RelationIndex
from server.memory.api.models_facts import (
    FactsTraverseInput,
    FactsTraverseOutput,
    _PathEdge,
    _TraversalNode,
)
from server.memory.app.facts import (
    RELATIONS_SQL,
    WalkSetup,
    colour_by_community,
    query_relation,
    walk_hops,
    walk_setup,
)
from server.memory.domain.graph_closure import ClosureNode, ClosureWalk
from server.memory.domain.graph_path import Side
from server.memory.domain.graph_quality import lemma_relation
from server.memory.store.fact_graph import _traverse_hop_sql

NEEDS_ONE_RELATION = (
    "closure follows exactly one relation: send relations=[<name>] and labeled=false"
)
# The step a closure's walk adds after the request's tag in `system.query_log.log_comment`:
# on its hop statements and on the identity reads for the names each hop reaches.
TAG: Final = "memory.facts_closure"
# The direction an inverse walks: its facts are stored from the other end.
_REVERSED: Final[dict[str, Literal["out", "in"]]] = {"out": "in", "in": "out"}


@dataclass(frozen=True, slots=True)
class Closure:
    """What a closure walks: the stored forms of the verb's name and aliases, read in
    `direction`."""

    forms: list[str]
    direction: Literal["out", "in"]


async def closure_walk(input: FactsTraverseInput, ch: Any) -> FactsTraverseOutput:
    """The closure of `input.relations[0]` from the seed in the direction `input.closure`.
    `handle_facts_traverse` has checked the relation; it is resolved again here, from the
    cached snapshot, for the forms and the direction the walk reads."""
    follow = await require_transitive(input)
    setup = await walk_setup(input, ch)
    if setup.hidden:
        return setup.unwalked()
    setup.params["rels"] = follow.forms
    sql = _traverse_hop_sql(
        typed=True,
        relation_predicate=RELATIONS_SQL,
        validity_predicate=setup.validity,
        supported=setup.supported,
        past=setup.past,
        closure=follow.direction,
    )
    roots = Side(root=setup.seeds[0], spellings=tuple(setup.seeds[1:]))
    walk = ClosureWalk(roots, max_hops=walk_hops(input), max_nodes=int(input.max_nodes))
    seed = setup.seeds[0]
    with query_step_tag(TAG):
        while not walk.done():
            rows, seen = await _hop(walk, sql, setup, ch)
            if walk.hop == 0:
                # The first of the seed's names with an edge, as a walk names the seed.
                with_edges = {str(r["src"]) for r in rows}
                seed = next((s for s in setup.seeds if s in with_edges), seed)
            walk.take(rows, seen)
    nodes = sorted((_node(walk, n) for n in walk.nodes.values()), key=lambda n: (n.hop, n.entity))
    seed_cid = await colour_by_community(ch, input.org, input.namespace, seed, nodes)
    return FactsTraverseOutput(
        seed=seed,
        seed_community_id=seed_cid,
        nodes=nodes,
        truncated=walk.truncated,
        identity=setup.block,
    )


async def _hop(
    walk: ClosureWalk, sql: str, setup: WalkSetup, ch: Any
) -> tuple[list[dict[str, Any]], dict[str, tuple[str, ...]]]:
    """One hop: the rows of every frontier chunk, and what `see` answered for their new
    names. A chunk's statement that returned `cap` rows may hold more names. When the new
    names of that chunk make `room` nodes or fewer (one cluster's names take one place, a
    hidden name none), that chunk alone is read again with twice the cap. A chunk whose
    own names make more already holds more nodes than the hop keeps, each stronger than
    any row it cut, so the nodes the walk keeps and `truncated` are those of the whole
    hop."""
    # The visited names past one parameter are not bound: `cap` counts them.
    bound = fitting(walk.visited())
    at = {**setup.params, "visited": bound}
    cap = walk.cap(len(bound))
    pending = list(chunks(walk.frontier()))
    rows: list[dict[str, Any]] = []
    seen: dict[str, tuple[str, ...]] = {}
    asked: set[str] = set()  # names `see` answered, visible or hidden
    while pending:
        found = await asyncio.gather(
            *(ch.query_all(sql, params={**at, "frontier": part, "cap": cap}) for part in pending)
        )
        new = [n for n in walk.fresh(r for got in found for r in got) if n not in asked]
        asked.update(new)
        seen |= await setup.see(new)
        again = []
        for part, got in zip(pending, found, strict=True):
            if len(got) == cap and not walk.overflows(got, seen):
                again.append(part)
            else:
                rows += got
        pending, cap = again, cap * 2
    return rows, seen


def _node(walk: ClosureWalk, node: ClosureNode) -> _TraversalNode:
    """A listed node, its edge fields those of the last edge of its chain."""
    path, edges = walk.chain(node.reached)
    last = edges[-1]
    return _TraversalNode(
        entity=node.entity,
        spellings=node.spellings,
        hop=node.hop,
        cumulative_weight=1.0 / node.hop,
        via_co_occur=last.co_occur,
        via_relation=last.relation,
        via_direction=last.direction,
        via_provenance=node.provenance,
        valid_from=iso_utc_ms(last.valid_from),
        valid_to=iso_utc_ms(last.valid_to),
        path=path,
        chain=[_PathEdge.model_validate(e, from_attributes=True) for e in edges],
    )


async def require_transitive(input: FactsTraverseInput) -> Closure:
    """What the closure walks: the accepted verb its relation names in the namespace's
    relation map, which must be marked transitive. The verb's name or an alias walks in
    the direction asked, its inverse the other way, each over the stored forms of the
    verb's name and aliases. Refuse (422) a closure that does not follow one relation, or
    whose relation names no accepted verb marked transitive. A failed read of the
    namespace's ontology raises: a closure never guesses."""
    if len(input.relations) != 1 or input.labeled:
        raise ValidationError(NEEDS_ONE_RELATION, reason="closure_needs_one_relation")
    sent = input.relations[0].strip()
    snapshot = await namespace_ontology.load_snapshot(input.org, input.namespace)
    rmap = snapshot.relation_map
    hit = rmap.resolve(sent)
    if hit is not None and rmap.defs[hit.canonical].transitive:
        asked = input.closure
        assert asked is not None  # only a closure is checked
        return Closure(
            sorted(rmap.forward.get(hit.canonical, ())),
            _REVERSED[asked] if hit.is_inverse else asked,
        )
    stored = stored_form(sent)
    if hit is None and stored in rmap.collisions:
        names = " and ".join(rmap.collisions[stored])
        text = f"{names} are stored as the same verb {stored} in namespace {input.namespace}; "
        text += "a closure follows neither until an admin retires one"
        raise ValidationError(text, reason="relation_not_transitive", relation=sent)
    # An alias or the inverse of an accepted verb is refused in the verb's name.
    rel = stored_form(hit.canonical) if hit is not None else query_relation(sent)
    text, name = not_transitive_text(rel, sent, snapshot.relations, input.namespace)
    raise ValidationError(text, reason="relation_not_transitive", relation=name)


def not_transitive_text(
    rel: str, sent: str, index: RelationIndex, namespace: str
) -> tuple[str, str]:
    """(the refusal's words, the relation they name) for `rel`, a stored form no accepted
    transitive verb of the namespace has: an accepted verb not marked transitive, a
    pending one, a retired one, or none. Each command names `--namespace`, so a shell
    whose default namespace is another one changes this one."""
    same = [d for d in index.relations.values() if lemma_relation(d.name) == rel]
    accepted = next((d for d in same if d.status == "accepted"), None)
    pending = next((d for d in same if d.status == "pending"), None)
    retired = next((d for d in same if d.status == "tombstoned"), None)
    ns = shlex.quote(namespace)

    def mark(name: str, *, accept: bool = False) -> str:
        status = " --status accepted" if accept else ""
        command = f"loom ontology set {shlex.quote(name)} --kind relation_verb{status}"
        return f"`{command} --transitive --namespace {ns} --apply`"

    if accepted is not None:
        text = f"relation {accepted.name} is not marked transitive in namespace {namespace}; "
        text += f"an admin marks it with {mark(accepted.name)} "
        return text + "(namespace.register_ontology transitive=true)", accepted.name
    if pending is not None:
        # one register accepts and marks it
        text = f"relation {pending.name} is pending in namespace {namespace}; an admin "
        text += f"accepts and marks it with {mark(pending.name, accept=True)} "
        text += "(namespace.register_ontology status=accepted transitive=true)"
        return text, pending.name
    if retired is not None:
        restore = f"loom ontology restore {shlex.quote(retired.name)} --kind relation_verb"
        text = f"relation {retired.name} is retired in namespace {namespace}; "
        text += f"an admin restores it with `{restore} --namespace {ns} --apply`"
        if not retired.transitive:
            text += f", then marks it with {mark(retired.name)}"
        return text, retired.name
    listing = f"`loom ontology list --kind relation_verb --namespace {ns}`"
    text = f"no relation {sent} in namespace {namespace}; its relations are listed by {listing}"
    return text, sent
