"""namespace.register_ontology + namespace.list_ontology.

Operator/admin surface for typed entity/relation registration. The statements are in
`server/identity/store/ontology.py`. A namespace's entries are read once per namespace
and cached (`_snapshot`): the extraction prompt offers the accepted entity types and
verbs, the triple writer reads the verbs' cardinality, `facts.list` and `facts.related`
read the accepted types (`load_ontology`), and link writers and readers read the
relation registry, the seed vocabulary merged under the namespace's relation verbs
(`load_relations`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any, NamedTuple

from server.auth import machines
from server.core.ch import get_client, sequential_reads
from server.core.datetimes import naive_utc_now_seconds, to_naive_utc
from server.core.errors import ValidationError
from server.core.ttl_cache import TtlCache
from server.identity.api.models_namespace_catalog import (
    RELATION_FIELDS,
    NamespaceListOntologyInput,
    NamespaceListOntologyOutput,
    NamespaceRegisterOntologyInput,
    NamespaceRegisterOntologyOutput,
    _OntologyEntry,
    _RelationAttribute,
)
from server.identity.domain import relations
from server.identity.domain.relations import AttributeDef, RelationDef, RelationIndex
from server.identity.store import ontology as store
from server.settings import settings

log = logging.getLogger(__name__)

# The update time a seed entry answers: it was never registered here, and older clients
# read the field as a time.
_SEED_UPDATED_AT = datetime(1970, 1, 1)
_SECOND = timedelta(seconds=1)

_TEXT = {
    "relation_fields_on_kind": (
        "Not registered: inverse, direction, authority_class, from_types, to_types, "
        "attributes and aliases apply to a relation_verb entry only."
    ),
    "relation_unreadable": (
        "Not registered: the stored relation fields of {name} are in a form this server "
        "cannot read; send all seven relation fields to replace them."
    ),
    "relation_name": "Not registered: {field} is not a relation name ({rule}): {detail}.",
    "relation_endpoint": (
        "Not registered: {field} is not an endpoint type (item, item:<kind>, entity or "
        "entity:<kind>): {detail}."
    ),
    "relation_direction": (
        "Not registered: direction is '' or '<from type>-><to type>', each within "
        "from_types and to_types: {detail}."
    ),
    "relation_attribute": "Not registered: {field} {detail}.",
    "relation_attributes_max": (
        "Not registered: {detail} attributes is more than "
        "knowledge_relation_attributes_max ({max})."
    ),
    "relation_alias_conflict": (
        "Not registered: {detail} is already a spelling of the relation {other}."
    ),
    "relations_max": (
        "Not registered: the namespace holds {count} relations, the most "
        "knowledge_relations_max ({max}) allows. Retire one, or ask an operator to raise "
        "the limit."
    ),
}


async def require_registry_fleet() -> None:
    """A relation field is stored only once every live replica runs the registry
    migration: an older build's register would write the row without them."""
    await machines.require_fleet(get_client(), relations.RELATION_REGISTRY_MIGRATION)


async def handle_namespace_register_ontology(
    input: NamespaceRegisterOntologyInput,
) -> NamespaceRegisterOntologyOutput:
    from server.auth.context import current_auth

    auth = current_auth()
    actor = auth.subject if auth is not None and auth.subject else ""
    org, ns, relation = input.org, input.namespace, input.kind == "relation_verb"
    sent = input.relation_fields()
    if sent and not relation:
        raise ValidationError(_TEXT["relation_fields_on_kind"], reason="relation_fields_on_kind")
    if sent:
        await require_registry_fleet()
    # Uncached: the conflict and count checks must see what another replica just stored.
    with sequential_reads():
        if relation:
            stored, rows = await asyncio.gather(
                store.read_entry(org, ns, input.kind, input.name),
                store.read_snapshot(org, ns, chars=DESCRIPTION_CHARS),
            )
        else:
            stored, rows = await store.read_entry(org, ns, input.kind, input.name), []
    now = naive_utc_now_seconds()
    # `version` is the second of `updated_at`: a change in the same second still wins.
    updated_at = now if stored is None else max(now, to_naive_utc(stored["updated_at"]) + _SECOND)
    candidate = RelationDef(input.name)
    if relation:
        candidate = _candidate(input, stored, sent)
        _check_definition(candidate, rows, attributes_sent="attributes" in sent)
        _check_count(input, stored, rows)
    row = {
        "org": org,
        "namespace": ns,
        "kind": input.kind,
        "name": input.name,
        "status": input.status,
        "description": input.description,
        "cardinality": input.cardinality if input.kind in ("relation_verb", "attribute") else "",
        "created_by": actor,
        # Carried, so it is when the entry was first registered.
        "created_at": now if stored is None else stored["created_at"],
        "updated_at": updated_at,
        **_columns(candidate),
    }
    await store.insert_entry(row)
    _forget(org, ns)
    seed = relations.seed_entry(input.name) if relation else None
    previous: _OntologyEntry | None = None
    if stored is not None:
        previous = _served(stored)
    elif seed is not None:
        previous = _seed_served(seed)
    return NamespaceRegisterOntologyOutput(
        registered=True,
        org=org,
        namespace=ns,
        kind=input.kind,
        name=input.name,
        status=input.status,
        previous=previous,
        entry=_served(row),
    )


def _candidate(
    input: NamespaceRegisterOntologyInput, stored: Mapping[str, Any] | None, sent: dict[str, Any]
) -> RelationDef:
    """The entry this call stores, under the call's name, status, description and
    cardinality. Without a relation field it keeps the stored ones, so an entry at their
    defaults goes on following the seed. Each one sent replaces its own over the fields
    the list serves for the name: the stored entry's, or the seed's when the namespace
    has none, which this call then copies."""
    kept = RelationDef(input.name)
    if stored is not None:
        parsed = relations.from_row(stored)
        if parsed is None and len(sent) < len(RELATION_FIELDS):
            raise ValidationError(
                _TEXT["relation_unreadable"].format(name=input.name), reason="relation_unreadable"
            )
        kept = parsed or kept
    if sent:
        kept = relations.inherited(kept)
    changed: dict[str, Any] = {}
    for name, value in sent.items():
        if name == "direction":
            value = relations.split_direction(value)
        elif name == "attributes":
            value = tuple(AttributeDef(a.name, a.type, tuple(a.enum), a.required) for a in value)
        elif isinstance(value, list):
            value = tuple(value)
        changed[name] = value
    return replace(
        kept,
        name=input.name,
        status=input.status,
        description=input.description,
        cardinality=input.cardinality,
        **changed,
    )


def _check_definition(
    candidate: RelationDef, rows: list[dict[str, Any]], *, attributes_sent: bool
) -> None:
    """Refuses a definition the registry does not take, checked against the namespace's
    other relations and the seed. An entry this build cannot read keeps the seed entry of
    its name here, so no new spelling takes one of the seed's. The attribute limit holds
    for attributes the call sends, so an entry stored with more before the limit was
    lowered can still be retired."""
    defs, _unreadable = _relation_defs(r for r in rows if r["name"] != candidate.name)
    others = relations.index(defs)
    limit = settings.knowledge_relation_attributes_max if attributes_sent else None
    refused = relations.check_definition(candidate, others, attributes_max=limit)
    if refused is not None:
        text = _TEXT[refused.reason].format(
            field=refused.field,
            detail=refused.detail,
            other=refused.other,
            max=limit,
            rule=relations.NAME_RULE,
        )
        raise ValidationError(text, reason=refused.reason, field=refused.field)


def _check_count(
    input: NamespaceRegisterOntologyInput,
    stored: Mapping[str, Any] | None,
    rows: list[dict[str, Any]],
) -> None:
    """A relation that becomes live past `knowledge_relations_max` is refused; an edit or
    a retire of a live one is not. Memory verbs count, as they share the kind."""
    if input.status == "tombstoned" or (stored is not None and stored["status"] != "tombstoned"):
        return
    limit = settings.knowledge_relations_max
    live = sum(1 for r in rows if r["kind"] == "relation_verb" and r["status"] != "tombstoned")
    if live >= limit:
        raise ValidationError(
            _TEXT["relations_max"].format(count=live, max=limit),
            reason="relations_max",
            count=live,
            limit=limit,
        )


def _columns(rel: RelationDef) -> dict[str, Any]:
    """The stored relation columns of a definition, each list without repeats: the checks
    ran on the lists as sent, so a refusal named the request's path."""
    return {
        "inverse": rel.inverse,
        "direction": relations.direction_text(rel.direction),
        "authority_class": rel.authority_class,
        "from_types": list(dict.fromkeys(rel.from_types)),
        "to_types": list(dict.fromkeys(rel.to_types)),
        "attributes": relations.attributes_json(rel.attributes),
        "aliases": list(dict.fromkeys(rel.aliases)),
    }


def _relation_defs(rows: Iterable[Mapping[str, Any]]) -> tuple[list[RelationDef], list[str]]:
    """The relation verbs among stored rows as definitions, and the names of those this
    build cannot parse, with one warning for the read."""
    defs: list[RelationDef] = []
    unread: list[str] = []
    for r in rows:
        if r["kind"] != "relation_verb":
            continue
        d = relations.from_row(r)
        if d is None:
            unread.append(str(r["name"]))
        else:
            defs.append(d)
    if unread:
        log.warning(
            "%d relation entries cannot be read and are left out, links under them are "
            "refused (first: %s)",
            len(unread),
            unread[0],
        )
    return defs, unread


def _relation_wire(rel: RelationDef) -> dict[str, Any]:
    """The relation fields as an entry serves them, the attributes as objects."""
    return {
        "inverse": rel.inverse,
        "direction": relations.direction_text(rel.direction),
        "authority_class": rel.authority_class,
        "from_types": list(rel.from_types),
        "to_types": list(rel.to_types),
        "attributes": [
            _RelationAttribute(name=a.name, type=a.type, enum=list(a.enum), required=a.required)
            for a in rel.attributes
        ],
        "aliases": list(rel.aliases),
    }


def _served(row: Mapping[str, Any]) -> _OntologyEntry:
    """A stored entry as the list serves it: a relation verb with its relation fields, an
    entry of a seed name with every one at its default taking the seed's."""
    fields: dict[str, Any] = {}
    if row["kind"] == "relation_verb" and (rel := relations.from_row(row)) is not None:
        fields = _relation_wire(relations.inherited(rel))
    return _OntologyEntry(
        kind=str(row["kind"]),
        name=str(row["name"]),
        status=str(row["status"]),
        description=str(row.get("description") or ""),
        cardinality=str(row.get("cardinality") or ""),
        created_by=str(row.get("created_by") or ""),
        updated_at=row["updated_at"],
        **fields,
    )


def _seed_served(rel: RelationDef) -> _OntologyEntry:
    return _OntologyEntry(
        kind="relation_verb",
        name=rel.name,
        status=rel.status,
        description=rel.description,
        cardinality=rel.cardinality,
        created_by="",
        updated_at=_SEED_UPDATED_AT,
        origin="seed",
        **_relation_wire(rel),
    )


async def handle_namespace_list_ontology(
    input: NamespaceListOntologyInput,
) -> NamespaceListOntologyOutput:
    """List the ontology terms (entity and relation kinds) registered for a namespace,
    with the seed relations the namespace does not register itself."""
    seeds = input.origin != "namespace" and input.kind in (None, "relation_verb")
    if input.origin == "seed" and not seeds:
        rows: list[dict[str, Any]] = []
    else:
        kind = "relation_verb" if input.origin == "seed" else input.kind
        rows = await store.read_entries(input.org, input.namespace, kind=kind, status=input.status)
    entries = [] if input.origin == "seed" else [_served(r) for r in rows]
    if seeds:
        registered = {r["name"] for r in rows if r["kind"] == "relation_verb"}
        entries += [_seed_served(d) for d in relations.seed() if d.name not in registered]
    if input.status is not None:
        entries = [e for e in entries if e.status == input.status]
    entries.sort(key=lambda e: (e.kind, e.name))
    return NamespaceListOntologyOutput(
        entries=entries,
        org=input.org,
        namespace=input.namespace,
    )


def register_audit_subject(
    input: NamespaceRegisterOntologyInput, response: dict[str, Any]
) -> dict[str, Any]:
    """Before and after of the entry, never its free text or a writer's name:
    loom.audit_log outlives erasures. The description as its sha256 and length, the
    attributes as their shape and a digest."""
    return {
        "kind": input.kind,
        "name": input.name,
        "before": _audited(response.get("previous")),
        "after": _audited(response.get("entry")),
    }


def _audited(entry: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if entry is None:
        return None
    description = str(entry.get("description") or "")
    attributes = list(entry.get("attributes") or [])
    shape = [
        [a["name"], a["type"], bool(a.get("required")), len(a.get("enum") or [])]
        for a in attributes
    ]
    canonical = relations.attributes_json(
        AttributeDef(a["name"], a["type"], tuple(a.get("enum") or ()), bool(a.get("required")))
        for a in attributes
    )
    return {
        "status": entry.get("status", ""),
        "cardinality": entry.get("cardinality", ""),
        "origin": entry.get("origin", "namespace"),
        "inverse": entry.get("inverse", ""),
        "direction": entry.get("direction", ""),
        "authority_class": entry.get("authority_class", ""),
        "from_types": list(entry.get("from_types") or []),
        "to_types": list(entry.get("to_types") or []),
        "aliases": list(entry.get("aliases") or []),
        "attributes": shape,
        "attributes_sha256": sha256(canonical.encode()).hexdigest(),
        "description_sha256": sha256(description.encode()).hexdigest(),
        "description_chars": len(description),
    }


# The characters of an entity type's description extraction is shown, and the most a
# drafted definition keeps. Not a setting: it bounds the prompt.
DESCRIPTION_CHARS = 160


class OntologyEntry(NamedTuple):
    kind: str
    name: str
    description: str
    cardinality: str


@dataclass(frozen=True, slots=True)
class OntologySnapshot:
    # accepted entries of every kind, the seed left out: what load_ontology answers
    entries: tuple[OntologyEntry, ...]
    # the seed merged under the namespace's relation verbs, pending and retired ones kept
    relations: RelationIndex


# (org, namespace) -> (loaded_at_monotonic, snapshot), kept the TTL read at the put; the
# setting is live, so a reader checks the age too.
_ontology_cache: TtlCache[tuple[str, str], tuple[float, OntologySnapshot]] = TtlCache(
    lambda: settings.namespace_ontology_cardinality_ttl_s,
    # `LOOM_PROCESS_CACHE_ENTRIES` sizes caches by name; renaming this one would drop an
    # operator's configured size.
    name="identity.ontology_cardinality",
    maxsize=50_000,
)
# The registrations this process stored: a snapshot read under way across one is not kept.
# One count for every namespace, so nothing grows per namespace: a registration is rare,
# and a read of another namespace it voids costs that namespace one more read.
_registrations = 0


def _forget(org: str, namespace: str) -> None:
    """Drop the namespace's snapshot after a registration, and keep no read already under
    way: it may hold the rows from before the registration."""
    global _registrations
    _registrations += 1
    _ontology_cache.pop((org, namespace), None)


async def _snapshot(org: str, namespace: str) -> OntologySnapshot:
    """The namespace's entries, cached per process (`namespace_ontology_cardinality_ttl_s`);
    register_ontology drops the entry, and a read under way across it is not kept, so a
    fresh registration reaches the next read. A failed read raises and is not cached, so
    the next call reads again."""
    key = (org, namespace)
    now = time.monotonic()
    hit = _ontology_cache.get(key)
    if hit is not None and now - hit[0] < settings.namespace_ontology_cardinality_ttl_s:
        return hit[1]
    registrations = _registrations
    rows = await store.read_snapshot(org, namespace, chars=DESCRIPTION_CHARS)
    defs, unreadable = _relation_defs(rows)
    snapshot = OntologySnapshot(
        entries=tuple(
            OntologyEntry(
                str(r.get("kind") or ""),
                str(r.get("name") or ""),
                str(r.get("description") or ""),
                str(r.get("cardinality") or ""),
            )
            for r in rows
            if r["status"] == "accepted"
        ),
        relations=relations.index(defs, unreadable=unreadable),
    )
    if _registrations == registrations:
        _ontology_cache.put(key, (now, snapshot), started=now)
    return snapshot


async def load_ontology(org: str, namespace: str) -> tuple[OntologyEntry, ...]:
    """The namespace's accepted ontology entries, by kind and name; empty on a cold
    namespace. Seed relations are not entries: the memory extraction prompt, the triple
    writer and the typed facts reads see only what the namespace registered."""
    return (await _snapshot(org, namespace)).entries


async def load_relations(org: str, namespace: str) -> RelationIndex:
    """The namespace's relation registry: the seed merged under its relation verbs, every
    status kept, so a retired relation still renders stored links."""
    return (await _snapshot(org, namespace)).relations


async def load_namespace_ontology(org: str, namespace: str) -> dict[str, list[str]]:
    """{kind: [accepted names]} for the namespace; empty lists on a cold one. A failed read
    raises, for the warnings check that reports it."""
    out: dict[str, list[str]] = {"entity_type": [], "relation_verb": []}
    for entry in await load_ontology(org, namespace):
        out.setdefault(entry.kind, []).append(entry.name)
    return out


async def load_relation_cardinality(org: str, namespace: str) -> dict[str, str]:
    """{lemma relation: "one" | "many"} declared for the namespace, read by the triple
    writer before its seed list on every write; empty when the read fails, so the writer
    falls through to its seed list, never to a guess."""
    from server.memory.domain.graph_quality import declared_cardinality

    try:
        entries = await load_ontology(org, namespace)
    except Exception:  # noqa: BLE001 — a cardinality read never blocks a write
        return {}
    return declared_cardinality(
        (e.name, e.cardinality) for e in entries if e.kind == "relation_verb" and e.cardinality
    )
