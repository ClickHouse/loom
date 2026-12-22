"""Source link profiles (docs/guides/source-profiles.md): the one loader of a source's
stored profile, its check against the namespace's relation registry, a namespace
admin's change under the sources lease, and the preview of a change over a stable sample
of the source's stored items, read as the caller may read them.

A profile is stored under the source's registration namespace, never a mirror, as rows
of the rules table of the kinds `source_profile.RUN_KINDS` names. A change is a patch:
each top-level key sent replaces that part of the stored profile, a key left out keeps
it, so a build never clears a kind its caller did not send, and the rows and profile-row
keys of kinds this build does not run are written back as they were."""

from __future__ import annotations

import contextlib
import logging
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from itertools import batched
from typing import Any, Final

from server.core.ch import query_tag, sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import ValidationError
from server.identity.app.namespace_ontology import load_relations
from server.identity.domain import relations
from server.identity.domain.relations import RelationIndex
from server.knowledge.api.models_sources import (
    PreviewItem,
    PreviewLink,
    ProfileAnswer,
    ProfilePreview,
)
from server.knowledge.app import item_links_write
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain import sources as domain
from server.knowledge.domain.item_links import INVALIDS, REFUSALS, LinkAssertion, LiveRow
from server.knowledge.domain.source_profile import (
    ProfileUnreadable,
    SourceProfile,
    StoredProfile,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import documents as documents_store
from server.knowledge.store import source_rules
from server.knowledge.store import sources as sources_store
from server.knowledge.store.documents import DocumentRow
from server.memory.app.provenance import writer_actor
from server.observability import audit

log = logging.getLogger("loom.knowledge.source_profile")

AUDIT_EVENT: Final = "knowledge.source.profile_changed"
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


async def for_sources(
    org: str, keys: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], StoredProfile]:
    """The stored profile of each (registration namespace, source name) of `keys`: one
    statement per namespace, memoised in the bound sync pass. A key with no rows reads
    the defaults. ProfileUnreadable for a read that failed or a row that does not
    decode: nothing is derived under a profile that cannot be read."""
    memo = _PASS.get()
    found: dict[tuple[str, str], StoredProfile] = {}
    missing: dict[str, list[str]] = {}
    for ns, name in sorted(set(keys)):
        if memo is not None and (org, ns, name) in memo:
            found[(ns, name)] = memo[(org, ns, name)]
        else:
            missing.setdefault(ns, []).append(name)
    with query_tag("knowledge.source.profile"):
        for ns, names in missing.items():
            try:
                rows = await read_profile_rows(org, ns, names)
            except Exception as e:  # an unread profile is an unreadable one: nothing derived
                raise ProfileUnreadable(type(e).__name__) from e
            for name in names:
                found[(ns, name)] = profiles.decode(rows.get(name, []))
                if memo is not None:
                    memo[(org, ns, name)] = found[(ns, name)]
    return found


async def read(src: KnowledgeSource) -> StoredProfile:
    """The source's stored profile, the defaults at version 0 while none is stored.
    ProfileUnreadable as `for_sources` raises it."""
    return (await for_sources(src.org, [(src.namespace, src.name)]))[(src.namespace, src.name)]


async def effective(src: KnowledgeSource) -> StoredProfile:
    """The profile a derive of the source's items applies: its stored profile."""
    return await read(src)


# ---- checking ----


def _refused(i: int, name: str, reason: str, text: str) -> ValidationError:
    where = f"profile.links[{i}].{name}"
    return ValidationError(f"{where}: {text}", reason=reason, field=where)


def _ends(to: str, entity_kind: str | None, reverse: bool) -> tuple[str, str]:
    """The endpoint tokens of a field rule's links: the item, and what its values name."""
    target = {"entity": f"entity:{entity_kind}", "person": "entity:person"}.get(to, "item")
    return (target, "item") if reverse else ("item", target)


def validate(p: SourceProfile, index: RelationIndex) -> None:
    """Refuse a field rule this build would not write links by: a reserved id, a person
    rule while `person_edges` is off, an entity kind without `to` entity (or the
    reverse), a template without `{value}` exactly once (a person rule takes none), a
    relation the registry does not hold, has retired, or whose ends do not fit, and a
    constant attribute the relation does not type. Each a ValidationError with its
    reason and the field at fault."""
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
    if not await item_links_write.links_open():
        raise item_links_write.not_ready()


def _answer(stored: StoredProfile, p: SourceProfile, changed: bool) -> ProfileAnswer:
    return ProfileAnswer(profile_version=stored.version, digest=profiles.digest(p), changed=changed)


async def apply(src: KnowledgeSource, sent: SourceProfile) -> ProfileAnswer:
    """Store `sent` merged over the source's profile, for a namespace admin, once every
    live replica runs the link writers: under the sources lease, the audit row first (each
    rule's kind, id, version, hash and length before and after; never a rule's text),
    then the rows of the kinds this build runs at one version, the trust rows dropped
    from the policy written removed. A merged profile equal to the stored one writes
    nothing. Each item's links follow at the next sync pass, from its stored text."""
    # Imported here: the sources handlers import this module.
    from server.knowledge.app.sources import require_source_admin, sources_lease

    await require_source_admin(
        src.org, src.namespace, "a namespace administrator changes a source's profile"
    )
    await require_open()
    async with sources_lease(src.org, src.namespace):
        with query_tag("knowledge.source.profile"):
            with sequential_reads():
                rows = (await read_profile_rows(src.org, src.namespace, [src.name]))[src.name]
            before = profiles.decode(rows)
            p = profiles.merge(before.profile, sent)
            await validate_all(src.org, src.namespace, p)
            if profiles.digest(p) == profiles.digest(before.profile):
                return _answer(before, p, changed=False)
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
        profiles.digest(p)[:16],
    )
    return ProfileAnswer(profile_version=version, digest=profiles.digest(p), changed=True)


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
    for each stored trust row the policy no longer holds."""
    now = utc_now()
    first = {str(r["rule_id"]): r for r in stored}
    out = []
    for kind, rule_id, value in profiles.encode(p, version, extra=before.extra):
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
    kept = {profiles.trust_row_id(e.id) for e in p.trust}
    out += [
        source_rules.removed_from_read(src, r, actor=actor, version=row_version)
        for r in stored
        if r.get("kind") == profiles.TRUST_KIND and str(r["rule_id"]) not in kept
    ]
    return out


# ---- previewing ----


async def preview(src: KnowledgeSource, sent: SourceProfile) -> ProfilePreview:
    """What storing `sent` merged over the source's profile would do, with nothing
    written: the rule ids it adds, removes and changes, and
    the links it would add and remove on up to PREVIEW_ITEMS stored items the caller may
    read, drawn in a stable order from twice as many (`sample_source_uris`). An item the
    caller may not read is neither listed nor counted. The update op's gate admits a
    writer of the namespace: a writer previews what an admin applies."""
    with query_tag("knowledge.source.profile"):
        with sequential_reads():
            before = await read(src)
        candidate = profiles.merge(before.profile, sent)
        await validate_all(src.org, src.namespace, candidate)
        rules = profiles.rule_changes(before.profile, candidate)
        stored = StoredProfile(candidate, before.version + 1, profiles.digest(candidate))
        sample = _Sample()
        namespace = await item_links_write.home_of(src)
        if namespace:
            for rows in await _readable(src, namespace):
                p = await item_links_write.preview_plan(src.namespace, rows, stored)
                titles = {r.source_uri: r.title for r in rows}
                for o in p.owners:
                    uri = o.entry.item.owner_uri
                    sample.add(_shown_uri(src, uri), titles.get(uri, ""), o)
    return sample.answer(rules)


def _shown_uri(src: KnowledgeSource, uri: str) -> str:
    """A copy's address as its source names it: a mirrored copy's without its suffix."""
    if src.access == domain.MIRRORED_ACCESS:
        return uri.removesuffix(domain.mirror_uri_suffix(src.source_id))
    return uri


def _tag(src: KnowledgeSource) -> str:
    if src.access == domain.MIRRORED_ACCESS:
        return domain.source_id_tag(src.source_id)
    return domain.source_tag(src.name)


async def _readable(src: KnowledgeSource, namespace: str) -> list[list[DocumentRow]]:
    """The first PREVIEW_ITEMS stored items of the source the caller may read, in chunks,
    by the one visibility check of a links read (`item_links_read.visible`): an ordinary
    item by the caller's reach and labels, a mirrored copy by its access list."""
    # Imported here: the links read reaches the source access module, whose write path
    # imports this one.
    from server.knowledge.app import item_links_read

    uris = await sources_store.sample_source_uris(src.org, namespace, _tag(src), 2 * PREVIEW_ITEMS)
    if not uris:
        return []
    scope = await item_links_read.scope_for(src.org, src.namespace)
    out: list[list[DocumentRow]] = []
    kept = 0
    for chunk in batched(uris, _PREVIEW_CHUNK):
        heads = await documents_store.head_columns(
            src.org, namespace, list(chunk), (), deleted=False
        )
        seen = await item_links_read.visible(src.org, scope, heads.values())
        wanted = [u for u in chunk if (namespace, u) in seen][: PREVIEW_ITEMS - kept]
        if not wanted:
            continue
        got = {
            r.source_uri: r
            for r in await documents_store.get_many_by_uris(src.org, namespace, wanted)
        }
        rows = [got[u] for u in wanted if u in got]
        if rows:
            out.append(rows)
            kept += len(rows)
        if kept >= PREVIEW_ITEMS:
            break
    return out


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

    def add(self, uri: str, title: str, o: item_links_write.Owned) -> None:
        self.sampled += 1
        reasons = o.counts.reasons
        added = [_link(w.assertion) for w in o.links.inserts]
        removed = [_link(t) for t in o.links.tombstones]
        invalid = {r: n for r, n in reasons.items() if r in INVALIDS}
        dropped = {
            r: n
            for r, n in reasons.items()
            if r not in INVALIDS and r not in REFUSALS and r not in _STORED_AS
        }
        if o.counts.capped:
            dropped["capped"] = o.counts.capped
        unchanged = max(0, o.kept - len(added))
        self.totals.update(
            added=len(added),
            removed=len(removed),
            unchanged=unchanged,
            refused=sum(o.counts.refused.values()),
            invalid=sum(invalid.values()),
            dropped=sum(dropped.values()),
            items_changed=int(bool(added or removed)),
        )
        if not (added or removed or o.counts.refused or invalid or dropped):
            return
        if len(self.items) == PREVIEW_LISTED:
            self.truncated = True
            return
        if len(added) > PREVIEW_LINKS or len(removed) > PREVIEW_LINKS:
            self.truncated = True
        self.items.append(
            PreviewItem(
                source_uri=uri,
                title=title,
                added=added[:PREVIEW_LINKS],
                removed=removed[:PREVIEW_LINKS],
                unchanged=unchanged,
                refused=dict(o.counts.refused),
                invalid=invalid,
                dropped=dropped,
            )
        )

    def answer(self, rules: Mapping[str, profiles.RuleChanges]) -> ProfilePreview:
        keys = ("items_changed", "added", "removed", "unchanged", "refused", "invalid", "dropped")
        return ProfilePreview(
            sampled=self.sampled,
            items=self.items,
            totals={k: self.totals[k] for k in keys},
            rules=dict(rules),
            truncated=self.truncated,
        )
