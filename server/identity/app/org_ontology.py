"""The org's vocabulary: the terms every namespace of the org inherits, stored under the
reserved namespace `ORG_LAYER`, and where a change of them reaches.

Each op runs its namespace op's core with `namespace` set to `ORG_LAYER` (the register,
list, set_inherited, export, plan and apply of `namespace_ontology`, `ontology_inherited`,
`ontology_files` and `ontology_plan_apply`), which read the org layer as a scope whose
only inheritance is the seed, and words its refusals for the org. Reach reads the whole
org's vocabulary (`store.reach_*`, `ontology_reach`); a dry run, a plan and the list's
`with_reach` answer it."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from typing import Any

from pydantic import BaseModel

from server.auth import authz
from server.core.errors import LoomServerError, ValidationError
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
    NamespacePlanOntologyOutput,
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
# How a namespace op's refusal names what the org op does instead.
_WORDS = (
    ("namespace.register_ontology", "org.register_ontology"),
    ("namespace.set_inherited_ontology", "org.set_inherited_ontology"),
    (f"--namespace {ORG_LAYER}", "--scope org"),
)

# (org, org layer fingerprint) -> the list's reach of every org term, kept the snapshot
# TTL, so namespace changes show within it.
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


async def _worded[T](org: str, call: Awaitable[T]) -> T:
    """`call`'s answer; a refusal it raises worded for the org: the org ops, and the org
    for its reserved namespace."""
    try:
        return await call
    except LoomServerError as e:
        text = e.message
        for old, new in _WORDS:
            text = text.replace(old, new)
        e.message = text.replace(f"in {ORG_LAYER}", f"in org {org}").replace(
            ORG_LAYER, f"org {org}"
        )
        e.args = (e.message,)
        raise


async def _gone(org: str) -> list[str]:
    """The namespaces that inherit nothing: code and deleted ones. An unread directory
    refuses (503), never a reach of 0."""
    kinds = await namespace_kinds.kind_map(org, fail_closed=True)
    deleted = await namespace_kinds.deleted(org, fail_closed=True)
    return sorted({ns for ns, kind in kinds.items() if kind == "code"} | deleted)


async def _directory(org: str) -> set[str]:
    """The namespaces of the org the directory lists."""
    return set(await namespace_kinds.kind_map(org, fail_closed=True))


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
    gone = await _gone(org)
    keys = [(c.kind, c.name) for c in candidates]
    terms, per_ns, spellings, listed = await asyncio.gather(
        store.reach_terms(org, gone, keys, _SEEDS),
        store.reach_namespaces(org, gone, retired),
        store.reach_spellings(org, gone, _SEEDS),
        _directory(org),
    )
    checked = len(spellings) <= REACH_SPELLINGS_MAX
    hits = ontology_reach.shadow_hits(candidates, spellings) if checked else set()
    shadows: list[tuple[str, str]] = []
    if hits:
        shadows = await store.reach_shadows(org, gone, _SEEDS, sorted(hits), skip=keys)
    namespaces = (listed - set(gone)) | {str(r["namespace"]) for r in per_ns}
    return ontology_reach.reach(
        candidates,
        terms,
        namespaces,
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
        shadowed=[ShadowedSpelling(namespace=n, spelling=s) for n, s in r.shadowed],
        shadow_checked=r.shadow_checked,
        loses_parent=[LostParent(namespace=n, types=list(t)) for n, t in r.loses_parent],
        delivered_in=r.delivered_in,
        offered_in=r.offered_in,
        first_type_in=r.first_type_in,
        over_offer_in=r.over_offer_in,
        lines=ontology_reach_text.lines(r, use=use),
    )


def _spellings(entry: Mapping[str, Any]) -> tuple[str, ...]:
    inverse = str(entry.get("inverse") or "")
    return tuple(
        dict.fromkeys(
            [str(entry["name"]), *(entry.get("aliases") or ()), *([inverse] if inverse else [])]
        )
    )


def _candidate(entry: Mapping[str, Any], change: Change) -> Candidate:
    return Candidate(
        kind=str(entry["kind"]),
        name=str(entry["name"]),
        change=change,
        spellings=_spellings(entry),
        accepted=entry["status"] == "accepted",
        usage_notes=bool(entry.get("usage_notes")),
    )


async def _accepted_types(org: str) -> int:
    """The org layer's accepted entity types now."""
    rows, _ = await store.read_org_rows(org, chars=0)
    return sum(1 for r in rows if r["kind"] == "entity_type" and r["status"] == "accepted")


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
    await onto.require_org_fleet()
    ns_input = _namespace_input(NamespaceRegisterOntologyInput, input, "dry_run")
    out = await _worded(input.org, onto.register(ns_input, dry_run=input.dry_run))
    reach = None
    if input.dry_run:
        assert out.entry is not None  # a register answers the entry it stores
        entry = out.entry.model_dump()
        before = out.previous.status if out.previous is not None else None
        change: Change = "add" if before is None else "change"
        if entry["status"] == "tombstoned" and before != "tombstoned":
            change = "retire"
        types = await _accepted_types(input.org)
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
    return OrgRegisterOntologyOutput(**out.model_dump(), dry_run=bool(input.dry_run), reach=reach)


async def handle_org_list_ontology(input: Any) -> OrgListOntologyOutput:
    one_org(input.org)
    ns_input = _namespace_input(NamespaceListOntologyInput, input, "with_reach")
    out = await onto.handle_namespace_list_ontology(ns_input)
    entries = [
        {**e.model_dump(), "origin": "org" if e.origin == "namespace" else e.origin}
        for e in out.entries
    ]
    checked = True
    if input.with_reach:
        reached = await _list_reach(input.org)
        checked = reached.shadow_checked
        parts = {
            key: (part, ontology_reach.Sample(len(shadowing), tuple(shadowing[:REACH_NAMES_MAX])))
            for key, part in reached.per_term.items()
            for shadowing in [sorted({ns for ns, _ in part.shadowed})]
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


async def _list_reach(org: str) -> ontology_reach.Reach:
    """The reach of every term the org layer holds, cached per (org, fingerprint)."""
    rows, stamp = await store.read_org_rows(org, chars=0)
    key = (org, stamp.fingerprint)
    hit = _reach_cache.get(key)
    if hit is not None:
        return hit

    async def read() -> ontology_reach.Reach:
        reached = await org_reach(org, [_candidate(r, "change") for r in rows])
        _reach_cache.put(key, reached)
        return reached

    return await _reach_reads.run(key, read)


async def handle_org_set_inherited_ontology(input: Any) -> OrgSetInheritedOntologyOutput:
    one_org(input.org)
    ns_input = _namespace_input(NamespaceSetInheritedOntologyInput, input)
    out = await _worded(
        input.org, ontology_inherited.handle_namespace_set_inherited_ontology(ns_input)
    )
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
    return OrgSetInheritedOntologyOutput(**out.model_dump(), reach=reach)


async def handle_org_export_ontology(input: Any) -> NamespaceExportOntologyOutput:
    one_org(input.org)
    ns_input = _namespace_input(NamespaceExportOntologyInput, input)
    return await ontology_files.handle_namespace_export_ontology(ns_input)


async def handle_org_plan_ontology(input: Any) -> OrgPlanOntologyOutput:
    one_org(input.org)
    ns_input = _namespace_input(NamespacePlanOntologyInput, input)
    out = await _worded(input.org, plan_apply.handle_namespace_plan_ontology(ns_input))
    return await _with_reach(input.org, out, OrgPlanOntologyOutput)


async def handle_org_apply_ontology(input: Any) -> OrgApplyOntologyOutput:
    one_org(input.org)
    await onto.require_org_fleet()
    ns_input = _namespace_input(NamespaceApplyOntologyInput, input)
    out = await _worded(input.org, plan_apply.handle_namespace_apply_ontology(ns_input))
    return await _with_reach(input.org, out, OrgApplyOntologyOutput)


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


async def _with_reach[O: BaseModel](
    org: str, out: NamespacePlanOntologyOutput, model: Callable[..., O]
) -> O:
    """A plan's answer with where each changed row reaches (`reach_lines`) and the
    plan's reach over every row."""
    rows = out.model_dump()["rows"]
    changed = [(r, _PLAN_CHANGE[r["action"]]) for r in rows if r["action"] in _PLAN_CHANGE]
    if not changed:
        return model(**out.model_dump())
    candidates = [
        Candidate(
            kind=r["kind"],
            name=r["name"],
            change=change,
            spellings=(r["name"],),
            accepted=change not in ("retire", "hide"),
            usage_notes=any(f["field"] == "usage_notes" and f["result"] for f in r["fields"]),
        )
        for r, change in changed
    ]
    retired = [c.name for c in candidates if c.change == "retire" and c.kind == "entity_type"]
    before = out.types_accepted
    after = before + sum(int(r.get("type_delta") or 0) for r in rows)
    reached = await org_reach(
        org, candidates, retired=retired, types_before=before, types_after=after
    )
    for r in rows:
        part = reached.per_term.get((r["kind"], r["name"]))
        if part is not None:
            r["reach_lines"] = ontology_reach_text.lines(part)
    return model(**{**out.model_dump(), "rows": rows, "reach": await wire_reach(org, reached)})
