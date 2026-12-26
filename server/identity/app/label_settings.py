"""A namespace's or collection's label settings on `namespace.register` and
`collection.settings_set` (docs/architecture/labels.md): who may change each, what a change
of the default label or of the bots it works for does to who reads it (its dry run, whose
part of the call's `preview_sha256` is `Plan.labels_hash`), and the confirmed change,
journalled and audited."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from server.auth import authz, machines, namespace_labels, reach, sharing
from server.auth.context import current_auth
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core import governance_journal, label_scope, naming
from server.core.background import bounded_gather
from server.core.errors import AuthInsufficientError, ValidationError
from server.core.principals import EVERYONE, GROUP, PUBLIC
from server.identity.api.models_labels import (
    ADMINS_NAMED_MAX,
    LABEL_FIELDS,
    LabelPreview,
    LabelSettingsOut,
)
from server.identity.app import attribution_settings
from server.identity.domain import widening
from server.identity.store import grants as grants_repo
from server.observability import audit
from server.operations.base import Role, grant_rank, rank_role

log = logging.getLogger(__name__)

TABLE: Final = "loom.namespace_label_settings"
CHANGED_EVENT: Final = "namespace.label_settings"
# The settings whose change answers a dry run first and is confirmed by its hash.
PREVIEWED: Final = frozenset({"default_label", "working_for"})
# How the journal reads `declassify_role`, by class: the admins, or a group's role, which
# widens who may declassify.
DECLASSIFY_CLASSES: Final = ("admin", "group")
# not a setting: the reads of what a grant holder reads that a dry run runs at once
_READS_AT_ONCE: Final = 8
_DEFAULTS: Final = NamespaceLabelFacts()
_ORG_ADMIN = "default_label and working_for are set by an org admin"
_UNREAD = (
    "Loom couldn't check the namespaces this default label names; nothing was changed. Try "
    "again in a minute."
)


class _Fields(Protocol):
    org: str
    namespace: str
    default_label: list[str] | None
    working_for: list[str] | None
    declassify_role: str | None
    label_person_writes: bool | None
    declassify_review: bool | None
    dry_run: bool


@dataclass(frozen=True, slots=True)
class Plan:
    """A call's change of the label settings: the stored settings, the ones it would
    store, the fields that differ and, for a change of `default_label` or `working_for`,
    its counts and the label part of the call's `preview_sha256`."""

    old: NamespaceLabelFacts
    new: NamespaceLabelFacts
    changed: frozenset[str]
    counts: dict[str, Any] = field(default_factory=dict)
    labels_hash: str = ""

    def preview(self, preview_sha256: str) -> LabelPreview | None:
        """The dry run's counts with the call's value ('' on the answer that wrote it);
        None for a change that is not previewed."""
        if not self.labels_hash:
            return None
        return LabelPreview(**self.counts, preview_sha256=preview_sha256)


def sent(input: Any) -> dict[str, Any]:
    """The label fields the call sent, by name."""
    return {f: v for f in LABEL_FIELDS if (v := getattr(input, f, None)) is not None}


def person_fields(input: Any) -> tuple[str, ...]:
    """The person fields of `namespace.register` and `collection.settings_set`, which MCP
    refuses (`Operation.person_fields`): the attribution opt-out lists and every label
    field the call sent, a dry run's included, a person's decision about who reads the
    namespace's rows."""
    return (*attribution_settings.person_fields(input), *sent(input))


async def plan(
    input: _Fields, ch: Any, *, collection: bool, caller: str = "", fresh: bool = False
) -> Plan | None:
    """The call's change, None when it sends no label field. A change that stores nothing
    new needs nothing more (no dry run asks for it); any other is admitted: 503
    `rollout_incomplete` until every replica applies default labels, 403 unless an org
    admin changes `default_label` or `working_for`, 422 for a value refused. A change of
    either of those two is counted (`_preview`). `caller` is the subject the call resolves
    (by default the token's); `fresh` for a namespace this call registers, whose one grant
    holder is its caller."""
    asked = sent(input)
    if not asked:
        return None
    org, namespace = input.org, input.namespace
    old = await namespace_labels.stored_settings(org, namespace)
    new = namespace_labels.with_settings(old, **asked)
    changed = frozenset(f for f in asked if getattr(old, f) != getattr(new, f))
    if not changed and not input.dry_run:
        return Plan(old, new, changed)
    await machines.require_fleet(ch, label_scope.LABEL_READER_MIGRATION)
    if changed & PREVIEWED:
        _require_org_admin(org)
    reads = await _validated(org, namespace, old, new, collection=collection)
    if not changed & PREVIEWED:
        return Plan(old, new, changed)
    counts, labels_hash = await _preview(
        org, namespace, old, new, caller=caller, collection=collection, fresh=fresh, reads=reads
    )
    return Plan(old, new, changed, counts, labels_hash)


def _require_org_admin(org: str) -> None:
    auth = current_auth()
    if auth is not None and not authz.org_wide_admin(auth, org):
        raise AuthInsufficientError(_ORG_ADMIN)


async def _validated(
    org: str,
    namespace: str,
    old: NamespaceLabelFacts,
    new: NamespaceLabelFacts,
    *,
    collection: bool,
) -> dict[str, bool]:
    """Refuse a value the namespace may not take; each namespace of the new default label
    with whether the caller reads it. A namespace or bot the stored settings already name
    stays."""
    if namespace in new.default_label:
        raise ValidationError(
            "a default label names other namespaces, never its own",
            reason="label_namespace_unreadable",
        )
    reads: dict[str, bool] = {}
    for name in new.default_label:
        verdict = await authz.row_reach(org, name) if not naming.is_reserved_name(name) else False
        if verdict is None:
            raise namespace_labels.LabelStateUnavailable(_UNREAD)
        reads[name] = verdict
    for name in new.default_label:
        if name not in old.default_label and not reads[name]:
            # The words of a namespace that does not exist: they confirm nothing.
            raise ValidationError(
                f"default_label names {name!r}, which is not a namespace you can read",
                reason="label_namespace_unreadable",
            )
    if new.working_for and not new.default_label:
        raise ValidationError(
            "working_for needs a default label: the bots' writes carry it in place of the "
            "namespace",
            reason="working_for_needs_default_label",
        )
    for bot in new.working_for:
        if bot in old.working_for:
            continue
        found = await machines.get(bot)
        if found is None or found["org"] != org:
            raise ValidationError(
                f"working_for names {bot!r}, which is not an active bot of this org",
                reason="working_for_unknown_bot",
            )
    role = new.declassify_role
    if role != old.declassify_role and role.startswith(GROUP):
        if not collection:
            raise ValidationError(
                "a group holds grants on collections only: use admin, or set it on a collection",
                reason="declassify_group_collection_only",
            )
        granted = await sharing.granted_role(org, role, namespace)
        if granted is None or granted < Role.VIEWER:
            raise ValidationError(
                f"declassify_role names {role!r}, which holds no grant on this collection",
                reason="declassify_group_without_grant",
            )
    return reads


async def _preview(
    org: str,
    namespace: str,
    old: NamespaceLabelFacts,
    new: NamespaceLabelFacts,
    *,
    caller: str,
    collection: bool,
    fresh: bool,
    reads: dict[str, bool],
) -> tuple[dict[str, Any], str]:
    """The change's counts and its hash. Who holds a grant on the namespace, directly or
    through a group (a collection's: on it or a collection above), and who of them reads
    it now and would not: a principal reads a namespace of the label when its own grants
    reach it, as the principal's audience would (`reach.audience_namespaces`); the caller,
    by the gate's own check. The hash covers the change, the grants, the stored settings
    and the removal entries a namespace taken out of the label lapses; never a count."""
    grants = {caller: Role.ADMIN} if fresh else await _grants(org, namespace, collection=collection)
    groups = [s for s in grants if s.startswith(GROUP) or s in (EVERYONE, PUBLIC)]
    members = await sharing.members_by_group(org, groups)
    persons: dict[str, Role] = {}
    for subject, role in grants.items():
        for person in members.get(subject, ()) if subject in groups else (subject,):
            key = person.lower()
            persons[key] = max(role, persons.get(key, role))
    me = (caller or str(getattr(current_auth(), "subject", "") or "")).lower()

    async def loses(audience: reach.Audience) -> bool:
        if not new.default_label:
            return False
        read = await reach.audience_namespaces(org, audience)
        return set(old.default_label) <= read and not set(new.default_label) <= read

    # The caller is judged by the gate's own check; every other grant holder, and each
    # group, by what its own grants reach, a few reads at once.
    others = sorted(p for p in persons if p != me)
    audiences = [reach.Audience("user", p) for p in others] + [_audience(g) for g in groups]
    lost = await bounded_gather(_READS_AT_ONCE, [loses(a) for a in audiences])
    persons_lost, groups_lost = lost[: len(others)], lost[len(others) :]
    losing = [p for p, gone in zip(others, persons_lost, strict=True) if gone]
    if me in persons and not all(reads.values()):
        losing = sorted([*losing, me])
    groups_losing = [g for g, gone in zip(groups, groups_lost, strict=True) if gone]
    admins = [p for p in losing if persons[p] >= Role.ADMIN]
    # Both settings at once: a namespace made a working one, with a default label the public
    # reaches whole, lets the public reach it.
    change = label_scope.GrantChange(
        "default_label",
        namespace,
        default_label=new.default_label,
        working_for=bool(new.working_for),
    )
    lapsing = (await namespace_labels.newly_lapsing(org, change)).get(namespace, [])
    counts = {
        "grant_holders": len(persons),
        "persons_losing": len(losing),
        "groups_losing": len(groups_losing),
        "rows_withheld": sum(r.est_rows for r in lapsing if not r.cleared),
        "admins_losing": admins[:ADMINS_NAMED_MAX],
        "admins_losing_total": len(admins),
        "caller_keeps": me not in losing,
    }
    labels_hash = widening.decision_hash(
        {
            "org": org,
            "namespace": namespace,
            "default_label": list(new.default_label),
            "working_for": list(new.working_for),
        },
        grants=[(s, r.name.lower()) for s, r in grants.items()],
        labels={"default_label": list(old.default_label), "working_for": list(old.working_for)},
        removals=[(r.holder, r.rule) for r in lapsing],
    )
    return counts, labels_hash


def _audience(principal: str) -> reach.Audience:
    """The audience a grant's group principal reads as."""
    if principal.startswith(GROUP):
        return reach.Audience("group", principal.removeprefix(GROUP))
    return reach.Audience("everyone" if principal == EVERYONE else "public")


async def _grants(org: str, namespace: str, *, collection: bool) -> dict[str, Role]:
    """Each subject's role on the namespace from its live grants: a collection's on it and
    the collections above, as sharing reads them."""
    if collection:
        lineage = (await sharing.tree(org)).lineage(namespace)
        ranks = sharing.reach_map(namespace, await grants_repo.lineage_grants(org, lineage))
        return {s: role for s, rank in ranks.items() if (role := rank_role(rank)) is not None}
    out: dict[str, Role] = {}
    for g in await grants_repo.active_on(org, namespace):
        if (role := rank_role(grant_rank(str(g["role"])))) is not None:
            out[str(g["subject"])] = max(role, out.get(str(g["subject"]), role))
    return out


async def apply(org: str, namespace: str, change: Plan, preview_sha256: str, *, actor: str) -> None:
    """Store the confirmed change, journalled, then its audit row: what each changed field
    held and holds, the counts and the value that confirmed it ('' for a change that needs
    none). The caller compared the value and holds the account lock; nothing is compared
    again."""
    new, old = change.new, change.old
    await governance_journal.governed_write(
        TABLE,
        [_journalled(org, namespace, new)],
        lambda: namespace_labels.put_settings(org, namespace, new, set_by=actor),
        stored=[_journalled(org, namespace, old)],
    )
    fields = sorted(change.changed)
    await audit.emit(
        CHANGED_EVENT,
        org=org,
        namespace=namespace,
        actor=actor,
        subject={
            "from": {f: _shown(getattr(old, f)) for f in fields},
            "to": {f: _shown(getattr(new, f)) for f in fields},
            "counts": change.counts,
            "preview_sha256": preview_sha256,
        },
    )
    log.info("label settings changed on %s/%s", org, namespace)


def _journalled(org: str, namespace: str, facts: NamespaceLabelFacts) -> dict[str, Any]:
    """The row as the journal compares it: `declassify_role` by its class, since who a
    group's role admits is a grant's to record."""
    admins, group = DECLASSIFY_CLASSES
    return {
        "org": org,
        "namespace": namespace,
        "default_label": list(facts.default_label),
        "working_for": list(facts.working_for),
        "declassify_role": group if facts.declassify_role.startswith(GROUP) else admins,
        "label_person_writes": facts.label_person_writes,
        "declassify_review": facts.declassify_review,
    }


def _shown(value: Any) -> Any:
    return list(value) if isinstance(value, tuple) else value


async def settings_out(
    org: str, namespace: str, facts: NamespaceLabelFacts | None = None
) -> LabelSettingsOut | None:
    """The settings as the caller reads them back, None while each holds its default:
    the default label's namespaces the caller reads, the others only counted."""
    if facts is None:
        facts = (await namespace_labels.facts(org, [namespace]))[namespace]
    if _settings(facts) == _settings(_DEFAULTS):
        return None
    shown = [k for k in facts.default_label if await authz.row_reach(org, k)]
    return LabelSettingsOut(
        default_label=shown,
        default_label_hidden=len(facts.default_label) - len(shown),
        working_for=list(facts.working_for),
        declassify_role=facts.declassify_role,
        label_person_writes=facts.label_person_writes,
        declassify_review=facts.declassify_review,
    )


def _settings(facts: NamespaceLabelFacts) -> tuple[Any, ...]:
    return tuple(getattr(facts, f) for f in namespace_labels.SETTINGS_FIELDS)


__all__ = [
    "CHANGED_EVENT",
    "DECLASSIFY_CLASSES",
    "PREVIEWED",
    "TABLE",
    "Plan",
    "apply",
    "person_fields",
    "plan",
    "sent",
    "settings_out",
]
