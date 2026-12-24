"""Source link profiles (docs/guides/source-profiles.md): the one loader of a source's
stored profile, its check against the namespace's relation registry and the limits, a
namespace admin's change under the sources lease, the preview of a change over a stable
sample of the source's stored items, read as the caller may read them, and the
profile's reference extractors and facet rules as the derive runs them
(`compiled_extractors`, `extraction_contributor`, `known_numbers`, `compiled_facets`).

A profile is stored under the source's registration namespace, never a mirror, as rows
of the rules table under the source's id, of the kinds `source_profile.RUN_KINDS` names.
A change is a patch: each top-level key sent replaces that part of the stored profile, a
key left out keeps it, so a build never clears a kind its caller did not send, and the
rows and profile-row keys of kinds this build does not run are written back as they
were."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import Counter
from collections.abc import (
    AsyncGenerator,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
    Set,
)
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING, Any, Final

from server.core.caller_regex import compile_caller_regex
from server.core.ch import query_step_tag, sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import PreconditionFailedError, ValidationError
from server.core.ttl_cache import MISS, TtlCache
from server.identity.app.namespace_ontology import load_relations
from server.identity.domain import relations
from server.identity.domain.relations import RelationIndex
from server.knowledge.api.models_sources import (
    PreviewBackfill,
    PreviewFacet,
    PreviewItem,
    PreviewKey,
    PreviewLink,
    PreviewMatch,
    ProfileAnswer,
    ProfilePreview,
)
from server.knowledge.app import copy_freshness, source_publication
from server.knowledge.domain import extraction, facets, hidden_text, reference_rules
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain import sources as domain
from server.knowledge.domain.addresses import (
    PERSON_KIND,
    end_kind,
    is_person_address,
    strip_mirror,
)
from server.knowledge.domain.extraction import (
    KEY_CAPPED,
    KEY_HIDDEN,
    KEY_READ_IN_PART,
    CompiledExtractor,
    ContainerSpec,
)
from server.knowledge.domain.item_keys import KEY_KIND_CHARS_MAX, KEY_TOO_LONG, KeyRun, KeySpan
from server.knowledge.domain.item_links import (
    INVALIDS,
    REFUSALS,
    Contribution,
    DeriveInput,
    ItemRef,
    LinkAssertion,
    LiveRow,
)
from server.knowledge.domain.reference_rules import ReferenceRule
from server.knowledge.domain.source_profile import (
    DefaultExtractor,
    ExtractorSpec,
    SourceProfile,
    StoredProfile,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import documents as documents_store
from server.knowledge.store import item_derive as item_derive_store
from server.knowledge.store import link_audits as link_audit_store
from server.knowledge.store import source_rules
from server.knowledge.store import sources as sources_store
from server.knowledge.store.documents import DocumentRow
from server.memory.app.log_once import LogOnce
from server.memory.app.provenance import writer_actor
from server.memory.app.read_receipts import note_document
from server.observability import audit
from server.observability.metrics import record_extractor_matches
from server.settings import settings

if TYPE_CHECKING:
    from server.knowledge.app.item_links_write import Owned

log = logging.getLogger("loom.knowledge.source_profile")

AUDIT_EVENT: Final = "knowledge.source.profile_changed"
# The refusal of a profile change, on an add or an update, to a caller who is no
# namespace admin.
ADMIN_REASON: Final = "a namespace administrator changes a source's profile"
# not a setting: the readable stored items one preview reads, from twice as many drawn
PREVIEW_ITEMS: Final = 200
# not a setting: the items one read and one plan of a preview take
_PREVIEW_CHUNK: Final = 20
# not a setting: the items a preview answer lists
PREVIEW_LISTED: Final = 50
# not a setting: the links of each side a listed item shows
PREVIEW_LINKS: Final = 20
# not a setting: the matches a listed item shows
PREVIEW_MATCHES_PER_ITEM: Final = 10
# The profile keys a change sends that check its extractors again (`validate_all`).
EXTRACTOR_KEYS: Final = frozenset({"extractors", "container"})
# not a setting: the keys a listed item shows
PREVIEW_KEYS_PER_ITEM: Final = 20
# not a setting: the facet values a listed item shows, added and removed ones first
PREVIEW_FACETS_PER_ITEM: Final = 50
# The placeholder ends a field rule's relation is checked with.
_FROM, _TO = "profile:from", "profile:to"
# Counts that say how a link was stored or a range check or scan went, not that one was
# dropped.
_STORED_AS: Final = frozenset({"signature_stripped", "range_unchecked", extraction.READ_IN_PART})
# The sources, by profile digest, whose extractors this build does not run were logged.
_UNLOADABLE_LOGGED = LogOnce()
# Each profile's compiled facet patterns and path lookups by the digest of the facets
# class, which covers every facet rule; equal profiles share one entry.
_FACET_COMPILED: TtlCache[str, Mapping[str, Any]] = TtlCache(
    3600, name="knowledge.facets.compiled", maxsize=512
)
# The highest number stored under a container prefix, by (org, namespace, prefix,
# container pattern); 0 when none is.
_KNOWN: TtlCache[tuple[str, str, str, str], int] = TtlCache(
    300, name="knowledge.extractors.known", maxsize=4096
)

# Each source's stored profile by (org, registration namespace, name), read once a sync
# pass (`pass_profiles`).
_PASS: ContextVar[dict[tuple[str, str, str], StoredProfile] | None] = ContextVar(
    "source_profiles", default=None
)


@contextlib.contextmanager
def pass_profiles(memo: dict[tuple[str, str, str], StoredProfile]) -> Iterator[None]:
    """The block's profile reads, a sync pass's, keep each source's profile in `memo`: a
    change applied during the pass is read by the next one."""
    token = _PASS.set(memo)
    try:
        yield
    finally:
        _PASS.reset(token)


# ---- reading ----


async def read_profile_rows(
    org: str, namespace: str, names: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """The live profile rows of the kinds this build runs of each source among `names`
    in `namespace`, by source name: one statement per batch of sources
    (`source_rules.profile_rows`)."""
    out: dict[str, list[dict[str, Any]]] = {n: [] for n in names}
    for row in await source_rules.profile_rows(org, namespace, names, profiles.RUN_KINDS):
        out.setdefault(str(row["source_name"]), []).append(row)
    return out


def _own(row: Mapping[str, Any], source_id: str) -> bool:
    """Whether `source_id` wrote `row`. A source's profile is the rows of its own id, as
    its exclusion rules are (`source_rules.decoded`): rows a retired source left under its
    name are no later source's, which starts from the defaults."""
    return str(row.get("source_id") or "") == source_id


def _of(rows: Iterable[Mapping[str, Any]], source_id: str) -> list[Mapping[str, Any]]:
    """The rows one source id wrote (`_own`)."""
    return [r for r in rows if _own(r, source_id)]


def stored_of(rows: Iterable[Mapping[str, Any]], source_id: str) -> StoredProfile:
    """The profile the rows of one source id hold (`_of`), from `read_profile_rows`: the
    defaults at version 0 while it wrote none. Raises `ProfileUnreadable`."""
    return profiles.decode(_of(rows, source_id))


async def _registered(org: str, keys: Sequence[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """The id each (namespace, name) of `keys` is registered under now, active or not:
    one statement."""
    found = await sources_store.source_kinds(org, keys, ())
    return {(ns, name): source_id for ns, name, source_id, _ in found}


async def for_sources(
    org: str,
    keys: Iterable[tuple[str, str]],
    *,
    ids: Mapping[tuple[str, str], str] | None = None,
) -> dict[tuple[str, str], StoredProfile]:
    """The profile of each (registration namespace, source name) of `keys`: the one a
    derive of its items applies and `behind` compares their records with, from the rows
    of the source's own id (`_of`). That id is the one `ids` gives, else the one the name
    is registered under now, read for the keys that hold rows alone. One statement per
    namespace, memoised in the bound sync pass; a key with no rows of its id reads the
    defaults. ProfileUnreadable for a row that does not decode, so nothing is derived
    under it; a failed read raises as the store raised it, so a retry may pass."""
    memo = _PASS.get()
    found: dict[tuple[str, str], StoredProfile] = {}
    missing: dict[str, list[str]] = {}
    for ns, name in sorted(set(keys)):
        if memo is not None and (org, ns, name) in memo:
            found[(ns, name)] = memo[(org, ns, name)]
        else:
            missing.setdefault(ns, []).append(name)
    if not missing:
        return found
    held: dict[tuple[str, str], list[dict[str, Any]]] = {}
    owners = dict(ids or {})
    with query_step_tag("knowledge.source.profile"):
        for ns, names in missing.items():
            by_name = await read_profile_rows(org, ns, names)
            held.update({(ns, name): by_name[name] for name in names})
        if unknown := [k for k, rows in held.items() if rows and k not in owners]:
            owners.update(await _registered(org, unknown))
    for k, rows in held.items():
        found[k] = profiles.decode(_of(rows, owners.get(k, "")))
        if memo is not None:
            memo[(org, *k)] = found[k]
    return found


async def read(src: KnowledgeSource) -> StoredProfile:
    """The source's profile (`for_sources`), the defaults at version 0 while none is
    stored."""
    key = (src.namespace, src.name)
    return (await for_sources(src.org, [key], ids={key: src.source_id}))[key]


async def read_org(org: str, sources: Sequence[KnowledgeSource]) -> dict[str, StoredProfile]:
    """The profile `read` answers for each of `sources`, sources of one org across its
    namespaces, by source id: from the rows of its own id, in one statement for them all
    (`source_rules.org_profile_rows`), never one a source. A source whose rows this build
    cannot decode is left out, and counted in one log line; a failed read raises as the
    store raised it."""
    pairs = sorted({(s.namespace, s.name) for s in sources})
    if not pairs:
        return {}
    with query_step_tag("knowledge.source.profile"):
        rows = await source_rules.org_profile_rows(org, pairs, profiles.RUN_KINDS)
    held: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in rows:
        held.setdefault((str(r["namespace"]), str(r["source_name"])), []).append(r)
    out: dict[str, StoredProfile] = {}
    unreadable = 0
    for s in sources:
        try:
            out[s.source_id] = stored_of(held.get((s.namespace, s.name), []), s.source_id)
        except profiles.ProfileUnreadable:
            unreadable += 1
    if unreadable:
        log.warning("source profiles in %s unreadable: %d sources", org, unreadable)
    return out


async def for_item(
    org: str, namespace: str, source_uri: str, tags: Sequence[str]
) -> tuple[ItemRef, StoredProfile] | None:
    """The owner reference and the profile a derive of a sync's item at `source_uri`
    with `tags` in `namespace` reads (`item_links_write.item_source`, then
    `for_sources`), so the write path keys its chunks under the profile the derive and a
    stored-keys check read; None for an item no source profile governs. Raises as
    `for_sources` does."""
    # Imported here: the link writer imports this module.
    from server.knowledge.app import item_links_write

    found = await item_links_write.item_source(org, namespace, source_uri, tags)
    if found is None:
        return None
    item, source, sid = found
    stored = await for_sources(org, [source], ids={source: sid} if sid else None)
    return item, stored[source]


async def _stored(src: KnowledgeSource) -> tuple[list[dict[str, Any]], StoredProfile]:
    """The live profile rows of the source's name, read in order with the caller's last
    write, and the profile its own id's rows hold (`_of`): what a change is merged over.
    A row of its id that does not decode refuses the change (409 `profile_unreadable`,
    naming the row): a later release wrote it, and a change merged over the defaults
    would drop what it holds."""
    with sequential_reads():
        rows = (await read_profile_rows(src.org, src.namespace, [src.name]))[src.name]
    try:
        return rows, profiles.decode(_of(rows, src.source_id))
    except profiles.ProfileUnreadable as e:
        raise unreadable_refusal(e) from e


def unreadable_refusal(e: profiles.ProfileUnreadable) -> PreconditionFailedError:
    """The 409 `profile_unreadable`, naming the row, of a change to a source whose stored
    profile row this build cannot decode: a later release wrote it, and only a server of
    that release reads it."""
    return PreconditionFailedError(
        f"this server cannot read the stored profile row {e.row}; change the source "
        "from a server of the release that wrote it",
        reason="profile_unreadable",
        row=e.row,
    )


# ---- checking ----


def _refused(i: int, name: str, reason: str, text: str) -> ValidationError:
    where = f"profile.links[{i}].{name}"
    return ValidationError(f"{where}: {text}", reason=reason, field=where)


def _ends(to: str, entity_kind: str | None, reverse: bool) -> tuple[str, str]:
    """The endpoint tokens of a field rule's links: the item, and what its values name."""
    target = {"entity": f"entity:{entity_kind}", "person": "entity:person"}.get(to, "item")
    return (target, "item") if reverse else ("item", target)


def _names_people(rule: profiles.LinkFieldRule) -> str | None:
    """The field by which a rule whose `to` is not `person` names people anyway: an
    entity kind of `person`, or a template that is a person's address."""
    if rule.to == "entity":
        return "entity_kind" if rule.entity_kind == PERSON_KIND else None
    if rule.to == "address" and is_person_address(rule.template):
        return "template"
    return None


def validate(p: SourceProfile, index: RelationIndex) -> None:
    """Refuse a field rule this build would not write links by: a reserved id, a person
    rule while `person_edges` is off, an entity kind without `to` entity (or the
    reverse), a rule that names people without `to` person, a template without
    `{value}` exactly once (a person rule takes none), a relation the registry does not
    hold, has retired, or whose ends do not fit, and a constant attribute the relation
    does not type. Each a ValidationError with its reason and the field at fault."""
    for i, rule in enumerate(p.links):
        if rule.id in profiles.RESERVED_RULE_IDS:
            raise _refused(i, "id", "rule_id_reserved", f"{rule.id} names links stated in text")
        if rule.to == "person" and not p.person_edges:
            raise _refused(
                i, "to", "person_edges_off", "a rule naming people needs person_edges on"
            )
        if (rule.entity_kind is None) == (rule.to == "entity"):
            raise _refused(
                i, "entity_kind", "profile_endpoint_type", "entity_kind is set with to entity alone"
            )
        # One spelling names people, so person_edges governs every person edge.
        if where := _names_people(rule):
            raise _refused(
                i, where, "profile_endpoint_type", "a rule naming people takes to person"
            )
        if rule.to == "person" and rule.template != "{value}":
            raise _refused(
                i, "template", "profile_template", "a rule naming people takes no template"
            )
        if rule.template.count("{value}") != 1:
            raise _refused(i, "template", "profile_template", "holds {value} exactly once")
        from_end, to_end = _ends(rule.to, rule.entity_kind, rule.reverse)
        n = relations.normalise(index, rule.relation, from_end, to_end, _FROM, _TO)
        if isinstance(n, relations.Refusal):
            if n.reason == "relation_unknown":
                raise _refused(
                    i, "relation", n.reason, relations.unknown_text(rule.relation, index)
                )
            if n.reason == "relation_retired":
                raise _refused(i, "relation", n.reason, f"relation {n.detail} is retired")
            raise _refused(
                i,
                "to",
                "profile_endpoint_type",
                f"relation {rule.relation} takes no {n.detail} end",
            )
        attrs = relations.check_attributes(n.definition, rule.attributes)
        if isinstance(attrs, relations.Refusal):
            raise _refused(
                i,
                "attributes",
                "profile_attribute",
                f"{attrs.reason}: {attrs.field} {attrs.detail}",
            )


async def validate_all(
    org: str,
    namespace: str,
    p: SourceProfile,
    sent: Set[str] | None = None,
    *,
    unread: Collection[str] = (),
) -> None:
    """The one check of a merged profile, which an apply, a preview and an add run: its
    field rules, then its extractors and container rule, then its facet rules beside the
    stored ones of a kind this build does not read (`unread`, by rule id). `sent` holds
    the keys a change sends (None on an add, which sends them all): the extractors' own
    checks run only for a change that sends one of EXTRACTOR_KEYS
    (`validate_extractors`)."""
    if p.links:
        validate(p, await load_relations(org, namespace))
    own = sent is None or not sent.isdisjoint(EXTRACTOR_KEYS)
    await validate_extractors(org, namespace, p, own=own)
    validate_facets(p, unread=unread)


def _facet_refused(where: str, reason: str, text: str) -> ValidationError:
    return ValidationError(f"{where}: {text}", reason=reason, field=where)


def validate_facets(p: SourceProfile, *, unread: Collection[str] = ()) -> None:
    """Refuse a profile's facet rules this build would not run as written, or that would
    overwrite the stored rules of a kind it does not read (`unread`, by rule id, which an
    apply keeps): more than `knowledge_facet_rules_per_source_max` of them with the
    unread ones (`facet_rules_max`), the id of an unread one (`facet_id_unread`), an enum
    without its values (`facet_enum_values`), a derived rule whose input no rule before it
    sets, or whose duration does not read two datetime fields (`facet_derived_input`), a
    pattern RE2 refuses (`facet_pattern`), and a field two rules set with two types
    (`facet_field_type`). Each a ValidationError with its reason and the field at
    fault."""
    rules = p.facets
    if (held := len(rules) + len(unread)) > (cap := settings.knowledge_facet_rules_per_source_max):
        beside = f" ({len(unread)} stored of a kind this build does not read)" if unread else ""
        raise ValidationError(
            f"the profile holds {held} facet rules{beside}, more than the {cap} one source "
            "may hold (knowledge_facet_rules_per_source_max)",
            reason="facet_rules_max",
            field="profile.facets",
            limit=cap,
        )
    types: dict[str, str] = {}
    set_before: dict[str, str] = {}  # field -> type, of the non-derived rules so far
    for i, r in enumerate(rules):
        where = f"profile.facets[{i}]"
        if r.id in unread:
            raise _facet_refused(
                f"{where}.id",
                "facet_id_unread",
                f'facets[{i}].id "{r.id}" names a stored rule of a kind this build does not '
                "read; give the rule another id",
            )
        if r.type == "enum" and not r.values:
            raise _facet_refused(
                where, "facet_enum_values", f"facets[{i}] is an enum; list its values"
            )
        if (was := types.setdefault(r.field, r.type)) != r.type:
            raise _facet_refused(
                f"{where}.type",
                "facet_field_type",
                f'facet field "{r.field}" is declared as {was} and {r.type}',
            )
        rule = r.rule
        if isinstance(rule, facets.DerivedRule):
            for f in rule.inputs:
                if f not in set_before:
                    raise _facet_refused(
                        f"{where}.rule.inputs",
                        "facet_derived_input",
                        f'facets[{i}].rule.inputs names "{f}", which no facet rule before it sets',
                    )
            if rule.op == "duration" and (
                len(rule.inputs) != 2 or any(set_before[f] != "datetime" for f in rule.inputs)
            ):
                raise _facet_refused(
                    f"{where}.rule.inputs",
                    "facet_derived_input",
                    f"facets[{i}]: a duration takes two datetime fields, start then end",
                )
        else:
            set_before.setdefault(r.field, r.type)
        if (pattern := facets.patterned(r)) is not None:
            try:
                compile_caller_regex(pattern)
            except ValidationError as e:
                raise _facet_refused(f"{where}.rule.pattern", "facet_pattern", e.message) from None


def _extractor_refused(
    where: str, rule_id: str, text: str, reason: str, **extra: Any
) -> ValidationError:
    return ValidationError(
        f"extractor {rule_id!r}: {text}", reason=reason, field=where, extractor=rule_id, **extra
    )


async def validate_extractors(
    org: str, namespace: str, p: SourceProfile, *, own: bool = True
) -> None:
    """Refuse `p` unless each extractor it runs passes: an id no other entry takes
    (`extractor_duplicate`), a default Loom ships (`extractor_default_unknown` names the
    ids it does), at most `knowledge_extractors_per_source_max` of them
    (`extractors_max`), an id no field rule takes, since a trust entry's `rule` names one
    origin (`rule_id_shared`, and `rule_id_reserved` for the stated links' id), a rule and
    container rule that compile (`reference_rules.compile`'s and `container_of`'s
    refusals), each key output's kind at most 32 characters (`profile_key_kind`) and
    naming no kind a source row carries, a name a key kind may not take
    (`profile_key_kind_reserved`),
    no output naming people while `person_edges` is off (`person_edges_off`), and each
    other output's relation registered and active with ends that fit
    (`relation_unknown`, `relation_retired`, `profile_endpoint_type`). Each a
    ValidationError with its reason, the extractor and the field at fault. Without
    `own`, for a change that leaves the stored extractors and container as they are,
    only the checks its other keys can fail run: the ids the field rules take and the
    people the outputs name. A stored extractor passed when it was stored; checked again,
    a rule a later build admits or a count past a lowered limit would refuse a change
    that does not touch it."""
    shipped = reference_rules.default_rules()
    at = _positions(p.extractors, {r.id for r in shipped}, own=own)
    specs = profiles.extractor_specs(p.extractors, shipped)
    fields = {r.id for r in p.links}
    for s in specs:
        _check_ids_and_people(s.rule, at[s.rule.id], fields, person_edges=p.person_edges)
    if not own:
        return
    if len(specs) > (cap := settings.knowledge_extractors_per_source_max):
        raise ValidationError(
            f"profile.extractors: the profile runs {len(specs)} extractors; the most is {cap}",
            reason="extractors_max",
            field="profile.extractors",
            limit=cap,
        )
    # Compiled in a worker thread, as a derive compiles them: a rule or container rule the
    # compile caches do not hold costs milliseconds each, which the event loop never pays.
    container = (
        await asyncio.to_thread(extraction.container_of, p.container.pattern, p.container.prefix)
        if p.container is not None
        else extraction.NO_CONTAINER
    )
    if specs:
        index = await load_relations(org, namespace)
        await asyncio.to_thread(_check_rules, specs, at, container.fields, index)


def _positions(
    entries: Sequence[DefaultExtractor | ReferenceRule], known: Set[str], *, own: bool
) -> dict[str, int]:
    """Each extractor id's position in the profile, its first. With `own`, an id taken
    again is refused at the second (`extractor_duplicate`), and so is a default Loom
    does not ship (`extractor_default_unknown`)."""
    at: dict[str, int] = {}
    for i, e in enumerate(entries):
        rule_id = profiles.entry_id(e)
        first = at.setdefault(rule_id, i)
        if own and first != i:
            raise _extractor_refused(
                f"profile.extractors[{i}]",
                rule_id,
                f"profile.extractors[{first}] has this id; each extractor takes its own",
                "extractor_duplicate",
            )
        if own and isinstance(e, DefaultExtractor) and e.default not in known:
            raise _extractor_refused(
                f"profile.extractors[{i}].default",
                e.default,
                f"Loom ships no such reference rule; it ships {', '.join(sorted(known))}",
                "extractor_default_unknown",
            )
    return at


def _check_ids_and_people(
    rule: ReferenceRule, i: int, fields: Set[str], *, person_edges: bool
) -> None:
    """Refuse the extractor at `profile.extractors[i]` for an id a field rule of `fields`
    or the stated links take, and, while `person_edges` is off, for an output that names
    people."""
    where = f"profile.extractors[{i}]"
    if rule.id in fields or rule.id in profiles.RESERVED_RULE_IDS:
        shared = rule.id in fields
        raise _extractor_refused(
            where,
            rule.id,
            "a field rule has this id, and a trust entry's rule names one origin"
            if shared
            else f"{rule.id} names links stated in text",
            "rule_id_shared" if shared else "rule_id_reserved",
        )
    if person_edges:
        return
    for j, o in enumerate(rule.output):
        # One spelling names people, so person_edges governs every person edge.
        if (o.type == "mention" and o.entity_kind == PERSON_KIND) or (
            o.type == "link" and is_person_address(rule.address.template)
        ):
            raise _extractor_refused(
                f"{where}.output[{j}]",
                rule.id,
                "an extractor naming people needs person_edges on",
                "person_edges_off",
            )


def _check_rules(
    specs: Sequence[ExtractorSpec],
    at: Mapping[str, int],
    context: frozenset[str],
    index: RelationIndex,
) -> None:
    """`_check_rule` over `specs` in profile order: the first refusal is raised."""
    for s in specs:
        _check_rule(s, at[s.rule.id], context, index)


def _check_rule(s: ExtractorSpec, i: int, context: frozenset[str], index: RelationIndex) -> None:
    """Refuse the extractor at `profile.extractors[i]` for a rule that does not compile
    with the container fields `context`, its `field` the refused part's path, a key
    output whose kind is not a key kind (`_check_key_kind`), and any other output whose
    relation the registry does not hold, has retired, or whose ends do not fit."""
    rule, where = s.rule, f"profile.extractors[{i}]"
    try:
        reference_rules.compiled_json(s.rule_json, context)
    except ValidationError as e:
        extra = dict(e.extra)
        path = extra.pop("path", "")
        raise ValidationError(
            e.message,
            **{**extra, "field": f"{where}.{path}" if path else where, "extractor": rule.id},
        ) from None
    for j, o in enumerate(rule.output):
        out = f"{where}.output[{j}]"
        if o.type == "key":
            _check_key_kind(f"{out}.kind", rule.id, o.kind)
            continue
        # each end typed as the derive types the address it writes; a mention's
        # relation is `mentions`, decided by its entity kind
        name, to, part = (
            (o.relation, end_kind(rule.address.template), "relation")
            if o.type == "link"
            else (extraction.MENTION_RELATION, f"entity:{o.entity_kind}", "entity_kind")
        )
        n = relations.normalise(index, name, "item", to, _FROM, _TO)
        if not isinstance(n, relations.Refusal):
            continue
        if n.reason == "relation_unknown":
            text, reason = relations.unknown_text(name, index), n.reason
        elif n.reason == "relation_retired":
            text, reason = f"relation {n.detail} is retired in this namespace", n.reason
        else:
            text, reason = f"relation {name} takes no {n.detail} end", "profile_endpoint_type"
        raise _extractor_refused(f"{out}.{part}", rule.id, text, reason, relation=name)


async def check_versions(
    src: KnowledgeSource, before: SourceProfile, after: SourceProfile
) -> list[tuple[str, int]]:
    """Refuse a change of `before`, the source's stored profile, to `after` that gives an
    extractor's id and version to another rule (`extraction.reused_version`): the
    version's links and audit labels would be read as the other rule's. 422
    `extractor_version_reused`, naming the extractor, and for an inline rule the highest
    version it holds. The versions holding audit rows are read only for an inline rule at
    a version `before` does not run. The inline versions the change stops running, whose
    audit rows an apply retires (`extraction.stopped_inline`)."""
    shipped = reference_rules.default_rules()
    was = profiles.extractor_specs(before.extractors, shipped)
    now = profiles.extractor_specs(after.extractors, shipped)
    ran = {(s.rule.id, s.rule.version) for s in was}
    new = [
        s.rule.id
        for s in now
        if s.origin == "deployment" and (s.rule.id, s.rule.version) not in ran
    ]
    audited = await link_audit_store.audited_versions(src.org, src.namespace, src.name, new)
    if (spec := extraction.reused_version(was, now, audited)) is None:
        return extraction.stopped_inline(was, now)
    rule = spec.rule
    at = next(i for i, e in enumerate(after.extractors) if profiles.entry_id(e) == rule.id)
    where = f"profile.extractors[{at}]"
    if spec.origin == "deployment":
        held = max(v for rule_id, v in ran | audited if rule_id == rule.id)
        where += ".version"
        fix = f"give the changed rule a version above {held}, or another id"
    else:
        # A shipped rule's version is not the profile's to change.
        fix = (
            "apply the profile without the inline rule first, which retires its audit "
            "labels, then add the shipped one"
        )
    raise _extractor_refused(
        where,
        rule.id,
        f"version {rule.version} names another rule of this id, whose links and audit labels "
        f"it keeps; {fix}",
        "extractor_version_reused",
    )


def _check_key_kind(where: str, rule_id: str, kind: str) -> None:
    """Refuse a key output's kind that is longer than a key kind, or that names a kind a
    source row carries (`sources.ROW_KINDS`, the worker kind among them), which a search's
    `kinds` would read as that source kind; the profile's schema checks its characters."""
    if len(kind) > KEY_KIND_CHARS_MAX:
        raise _extractor_refused(
            where,
            rule_id,
            f'kind "{kind}" is not a key kind: at most {KEY_KIND_CHARS_MAX} characters',
            "profile_key_kind",
        )
    if kind in domain.ROW_KINDS:
        raise _extractor_refused(
            where,
            rule_id,
            f'kind "{kind}" names a source kind, a name a key kind may not take: choose '
            "another key kind",
            "profile_key_kind_reserved",
        )


# ---- extracting ----


def container_spec(p: SourceProfile) -> ContainerSpec:
    """The profile's container rule, compiled; none without one, and for a stored rule
    this build refuses, whose extractors then resolve no bare reference."""
    if p.container is None:
        return extraction.NO_CONTAINER
    try:
        return extraction.container_of(p.container.pattern, p.container.prefix)
    except ValidationError:
        return extraction.NO_CONTAINER


@dataclass(frozen=True, slots=True)
class Loaded:
    """A profile's extractors as this build runs them: the compiled ones in profile
    order, the origin and id of each one it names that this build does not run (a
    default it does not ship, a rule it cannot compile), and its container rule."""

    compiled: tuple[CompiledExtractor, ...] = ()
    unloaded: tuple[tuple[profiles.ExtractorOrigin, str], ...] = ()
    container: ContainerSpec = extraction.NO_CONTAINER

    @property
    def unloaded_ids(self) -> tuple[str, ...]:
        return tuple(rule_id for _, rule_id in self.unloaded)


NOT_LOADED: Final = Loaded()


def compiled_extractors(p: SourceProfile, *, keys: bool = False) -> Loaded:
    """The effective extractors of `p` and its container rule compiled, and the defaults
    it names that this build does not ship; with `keys`, of the extractors only those
    with a key output, which a write keys its chunks by (`key_outputs.keyed`). Each rule
    comes from `reference_rules.compiled_json`, the one cache of compiled rules, so its
    bound holds every rule a replica keeps compiled: nothing here outlives the derive or
    preview that asked, and a profile shares each rule with every other that runs it,
    whatever their trust policies. A rule that cache no longer holds compiles again, so
    the derive, the preview and a write call this in a worker thread (both caches are
    thread-safe) and pass the result to the matcher (`DeriveInput.extractors`,
    `.container`). A stored rule this build cannot compile (a later build's, or one an
    older check let through) and a default it does not ship are left `unloaded`."""
    if not p.extractors:
        return NOT_LOADED
    shipped = reference_rules.default_rules()
    known = {r.id for r in shipped}
    unloaded: list[tuple[profiles.ExtractorOrigin, str]] = [
        ("default", e.default)
        for e in p.extractors
        if isinstance(e, DefaultExtractor) and e.default not in known
    ]
    container = container_spec(p)
    compiled: list[CompiledExtractor] = []
    for spec in profiles.extractor_specs(p.extractors, shipped):
        if keys and not spec.emits_keys:
            continue
        try:
            rule = reference_rules.compiled_json(spec.rule_json, container.fields)
        except ValidationError:
            unloaded.append((spec.origin, spec.rule.id))
            continue
        compiled.append(CompiledExtractor(spec, rule))
    return Loaded(tuple(compiled), tuple(unloaded), container)


async def source_extractors(
    p: SourceProfile, digest: str, *, org: str, namespace: str, name: str
) -> Loaded:
    """The extractors a derive of source `name`, registered in `namespace`, runs, compiled
    in a worker thread (`compiled_extractors`). Each one it names but does not run is
    counted `extractor_unloadable` at each derive, and logged once per `digest`, the
    profile's `extractors` class digest, with the org and source, by rule id and never
    its text: both on the event loop."""
    if not p.extractors:
        return NOT_LOADED
    loaded = await asyncio.to_thread(compiled_extractors, p)
    if loaded.unloaded:
        record_extractor_matches(Counter((o, "extractor_unloadable") for o, _ in loaded.unloaded))
        if _UNLOADABLE_LOGGED.first((org, namespace, name, digest, loaded.unloaded)):
            log.warning(
                "source profile extractors not loaded: org=%s source=%s/%s digest=%s rules=%s",
                org,
                namespace,
                name,
                digest,
                ",".join(loaded.unloaded_ids),
            )
    return loaded


def compiled_facets(stored: StoredProfile, *, source: str = "") -> Mapping[str, Any]:
    """Each facet rule's pattern compiled and each path map's lookup built
    (`facets.path_lookup`), by rule id, cached by the digest of the facets class. Read on
    the event loop and passed to the derive (`DeriveInput.facet_compiled`): the cache is
    not thread-safe. A stored pattern this build cannot compile is left out, and the
    rule's values are counted `pattern_unloadable` on each item; logged once per digest,
    by rule id and never the pattern."""
    p = stored.profile
    if not p.facets:  # before the digest, which dumps the whole profile
        return {}
    digest = profiles.class_digests(p, (profiles.FACETS_CLASS,))[profiles.FACETS_CLASS]
    if (hit := _FACET_COMPILED.get(digest)) is not None:
        return hit
    out: dict[str, Any] = {}
    skipped: list[str] = []
    for r in p.facets:
        if isinstance(r.rule, facets.PathMapRule):
            out[r.id] = facets.path_lookup(r.rule)
        elif (pattern := facets.patterned(r)) is not None:
            try:
                out[r.id] = compile_caller_regex(pattern)
            except ValidationError:
                skipped.append(r.id)
    if skipped:
        log.warning(
            "source profile facet patterns not loaded: source=%s digest=%s rules=%s",
            source,
            digest,
            ",".join(skipped),
        )
    _FACET_COMPILED.put(digest, out)
    return out


def extraction_contributor(inp: DeriveInput) -> Contribution:
    """The `extractors` contributor: the links and mentions the profile's extractors
    assert of one item, and every version of the ones it does not run held. It reads the
    compiled extractors, container rule and known numbers its input carries and no
    cache, so it may run in a worker thread; nothing while `link_edges` is off."""
    p = inp.profile.profile
    if not p.link_edges or not (inp.extractors or inp.unloaded):
        return Contribution()
    facts = extraction.item_facts(inp, inp.container or extraction.NO_CONTAINER)
    return extraction.contribute(
        inp,
        facts,
        inp.extractors,
        p.trust,
        limit=settings.knowledge_extractor_matches_per_item_max,
        notes=inp.notes,
        unloaded=inp.unloaded,
    )


async def known_numbers(
    org: str,
    namespace: str,
    profile: SourceProfile,
    loaded: Loaded,
    owners: Sequence[str],
) -> dict[str, int]:
    """The highest number stored under each container prefix of `owners` (their
    canonical addresses), read once per prefix (`documents_store.highest_number`) and
    cached 300 s; {} without a container rule that reads a number, or without an
    extractor of `loaded` that checks a range: the profile's compiled extractors the
    caller runs, the derive's link and mention extractors or the write path's key
    extractors. A prefix whose read fails is left out, so the range check abstains on
    its items (`range_unchecked`); logged once a call, with why."""
    rule, container = profile.container, loaded.container
    if rule is None or not any(c.compiled.ranged for c in loaded.compiled):
        return {}
    if not container.number_group:
        return {}
    pattern = rule.pattern
    prefixes = {container.prefix_of(values) for values, _ in map(container.read, owners) if values}
    out: dict[str, int] = {}
    failed: Counter[str] = Counter()
    with query_step_tag("knowledge.links.known_numbers"):
        for prefix in sorted(prefixes - {""}):
            key = (org, namespace, prefix, pattern)
            n = _KNOWN.get(key, MISS)
            if n is MISS:
                try:
                    n = (
                        await documents_store.highest_number(
                            org, namespace, prefix, pattern, container.number_group
                        )
                        or 0
                    )
                except Exception as e:  # noqa: BLE001 — an unread number leaves its range check abstaining
                    failed[type(e).__name__] += 1
                    continue
                _KNOWN.put(key, n)
            if n:
                out[prefix] = n
    if failed:
        log.warning(
            "highest known numbers in %s/%s unread for %d prefixes: %s",
            org,
            namespace,
            failed.total(),
            ",".join(sorted(failed)),
        )
    return out


# ---- changing ----


async def require_open() -> None:
    """Profile rows are link writes: refused until every live replica runs the link
    writers (503 `rollout_incomplete`)."""
    # Imported here: the link writer imports this module.
    from server.knowledge.app import item_links_write

    if not await item_links_write.links_open():
        raise item_links_write.not_ready()


async def apply(src: KnowledgeSource, sent: SourceProfile) -> ProfileAnswer:
    """Store `sent` merged over the source's profile, for a namespace admin, once every
    live replica runs the link writers: under the sources lease, the source read again
    (a removed one is not found, one added again under its name is refused), the audit
    row first (each rule's kind, id, version, hash and length before and after; never a
    rule's text), then the rows of the kinds this build runs at one version, the trust
    rows dropped from the policy and the rows another source of the name left written
    removed (`_rows`), after the audit samples and labels of each inline extractor version
    the profile stops running are retired, and this replica's declared key kinds of the
    org dropped (`key_outputs.forget_declared`). A merged profile equal to the stored one
    writes nothing, and a stored row this build cannot read refuses it (`_stored`), as does
    an extractor version given to another rule (`check_versions`). Each item takes it when
    it is derived again: at its next write, or at a sync turn that compares its stored copy
    (`item_links_write.behind`)."""
    # Imported here: the sources handlers and the key outputs module import this module.
    from server.knowledge.app import key_outputs
    from server.knowledge.app import sources as source_ops

    await source_ops.require_source_admin(src.org, src.namespace, ADMIN_REASON)
    await require_open()
    async with source_ops.sources_lease(src.org, src.namespace):
        # A source removed while this waited for the lease has its profile rows dropped:
        # none is written back for it, or for a later source of its name.
        src = await source_ops.fresh_under_lease(src, "knowledge.source.update")
        with query_step_tag("knowledge.source.profile"):
            rows, before = await _stored(src)
            p = profiles.merge(before.profile, sent)
            await validate_all(
                src.org,
                src.namespace,
                p,
                sent.model_fields_set,
                unread=before.unread_facet_rules(),
            )
            stopped = await check_versions(src, before.profile, p)
            digest = profiles.digest(p)
            if digest == profiles.digest(before.profile):
                return ProfileAnswer(profile_version=before.version, digest=digest, changed=False)
            version = before.version + 1
            actor = writer_actor()
            await audit.emit_strict(
                AUDIT_EVENT,
                org=src.org,
                namespace=src.namespace,
                actor=actor,
                subject={
                    "source": src.name,
                    "profile_version": version,
                    "before": profiles.audit_summary(before.profile),
                    "after": profiles.audit_summary(p),
                },
            )
            # Before the profile rows, whose retry would change nothing and retire nothing:
            # an apply that fails between the two leaves the version running with no
            # label, which serves leads.
            await link_audit_store.retire_versions(src.org, src.namespace, src.name, stopped)
            row_version = await source_rules.rules_next_version(src.org, src.namespace, src.name)
            await source_rules.insert(_rows(src, rows, p, version, before, actor, row_version))
            # And after them: a label written since the first retirement was checked
            # against the profile these rows replace, and is retired here; a later one
            # finds them when it checks (`link_audits._holds_labels`).
            await link_audit_store.retire_versions(src.org, src.namespace, src.name, stopped)
    key_outputs.forget_declared(src.org)
    log.info(
        "source profile applied: source=%s version=%d digest=%s",
        src.source_id,
        version,
        digest[:16],
    )
    return ProfileAnswer(profile_version=version, digest=digest, changed=True)


def _rows(
    src: KnowledgeSource,
    stored: Sequence[Mapping[str, Any]],
    p: SourceProfile,
    version: int,
    before: StoredProfile,
    actor: str,
    row_version: int,
) -> list[dict[str, Any]]:
    """The rows of `p` at `version`, each keeping who first wrote it, then a removed row
    for each stored row they leave: a trust entry, extractor or facet rule the profile no
    longer holds, and any row another source of the name left (`_own`). A facet rule of
    a kind this build does not read stays as stored, moved only to keep its place among
    the rules this build reads (`source_profile.encode`)."""
    now = utc_now()
    first = {str(r["rule_id"]): r for r in _of(stored, src.source_id)}
    encoded = profiles.encode(p, version, extra=before.extra, stored=before)
    out = []
    for kind, rule_id, value in encoded:
        was = first.get(rule_id, {})
        out.append(
            source_rules.profile_row(
                src,
                kind,
                rule_id,
                value,
                created_by=str(was.get("created_by") or actor),
                created_at=was.get("created_at") or now,
                version=row_version,
            )
        )
    # a facet rule of a kind this build does not read is a later build's, never removed
    written = {rule_id for _, rule_id, _ in encoded} | set(before.unread_facets)
    out += [
        source_rules.removed_from_read(src, r, actor=actor, version=row_version)
        for r in stored
        if str(r["rule_id"]) not in written
        and (r.get("kind") in profiles.ENTRY_KINDS or not _own(r, src.source_id))
    ]
    return out


# ---- previewing ----


async def preview(src: KnowledgeSource, sent: SourceProfile) -> ProfilePreview:
    """What storing `sent` merged over the source's profile would do, with nothing
    written: the rule ids it adds, removes and changes, and the links it would add,
    rewrite (a new authority, trust entry or attributes) and remove on up to
    PREVIEW_ITEMS stored items the caller may read, drawn in a stable order from twice as
    many (`sample_source_uris`), with each item's extractor matches, their spans and a
    little context either side, the keys a write under the change would give its chunks,
    by the write path's matcher (`key_outputs.key_spans`), and the facet values it would
    add, remove and keep, with the values its facet rules drop. All of it is planned over
    the text a read serves (`_as_served`), spans being offsets into that text: a passage
    a read leaves out gives no match, link, key, facet value or count. The write derives
    links over the stored text, so for an item with such a passage the preview may list
    fewer links than the write adds, and list as removed a stored link only the passage
    states, which the write keeps; and a match across the place a passage was cut can
    show a link, key or facet value the write does not give. An item the caller may not
    read is neither listed nor counted, nor read by a range check, and a stored row this
    build cannot read refuses the preview (`_stored`), as does an extractor version given
    to another rule (`check_versions`). Each listed item is noted at the revision read
    (`note_document`), for the receipts of the update op's dry run. A deployment's rules
    read at most `extraction.DEPLOYMENT_SCAN_CHARS` of each item, which bounds the
    preview's scans. The update op's gate admits a writer of the namespace: a writer
    previews what an admin applies."""
    # Imported here: the link writer and the key outputs module import this module.
    from server.knowledge.app import item_links_write, key_outputs

    with query_step_tag("knowledge.source.profile"):
        _, before = await _stored(src)
        candidate = profiles.merge(before.profile, sent)
        await validate_all(
            src.org,
            src.namespace,
            candidate,
            sent.model_fields_set,
            unread=before.unread_facet_rules(),
        )
        await check_versions(src, before.profile, candidate)
        rules = profiles.rule_changes(before.profile, candidate)
        stored = StoredProfile(candidate, before.version + 1, unread_facets=before.unread_facets)
        # Compiled in a worker thread, as the derive compiles them, while `link_edges` is
        # on or an extractor has a key output, which keys a write either way. A stored
        # extractor this build does not run, left as it is by the change, holds its links
        # as the derive does.
        specs = profiles.extractor_specs(candidate.extractors, reference_rules.default_rules())
        loaded = (
            await asyncio.to_thread(compiled_extractors, candidate)
            if (candidate.link_edges and candidate.extractors) or any(s.emits_keys for s in specs)
            else NOT_LOADED
        )
        extractors = loaded.compiled
        linking = candidate.link_edges and any(e.asserts for e in extractors)
        keying = any(e.emits_keys for e in extractors)
        faceting = bool(candidate.facets or before.profile.facets)
        sample = _Sample(extracting=linking, keying=keying, faceting=faceting)
        namespace = await item_links_write.home_of(src)
        checked = await _readable(src, namespace) if namespace else {}
        # A range check reads the highest number of the items the caller may read, never
        # the store's, which counts the items hidden from them.
        known = (
            extraction.highest_numbers(
                loaded.container, map(item_links_write.owner_address, checked)
            )
            if extractors
            else {}
        )
        ext = item_links_write.Extracting(
            extractors,
            known,
            loaded.unloaded_ids,
            loaded.container,
            compiled_facets(stored, source=src.source_id),
        )
        async with contextlib.aclosing(_texts(src, namespace, checked)) as chunks:
            async for rows in chunks:
                p, keys = await item_links_write.preview_plan(
                    src.namespace,
                    rows,
                    stored,
                    ext,
                    notes=PREVIEW_MATCHES_PER_ITEM,
                    beside=key_outputs.rows_matcher(stored, rows) if keying else None,
                )
                for i, (row, o) in enumerate(zip(rows, p.owners, strict=True)):
                    uri = strip_mirror(row.source_uri, row.tags)
                    if sample.add(uri, row.title, o, keys[i] if keying else None):
                        note_document(
                            namespace,
                            row.source_uri,
                            revision=row.revision,
                            doc_version=row.version,
                        )
        answer = sample.answer(rules)
        if namespace and domain.governed(src):
            answer.backfill = await _backfill(src, namespace, before.profile, candidate)
    return answer


async def _backfill(
    src: KnowledgeSource,
    namespace: str,
    before: profiles.SourceProfile,
    after: profiles.SourceProfile,
) -> PreviewBackfill:
    """What the backfill an apply starts would re-derive: every live copy of the source
    when a class this build applies digests otherwise under `after`, else none. The
    copies are counted only for a source shown to every reader of its namespace
    (`served`), as its other sync counts are: a mirrored source's read 0, since its copies
    are each shown only to the readers its access list admits."""
    from server.knowledge.app import item_links_write  # it imports this module

    applied = item_links_write.applied_classes()
    was, now = profiles.class_digests(before, applied), profiles.class_digests(after, applied)
    classes = sorted({c for c in applied if was.get(c, "") != now.get(c, "")})
    if not classes or not domain.served(src):
        return PreviewBackfill(classes=classes)
    items = await item_derive_store.live_count(src.org, namespace, domain.copy_tag(src))
    return PreviewBackfill(items=items, classes=classes)


async def _readable(src: KnowledgeSource, namespace: str) -> dict[str, int]:
    """The sampled stored items of the source the caller may read, in the sample's
    order, each with the version of the row that was checked: those a read of the
    namespace serves (`copy_freshness.served`), by the one visibility check of a links
    read (`item_links_read.visible`) over the heads it selects
    (`item_links_read.head_rows`), an ordinary item by the caller's reach and labels, a
    mirrored copy by its access list. The answer may rest on every item returned, listed
    or not (with an extractor a range check reads them all), so it retains the proof of
    each mirrored copy among them: access that ends before the answer is sent refuses
    it."""
    # Imported here: the links read and the proofs reach the source access module, whose
    # write path imports this one.
    from server.knowledge.app import item_links_read
    from server.knowledge.app.source_corpus import Proofs

    uris = await copy_freshness.served(
        src.org,
        namespace,
        await sources_store.sample_source_uris(
            src.org, namespace, domain.copy_tag(src), 2 * PREVIEW_ITEMS
        ),
    )
    if not uris:
        return {}
    scope = await item_links_read.scope_for(src.org, src.namespace)
    heads = await item_links_read.head_rows(src.org, [(namespace, u) for u in uris])
    seen = await item_links_read.visible(src.org, scope, heads.values())
    readable = [u for u in uris if (namespace, u) in seen]
    admitted = tuple(a for u in readable if (a := seen[namespace, u]) is not None)
    source_publication.retain(Proofs(scope.plan, admitted))
    checked = {}
    for u in readable:
        admission = seen[namespace, u]
        # A copy's list was checked on the row the plan read, an ordinary item's labels
        # on its head row.
        row = admission.document if admission is not None else heads[namespace, u]
        checked[u] = int(row["version"])
    return checked


async def _texts(
    src: KnowledgeSource, namespace: str, checked: Mapping[str, int]
) -> AsyncGenerator[list[DocumentRow]]:
    """The first PREVIEW_ITEMS of `checked` still stored at the version its visibility
    check read, a chunk at a time, so a preview plans each chunk before it reads the next
    text. An item written again since is left out: its new row was not checked. A mirrored
    copy written again also fails its proof, which refuses the whole answer."""
    # served: hidden_text.served — each row is read as a read serves it (`_as_served`)
    kept = 0
    for chunk in batched(checked, _PREVIEW_CHUNK):
        wanted = list(chunk[: PREVIEW_ITEMS - kept])
        got = {
            r.source_uri: r
            for r in await documents_store.get_many_by_uris(src.org, namespace, wanted)
        }
        rows = [
            _as_served(r)
            for u in wanted
            if (r := got.get(u)) is not None and r.version == checked[u]
        ]
        if rows:
            kept += len(rows)
            yield rows
        if kept >= PREVIEW_ITEMS:
            return


def _as_served(row: DocumentRow) -> DocumentRow:
    """`row` with the text a read serves (`hidden_text.served`) and the spans of the
    passages that text keeps, at their offsets there: a preview's matches, links, keys and
    counts come from no passage a read leaves out, and its key step still gives no key in
    a kept passage, as a write gives none. Stored spans that do not verify serve the
    stored text, as a read does."""
    if not row.hidden_json:
        return row
    s = hidden_text.served(row.content, row.hidden_json, row.hidden_visible)
    if not s.omitted:
        return row
    kept = [
        hidden_text.HiddenSpan(p.passage_sha256, p.reason, p.place, p.start, p.end)
        for p in s.passages
    ]
    return row.model_copy(
        update={"content": s.text, "hidden_json": hidden_text.spans_json(kept, checked=True)}
    )


def _link(a: LinkAssertion | LiveRow) -> PreviewLink:
    # Through the wire name: mypy reads the alias as the only constructor keyword.
    return PreviewLink.model_validate(
        {
            "relation": a.relation,
            "from": a.from_address,
            "to": a.to_address,
            "basis": str(a.basis),
            "authority": "strong" if str(a.authority) == "strong" else "lead",
            "authority_rule": a.authority_rule,
            "asserter": a.asserter,
        }
    )


class _Sample:
    """A preview's sums and listed items, as the plans of its chunks come in; while
    `extracting`, each item's extractor matches and the sums of what they matched and
    dropped; with `keying`, each item's keys and the sums of the keys and of the key
    matches that give none; with `faceting`, each item's facet values and drops and
    their sums."""

    def __init__(
        self, *, extracting: bool = False, keying: bool = False, faceting: bool = False
    ) -> None:
        self.extracting = extracting
        self.keying = keying
        self.faceting = faceting
        self.sampled = 0
        self.items: list[PreviewItem] = []
        self.totals: Counter[str] = Counter()
        self.reasons: Counter[str] = Counter()  # the extractors' drops, by reason
        self.truncated = False

    def add(self, uri: str, title: str, o: Owned, keyed: KeyRun | None = None) -> bool:
        """Count one sampled item; whether it is listed, its title, matches and keys
        shown."""
        self.sampled += 1
        spans, no_key = keyed if keyed is not None else ([], Counter[str]())
        self.totals.update(no_key)
        self.totals["keys"] += len(spans)
        reasons = o.counts.reasons
        added: list[PreviewLink] = []
        changed: list[PreviewLink] = []  # kept, with a new authority, entry or attributes
        for w in o.links.inserts:
            (changed if w.key in o.rewrites else added).append(_link(w.assertion))
        removed = [_link(t) for t in o.links.tombstones]
        invalid = {r: n for r, n in reasons.items() if r in INVALIDS}
        # an extractor's reason is counted again under its label (`<label>:<reason>`)
        dropped = {
            r: n
            for r, n in reasons.items()
            if r not in INVALIDS and r not in REFUSALS and r not in _STORED_AS and ":" not in r
        }
        if o.counts.capped:
            dropped["capped"] = dropped.get("capped", 0) + o.counts.capped
        unchanged = max(0, o.kept - len(added) - len(changed))
        extracted = o.entry.extractors.values()
        matched = sum(c.matched for c in extracted)
        # every candidate found: the accepted ones and those a rule did not accept
        found = matched
        for c in extracted:
            self.reasons.update(c.dropped)
            found += sum(n for r, n in c.dropped.items() if r in reference_rules.REASONS)
        self.totals.update(
            added=len(added),
            changed=len(changed),
            removed=len(removed),
            unchanged=unchanged,
            refused=sum(o.counts.refused.values()),
            invalid=sum(invalid.values()),
            dropped=sum(dropped.values()),
            items_changed=int(bool(added or changed or removed)),
            matched=matched,
            read_in_part=int(any(c.read_in_part for c in extracted)),
        )
        notes = o.entry.notes
        facet_list, facet_drops, facets_dropped = _facets(o) if self.faceting else ([], {}, 0)
        self.totals.update(f"facets_{f.change}" for f in facet_list)
        self.totals["facets_dropped"] += facets_dropped
        facet_changed = any(f.change != "unchanged" for f in facet_list)
        listed = added or changed or removed or o.counts.refused or invalid or dropped
        if not (listed or facet_changed or facet_drops or notes or spans):
            return False
        if len(self.items) == PREVIEW_LISTED:
            self.truncated = True
            return False
        if max(len(added), len(changed), len(removed)) > PREVIEW_LINKS:
            self.truncated = True
        if len(spans) > PREVIEW_KEYS_PER_ITEM or len(facet_list) > PREVIEW_FACETS_PER_ITEM:
            self.truncated = True
        shown = sorted(spans, key=lambda s: (s.start, s.end))[:PREVIEW_KEYS_PER_ITEM]
        self.items.append(
            PreviewItem(
                source_uri=uri,
                title=title,
                added=added[:PREVIEW_LINKS],
                changed=changed[:PREVIEW_LINKS],
                removed=removed[:PREVIEW_LINKS],
                unchanged=unchanged,
                refused=dict(o.counts.refused),
                invalid=invalid,
                dropped=dropped | facet_drops,
                matches=[_match(n) for n in notes] if self.extracting else None,
                matches_total=found if self.extracting else None,
                keys=[_key(s) for s in shown] if self.keying else None,
                keys_total=len(spans) if self.keying else None,
                facets=facet_list[:PREVIEW_FACETS_PER_ITEM] if self.faceting else None,
            )
        )
        return True

    def answer(self, rules: Mapping[str, profiles.RuleChanges]) -> ProfilePreview:
        keys = (
            "items_changed",
            "added",
            "changed",
            "removed",
            "unchanged",
            "refused",
            "invalid",
            "dropped",
        )
        totals = {k: self.totals[k] for k in keys}
        if self.extracting:
            totals["matched"] = self.totals["matched"]
            totals["read_in_part"] = self.totals["read_in_part"]
            # `match_<reason>`: a match reason such as `invalid` names no link count
            totals |= {f"match_{r}": n for r, n in sorted(self.reasons.items())}
        if self.keying:
            keyed = ("keys", KEY_HIDDEN, KEY_TOO_LONG, KEY_CAPPED, KEY_READ_IN_PART)
            totals |= {k: self.totals[k] for k in keyed}
        if self.faceting:
            totals |= {k: self.totals[k] for k in _FACET_TOTALS}
        return ProfilePreview(
            sampled=self.sampled,
            items=self.items,
            totals=totals,
            rules=dict(rules),
            truncated=self.truncated,
        )


# A preview's facet sums, with each value's change and the values its rules dropped.
_FACET_TOTALS: Final = ("facets_added", "facets_removed", "facets_unchanged", "facets_dropped")


def _facets(o: Owned) -> tuple[list[PreviewFacet], dict[str, int], int]:
    """An item's facet values under the change, those it adds and removes first, then
    those it keeps; its facet drops as `facet:<rule id>:<reason>`, a template rule no
    generation of which matched counted `template_unmatched`; and the values its rules
    dropped, as a sync counts them: a template that matched no generation drops none."""
    res = o.entry.facets or facets.FacetResult()
    added: list[PreviewFacet] = []
    kept: list[PreviewFacet] = []
    for v in res.values:
        held = facets.FacetKey(v.field, v.value) in o.facets_held
        (kept if held else added).append(
            PreviewFacet(
                field=v.field,
                value=v.value,
                type=v.type,
                rule_id=v.rule_id,
                change="unchanged" if held else "added",
            )
        )
    removed = [
        PreviewFacet(
            field=t.field, value=t.value, type=t.value_type, rule_id=t.rule_id, change="removed"
        )
        for t in o.facets.tombstones
    ]
    drops = {f"{facets.COUNT_PREFIX}{k}": n for k, n in res.dropped.items()}
    drops |= {
        f"{facets.COUNT_PREFIX}{r}:{facets.TEMPLATE_UNMATCHED}": n for r, n in res.unmatched.items()
    }
    return [*added, *removed, *kept], drops, sum(res.dropped.values())


def _key(s: KeySpan) -> PreviewKey:
    return PreviewKey(kind=s.kind, value=s.value, span=(s.start, s.end))


def _match(n: extraction.MatchNote) -> PreviewMatch:
    return PreviewMatch(
        extractor=n.extractor,
        field=n.field,
        span=n.span,
        text=n.text,
        before=n.before,
        after=n.after,
        address=n.address,
        outcome=n.outcome,
    )
