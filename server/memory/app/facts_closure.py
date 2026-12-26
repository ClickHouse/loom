"""facts.traverse with `closure`: what one transitive relation reaches from a seed, in one
direction, with the chain of stored facts behind each node.

The relation must name an accepted relation verb of the namespace marked transitive, by
its name, an alias or its inverse (`require_transitive`); a refusal names why it is not
and what changes it. Each hop is one statement per frontier chunk that returns each name
not yet reached once, through its strongest edge (`fact_graph._traverse_hop_sql` with
`closure`), and `graph_closure.ClosureWalk` decides what the walk keeps. There is no
per-parent top-K and no hub stop: `max_nodes` bounds the walk, and `truncated` says when
it did.
"""

from __future__ import annotations

import asyncio
import shlex
from dataclasses import dataclass, replace
from typing import Any, Final, Literal

from server.core.ch import query_step_tag
from server.core.ch_params import chunks, fitting
from server.core.datetimes import iso_utc_ms
from server.core.errors import ValidationError
from server.core.listed_names import quoted_name
from server.identity.app import namespace_ontology
from server.identity.domain.ontology_layers import OntologySnapshot
from server.identity.domain.relation_map import Forms, RelationMap, Resolved, stored_form
from server.identity.domain.relations import RelationDef, RelationIndex
from server.memory.api.models_facts import (
    FactsTraverseInput,
    FactsTraverseOutput,
    _PathEdge,
    _TraversalNode,
)
from server.memory.app.facts import (
    RELATIONS_SQL,
    NodeTypeGate,
    WalkSetup,
    colour_by_community,
    walk_hops,
    walk_setup,
)
from server.memory.app.facts_served import serve_edges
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
# The relation filter of a closure's other half, over the stored forms of the verb's
# inverse.
INVERSE_SQL: Final = "AND relation IN {irels:Array(String)}"


@dataclass(frozen=True, slots=True)
class Closure:
    """What a closure walks: the stored forms of the verb's name and aliases, read in
    `direction`, and those of its inverse (for a verb that is its own inverse, its own
    forms again), read the other way, its edges served as the spelling sent reads them
    (`asked`)."""

    forms: tuple[str, ...]
    direction: Literal["out", "in"]
    inverse: tuple[str, ...]
    asked: Forms

    def key(self) -> tuple[object, ...]:
        """What the walk memo keys a closure by: what it reads and the names it serves."""
        return (self.forms, self.direction, self.inverse, self.asked.shown, self.asked.read_from)


async def closure_walk(
    input: FactsTraverseInput, follow: Closure, ch: Any, *, gate: NodeTypeGate | None = None
) -> FactsTraverseOutput:
    """The closure of `input.relations[0]` from the seed, over what `handle_facts_traverse`
    resolved it to (`require_transitive`): the walk reads the forms its memo entry is
    keyed by, even when a register lands in this process in between. With `gate`
    (`node_types`) a name of another type is left out as a hidden one is, and a hop the
    label budget cannot label whole ends the walk, `truncated`."""
    setup = await walk_setup(input, ch)
    if setup.hidden:
        return setup.unwalked()
    setup.params["rels"] = list(follow.forms)
    if follow.inverse:
        setup.params["irels"] = list(follow.inverse)
    sql = _traverse_hop_sql(
        typed=True,
        relation_predicate=RELATIONS_SQL,
        validity_predicate=setup.validity,
        supported=setup.supported,
        past=setup.past,
        closure=follow.direction,
        inverse_predicate=INVERSE_SQL if follow.inverse else None,
    )
    roots = Side(root=setup.seeds[0], spellings=tuple(setup.seeds[1:]))
    walk = ClosureWalk(roots, max_hops=walk_hops(input), max_nodes=int(input.max_nodes))
    seed = setup.seeds[0]
    with query_step_tag(TAG):
        while not walk.done():
            rows, seen = await _hop(walk, sql, setup, ch, gate)
            if walk.hop == 0:
                # The first of the seed's names with an edge, as a walk names the seed.
                with_edges = {str(r["src"]) for r in rows}
                seed = next((s for s in setup.seeds if s in with_edges), seed)
            walk.take(_walked(rows, follow.asked, input.closure), seen)
            walk.truncated = walk.truncated or (gate is not None and gate.budget.exhausted)
    labels = gate.labels if gate is not None else {}
    nodes = sorted(
        (_node(walk, n, labels.get(n.reached, "")) for n in walk.nodes.values()),
        key=lambda n: (n.hop, n.entity),
    )
    seed_cid = await colour_by_community(ch, input.org, input.namespace, seed, nodes)
    return FactsTraverseOutput(
        seed=seed,
        seed_community_id=seed_cid,
        nodes=nodes,
        truncated=walk.truncated,
        identity=setup.block,
    )


async def _hop(
    walk: ClosureWalk, sql: str, setup: WalkSetup, ch: Any, gate: NodeTypeGate | None
) -> tuple[list[dict[str, Any]], dict[str, tuple[str, ...]]]:
    """One hop: the rows of every frontier chunk, and what `see` answered for their new
    names, those of a type `gate` does not admit left out. A chunk's statement that
    returned `cap` rows may hold more names. When the new names of that chunk make `room`
    nodes or fewer (one cluster's names take one place, a hidden name or one left out
    none), that chunk alone is read again with twice the cap. A chunk whose
    own names make more already holds more nodes than the hop keeps, each stronger than
    any row it cut, so the nodes the walk keeps and `truncated` are those of the whole
    hop. Once `gate`'s labels run out no new name can be admitted, so nothing is read
    again: the label budget bounds a filtered hop's reads, and the walk ends `truncated`."""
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
        visible = await setup.see(new)
        seen |= await gate.admit(visible) if gate is not None else visible
        spent = gate is not None and gate.budget.exhausted
        again = []
        for part, got in zip(pending, found, strict=True):
            if len(got) == cap and not spent and not walk.overflows(got, seen):
                again.append(part)
            else:
                rows += got
        pending, cap = again, cap * 2
    return rows, seen


def _walked(
    rows: list[dict[str, Any]], asked: Forms, direction: str | None
) -> list[dict[str, Any]]:
    """A hop's edges as `asked` serves them, each in the walk's `direction`: an edge the
    hop read in its other half is read the other way round. The half is told by the edge's
    direction, not its stored form, which a verb that is its own inverse reads in both."""
    every = asked.fwd | asked.bwd
    stated = replace(asked, fwd=every, bwd=frozenset())
    swapped = replace(asked, fwd=frozenset(), bwd=every)
    return [
        *serve_edges([r for r in rows if r["direction"] == direction], [stated]),
        *serve_edges([r for r in rows if r["direction"] != direction], [swapped]),
    ]


def _node(walk: ClosureWalk, node: ClosureNode, entity_type: str) -> _TraversalNode:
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
        via_inverse=last.via_inverse,
        read_from=last.read_from,
        relation_stored=last.relation_stored,
        via_provenance=node.provenance,
        valid_from=iso_utc_ms(last.valid_from),
        valid_to=iso_utc_ms(last.valid_to),
        path=path,
        chain=[_PathEdge.model_validate(e, from_attributes=True) for e in edges],
        entity_type=entity_type,
    )


async def require_transitive(input: FactsTraverseInput) -> Closure:
    """What the closure walks: the accepted verb its relation names in the namespace's
    relation map, which must be marked transitive. The verb's name or an alias walks in
    the direction asked, its inverse the other way, each over the stored forms of the
    verb's name and aliases and, the other way round, of its inverse; a verb that is its
    own inverse reads its own forms the other way round too. Refuse (422) a
    closure that does not follow one relation, or whose relation names no accepted verb
    marked transitive with a form in the map, or a verb whose name or an alias stores as
    a collision (`_collided`). A failed read of the namespace's ontology raises: a
    closure never guesses."""
    if len(input.relations) != 1 or input.labeled:
        raise ValidationError(NEEDS_ONE_RELATION, reason="closure_needs_one_relation")
    sent = input.relations[0].strip()
    # Not `stored_form`, whose cache would keep every spelling a caller sends.
    stored = lemma_relation(sent)
    snapshot = await namespace_ontology.load_snapshot(input.org, input.namespace)
    rmap = snapshot.relation_map
    hit = rmap.resolve(stored)
    if hit is not None and rmap.defs[hit.canonical].transitive:
        forms = rmap.forward.get(hit.canonical)
        if forms and _collided(hit.canonical, rmap) is None:
            direction = input.closure
            assert direction is not None  # only a closure is checked
            asked = rmap.forms(stored)
            assert asked is not None  # `stored` resolved
            return Closure(
                tuple(sorted(forms)),
                _REVERSED[direction] if hit.is_inverse else direction,
                tuple(sorted(rmap.backward.get(hit.canonical, ()))),
                asked,
            )
    text, name = _refusal_text(sent, stored, hit, snapshot, input.namespace)
    raise ValidationError(text, reason="relation_not_transitive", relation=name)


def _refusal_text(
    sent: str, stored: str, hit: Resolved | None, snapshot: OntologySnapshot, namespace: str
) -> tuple[str, str]:
    """(the refusal's words, the relation they name) for a closure over `sent`, stored as
    `stored`, which the relation map resolves to `hit`. An alias or the inverse of an
    accepted verb is refused in the verb's name."""
    rmap = snapshot.relation_map
    if hit is None:
        return _left_out_text(sent, stored, rmap, namespace) or not_transitive_text(
            stored, sent, snapshot.relations, namespace
        )
    if not rmap.defs[hit.canonical].transitive:
        return _unmarked_text(hit.canonical, namespace), hit.canonical
    # Marked, and a spelling of its name or aliases is a collision, or none stores a verb.
    spelling = _collided(hit.canonical, rmap) or hit.canonical
    refusal = _left_out_text(spelling, stored_form(spelling), rmap, namespace)
    assert refusal is not None  # a collision, or the verb's name stores as no verb
    return refusal[0], hit.canonical


def _collided(name: str, rmap: RelationMap) -> str | None:
    """The first spelling of verb `name`'s name and aliases whose stored form is a
    collision; None for none. A walk would miss the facts stored under that form, so the
    verb is refused however it is asked, not answered with a closure that looks whole."""
    return next(
        (
            s
            for s, inverse in rmap.defs[name].spellings()
            if not inverse and stored_form(s) in rmap.collisions
        ),
        None,
    )


def _left_out_text(
    spelling: str, stored: str, rmap: RelationMap, namespace: str
) -> tuple[str, str] | None:
    """(the refusal's words, the relation they name) when the relation map leaves out
    `stored`, the stored form of `spelling`, with what changes it where something does:
    the form is no verb, two verbs claim it, or one verb reads it both as stated and from
    the other end, which is refused in that verb's name. None for a form no accepted verb
    spells."""
    ns, where = shlex.quote(namespace), quoted_name(namespace)
    if len(stored) < 2:
        # No command helps: the triple writer keeps no fact under such a verb.
        text = f"relation {spelling} stores as no verb, so no fact is stored under it for a "
        text += "closure to follow: the triple writer keeps no verb shorter than two characters"
        return text, spelling
    names = rmap.collisions.get(stored)
    if names is None:
        return None
    if len(names) > 1:
        claims = [_claim(rmap.defs[n], stored, ns) for n in names]
        text = f"{' and '.join(c for c, _ in claims)} are stored as the same verb {stored} in "
        text += f"namespace {where}, so a closure cannot tell which relation those facts "
        text += "state until all but one of them are taken off it: "
        return text + " or ".join(change for _, change in claims), spelling
    rel = rmap.defs[names[0]]
    if stored_form(rel.name) == stored:
        # `loom ontology set` sends no inverse.
        text = f"relation {rel.name} stores its name and its inverse {rel.inverse} as the same "
        text += f"verb {stored} in namespace {where}, so a closure cannot tell which way "
        text += "its facts read; an admin gives it another inverse "
        return text + "(namespace.register_ontology inverse=<name>)", rel.name
    aliases = [a for a in rel.aliases if stored_form(a) == stored]
    held = " and ".join(aliases)
    text = f"relation {rel.name} stores {held} and its inverse {rel.inverse} as the same verb "
    text += f"{stored} in namespace {where}, so a closure cannot tell which way those facts "
    text += f"read; an admin removes {held} from its aliases with "
    return text + _remove_aliases(rel.name, aliases, ns), rel.name


def _claim(rel: RelationDef, stored: str, ns: str) -> tuple[str, str]:
    """(the spellings of `rel` stored as `stored`, what takes the form off `rel`): the
    retire of a relation whose name is stored so, else the removal of its aliases stored
    so and another inverse when its inverse is. `ns` is shell-quoted (`shlex.quote`)."""
    if stored_form(rel.name) == stored:
        retire = f"loom ontology retire {shlex.quote(rel.name)} --kind relation_verb"
        return f"relation {rel.name}", f"`{retire} --namespace {ns} --apply`"
    spellings: list[str] = []
    changes: list[str] = []
    aliases = [a for a in rel.aliases if stored_form(a) == stored]
    if aliases:
        spellings.append(f"alias {' and '.join(aliases)}")
        changes.append(_remove_aliases(rel.name, aliases, ns))
    if rel.inverse and stored_form(rel.inverse) == stored:
        # `loom ontology set` sends no inverse.
        spellings.append(f"inverse {rel.inverse}")
        changes.append(
            f"another inverse for {rel.name} (namespace.register_ontology inverse=<name>)"
        )
    return f"the {' and '.join(spellings)} of {rel.name}", " and ".join(changes)


def _remove_aliases(name: str, aliases: list[str], ns: str) -> str:
    """The command that removes `aliases` from relation `name`; `ns` is shell-quoted
    (`shlex.quote`)."""
    remove = " ".join(f"--remove-alias {shlex.quote(a)}" for a in aliases)
    command = f"loom ontology set {shlex.quote(name)} --kind relation_verb {remove}"
    return f"`{command} --namespace {ns} --apply`"


def _mark(name: str, namespace: str, *, accept: bool = False) -> str:
    """The command that marks relation `name` transitive, accepting it when `accept`. It
    names `--namespace`, so a shell whose default namespace is another one changes this
    one."""
    status = " --status accepted" if accept else ""
    command = f"loom ontology set {shlex.quote(name)} --kind relation_verb{status}"
    return f"`{command} --transitive --namespace {shlex.quote(namespace)} --apply`"


def _unmarked_text(name: str, namespace: str) -> str:
    """The refusal of a closure over `name`, an accepted relation not marked transitive."""
    text = f"relation {name} is not marked transitive in namespace {quoted_name(namespace)}; "
    text += f"an admin marks it with {_mark(name, namespace)} "
    return text + "(namespace.register_ontology transitive=true)"


def not_transitive_text(
    rel: str, sent: str, index: RelationIndex, namespace: str
) -> tuple[str, str]:
    """(the refusal's words, the relation they name) for `rel`, a stored form no accepted
    transitive verb of the namespace has, refused in the name of the relation that spells
    it by its name, else by an alias or its inverse: an accepted relation not marked
    transitive (a seed relation with no entry of the namespace, asked as `causes` for
    `caused_by`), a pending one, a retired one, or none."""
    same = [
        d for d in index.relations.values() if any(stored_form(s) == rel for s, _ in d.spellings())
    ]
    # A verb's own name first: a namespace's pending `fixed_by` is what a closure over
    # `fixed_by` walks once accepted, not the seed `fixes` whose inverse it spells.
    named = [d for d in same if stored_form(d.name) == rel] or same
    accepted = next((d for d in named if d.status == "accepted"), None)
    pending = next((d for d in named if d.status == "pending"), None)
    retired = next((d for d in named if d.status == "tombstoned"), None)
    ns, where = shlex.quote(namespace), quoted_name(namespace)
    if accepted is not None:
        return _unmarked_text(accepted.name, namespace), accepted.name
    if pending is not None:
        # one register accepts and marks it
        text = f"relation {pending.name} is pending in namespace {where}; an admin "
        text += f"accepts and marks it with {_mark(pending.name, namespace, accept=True)} "
        text += "(namespace.register_ontology status=accepted transitive=true)"
        return text, pending.name
    if retired is not None:
        restore = f"loom ontology restore {shlex.quote(retired.name)} --kind relation_verb"
        text = f"relation {retired.name} is retired in namespace {where}; "
        text += f"an admin restores it with `{restore} --namespace {ns} --apply`"
        if not retired.transitive:
            text += f", then marks it with {_mark(retired.name, namespace)}"
        return text, retired.name
    listing = f"`loom ontology list --kind relation_verb --namespace {ns}`"
    text = f"no relation {sent} in namespace {where}; its relations are listed by {listing}"
    return text, sent
