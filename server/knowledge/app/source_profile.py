"""Source link profiles (docs/guides/source-profiles.md): the one loader of a source's
stored profile, its check against the namespace's relation registry, a namespace
admin's change under the sources lease, and the preview of a change over a stable sample
of the source's stored items, read as the caller may read them.

A profile is stored under the source's registration namespace, never a mirror, as rows
of the rules table under the source's id, of the kinds `source_profile.RUN_KINDS` names.
A change is a patch: each top-level key sent replaces that part of the stored profile, a
key left out keeps it, so a build never clears a kind its caller did not send, and the
rows and profile-row keys of kinds this build does not run are written back as they
were."""

from __future__ import annotations

import contextlib
import logging
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from itertools import batched
from typing import TYPE_CHECKING, Any, Final

from server.core.ch import query_step_tag, sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import PreconditionFailedError, ValidationError
from server.identity.app.namespace_ontology import load_relations
from server.identity.domain import relations
from server.identity.domain.relations import RelationIndex
from server.knowledge.api.models_sources import (
    PreviewItem,
    PreviewLink,
    ProfileAnswer,
    ProfilePreview,
)
from server.knowledge.app import copy_freshness
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain import sources as domain
from server.knowledge.domain.addresses import PERSON_KIND, is_person_address, strip_mirror
from server.knowledge.domain.item_links import INVALIDS, REFUSALS, LinkAssertion, LiveRow
from server.knowledge.domain.source_profile import SourceProfile, StoredProfile
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import documents as documents_store
from server.knowledge.store import source_rules
from server.knowledge.store import sources as sources_store
from server.knowledge.store.documents import DocumentRow
from server.memory.app.provenance import writer_actor
from server.observability import audit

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
# The placeholder ends a field rule's relation is checked with.
_FROM, _TO = "profile:from", "profile:to"
# A count that says how a link was stored, not that it was dropped.
_STORED_AS: Final = frozenset({"signature_stripped"})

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
    in `namespace`, by source name: one statement for many sources."""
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
        raise PreconditionFailedError(
            f"this server cannot read the stored profile row {e.row}; change the profile "
            "from a server of the release that wrote it",
            reason="profile_unreadable",
            row=e.row,
        ) from e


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


async def validate_all(org: str, namespace: str, p: SourceProfile) -> None:
    """The one check of a merged profile, which an apply, a preview and an add run."""
    if p.links:
        validate(p, await load_relations(org, namespace))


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
    removed (`_rows`). A merged profile equal to the stored one writes nothing, and a
    stored row this build cannot read refuses it (`_stored`). Each item takes it when it
    is derived again: at its next write, or at a sync turn that compares its stored copy
    (`item_links_write.behind`)."""
    # Imported here: the sources handlers import this module.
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
            await validate_all(src.org, src.namespace, p)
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
            row_version = await source_rules.rules_next_version(src.org, src.namespace, src.name)
            await source_rules.insert(_rows(src, rows, p, version, before, actor, row_version))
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
    for each stored row they leave: a trust entry the policy no longer holds, and any row
    another source of the name left (`_own`)."""
    now = utc_now()
    first = {str(r["rule_id"]): r for r in _of(stored, src.source_id)}
    encoded = profiles.encode(p, version, extra=before.extra)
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
    written = {rule_id for _, rule_id, _ in encoded}
    out += [
        source_rules.removed_from_read(src, r, actor=actor, version=row_version)
        for r in stored
        if str(r["rule_id"]) not in written
        and (r.get("kind") == profiles.TRUST_KIND or not _own(r, src.source_id))
    ]
    return out


# ---- previewing ----


async def preview(src: KnowledgeSource, sent: SourceProfile) -> ProfilePreview:
    """What storing `sent` merged over the source's profile would do, with nothing
    written: the rule ids it adds, removes and changes, and the links it would add,
    rewrite (a new authority, trust entry or attributes) and remove on up to
    PREVIEW_ITEMS stored items the caller may read, drawn in a stable order from twice as
    many (`sample_source_uris`). An item the caller may not read is neither listed nor
    counted, and a stored row this build cannot read refuses the preview (`_stored`).
    The update op's gate admits a writer of the namespace: a writer previews what an
    admin applies."""
    # Imported here: the link writer imports this module.
    from server.knowledge.app import item_links_write

    with query_step_tag("knowledge.source.profile"):
        _, before = await _stored(src)
        candidate = profiles.merge(before.profile, sent)
        await validate_all(src.org, src.namespace, candidate)
        rules = profiles.rule_changes(before.profile, candidate)
        stored = StoredProfile(candidate, before.version + 1)
        sample = _Sample()
        namespace = await item_links_write.home_of(src)
        if namespace:
            async for rows in _readable(src, namespace):
                p = await item_links_write.preview_plan(src.namespace, rows, stored)
                for row, o in zip(rows, p.owners, strict=True):
                    sample.add(strip_mirror(row.source_uri, row.tags), row.title, o)
    return sample.answer(rules)


async def _readable(src: KnowledgeSource, namespace: str) -> AsyncIterator[list[DocumentRow]]:
    """The first PREVIEW_ITEMS stored items of the source the caller may read, a chunk at a
    time, so a preview plans each chunk before it reads the next text: those a read of the
    namespace serves (`copy_freshness.served`), by the one visibility check of a links
    read (`item_links_read.visible`), an ordinary item by the caller's reach and labels, a
    mirrored copy by its access list. The heads of the whole sample are read as a links
    read reads them (`item_links_read.head_rows`), with the columns that check reads,
    and checked at once; only the texts are read a chunk at a time. A mirrored copy
    keeps the admission its check returned: the answer retains the proof of each copy a
    chunk lists before the chunk leaves here (`source_publication`), so access that ends
    before the answer is sent refuses it, as for every other read that serves a copy."""
    # Imported here: the links read and the proof of a copy reach the source access
    # module, whose write path imports this one.
    from server.knowledge.app import item_links_read, source_publication
    from server.knowledge.app.source_corpus import Proofs

    uris = await copy_freshness.served(
        src.org,
        namespace,
        await sources_store.sample_source_uris(
            src.org, namespace, domain.copy_tag(src), 2 * PREVIEW_ITEMS
        ),
    )
    if not uris:
        return
    scope = await item_links_read.scope_for(src.org, src.namespace)
    heads = await item_links_read.head_rows(src.org, [(namespace, u) for u in uris])
    seen = await item_links_read.visible(src.org, scope, heads.values())
    kept = 0
    for chunk in batched([u for u in uris if (namespace, u) in seen], _PREVIEW_CHUNK):
        wanted = list(chunk[: PREVIEW_ITEMS - kept])
        got = {
            r.source_uri: r
            for r in await documents_store.get_many_by_uris(src.org, namespace, wanted)
        }
        rows = [got[u] for u in wanted if u in got]
        if rows:
            kept += len(rows)
            admitted = [a for r in rows if (a := seen[namespace, r.source_uri]) is not None]
            source_publication.retain(Proofs(scope.plan, tuple(admitted)))
            yield rows
        if kept >= PREVIEW_ITEMS:
            return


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
    """A preview's sums and listed items, as the plans of its chunks come in."""

    def __init__(self) -> None:
        self.sampled = 0
        self.items: list[PreviewItem] = []
        self.totals: Counter[str] = Counter()
        self.truncated = False

    def add(self, uri: str, title: str, o: Owned) -> None:
        self.sampled += 1
        reasons = o.counts.reasons
        added: list[PreviewLink] = []
        changed: list[PreviewLink] = []  # kept, with a new authority, entry or attributes
        for w in o.links.inserts:
            (changed if w.key in o.rewrites else added).append(_link(w.assertion))
        removed = [_link(t) for t in o.links.tombstones]
        invalid = {r: n for r, n in reasons.items() if r in INVALIDS}
        dropped = {
            r: n
            for r, n in reasons.items()
            if r not in INVALIDS and r not in REFUSALS and r not in _STORED_AS
        }
        if o.counts.capped:
            dropped["capped"] = o.counts.capped
        unchanged = max(0, o.kept - len(added) - len(changed))
        self.totals.update(
            added=len(added),
            changed=len(changed),
            removed=len(removed),
            unchanged=unchanged,
            refused=sum(o.counts.refused.values()),
            invalid=sum(invalid.values()),
            dropped=sum(dropped.values()),
            items_changed=int(bool(added or changed or removed)),
        )
        if not (added or changed or removed or o.counts.refused or invalid or dropped):
            return
        if len(self.items) == PREVIEW_LISTED:
            self.truncated = True
            return
        if max(len(added), len(changed), len(removed)) > PREVIEW_LINKS:
            self.truncated = True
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
                dropped=dropped,
            )
        )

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
        return ProfilePreview(
            sampled=self.sampled,
            items=self.items,
            totals={k: self.totals[k] for k in keys},
            rules=dict(rules),
            truncated=self.truncated,
        )
