"""A namespace's or collection's label settings on `namespace.register` and
`collection.settings_set` (docs/architecture/labels.md): who may change each, what a change
of the default label or of the bots it works for does to who reads it (its dry run, whose
part of the call's `preview_sha256` is `Plan.labels_hash`), and the confirmed change,
journalled and audited."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Protocol

from server.auth import authz, consent, machines, namespace_labels, reach, sharing
from server.auth.context import current_auth
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core import governance_journal, label_scope
from server.core.background import bounded_gather, gather_or_cancel
from server.core.errors import AuthInsufficientError, BackendUnavailableError, ValidationError
from server.core.logging_config import log_value
from server.core.principals import (
    AGENT,
    EVERYONE,
    GROUP,
    PUBLIC,
    SERVICE_ACCOUNT,
    actor_for,
    subject_in,
)
from server.identity.api.models_labels import (
    ADMINS_NAMED_MAX,
    LABEL_FIELDS,
    PERSONS_JUDGED_MAX,
    LabelPreview,
    LabelSettingsOut,
)
from server.identity.app import attribution_settings, registration
from server.identity.domain import widening
from server.identity.domain.label_settings_audit import CHANGED_EVENT
from server.identity.store import grants as grants_repo
from server.observability import audit
from server.operations.base import Role, rank_role

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

log = logging.getLogger(__name__)

TABLE: Final = "loom.namespace_label_settings"
# The settings whose change answers a dry run first and is confirmed by its hash.
PREVIEWED: Final = frozenset({"default_label", "working_for"})
# not a setting: the reads of what a grant holder reads that a dry run runs at once
_READS_AT_ONCE: Final = 8
_DEFAULTS: Final = NamespaceLabelFacts()
# The delegators of the bots a namespace works for that one dry run reads; past it their
# count is a lower bound.
# not a setting: it bounds one preview's work, not who may read
DELEGATORS_READ_MAX: Final = 5_000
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
    await _validated(org, namespace, old, new, collection=collection)
    if not changed & PREVIEWED:
        return Plan(old, new, changed)
    counts, labels_hash = await _preview(
        org, namespace, old, new, caller=caller, collection=collection, fresh=fresh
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
) -> None:
    """Refuse a value the namespace may not take. Only a namespace or bot the change adds
    is checked: one the stored settings already name stays."""
    if namespace in new.default_label:
        raise ValidationError(
            "a default label names other namespaces, never its own",
            reason="label_namespace_unreadable",
        )
    for name in new.default_label:
        if name in old.default_label:
            continue
        verdict = await authz.row_reach(org, name)
        if verdict is None:
            # A grant that decides the caller's reach of it could not be read.
            raise BackendUnavailableError(_UNREAD, retry_after_s=5, reason="label_reach_unread")
        if not verdict:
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


async def _preview(
    org: str,
    namespace: str,
    old: NamespaceLabelFacts,
    new: NamespaceLabelFacts,
    *,
    caller: str,
    collection: bool,
    fresh: bool,
) -> tuple[dict[str, Any], str]:
    """The change's counts and its hash. Who holds a grant on the namespace, directly or
    through a group (a collection's: on it or a collection above), bots and agents left
    out, and who of them loses reach (`_losing`), of at most `PERSONS_JUDGED_MAX` judged
    one by one (`_judged`). A change that sets `working_for` to a new, non-empty list also
    counts what its bots read there (`_working_for_counts`). The hash covers the change,
    the grants, the stored settings and the removal entries a namespace taken out of the
    label lapses; never a count."""
    if fresh:
        # The grant the call stores before the label (`insert_admin_grant`), so a retry
        # after a failed label write hashes the grants it reads back the same.
        grants = {registration.admin_grantee(namespace, caller): Role.ADMIN}
    else:
        grants = await _grants(org, namespace, collection=collection)
    groups = [s for s in grants if s.startswith(GROUP) or s in (EVERYONE, PUBLIC)]
    grouped = frozenset(groups)
    members = await sharing.members_by_group(org, groups)
    persons: dict[str, Role] = {}
    for subject, role in grants.items():
        for person in members.get(subject, ()) if subject in grouped else (subject,):
            key = person.lower()
            if not key.startswith((SERVICE_ACCOUNT, AGENT)):  # a bot or an agent is no person
                persons[key] = max(role, persons.get(key, role))
    auth = current_auth()
    # An operator of the deployment in another org is `platform:<subject>` there, never a
    # member who shares its name (`principals.subject_in`).
    me = (caller or (subject_in(auth, org) if auth is not None and auth.subject else "")).lower()
    # Only a namespace added to the label takes reach away: nobody loses it otherwise, so
    # every grant holder is judged without a read.
    adds = not set(new.default_label) <= set(old.default_label)
    judged = _judged(persons, me) if adds else list(persons)
    losing, groups_losing = await _losing(org, old, new, judged, groups, me) if adds else ([], [])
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
        "persons_judged": len(judged),
        "persons_losing": len(losing),
        "groups_losing": len(groups_losing),
        "rows_withheld": sum(r.est_rows for r in lapsing if not r.cleared),
        "admins_losing": admins[:ADMINS_NAMED_MAX],
        "admins_losing_total": len(admins),
        "caller_keeps": me not in losing,
    }
    if new.working_for and new.working_for != old.working_for:
        everyone = EVERYONE in grants or PUBLIC in grants
        counts |= await _working_for_counts(
            org, namespace, new.working_for, holders=None if everyone else persons
        )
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


def _judged(persons: Mapping[str, Role], me: str) -> list[str]:
    """The grant holders a dry run judges one by one, at most `PERSONS_JUDGED_MAX`, since
    each is a read of what that person reaches: the caller first, then by role, admins
    first, then by subject. Every granted group is still judged whole."""
    ranked = sorted(persons, key=lambda p: (p != me, -persons[p], p))
    return ranked[:PERSONS_JUDGED_MAX]


async def _losing(
    org: str,
    old: NamespaceLabelFacts,
    new: NamespaceLabelFacts,
    persons: Collection[str],
    groups: list[str],
    me: str,
) -> tuple[list[str], list[str]]:
    """Of the grant holders `persons` and the granted `groups`, those who read every
    namespace of the stored default label and not every one of the new label, sorted.
    The caller (`me`) is judged as the gate judges its request (`namespace_labels.holds`);
    every other one by what its own grants reach, as its audience would
    (`reach.audience_namespaces`), a few reads at once."""

    async def loses(audience: reach.Audience) -> bool:
        read = await reach.audience_namespaces(org, audience)
        return set(old.default_label) <= read and not set(new.default_label) <= read

    others = sorted(p for p in persons if p != me)
    audiences = [reach.Audience("user", p) for p in others] + [_audience(g) for g in groups]
    lost = await bounded_gather(_READS_AT_ONCE, [loses(a) for a in audiences])
    persons_lost, groups_lost = lost[: len(others)], lost[len(others) :]
    losing = [p for p, gone in zip(others, persons_lost, strict=True) if gone]
    if me in persons and await _caller_loses(org, old, new):
        losing = sorted([*losing, me])
    return losing, [g for g, gone in zip(groups, groups_lost, strict=True) if gone]


async def _caller_loses(org: str, old: NamespaceLabelFacts, new: NamespaceLabelFacts) -> bool:
    """Whether the request holds every namespace of the stored default label and not
    every one of the new label, by the gate's own check; never with auth off. Validation
    already admitted each namespace the change adds by the caller's `row_reach`, which
    also takes that namespace's own label step, so this is true only when the caller's
    reach changed during the call."""
    auth = current_auth()
    if auth is None:
        return False
    held = await namespace_labels.holds(auth, org, old.default_label)
    return held and not await namespace_labels.holds(auth, org, new.default_label)


async def _working_for_counts(
    org: str, namespace: str, bots: Sequence[str], *, holders: Collection[str] | None
) -> dict[str, Any]:
    """What `bots` read of the namespace in their runs for people once `working_for` names
    them: its live rows under the caller's label scope, its shadow's included (memory rows,
    typed records and current documents); those the bots did not write under their own
    names, every typed record included, since a record keeps no writer; and the people
    whose live consent lets one of the bots read as them who are not among `holders`, the
    grant holders in lower case (None when everyone holds one), of at most
    `DELEGATORS_READ_MAX` read. The four reads run at once over one label scope, built
    first, and read no person's grants, so a row a bot wrote as a person and a grant held
    under another spelling of a person's name count against the bots: each count errs
    towards more read. The first read that fails cancels the others."""
    from server.knowledge.app.document_reads import document_counts_by_writer
    from server.memory.app.query import live_row_counts_by_writer
    from server.memory.app.records import record_tally

    actors = [actor_for(machines.subject(b), is_service_account=True) for b in bots]
    # Each count reads under this scope: the request keeps it once built, so the reads
    # started at once share it instead of each building its own.
    await label_scope.scope(org, [namespace])
    # Tasks awaited together, so each result keeps its own type.
    rows = asyncio.ensure_future(live_row_counts_by_writer(org, namespace, not_by=actors))
    tally = asyncio.ensure_future(record_tally(org, namespace))
    documents = asyncio.ensure_future(document_counts_by_writer(org, namespace, not_by=actors))
    consented = asyncio.ensure_future(consent.delegators(org, bots, DELEGATORS_READ_MAX + 1))
    await gather_or_cancel(rows, tally, documents, consented)
    memory, memory_others = rows.result()
    records, _ = tally.result()
    docs, docs_others = documents.result()
    delegators = consented.result()
    counted = delegators[:DELEGATORS_READ_MAX]
    return {
        "working_for_rows": memory + records + docs,
        "working_for_rows_not_by_named_bots": memory_others + records + docs_others,
        "working_for_delegators_without_grant": (
            0 if holders is None else sum(p.lower() not in holders for p in counted)
        ),
        "working_for_delegators_capped": len(delegators) > DELEGATORS_READ_MAX,
    }


def _audience(principal: str) -> reach.Audience:
    """The audience a grant's group principal reads as."""
    if principal.startswith(GROUP):
        return reach.Audience("group", principal.removeprefix(GROUP))
    return reach.Audience("everyone" if principal == EVERYONE else "public")


async def _grants(org: str, namespace: str, *, collection: bool) -> dict[str, Role]:
    """Each subject's role on the namespace from its live grants: a collection's on it and
    the collections above, as sharing reads them."""
    names = (await sharing.tree(org)).lineage(namespace) if collection else [namespace]
    ranks = sharing.reach_map(namespace, await grants_repo.lineage_grants(org, names))
    return {s: role for s, rank in ranks.items() if (role := rank_role(rank)) is not None}


async def apply(org: str, namespace: str, change: Plan, preview_sha256: str, *, actor: str) -> None:
    """Store the confirmed change, journalled, then its audit row: what each changed field
    held and holds, the counts and the value that confirmed it ('' for a change that needs
    none). The row keeps every name of a changed default label, and a reader of it is
    named the ones it reads (`label_settings_audit.scoped_label_subject`). The caller
    compared the value and holds the account lock; nothing is compared again."""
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
    log.info("label settings changed on %s/%s", log_value(org), log_value(namespace))


def _journalled(org: str, namespace: str, facts: NamespaceLabelFacts) -> dict[str, Any]:
    """The row as the journal compares it: `declassify_role` by its class, `admin` or a
    `group`'s role, which widens who may declassify; who that group admits is a grant's to
    record."""
    return {
        "org": org,
        "namespace": namespace,
        "default_label": list(facts.default_label),
        "working_for": list(facts.working_for),
        "declassify_role": "group" if facts.declassify_role.startswith(GROUP) else "admin",
        "label_person_writes": facts.label_person_writes,
        "declassify_review": facts.declassify_review,
    }


def _shown(value: Any) -> Any:
    return list(value) if isinstance(value, tuple) else value


async def settings_out(
    org: str, namespace: str, facts: NamespaceLabelFacts | None = None
) -> LabelSettingsOut | None:
    """The settings as the caller reads them back, None while each holds its default
    (`settings_out_of`)."""
    if facts is None:
        facts = (await namespace_labels.settings_of(org, [namespace]))[namespace]
    return (await settings_out_of(org, {namespace: facts})).get(namespace)


async def settings_out_of(
    org: str, facts: Mapping[str, NamespaceLabelFacts]
) -> dict[str, LabelSettingsOut]:
    """The settings of each namespace of `facts` that sets one, as the caller reads them
    back: the default label's namespaces the caller reads, the others only counted. Each
    label namespace is checked once, however many of them name it."""
    defaults = _settings(_DEFAULTS)
    kept = {ns: f for ns, f in facts.items() if _settings(f) != defaults}
    named = sorted({k for f in kept.values() for k in f.default_label})
    readable = {k for k in named if await authz.row_reach(org, k)}
    return {
        ns: LabelSettingsOut(
            default_label=[k for k in f.default_label if k in readable],
            default_label_hidden=sum(k not in readable for k in f.default_label),
            working_for=list(f.working_for),
            declassify_role=f.declassify_role,
            label_person_writes=f.label_person_writes,
            declassify_review=f.declassify_review,
        )
        for ns, f in kept.items()
    }


def _settings(facts: NamespaceLabelFacts) -> tuple[Any, ...]:
    return tuple(getattr(facts, f) for f in namespace_labels.SETTINGS_FIELDS)


__all__ = [
    "CHANGED_EVENT",
    "DELEGATORS_READ_MAX",
    "PREVIEWED",
    "TABLE",
    "Plan",
    "apply",
    "person_fields",
    "plan",
    "sent",
    "settings_out",
    "settings_out_of",
]
