"""The org's vocabulary: the terms every namespace of the org inherits, stored under the
reserved namespace `ORG_LAYER`, and where a change of them reaches.

Each op runs its namespace op's core with `namespace` set to `ORG_LAYER` (the register,
list, set_inherited, export, plan and apply of `namespace_ontology`, `ontology_inherited`,
`ontology_files` and `ontology_plan_apply`), which read the org layer as a scope whose
only inheritance is the seed, and word its refusals for the org (`scope_words`,
`scope_op`). Reach reads the whole
org's vocabulary (`store.reach_*`, `ontology_reach`); a dry run, a plan and the list's
`with_reach` answer it."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from pydantic import BaseModel

from server.auth import authz
from server.core import request_work
from server.core.errors import ValidationError
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.identity.api.models_namespace_catalog import (
    NamespaceListOntologyInput,
    NamespaceRegisterOntologyInput,
)
from server.identity.api.models_ontology_files import (
    NamespaceApplyOntologyInput,
    NamespaceExportOntologyInput,
    NamespaceExportOntologyOutput,
    NamespacePlanOntologyInput,
)
from server.identity.api.models_ontology_inherited import NamespaceSetInheritedOntologyInput
from server.identity.api.models_org_ontology import (
    LostParent,
    NamespaceName,
    NamespaceSample,
    OrgApplyOntologyOutput,
    OrgListOntologyOutput,
    OrgPlanOntologyOutput,
    OrgRegisterOntologyOutput,
    OrgSetInheritedOntologyOutput,
    Reach,
    ShadowedSpelling,
)
from server.identity.app import namespace_kinds, ontology_files, ontology_inherited
from server.identity.app import namespace_ontology as onto
from server.identity.app import ontology_plan_apply as plan_apply
from server.identity.app.org_admin import one_org
from server.identity.domain import ontology_reach, ontology_reach_text
from server.identity.domain.ontology_doc import Key
from server.identity.domain.ontology_layers import ORG_FIELD_REFUSED, ORG_LAYER, SEED_BY_NAME
from server.identity.domain.ontology_reach import (
    REACH_NAMES_MAX,
    REACH_SPELLINGS_MAX,
    Candidate,
    Change,
)
from server.identity.store import ontology as store
from server.settings import settings

_SEEDS = tuple(sorted(SEED_BY_NAME))

# (org, the candidates' hash) -> the list's reach of the org terms it lists, kept the
# snapshot TTL, so namespace changes show within it.
_reach_cache: TtlCache[tuple[str, int], ontology_reach.Reach] = TtlCache(
    lambda: settings.namespace_ontology_cardinality_ttl_s,
    name="identity.ontology_reach",
    maxsize=1_000,
)
_reach_reads: SingleFlight[tuple[str, int], ontology_reach.Reach] = SingleFlight()


def _namespace_input[M: BaseModel](model: type[M], input: BaseModel, *drop: str) -> M:
    """The namespace op's input of an org op's `input`, in the org layer, with the fields
    it sent and no others, so a field left out keeps its stored value as there."""
    sent = input.model_dump(include=input.model_fields_set - set(drop))
    return model.model_validate({**sent, "namespace": ORG_LAYER})


async def _directory(org: str) -> tuple[list[str], set[str], list[str]]:
    """The org's namespaces as a reach reads them: those that inherit nothing (code and
    deleted ones), the others the directory lists, and the trackers among those, which
    read relation verbs alone. An unread directory refuses (503), never a reach of 0."""
    kinds = await namespace_kinds.kind_map(org, fail_closed=True)
    deleted = await namespace_kinds.deleted(org, fail_closed=True)
    gone = {ns for ns, kind in kinds.items() if kind == "code"} | deleted
    listed = set(kinds) - gone
    trackers = sorted(ns for ns in listed if kinds[ns] in ("tracker", "qa"))
    return sorted(gone), listed, trackers


async def org_reach(
    org: str,
    candidates: Sequence[Candidate],
    *,
    retired: Sequence[str] = (),
    types_before: int = 0,
    types_after: int = 0,
) -> ontology_reach.Reach:
    """Where a change of `candidates` reaches in the org's namespaces: three concurrent
    reads, then the namespaces holding a spelling that shadows a candidate's, if any.
    `retired` names the entity types the change retires, whose subtypes lose their parent
    type; `types_before` and `_after` count the org's accepted entity types around it."""
    gone, listed, trackers = await _directory(org)
    keys = [(c.kind, c.name) for c in candidates]
    terms, per_ns, spellings = await asyncio.gather(
        store.reach_terms(org, gone, keys, _SEEDS, trackers=trackers),
        # entity types alone, which a tracker does not read
        store.reach_namespaces(org, [*gone, *trackers], retired),
        store.reach_spellings(org, gone, _SEEDS),
    )
    checked = len(spellings) <= REACH_SPELLINGS_MAX
    hits = ontology_reach.shadow_hits(candidates, spellings) if checked else None
    shadows: list[ontology_reach.HeldSpelling] = []
    if hits is not None and hits.spellings:
        shadows = await store.reach_shadows(
            org, gone, _SEEDS, sorted(hits.spellings), own=sorted(hits.own)
        )
    namespaces = listed | {str(r["namespace"]) for r in per_ns}
    return ontology_reach.reach(
        candidates,
        terms,
        namespaces,
        trackers=trackers,
        per_namespace=per_ns,
        shadows=shadows,
        shadow_checked=checked,
        org_types_before=types_before,
        org_types_after=types_after,
    )


def _sample(s: ontology_reach.Sample, readable: Collection[str]) -> NamespaceSample:
    names = [NamespaceName(namespace=n, can_open=n in readable) for n in s.names]
    return NamespaceSample(total=s.total, names=names)


async def _readable(org: str, samples: Iterable[ontology_reach.Sample]) -> set[str]:
    """The namespaces the samples name that the caller may open, so a reach links only
    those (`authz.readable_among`)."""
    names = {n for s in samples for n in s.names}
    if not names:
        return set()
    return set(await authz.readable_among(org, names, unverified="reach_links_unverified"))


async def wire_reach(org: str, r: ontology_reach.Reach, *, use: bool = False) -> Reach:
    """The wire form of a reach, with its sentences."""
    readable = await _readable(org, (r.copied, r.hidden, r.memory_facts_own))
    return Reach(
        namespaces=r.namespaces,
        copied=_sample(r.copied, readable),
        hidden=_sample(r.hidden, readable),
        memory_facts_own=_sample(r.memory_facts_own, readable),
        memory_facts_in=r.memory_facts_in,
        shadowed=[ShadowedSpelling(namespace=s.namespace, spelling=s.spelling) for s in r.shadowed],
        shadow_checked=r.shadow_checked,
        loses_parent=[
            LostParent(
                namespace=lost.namespace, parent_type=lost.parent_type, types=list(lost.types)
            )
            for lost in r.loses_parent
        ],
        delivered_in=r.delivered_in,
        offered_in=r.offered_in,
        first_type_in=r.first_type_in,
        over_offer_in=r.over_offer_in,
        lines=ontology_reach_text.lines(r, use=use),
    )


def _candidate(entry: Mapping[str, Any], change: Change) -> Candidate:
    """The reach candidate of an org term as an org op serves it after `change`."""
    kind, name = str(entry["kind"]), str(entry["name"])
    return Candidate(
        kind=kind,
        name=name,
        change=change,
        spellings=ontology_reach.spellings(name, entry),
        accepted=entry["status"] == "accepted",
        usage_notes=bool(entry.get("usage_notes")),
        offered=ontology_reach.offers(kind, name, entry, entry.get("memory_facts")),
    )


def _as_org(entry: Mapping[str, Any]) -> dict[str, Any]:
    """An entry of the org layer as every org op serves it: the org's own term is `org`,
    as the namespaces that inherit it list it."""
    return {**entry, "origin": "org" if entry["origin"] == "namespace" else entry["origin"]}


def _org_answer(out: BaseModel) -> dict[str, Any]:
    """A namespace op's answer of the org layer, its entry and previous entry served as
    the org's (`_as_org`)."""
    answer = out.model_dump()
    for key in ("entry", "previous"):
        if answer[key] is not None:
            answer[key] = _as_org(answer[key])
    return answer


def _refuse_namespace_fields(input: Any) -> None:
    """Refuses code refs and an entity spec on an org term: a ref resolves against one
    namespace's repositories, and a spec ties records stored per namespace."""
    for field, text in ORG_FIELD_REFUSED.items():
        if getattr(input, field):
            why = text.format(name=input.name)
            raise ValidationError(why, reason="org_field_not_allowed", field=field)


async def handle_org_register_ontology(input: Any) -> OrgRegisterOntologyOutput:
    one_org(input.org)
    _refuse_namespace_fields(input)
    ns_input = _namespace_input(NamespaceRegisterOntologyInput, input, "dry_run")
    # the register core waits for the fleet at the org layer (`require_org_fleet`), on a
    # dry run too, so a dry run answers the 503 the save would
    out, types = await onto.register(ns_input, dry_run=input.dry_run)
    reach = None
    if input.dry_run:
        assert out.entry is not None  # a register answers the entry it stores
        entry = out.entry.model_dump()
        before = out.previous.status if out.previous is not None else None
        change: Change = "add" if before is None else "change"
        if entry["status"] == "tombstoned" and before != "tombstoned":
            change = "retire"
        delta = 0
        if input.kind == "entity_type":
            delta = int(entry["status"] == "accepted") - int(before == "accepted")
        reached = await org_reach(
            input.org,
            [_candidate(entry, change)],
            retired=[input.name] if change == "retire" and input.kind == "entity_type" else [],
            types_before=types,
            types_after=types + delta,
        )
        reach = await wire_reach(input.org, reached)
    return OrgRegisterOntologyOutput(**_org_answer(out), dry_run=bool(input.dry_run), reach=reach)


async def handle_org_list_ontology(input: Any) -> OrgListOntologyOutput:
    one_org(input.org)
    ns_input = _namespace_input(NamespaceListOntologyInput, input, "with_reach")
    out, rows = await onto.list_ontology(ns_input)
    entries = [_as_org(e.model_dump()) for e in out.entries]
    checked = True
    if input.with_reach:
        # the terms the org layer holds a row of, as the list serves them: a seed relation's
        # spellings are the seed's with the org's, as a dry run of the same term reads them
        stored = {(r["kind"], r["name"]) for r in rows}
        reached = await _list_reach(
            input.org,
            [_candidate(e, "change") for e in entries if (e["kind"], e["name"]) in stored],
        )
        checked = reached.shadow_checked
        parts = {
            key: (part, ontology_reach.Sample(len(shadowing), tuple(shadowing[:REACH_NAMES_MAX])))
            for key, part in reached.per_term.items()
            for shadowing in [sorted({s.namespace for s in part.shadowed})]
        }
        readable = await _readable(
            input.org, (s for p, sh in parts.values() for s in (p.copied, p.hidden, sh))
        )
        for e in entries:
            held = parts.get((e["kind"], e["name"]))
            if held is None:
                continue
            part, shadowed = held
            e["copied_in"] = _sample(part.copied, readable)
            e["hidden_in"] = _sample(part.hidden, readable)
            e["shadowed_in"] = _sample(shadowed, readable)
    return OrgListOntologyOutput.model_validate(
        {**out.model_dump(), "entries": entries, "shadow_checked": checked}
    )


async def _list_reach(org: str, candidates: Sequence[Candidate]) -> ontology_reach.Reach:
    """The reach of the listed org terms (`candidates`), cached per org and candidates: a
    term's reach reads its candidate and the namespaces alone, so an org write that changes
    a candidate reads again, and another list of the same terms is served from the cache.
    A list of no org term reads nothing, so it is never refused for an unread directory."""
    if not candidates:
        return ontology_reach.Reach()
    key = (org, hash(tuple(candidates)))
    hit = _reach_cache.get(key)
    if hit is not None:
        return hit

    async def read() -> ontology_reach.Reach:
        reached = await org_reach(org, candidates)
        _reach_cache.put(key, reached)
        return reached

    return await _reach_reads.run(key, read)


async def handle_org_set_inherited_ontology(input: Any) -> OrgSetInheritedOntologyOutput:
    one_org(input.org)
    ns_input = _namespace_input(NamespaceSetInheritedOntologyInput, input)
    out = await ontology_inherited.set_inherited(ns_input)
    reach = None
    if input.dry_run:
        changes: dict[str, Change] = {
            "use_for_memory_facts": "use",
            "stop_using_for_memory_facts": "stop",
            "hide": "hide",
            "show": "show",
        }
        change = changes.get(input.action, "change")
        entry = out.entry.model_dump()
        reached = await org_reach(input.org, [_candidate(entry, change)])
        reach = await wire_reach(input.org, reached, use=change in ("use", "stop"))
    return OrgSetInheritedOntologyOutput(**_org_answer(out), reach=reach)


async def handle_org_export_ontology(input: Any) -> NamespaceExportOntologyOutput:
    one_org(input.org)
    ns_input = _namespace_input(NamespaceExportOntologyInput, input)
    out = await ontology_files.export_ontology(ns_input)
    # the document is the org layer's terms, and the answer names no namespace to read
    # that from: the run read the org layer
    request_work.note_served(ORG_LAYER)
    return out


async def handle_org_plan_ontology(input: Any) -> OrgPlanOntologyOutput:
    one_org(input.org)
    ns_input = _namespace_input(NamespacePlanOntologyInput, input)
    out, candidates = await plan_apply.plan_with_candidates(ns_input)
    answer = out.model_dump()
    answer["rows"], answer["reach"] = await _plan_reach(input.org, answer, candidates)
    return OrgPlanOntologyOutput(**answer)


async def handle_org_apply_ontology(input: Any) -> OrgApplyOntologyOutput:
    one_org(input.org)
    ns_input = _namespace_input(NamespaceApplyOntologyInput, input)
    reached: list[tuple[list[dict[str, Any]], Reach | None]] = []

    async def reach_first(answer: Mapping[str, Any], candidates: Mapping[Key, Candidate]) -> None:
        # read before the apply stores anything: the reach of what it is about to change,
        # and an unread directory (503) refuses the apply rather than follow it
        reached.append(await _plan_reach(input.org, _plan_answer(answer), candidates))

    # the apply waits for the fleet before it stores an org row (`plan_apply._gates`)
    out = await plan_apply.apply(ns_input, before_write=reach_first)
    answer = out.model_dump()
    if reached:
        # the plan the apply wrote, whose answer `reach_first` was given, row for row
        answer["rows"], answer["reach"] = reached[0]
    return OrgApplyOntologyOutput(**answer)


def _plan_answer(answer: Mapping[str, Any]) -> dict[str, Any]:
    """A plan's answer as its wire model dumps it: its rows as plain mappings."""
    rows = [r.model_dump() if isinstance(r, BaseModel) else dict(r) for r in answer["rows"]]
    return {**answer, "rows": rows}


# The plan actions that change a term, and how reach words each.
_PLAN_CHANGE: Mapping[str, Change] = {
    "add": "add",
    "change": "change",
    "conflict": "change",
    "retire": "retire",
    "follow": "change",
    "hide": "hide",
    "show": "show",
}


async def _plan_reach(
    org: str, answer: Mapping[str, Any], terms: Mapping[Key, Candidate]
) -> tuple[list[dict[str, Any]], Reach | None]:
    """A plan's rows, each changed one with where it reaches (`reach_lines`, empty on the
    others), and the plan's reach over every row; no reach when no row changes a term.
    `terms` holds each row's term once applied (`plan_apply.plan_with_candidates`): its
    spellings, which a namespace term shadows, whether it is accepted and has usage notes,
    and whether extraction offers it, as a register's dry run of the same change reads
    them."""
    rows = [{**r, "reach_lines": []} for r in answer["rows"]]
    changed = [(r, _PLAN_CHANGE[r["action"]]) for r in rows if r["action"] in _PLAN_CHANGE]
    if not changed:
        return rows, None
    candidates = [
        replace(terms.get(key) or Candidate(*key, change, spellings=(key[1],)), change=change)
        for r, change in changed
        for key in [(r["kind"], r["name"])]
    ]
    retired = [c.name for c in candidates if c.change == "retire" and c.kind == "entity_type"]
    before = int(answer["types_accepted"])
    after = before + sum(int(r.get("type_delta") or 0) for r in rows)
    reached = await org_reach(
        org, candidates, retired=retired, types_before=before, types_after=after
    )
    for r in rows:
        part = reached.per_term.get((r["kind"], r["name"]))
        if part is not None:
            r["reach_lines"] = ontology_reach_text.lines(part)
    return rows, await wire_reach(org, reached)
