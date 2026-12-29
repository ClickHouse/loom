"""namespace.set_inherited_ontology and namespace.ontology_verbs.

A namespace inherits every seed relation (docs/architecture/team-vocabulary.md#seed-relations).
`set_inherited_ontology` changes one of its states without editing its fields: follow
drops the namespace's copy of the relation fields, hide and show turn the relation off and
on in the namespace, and the memory-facts actions choose whether memory facts use its
aliases and inverse (`ontology_layers.transition`). It runs as a register does: under the
namespace's vocabulary claim, over the rows read under it, with the `if_match_sha256`
precondition, the term's code-ref rows written and its stored facts counted after the
claim is released, and with `dry_run` it answers and refuses as the change would and
writes nothing.

`ontology_verbs` lists the verbs the namespace's facts store that its vocabulary holds in
no form, so an admin can register them.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, NoReturn

from server.auth import context as auth_context
from server.core.ch import query_step_tag, sequential_reads
from server.core.datetimes import naive_utc_now_seconds, to_naive_utc
from server.core.error_summary import error_summary
from server.core.errors import ValidationError
from server.core.principals import subject_in
from server.identity.api.models_ontology_inherited import (
    NamespaceOntologyVerbsInput,
    NamespaceOntologyVerbsOutput,
    NamespaceSetInheritedOntologyInput,
    NamespaceSetInheritedOntologyOutput,
    OntologyVerb,
)
from server.identity.app import namespace_kinds, ontology_lease
from server.identity.app import namespace_ontology as onto
from server.identity.app.namespace_tune import PLAIN_NAME
from server.identity.app.request_scope import request_scope
from server.identity.domain import ontology_layers, relation_map, relations
from server.identity.domain.ontology_layers import (
    MEMORY_FACTS_ACTIONS,
    ORG_LAYER,
    SEED_BY_NAME,
    Layer,
    Moved,
    Refused,
    Term,
    refs_live,
    term_of,
)
from server.identity.domain.relations import RelationDef
from server.identity.domain.vocabulary_fold import key_text
from server.identity.store import namespace_tune
from server.identity.store import ontology as store
from server.identity.store.ontology_refs import RefRow
from server.observability import degradations

log = logging.getLogger(__name__)

_TEXT = {
    "own_hide": ("Not changed: {name} is {namespace}'s own term; retire it with {register}."),
    "own_show": ("Not changed: {name} is {namespace}'s own term; restore it with {register}."),
    "own_follow": "Not changed: {name} is {namespace}'s own term; it follows nothing.",
    "none": "Not changed: {namespace} inherits no term {name}.",
    "memory_facts_seed_only": (
        "Not changed: {name} is registered by {namespace}; it is always used for memory facts "
        "while accepted."
    ),
    "memory_facts_kind": (
        "Not changed: memory-facts use applies to relations from the seed only, and {name} is "
        "{namespace}'s {kind_word}."
    ),
    "not_copied": (
        "Not changed: {namespace} does not keep a copy of {name}; it already follows the seed."
    ),
    "not_copied_hidden": (
        "Not changed: {name} is hidden in {namespace}; show it first, then follow the seed."
    ),
    "not_copied_org": (
        "Not changed: {namespace} does not keep a copy of {name}; it already follows the org."
    ),
    "not_copied_hidden_org": (
        "Not changed: {name} is hidden in {namespace}; show it first, then follow the org."
    ),
    "not_hidden": "Not changed: {name} is not hidden in {namespace}.",
    "relation_reserved": (
        "Not changed: {name} is a decision relation that Loom writes from decision lineage, "
        "so {namespace} cannot hide it; it can drop a copy of its fields with follow, and "
        "choose its memory-facts use."
    ),
    "pending_copy": (
        "Not changed: {name} is pending in {namespace}; accept it with {register}, or drop "
        "the copy with follow, then choose its memory-facts use."
    ),
    "pending_copy_hidden": (
        "Not changed: {name} is a hidden pending copy in {namespace}; show it, accept it "
        "with {register} or drop the copy with follow, then choose its memory-facts use."
    ),
    "spelling_stored": (
        "Not changed: {name} would store its {role} {spelling} as {namespace}'s {other} does; "
        "retire {namespace}'s {other} and register the verb under another name, or keep "
        "{name} {kept}."
    ),
    "spelling_stored_seed": (
        "Not changed: {name} would store its {role} {spelling} as {other} does, which memory "
        "facts use in {namespace}; stop using {other} for memory facts first, or keep {name} "
        "{kept}."
    ),
    "spelling_stored_org": (
        "Not changed: {name} would store its {role} {spelling} as the org relation {other} "
        "does in {namespace}; hide {other} first, or keep {name} {kept}."
    ),
    "spelling_stored_pending": (
        "Not changed: {name} would store its {role} {spelling} as {other} does, a pending "
        "copy in {namespace}; hide {other} first, or keep {name} {kept}."
    ),
    "spelling_stored_pending_reserved": (
        "Not changed: {name} would store its {role} {spelling} as {other} does, a pending "
        "copy in {namespace}; drop that copy with follow first, or keep {name} {kept}."
    ),
    "spelling_words": (
        "Not changed: {name} would match the same words ({spelling}) as {kind_word} {other} "
        "in {namespace}; retire {other} first, or keep {name} {kept}."
    ),
    "spelling_words_seed": (
        "Not changed: {name} would match the same words ({spelling}) as the seed relation "
        "{other} in {namespace}; hide {other} first, or keep {name} {kept}."
    ),
    "spelling_words_org": (
        "Not changed: {name} would match the same words ({spelling}) as the org {kind_word} "
        "{other} in {namespace}; hide {other} first, or keep {name} {kept}."
    ),
    "spelling_words_reserved": (
        "Not changed: {name} would match the same words ({spelling}) as the decision "
        "relation {other} in {namespace}, which is never hidden; keep {name} {kept}."
    ),
    "hide": "{name} stops applying in {namespace}: links refuse it, and no fact reads it.",
    "show": "{name} applies in {namespace} again, as it was before it was hidden.",
    "show_pending": (
        "{name} is pending in {namespace} again, as it was before it was hidden; accept it "
        "or follow the seed to apply it."
    ),
    "follow": "{name}: the seed's fields apply in {namespace}; memory-facts use does not change.",
    "follow_org": (
        "{name}: the org's fields apply in {namespace}, with its own code refs and aliases."
    ),
    "retired_org": (
        "Not changed: the org retired {name}, so {namespace} cannot follow it; hide it, or "
        "register it as {namespace}'s own term."
    ),
    "hidden_org": (
        "Not changed: {name} is hidden at {namespace}; an org admin shows it with "
        "org.set_inherited_ontology."
    ),
    "use": "{name} is used for memory facts in {namespace}",
    "stop": "{name} is no longer used for memory facts in {namespace}",
    "stays": (
        "{namespace} takes {name}'s memory-facts use from {chooser} again; it stays {used} here."
    ),
    "stays_own": (
        "{name} stays {used} for memory facts in {namespace}, now chosen here; "
        "inherit_memory_facts gives the choice back to {chooser}."
    ),
    "stays_org": (
        "{name} stays not used for memory facts in {namespace}, the seed's default; "
        "use_for_memory_facts uses it where a namespace chose none."
    ),
    "unchanged": "Nothing to change: {name} already has that state in {namespace}.",
    "hidden_use": (
        "{name} is hidden in {namespace}; once shown, it is {used} for memory facts there."
    ),
}
# What keeps the spellings a refused change would take free.
_KEPT = {
    "use_for_memory_facts": "unused",
    "show": "hidden",
    "follow": "as its copy",
    "inherit_memory_facts": "used",
}
_ROLE = {"name": "name", "inverse": "inverse"}
_SECOND = timedelta(seconds=1)


async def handle_namespace_set_inherited_ontology(
    input: NamespaceSetInheritedOntologyInput,
) -> NamespaceSetInheritedOntologyOutput:
    onto.refuse_org_layer(input.namespace)
    return await set_inherited(input)


async def set_inherited(
    input: NamespaceSetInheritedOntologyInput,
) -> NamespaceSetInheritedOntologyOutput:
    """The change of `input` in its scope, a namespace or the org layer
    (`org.set_inherited_ontology`)."""
    seed = onto.seed_name(input.kind, input.name)
    if not seed and input.namespace == ORG_LAYER:
        # The org layer inherits only the seed: its own terms are retired and restored
        # with org.register_ontology.
        await _refuse_own(input)
    if relations.is_reserved(input.name) and input.action == "hide":
        # Links read a decision relation as the seed's whatever the namespace stores. Show
        # stays open: a row of the name an earlier build retired reads hidden, and show is
        # how its memory-facts use comes back.
        words = {"name": input.name, "namespace": onto.scope_words(input.org, input.namespace)}
        text = _TEXT["relation_reserved"].format(**words)
        raise ValidationError(text, reason="relation_reserved", field="action")
    # Every action on a seed relation may store a status an older build reads as not
    # accepted; one on an org term is gated on the org migration (`_change`), which an
    # own term is refused before.
    if seed:
        await onto.require_layer_fleet()
    if input.namespace == ORG_LAYER:
        await onto.require_org_fleet()
    if input.dry_run:
        changed = await _change(input)
    else:
        async with ontology_lease.scope_lease(input.org, input.namespace):
            changed = await _change(input)
    out = changed.out
    if changed.moved is not None:
        # Counted once the claim is released: the namespace's other vocabulary saves never
        # wait on a read of its facts.
        consequence = await _consequence(input, *changed.moved)
        out = out.model_copy(update={"consequence": consequence})
    if changed.written is None:
        return out
    return await _follow_refs(input, out, changed.written)


@dataclass(frozen=True, slots=True)
class _Written:
    """The row an action stored under the claim, and what its code-ref rows follow from."""

    row: dict[str, Any]
    stored: dict[str, Any] | None  # the row before the action
    refs: onto.Refs  # the refs the row keeps, and how the caller sees them
    live: list[RefRow]  # the live ref rows read before the action
    org: Mapping[str, Any] | None  # the org layer's row of the term


@dataclass(frozen=True, slots=True)
class _Changed:
    """What `_change` answers, before the consequence it leaves to the caller."""

    out: NamespaceSetInheritedOntologyOutput
    # the term before and after the change; None when it already had the asked state
    moved: tuple[Term, Term] | None = None
    # the row stored, for `_follow_refs`; None for a dry run or no change
    written: _Written | None = None


async def _refuse_own(
    input: NamespaceSetInheritedOntologyInput, stored: Mapping[str, Any] | None = None
) -> NoReturn:
    """The refusal of an action on a term the namespace does not inherit: its own term,
    which the register retires and restores, or none."""
    if stored is None:
        with sequential_reads():
            stored = await store.read_entry(input.org, input.namespace, input.kind, input.name)
    words = {
        "name": input.name,
        "namespace": onto.scope_words(input.org, input.namespace),
        "kind_word": onto.KIND_WORD[input.kind],
        "register": onto.scope_op(input.namespace, "register_ontology"),
    }
    if input.action in MEMORY_FACTS_ACTIONS and stored is not None:
        key = "memory_facts_seed_only" if input.kind == "relation_verb" else "memory_facts_kind"
        reason = "memory_facts_seed_only"
    else:
        reason, key = "not_inherited", "none" if stored is None else f"own_{input.action}"
    raise ValidationError(_TEXT[key].format(**words), reason=reason, field="name")


async def _change(input: NamespaceSetInheritedOntologyInput) -> _Changed:
    """The action over the rows read now: refused, answered unchanged when the term
    already has the asked state, or stored (with `dry_run`, only answered). The answer
    comes back without its consequence, which reads the namespace's facts."""
    org, ns, key = input.org, input.namespace, (input.kind, input.name)
    with sequential_reads():
        with query_step_tag("ontology.layers"):
            layers = await onto.layers_view(org, ns, [key])
        stored = layers.stored(*key)
        live = await onto.live_rows(org, ns, stored)
    term = layers.terms.get(*key)
    if term is None or term.origin == "namespace":
        # no inherited term of the key: the namespace's own, or a former copy of a term
        # the org retired
        await _refuse_own(input, stored)
    org_row = layers.org_row(*key)
    if term.origin == "org" and term.off_at_org is not None and input.action == "follow":
        words = {"name": input.name, "namespace": onto.scope_words(org, ns)}
        raise ValidationError(
            _TEXT["retired_org"].format(**words), reason="not_inherited", field="name"
        )
    refs = list((stored or {}).get("code_refs") or ())
    view = await onto.ref_view(org, refs, admin=True)
    previous = _entry(stored, view, live, term)
    moved = ontology_layers.transition(term, input.action, layer=layers.layer)
    if moved is None:
        return _Changed(_answer(input, previous, previous, term, term, written=False))
    # As a register's: a change sent over a term changed since it was read is told who
    # changed it (409) before it is refused for a state the caller did not see.
    onto.check_precondition(input.name, input.if_match_sha256, stored, view)
    onto.check_inherited_precondition(input.name, org, input.if_match_inherited_sha256, org_row)
    if isinstance(moved, Refused):
        raise _refusal(input, moved, term)
    if term.origin == "org":
        await onto.require_org_fleet()
    row = _row(input, stored, moved, org_row if term.origin == "org" else None)
    after = term_of(row, org_row, layer=layers.layer)
    check_moved_spellings(input, layers, term, after)
    onto.check_count(stored, moved.status, layers)
    onto.check_entries(onto.scope_words(org, ns), stored, moved.status, layers)
    written: _Written | None = None
    if not input.dry_run:
        await store.insert_entry(row)
        onto.forget(org, ns)
        written = _Written(row, stored, onto.Refs(refs, view), live, org_row)
    entry = _entry(row, view, live, after)
    out = _answer(input, entry, previous, term, after, written=not input.dry_run)
    return _Changed(out, (term, after), written)


async def _follow_refs(
    input: NamespaceSetInheritedOntologyInput,
    out: NamespaceSetInheritedOntologyOutput,
    written: _Written,
) -> NamespaceSetInheritedOntologyOutput:
    """The code-ref rows of the row stored follow it once the claim is released, under
    their own leases, so no request holds two claims (as a register's,
    `namespace_ontology._answer`): a hide tombstones them, kept for the show that brings
    them back. When rows were written, the entry is served with the live rows they left."""
    org, ns, row = input.org, input.namespace, written.row
    key = (org, ns, input.kind, input.name)
    live_after = refs_live(str(row["status"]))
    if not await onto.write_ref_rows(
        key, live_after, written.stored, written.refs, written.live, _actor(org)
    ):
        return out
    with sequential_reads():
        live = await onto.live_rows(org, ns, row)
    layer: Layer = "org" if ns == ORG_LAYER else "namespace"
    entry = _entry(row, written.refs.view, live, term_of(row, written.org, layer=layer))
    return out.model_copy(update={"entry": entry})


def _actor(org: str) -> str:
    """Who the caller is in `org` (`subject_in`), as the rows it writes there name it."""
    auth = auth_context.current_auth()
    return subject_in(auth, org) if auth is not None and auth.subject else ""


def _row(
    input: NamespaceSetInheritedOntologyInput,
    stored: Mapping[str, Any] | None,
    moved: Moved,
    org: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The row the action stores: the stored one at the new status, its relation fields
    cleared on a follow; a new one holds no field of its own, so it follows the seed. Over
    an org term (`org`, its org row), a follow keeps the namespace's own fields alone
    (`ontology_layers.as_follow`), and any other action the row as stored."""
    now = naive_utc_now_seconds()
    held = dict(stored or {})
    if org is not None:
        return _org_term_row(input, held, moved, org, now)
    fields = onto.relation_columns(RelationDef(input.name))
    if stored is not None and not moved.follow:
        fields = {k: held[k] for k in fields}
    return {
        "org": input.org,
        "namespace": input.namespace,
        "kind": input.kind,
        "name": input.name,
        "status": moved.status,
        "description": str(held.get("description") or ""),
        "cardinality": str(held.get("cardinality") or ""),
        "created_by": _actor(input.org),
        "created_at": held.get("created_at") or now,
        # As a register's: the later of two writes holds the higher version.
        "updated_at": now
        if stored is None
        else max(now, to_naive_utc(stored["updated_at"]) + _SECOND),
        **fields,
        "usage_notes": str(held.get("usage_notes") or ""),
        "code_refs": list(held.get("code_refs") or ()),
        "transitive": int(bool(held.get("transitive"))),
        # every seed relation was accepted before the namespace stored a row of it
        "ever_accepted": 1,
        "entity_spec": "",
        "parent_type": "",
        "source": str(held.get("source") or ""),
    }


def _org_term_row(
    input: NamespaceSetInheritedOntologyInput,
    held: dict[str, Any],
    moved: Moved,
    org: Mapping[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """`_row` over an org term: a new row holds no field of its own, so it follows."""
    base: dict[str, Any] = {
        "description": "",
        "cardinality": "",
        **onto.relation_columns(RelationDef(input.name)),
        "usage_notes": "",
        "code_refs": [],
        "transitive": 0,
        "entity_spec": "",
        "parent_type": "",
        "source": "",
        **{k: v for k, v in held.items() if k in store.ROW_COLUMNS},
    }
    if moved.follow:
        base = ontology_layers.as_follow(base, org)
    return {
        **base,
        "org": input.org,
        "namespace": input.namespace,
        "kind": input.kind,
        "name": input.name,
        "status": moved.status,
        "created_by": _actor(input.org),
        "created_at": held.get("created_at") or now,
        "updated_at": now if not held else max(now, to_naive_utc(held["updated_at"]) + _SECOND),
        "ever_accepted": 1,
    }


def check_moved_spellings(
    input: NamespaceSetInheritedOntologyInput, layers: onto.LayersView, term: Term, after: Term
) -> None:
    """A change that makes the relation's spellings count again is refused when one of
    them is taken: by the stored form of a verb memory facts use or a pending one
    (Use, Show back to a used state, a follow restoring the seed's aliases and inverse),
    or by the words of another term that applies (Show, follow)."""
    before = term.relation
    rel = after.relation
    if rel is None:
        return
    served = relations.inherited(rel)
    if _claims(after):
        claimed = _claims(term)
        known = (
            {s for s, _ in relations.inherited(before).spellings()} if before and claimed else set()
        )
        hit = layers.spelling_claims.collides(served, known=known)
        if hit is not None and hit.reason == "relation_spelling_taken":
            role = _ROLE.get(hit.field, "alias")
            holder = layers.terms.get("relation_verb", hit.other)
            # who frees the spelling: the scope retires its own verb, and hides an org one
            origin = holder.origin if holder is not None else "namespace"
            key = "spelling_stored" if origin == "namespace" else f"spelling_stored_{origin}"
            if origin == "seed" and holder is not None and holder.status == "pending":
                # a seed relation is never retired: one memory facts use is stopped, and a
                # pending copy, which Stop using refuses, is hidden, or dropped with follow
                # when it is a decision relation's, which no hide takes
                reserved = relations.is_reserved(hit.other)
                key = "spelling_stored_pending_reserved" if reserved else "spelling_stored_pending"
            text = _TEXT[key].format(
                name=input.name,
                namespace=onto.scope_words(input.org, input.namespace),
                role=role,
                spelling=hit.spelling,
                other=hit.other,
                kept=_KEPT.get(input.action, "as it is"),
            )
            raise ValidationError(
                text,
                reason="relation_spelling_taken",
                field="action",
                spelling=hit.spelling,
                other=hit.other,
                other_kind="relation_verb",
                other_origin=origin,
            )
    if input.action not in ("show", "follow"):
        return
    words = {key_text(w): w for w in (input.name, *served.aliases)}
    # the other terms holding one of the words, looked up in the view's index of every
    # held word (`words_held`); the first by (kind, name) is named, with its first word
    # that is one of them
    held = layers.words_held.by_word
    holders = {
        k: h for w in words for k, h in held.get(w, {}).items() if k != (input.kind, input.name)
    }
    if not holders:
        return
    taken = holders[min(holders)]
    r = taken.row
    spelling = next(words[w] for w in taken.words if w in words)
    # an org term and a seed relation are hidden, never retired, and a decision relation
    # neither (`namespace_ontology.holder_row` marks an org term `seed` too)
    origin = "org" if r.get("org_term") else "seed" if r.get("seed") else "namespace"
    key = "spelling_words" if origin == "namespace" else f"spelling_words_{origin}"
    if origin == "seed" and relations.is_reserved(r["name"]):
        key = "spelling_words_reserved"
    text = _TEXT[key].format(
        name=input.name,
        namespace=onto.scope_words(input.org, input.namespace),
        spelling=spelling,
        kind_word=onto.KIND_WORD.get(r["kind"], r["kind"]),
        other=r["name"],
        kept=_KEPT.get(input.action, "as it is"),
    )
    raise ValidationError(
        text,
        reason="relation_spelling_taken",
        field="action",
        spelling=spelling,
        other=r["name"],
        other_kind=r["kind"],
        other_origin=origin,
    )


def _claims(term: Term) -> bool:
    """Whether the term's spellings claim their stored forms: a pending copy, or a relation
    memory facts use that is not hidden."""
    return term.status == "pending" or bool(term.memory_facts) and not term.hidden


def _refusal(
    input: NamespaceSetInheritedOntologyInput, why: Refused, term: Term
) -> ValidationError:
    key: str = why.reason
    scope = input.namespace
    # a hidden copy is shown before it follows; a hidden term that keeps no copy has
    # nothing to follow once shown
    if term.hidden and (key == "pending_copy" or key == "not_copied" and term.copy_of):
        key += "_hidden"
    if key in ("not_copied", "not_copied_hidden") and term.origin == "org":
        key += "_org"
    if key == "memory_facts_seed_only":
        # only an org term refuses it here (`_refuse_own` refuses an own term first): the
        # org registered it, and only a relation is used for memory facts at all
        scope = ORG_LAYER
        if input.kind != "relation_verb":
            key = "memory_facts_kind"
    if key == "not_inherited":
        # only a seed relation the org hides is refused so here (`_refuse_own` refuses an own
        # term first), whatever the action: only the org shows it again
        key, scope = "hidden_org", ORG_LAYER
    text = _TEXT[key].format(
        name=input.name,
        namespace=onto.scope_words(input.org, scope),
        register=onto.scope_op(input.namespace, "register_ontology"),
        kind_word=onto.KIND_WORD[input.kind],
    )
    # as `_refuse_own` words it: the term, not the action, is what the namespace lacks
    field = "name" if why.reason == "not_inherited" else "action"
    return ValidationError(text, reason=why.reason, field=field)


async def _consequence(input: NamespaceSetInheritedOntologyInput, term: Term, after: Term) -> str:
    """What the change does here, in one sentence. A change of memory-facts use names the
    spellings that start or stop reading as the relation, with how many stored facts each
    holds when they can be counted (one read; a failure drops the counts). The org layer
    holds no facts, so its sentence counts none: the facts are each namespace's, and the
    org op's dry run says in its reach how many namespaces the change reaches."""
    words = {"name": input.name, "namespace": onto.scope_words(input.org, input.namespace)}
    if input.action == "show" and after.status == "pending":
        return _TEXT["show_pending"].format(**words)
    if input.action not in MEMORY_FACTS_ACTIONS:
        key = (
            f"{input.action}_org"
            if after.origin == "org" and input.action == "follow"
            else input.action
        )
        return _TEXT[key].format(**words)
    if after.hidden:
        return _TEXT["hidden_use"].format(
            **words, used="used" if after.memory_facts else "not used"
        )
    if bool(term.memory_facts) == bool(after.memory_facts):
        if input.namespace == ORG_LAYER:
            # At the org layer only a Stop using of a relation it holds no row of keeps the use (a
            # Use of a used one changes nothing), and the org op has no inherit_memory_facts to give
            # the choice back with.
            return _TEXT["stays_org"].format(**words)
        # the org layer's row of a seed relation chooses its use, the seed where it holds none
        chooser = "the seed" if after.inherited is None else f"org {input.org}"
        used = "used" if after.memory_facts else "not used"
        key = "stays_own" if after.memory_facts_own else "stays"
        return _TEXT[key].format(**words, chooser=chooser, used=used)
    rel = relations.inherited(after.relation or SEED_BY_NAME[input.name])
    spelled = _folded(rel)
    forms = [form for _, _, form in spelled]
    counts = None if input.namespace == ORG_LAYER else await _counts(input, forms)
    head = _TEXT["use" if after.memory_facts else "stop"].format(**words)
    if not spelled:
        return f"{head}."
    lines = []
    for spelling, inverse, form in spelled:
        n = counts.get(form, 0) if counts is not None else None
        facts = "facts" if n is None else f"{n} stored fact{'' if n == 1 else 's'}"
        way = ", the other way" if inverse else ""
        if after.memory_facts:
            lines.append(f"{facts} written as {spelling} read as {input.name}{way}")
        else:
            lines.append(f"{facts} written as {spelling} no longer read as {input.name}")
    joined = "; ".join(lines)
    if after.memory_facts:
        return f"{head}; {joined}."
    return f"{head}; facts keep their verb, so {joined}."


def _folded(rel: RelationDef) -> list[tuple[str, bool, str]]:
    """(spelling, inverse, stored form) of each spelling a memory-facts use reads as the
    relation, besides its name: those stored apart from the name, each form once."""
    own = relation_map.stored_form(rel.name)
    seen: set[str] = {own}
    out: list[tuple[str, bool, str]] = []
    for spelling, inverse in ontology_layers.folds(rel):
        form = relation_map.stored_form(spelling)
        if form not in seen:
            seen.add(form)
            out.append((spelling, inverse, form))
    return out


async def _counts(
    input: NamespaceSetInheritedOntologyInput, forms: Sequence[str]
) -> dict[str, int] | None:
    """{stored form: stored facts} of `forms` under the caller's read scope; None when the
    read fails, noted on the answer: the change never waits on a count."""
    if not forms:
        return {}
    try:
        return await namespace_tune.relation_form_counts(
            input.org, input.namespace, scope=request_scope(), forms=forms
        )
    except Exception as e:  # noqa: BLE001 — a count never blocks the change
        degradations.partial("identity", "relation_counts_unread", e)
        log.warning("relation counts of %s unread: %s", input.name, error_summary(e))
        return None


def _entry(
    row: Mapping[str, Any] | None, view: onto.RefView, live: Sequence[Any], term: Term
) -> Any:
    """The term as the list serves it (`term`, its state in the merged view): the
    namespace's row over what it inherits, or the seed relation itself."""
    shown = row if term.inherited is None else (term.fields or row)
    if shown is None:
        return onto.seed_served(term)
    delivery = onto.delivery_for([shown], unfiltered=False)
    live = live if refs_live(str(shown["status"])) else ()
    return onto.served_entry(shown, view, delivery, live, term=term)


def _answer(
    input: NamespaceSetInheritedOntologyInput,
    entry: Any,
    previous: Any,
    term: Term,
    after: Term,
    *,
    written: bool,
) -> NamespaceSetInheritedOntologyOutput:
    folds: list[str] = []
    # Memory facts read the spellings differently only when the use of a relation that
    # applies changes: not on a hidden one, nor when the use stays (an unchanged answer too).
    if (
        input.action in MEMORY_FACTS_ACTIONS
        and bool(term.memory_facts) != bool(after.memory_facts)
        and not after.hidden
    ):
        rel = relations.inherited(after.relation or term.relation or SEED_BY_NAME[input.name])
        folds = [s for s, _, _ in _folded(rel)]
    consequence = _TEXT["unchanged"].format(
        name=input.name, namespace=onto.scope_words(input.org, input.namespace)
    )
    return NamespaceSetInheritedOntologyOutput(
        org=input.org,
        namespace=input.namespace,
        kind=input.kind,
        name=input.name,
        action=input.action,
        entry=entry,
        previous=previous,
        written=written,
        consequence=consequence,
        folds=folds,
        dry_run=input.dry_run,
    )


def set_inherited_audit_subject(
    input: NamespaceSetInheritedOntologyInput, response: dict[str, Any]
) -> dict[str, Any]:
    """The action and the term before and after it, as a register's subject holds them
    (`namespace_ontology.audited_entry`): no free text. A dry run is recorded too."""
    after = response.get("entry") or {}
    return {
        "kind": input.kind,
        "name": input.name,
        # the term histories word the action with the namespace it applies in
        "namespace": input.namespace,
        "action": input.action,
        "dry_run": input.dry_run,
        # the layer the action changes, so readers never infer it from the namespace
        "layer": "org" if input.namespace == ORG_LAYER else "namespace",
        # who the term inherits from after the action, and so who chooses a seed relation's
        # memory-facts use: the org layer where it holds a row of the term (the entry then
        # carries its digest), else the seed
        "inherited_from": "org" if after.get("inherited_sha256") else "seed",
        "before": onto.audited_entry(response.get("previous")),
        "after": onto.audited_entry(response.get("entry")),
        "written": bool(response.get("written")),
    }


async def handle_namespace_ontology_verbs(
    input: NamespaceOntologyVerbsInput,
) -> NamespaceOntologyVerbsOutput:
    """The verbs the namespace's facts store, under the caller's read scope, that its
    vocabulary holds in no form: no relation memory facts use resolves them, and no seed
    relation or row of the namespace spells them. Each on at least two memories, most
    memories first; `limit` 0 reads nothing."""
    onto.refuse_org_layer(input.namespace)
    forms = {s: relation_map.stored_form(s) for s in input.stored_form_of}
    out = NamespaceOntologyVerbsOutput(org=input.org, namespace=input.namespace, stored_forms=forms)
    if input.limit == 0:
        return out
    kinds = await namespace_kinds.kind_map(input.org)
    if (kinds.get(input.namespace) or "memory") != "memory":
        return out.model_copy(update={"skipped": "not_memory"})
    snap = await onto.load_snapshot(input.org, input.namespace)
    held = {*snap.relation_map.by_stored, *snap.relation_map.collisions}
    for t in snap.terms.by_key.values():
        if t.kind == "relation_verb" and t.relation is not None:
            # a seed relation's row with no relation field holds the seed's spellings
            spellings = relations.inherited(t.relation).spellings()
            held.update(relation_map.stored_form(s) for s, _ in spellings)
    rows = await namespace_tune.relation_verbs(
        input.org,
        input.namespace,
        scope=request_scope(),
        min_rows=2,
        name_pattern=PLAIN_NAME.pattern,
        per=1,
        limit=input.limit + 1,
        exclude=sorted(held),
    )
    verbs = [
        OntologyVerb(
            stored=str(r["relation"]), facts=int(r["triples"]), memories=int(r["memories"])
        )
        for r in rows[: input.limit]
    ]
    return out.model_copy(update={"verbs": verbs, "truncated": len(rows) > input.limit})
