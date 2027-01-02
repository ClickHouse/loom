"""knowledge.source.worker_assign: a namespace administrator names the worker subject
that may sync one document source into a namespace.

A worker has no person to own a source and no credential Loom may hold: the host's tool
channel adds the credential. So the assignment names only who syncs (the worker
subject), through which reader and which of the host's connections, and the documents.
It writes no document and starts no turn.

The copies will live in the namespace itself, read by every reader of it, or with
`access: mirrored` in the namespace's mirror, each read by the readers its upload's
access list admits, so the audience is fixed where the source is assigned, never by the
worker subject itself. A mirrored assignment is written only once every live process
stores access lists. A call that leaves `access` out keeps the held source's access and
its `permission_lag_bound_s` (`_kept`), and one that leaves `discover_org_wide` out keeps
`discover_org_wide`. A call that sends another access switches the source (`_Plan.switch`): its
copies at the previous home are retired, and its next turn, a full one once they are
gone, sends every document to the new home. A switch to `mirrored` narrows who reads the
copies and applies at once, then splits the decisions people stood behind so that the
versions only the source's documents support move to decisions only each document's
readers see (`_narrow_decisions`). One to `namespace` widens it, so the call confirms it
with the `preview_sha256` its preview answered (`_hash_of`). A new mail source is read
per thread by its mailbox's delegates or members when `access` is left out, so it needs
the namespace's mirror as any mirrored source does; one sent `access: namespace` widens
that, so it is confirmed the same way (`_wide_mail_hash`), and so is a held source every
reader of the namespace reads that the call makes a mail source (`_made_mail`). The
subject's kind decides the place (`_require_place`). An agent's subject syncs only the
agent's own namespace, and not while the agent has lent it to another agent
(`grants.share_agent` refuses the other way round). Any other subject, a service account
that runs a worker for a team, syncs only a namespace no workload trust made for an
agent and that takes a shared source: its readers are the audience, as for a source
added to the namespace.
Add and change are one op, since a host applies its wanted state repeatedly: a call
that changes nothing writes nothing. Binding a source to a profile digest is a person's
act, so over MCP only a call that keeps the digest the source is bound to is served
(`assign_person_fields`, checked again under the lease). `knowledge.source.update`
pauses and resumes an assignment through `set_paused`, and sets its `discover_org_wide`
through `set_discovery`, under the rule a re-sent assignment has.

The contract fields (`contract_admin.CONTRACT_FIELDS`) are checked as
knowledge.source.update checks them, against the source as the assignment leaves it.
They are written to the source's card under the same lease, after the registry row
(`catalog_admin.write_changes`).

A new profile digest on an assigned source approves a revision of its spec: it is
refused until the revision qualified under its own digest on a worker that holds both
(`conformance.revision_refusal`) and its record proves each rung an admin chose on the
card for a data set the revision declares, and each rung sent (`contract_admin.changes`
with `kept_rungs`). A rung no admin chose is computed from the proven words, so it
follows the revision's. After the registry row, the assignment writes the revision's
report, declared contract and link pattern as the assigned spec's into the sync state,
read again there so it keeps the full turn an access switch asked for
(`conformance.approved`).

A table or push source's owner webhook and `derived` flag live on its card too
(`source_push_turns.card_fields`): the assignment writes the columns that change in the
one card row it writes for the contract fields, and a call that leaves a field out keeps
the card's. A `push` source is assigned with the push contract
(`source_push_turns.validate_push_registration`), once every live process runs
`OWNER_WEBHOOK_MIGRATION`.

knowledge.source.worker_assign_preview takes the assignment's input, makes the same
checks through the same functions (`_request`, `_planned`, `card_fields`) and answers
what the assignment would do and who would read the copies. It takes no lease and writes
nothing.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import timedelta
from types import MappingProxyType
from typing import Any, NamedTuple, TypeGuard

import pydantic

from server.auth import agents, claim_codes, machines
from server.auth.context import caller_in
from server.auth.fail_closed import private_answer
from server.core import ch, governance_journal, instances, request_work
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.diagnostics import private_work
from server.core.errors import (
    AuthInsufficientError,
    BadConfigError,
    SourceReplacedError,
    SourceRetiringError,
    SourceWorkerNamespaceSharedError,
    ValidationError,
)
from server.core.read_envelope import Applied
from server.identity.app import collection_readers, direct_roles
from server.identity.domain import widening
from server.knowledge.api.models_contract import TermsInput
from server.knowledge.api.models_sources import (
    AFFECTED_DECISIONS_MAX,
    LOSING_REACH_MAX,
    AccessSwitch,
    AffectedDecision,
    DecisionSwitchPreview,
    KnowledgeSourceMailbox,
    KnowledgeSourceUpdateOutput,
    KnowledgeSourceWorkerAssignInput,
    KnowledgeSourceWorkerAssignOutput,
    KnowledgeSourceWorkerAssignPreviewInput,
    KnowledgeSourceWorkerAssignPreviewOutput,
    WorkerAssignFields,
)
from server.knowledge.app import (
    catalog_admin,
    collection_wide_ack,
    conformance,
    contract_admin,
    contract_view,
    copy_freshness,
    document_rules,
    mail_access,
    mail_guard,
    mirrors,
    served_counts,
    source_controls,
    source_narrowing,
    source_push_turns,
    source_windows,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.catalog_admin import CardContext
from server.knowledge.app.worker_spec import spec_summaries
from server.knowledge.domain import contract_choice, exposure, mining, mining_defaults, rolling
from server.knowledge.domain import mail_guard as mail_rules
from server.knowledge.domain import source_controls as controls_domain
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain import sources as domain
from server.knowledge.domain.access_list import DISCOVERABILITY_MIGRATION
from server.knowledge.domain.assigned_source import (
    MAPPED_READERS,
    MAX_ASSIGNED_DOCUMENTS,
    MAX_ITEM_ID_BYTES,
    OWNER_WEBHOOK_MIGRATION,
    PUSH_READER,
    AssignedItem,
    AssignedSourceConfig,
    AssignedSourceRefused,
    assigned_bound_s,
    bound_floor_s,
    decode_assigned_source,
    default_bound_s,
    encode_assigned_source,
    runs_mapped_spec,
    with_audience_admission,
    with_options,
    with_reads_as,
)
from server.knowledge.domain.audience_admission import Enrolment
from server.knowledge.domain.mail_guard import MailConfig, named_mailboxes
from server.knowledge.domain.source_contract import Terms
from server.knowledge.domain.source_passes import copies_labelled
from server.knowledge.domain.sources import (
    DEFAULT_IDENTITY_KIND,
    MIRRORED_ACCESS,
    NAMESPACE_ACCESS,
    GroupEvidence,
    KnowledgeSource,
)
from server.knowledge.store import sources as store
from server.knowledge.store.catalog import CardRow
from server.knowledge.store.source_retirements import ACCESS_CHANGED
from server.memory.app import decision_moves, decision_narrowing
from server.memory.domain.decision_scope import DECISION_SCOPE_MIGRATION
from server.observability import degradations
from server.observability.invocation import call_transport
from server.settings import PERMISSION_LAG_CAP_SETTING, settings

log = logging.getLogger(__name__)

# What a change keeps: another worker subject, reader or connection is another source,
# whose copies need a new id.
_FIXED = ("reader", "ref")


async def access_lists_stored() -> bool:
    """Whether every live process stores the access list a mirrored source's upload
    carries (`ACCESS_LISTS_MIGRATION`), which every claim and every ops.capabilities call
    asks: read at most once per `instances.FLEET_CACHE_S` per process, False on a failed
    read. An assignment's own gate reads the fleet afresh (`_planned`)."""
    return await instances.fleet_at_cached(domain.ACCESS_LISTS_MIGRATION)


def _registration(
    input: WorkerAssignFields,
) -> tuple[AssignedSourceConfig, tuple[AssignedItem, ...]]:
    """The assignment as sent, checked; BAD_CONFIG names the fields refused, never
    their values."""
    try:
        config = AssignedSourceConfig(
            version=1,
            reader=input.reader,
            ref=input.ref,
            generation=input.generation,
            profile_digest=input.profile_digest,
            selection=input.selection,  # type: ignore[arg-type]  # the model refuses another
            changed_since=input.changed_since,
            max_documents=input.max_documents,
            paused=input.paused,
            permission_lag_bound_s=input.permission_lag_bound_s,
        )
    except pydantic.ValidationError as e:
        fields = sorted({str(error["loc"][0]) for error in e.errors()})
        raise BadConfigError(f"the assignment is refused: check {', '.join(fields)}") from None
    if config.permission_lag_bound_s is not None:
        _check_bound(config.permission_lag_bound_s, access=input.access)
    try:
        items = tuple(AssignedItem(id=item.id) for item in input.items)
    except pydantic.ValidationError:
        raise BadConfigError(
            "items: an id is text that is not blank, holds no control character and is "
            f"at most {MAX_ITEM_ID_BYTES} bytes"
        ) from None
    limit = min(settings.knowledge_source_max_documents, MAX_ASSIGNED_DOCUMENTS)
    if config.max_documents > limit:
        raise BadConfigError(f"max_documents is at most {limit} on this deployment")
    return config, items


def _check_bound(bound: int, *, access: str | None) -> None:
    """Refuse a sent `permission_lag_bound_s` that is not a mirrored assignment's or lies
    outside the deployment's limits. A bound a held source keeps is not checked again:
    the reader clamps it (`assigned_bound_s`)."""
    if access != MIRRORED_ACCESS:
        raise BadConfigError(
            "permission_lag_bound_s: only a mirrored source has one; send it with "
            "access=mirrored (--access mirrored)"
        )
    if bound < (floor := bound_floor_s()):
        raise BadConfigError(
            f"permission_lag_bound_s is at least {floor} s on this deployment: each list "
            "must be read again before it expires"
        )
    if bound > (cap := int(settings.knowledge_source_permission_lag_max_seconds)):
        raise BadConfigError(
            f"permission_lag_bound_s is at most {cap} s on this deployment, the cap "
            f"{PERMISSION_LAG_CAP_SETTING} sets: send a bound within it, or have a platform "
            "admin raise the cap",
            reason="bound_above_cap",
            setting=PERMISSION_LAG_CAP_SETTING,
            limit=cap,
        )


def _not_home(namespace: str) -> ValidationError:
    return ValidationError(
        f"{namespace!r} is not the own namespace of the agent worker_subject names; an "
        "agent's source is assigned only there",
        code="SOURCE_WORKER_NAMESPACE",
    )


def _trust_of(namespace: str, worker_subject: str) -> str:
    """The trust of the agent `worker_subject` names, when `namespace` is that agent's
    own by name; '' for a subject that is no agent's, whose place the directory decides
    (`_require_place`). An agent's subject anywhere else is refused, and so is no
    subject: an assigned row is the one that names its worker."""
    found = agents.parse(worker_subject)
    if found is None:
        if not worker_subject.strip():
            raise ValidationError(
                "worker_subject names the subject whose token syncs the source",
                code="SOURCE_WORKER_NAMESPACE",
            )
        return ""
    if agents.home_of(worker_subject) != namespace:
        raise _not_home(namespace)
    return found[0]


async def _require_place(org: str, namespace: str, worker_subject: str, trust: str) -> None:
    """Where an assigned source may live, by its worker subject's kind. An agent's
    (`trust` is its trust): the directory row that trust made for it, while the agent
    has lent the namespace to nobody. Any other subject's: a namespace no trust made,
    released ones included, that takes a shared source (`_require_source_namespace`)."""
    if trust:
        if not await store.is_agent_home(
            org, namespace, tag=agents.tag(trust), agent=worker_subject
        ):
            raise _not_home(namespace)
        if await store.lent_by(org, namespace, worker_subject):
            raise SourceWorkerNamespaceSharedError(
                f"the agent of {namespace!r} has lent it to another agent; a source "
                "is assigned once it has taken its shares back"
            )
        return
    # A namespace claimed at sign-up carries the claim's mark, not a trust's: it is a
    # person's own place, which the shared-source check refuses.
    if await store.trust_made(
        org, namespace, prefix=agents.TAG_PREFIX, claim_tag=claim_codes.CLAIMED_TAG
    ):
        raise ValidationError(
            f"{namespace!r} is an agent's own namespace; only that agent's subject syncs "
            "a source there",
            code="SOURCE_WORKER_NAMESPACE",
        )
    await source_ops._require_source_namespace(org, namespace)


async def _require_fleet() -> None:
    """Refuse, 503 `rollout_incomplete`, while a live process of any deployment may run a
    build without the `worker_subject` column: its rewrite would drop the subject
    (docs/architecture/rolling-upgrades.md). An unread fleet refuses too. This gate
    answers before the access lists one, so a mirrored assignment names the same reason
    beside any older build."""
    await machines.require_fleet(ch.get_client(), domain.ASSIGNED_SOURCE_MIGRATION)


def _kept(request: _Request, held: KnowledgeSource) -> KnowledgeSource:
    """The row of an assignment sent without `access`: the held source keeps who reads its
    copies and its `permission_lag_bound_s`, so a pause or a change of its items never
    switches it or resets the bound. A held row this build does not read keeps the sent
    row, which `_change` refuses as replaced."""
    try:
        was, _items = decode_assigned_source(held)
    except AssignedSourceRefused:
        return request.row
    sent = request.row
    return encode_assigned_source(
        org=sent.org,
        namespace=sent.namespace,
        name=sent.name,
        source_id=sent.source_id,
        worker_subject=sent.worker_subject,
        registrant=sent.registrant_subject,
        access=held.access,
        config=request.config.model_copy(
            update={"permission_lag_bound_s": was.permission_lag_bound_s}
        ),
        items=request.items,
        discover_org_wide=sent.discover_org_wide,
        identity_stream=sent.identity_stream,
        identity_kind=sent.identity_kind,
    )


def _change(held: KnowledgeSource, row: KnowledgeSource, registrant: str) -> KnowledgeSource | None:
    """The version row that turns the assignment `held` into `row`, or None when they
    say the same. Refused for anyone but the subject that assigned it, and when the
    worker subject, reader or connection differs. Another access is a change: the
    switch `_planned` names."""
    if held.registrant_subject != registrant:
        raise AuthInsufficientError(
            f"source {held.name!r} is managed by {held.registrant_subject}; only that "
            "subject changes it",
            code="SOURCE_MANAGED_BY_REGISTRANT",
        )
    replaced = SourceReplacedError(
        f"source {held.name!r} is assigned to another worker subject, reader or connection; "
        "remove it and assign the new source under another name"
    )
    try:
        was, was_items = decode_assigned_source(held)
    except AssignedSourceRefused:
        # A stored assignment this build does not read is never changed in place.
        raise replaced from None
    now, now_items = decode_assigned_source(row)
    if held.worker_subject != row.worker_subject or any(
        getattr(was, field) != getattr(now, field) for field in _FIXED
    ):
        raise replaced
    same = (was, was_items, _options(held)) == (now, now_items, _options(row))
    if held.access == row.access and same:
        return None
    # The same registration: its id carries on, so its copies stay its own.
    return domain.same_registration(row, held)


def _options(row: KnowledgeSource) -> tuple[bool, bool, str, GroupEvidence]:
    """The options an assignment, or its registrant's `knowledge.source.update`, sets
    beside its registration."""
    return (row.discover_org_wide, row.identity_stream, row.identity_kind, row.group_evidence)


@dataclasses.dataclass(frozen=True)
class _Request:
    """An assignment as sent, checked before any read: the worker subject's trust, the
    source's name, the configuration, its items and the row it encodes to, and whether
    the call sent `access`, `discover_org_wide`, `identity_stream` and `identity_kind` (a
    row of a call that did not reads the default until `_planned` reads the held source)."""

    trust: str
    name: str
    config: AssignedSourceConfig
    items: tuple[AssignedItem, ...]
    row: KnowledgeSource
    access_sent: bool
    discovery_sent: bool
    identity_stream_sent: bool
    identity_kind_sent: bool
    contract: Mapping[str, Any]  # the contract fields sent, by name
    # Whether the call sends `shape: email_thread`.
    mail_shape: bool = False
    # A mail source sent with no `access`: a new one is read per thread, a held one keeps
    # its own.
    mail_default: bool = False
    # A mail source sent with `access: namespace`: a new one is read by every reader of
    # the namespace only once its preview's `preview_sha256` confirms it.
    wide_mail: bool = False


@dataclasses.dataclass(frozen=True)
class _Switch:
    """A switch of a held source's access: the source as held, and which way."""

    held: KnowledgeSource
    way: AccessSwitch


@dataclasses.dataclass(frozen=True)
class _Plan:
    """What an assignment does to the registry, decided before any write."""

    name: str
    # The row the source holds once the assignment is made: the stored one when the
    # assignment is already as sent.
    row: KnowledgeSource
    # Whether the assignment makes the source, and whether it writes `row`.
    created: bool
    changed: bool
    # The switch of the held source's access the assignment makes; None for none.
    switch: _Switch | None = None
    # The card columns the contract fields change, over `card`, the card the source holds,
    # and `detail`, its sync state (None when the plan read none); {} when they change none.
    card_changes: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    card: CardRow | None = None
    detail: Mapping[str, Any] | None = None
    # The digest of the revision of the source's spec the assignment approves; '' for
    # none. `detail` is then the sync detail the approval leaves.
    approves: str = ""
    # The source as held before the assignment; None for one it makes.
    held: KnowledgeSource | None = None
    # A mail source every reader of the namespace reads that the call makes, new or a held
    # namespace source whose card holds no mail fields yet (`_made_mail`): confirmed as a
    # widening.
    wide_mail: bool = False


# What a deployment with mirrored sources off refuses of a new mail source sent with no
# `access` (`sources.mirror_refusal`).
_MAIL_DEFAULT = (
    "a mail source, read per thread by its mailbox's delegates or members unless it is "
    "sent access=namespace with its preview's preview_sha256,"
)


def _request(input: WorkerAssignFields) -> _Request:
    """The checks an assignment and its preview make before any read, in one order."""
    registrant = caller_in(input.org)
    if not registrant:
        # With sign-in off no subject assigns, and so none could later be held to it.
        raise AuthInsufficientError("a signed-in namespace administrator assigns a source")
    if input.worker_subject == registrant:
        raise AuthInsufficientError(
            "a worker subject does not assign a source to itself",
            code="SOURCE_WORKER_SELF_ASSIGNED",
        )
    trust = _trust_of(input.namespace, input.worker_subject)
    name = domain.normalize_name(input.name)
    if not domain.valid_name(name):
        raise ValidationError(
            "source name: 2-32 lower-case letters, digits, - or _, starting with a letter",
            code="BAD_NAME",
        )
    if input.reader == PUSH_READER:
        source_push_turns.validate_push_registration(input)
    config, items = _registration(input)
    mail_shape = input.shape == mail_rules.SHAPE
    mail_default = input.access is None and mail_shape
    wide_mail = input.access == NAMESPACE_ACCESS and mail_shape
    try:
        row = encode_assigned_source(
            org=input.org,
            namespace=input.namespace,
            name=name,
            source_id=str(uuid.uuid4()),
            worker_subject=input.worker_subject,
            registrant=registrant,
            access=input.access or (MIRRORED_ACCESS if mail_default else NAMESPACE_ACCESS),
            config=config,
            items=items,
            discover_org_wide=bool(input.discover_org_wide),
            identity_stream=bool(input.identity_stream),
            identity_kind=input.identity_kind or DEFAULT_IDENTITY_KIND,
        )
    except AssignedSourceRefused:
        raise BadConfigError(
            "items: distinct ids, one or more for `selected` and exactly one for `listed`"
        ) from None
    return _Request(
        trust=trust,
        name=name,
        config=config,
        items=items,
        row=row,
        access_sent=input.access is not None,
        discovery_sent=input.discover_org_wide is not None,
        identity_stream_sent=input.identity_stream is not None,
        identity_kind_sent=input.identity_kind is not None,
        contract=catalog_admin.card_fields_sent(input, contract_admin.CONTRACT_FIELDS),
        mail_shape=mail_shape,
        mail_default=mail_default,
        wide_mail=wide_mail,
    )


async def _planned(request: _Request, *, over_mcp: bool = False) -> _Plan:
    """The checks an assignment and its preview make against what is stored, in one
    order, and what the assignment then writes. It writes nothing itself. An assignment
    `over_mcp`, under the sources lease, reads the held source as its person check did
    (`_require_bound_over_mcp`)."""
    row = request.row
    held: KnowledgeSource | None
    with sequential_reads():
        await _require_place(row.org, row.namespace, row.worker_subject, request.trust)
        await _require_fleet()
        if over_mcp:
            held = await _require_bound_over_mcp(request)
        else:
            held = await store.get_source(row.org, row.namespace, request.name)
    assigned = held if held is not None and domain.is_assigned(held) else None
    if assigned is not None and not request.access_sent:
        row = _kept(request, assigned)
    if assigned is not None:
        # An option the call left out keeps the held source's value.
        row = with_options(
            row,
            discover_org_wide=None if request.discovery_sent else assigned.discover_org_wide,
            identity_stream=None if request.identity_stream_sent else assigned.identity_stream,
            identity_kind=None if request.identity_kind_sent else assigned.identity_kind,
            # Set by other calls (`org.set_identity_source`, `knowledge.source.update`),
            # which an assignment never changes.
            org_identity=assigned.org_identity,
            group_evidence=assigned.group_evidence,
        )
        # The assign op sends no mapping: a re-sent assignment keeps the held one, and a
        # switch to namespace access drops it, since only a mirrored source holds one.
        row = with_reads_as(row, assigned.reads_as if row.access == MIRRORED_ACCESS else {})
        # Its audience admission likewise: kept, and dropped by a switch to namespace access.
        row = with_audience_admission(
            row, assigned.audience_admission if row.access == MIRRORED_ACCESS else ()
        )
        if row.org_identity and not row.identity_stream:
            # Its turns are what keeps the org's memberships within their bound.
            raise ValidationError(
                f"source {request.name!r} is the org's identity source; clear that with "
                "org.set_identity_source before turning its identity stream off",
                reason="org_identity_source",
            )
    # Before the fleet gates on what the assignment asks for (access lists, discovery, an
    # access switch): a change the held source refuses is refused for good, never answered
    # with one of their retries. The gate above answers first, before the held row is read.
    changed = _change(assigned, row, row.registrant_subject) if assigned is not None else None
    await _require_asked(request, row, assigned)
    if assigned is None:
        with sequential_reads():
            await source_ops._require_no_erasure(row.org, row.namespace)
        # A native or sealed source of the name refuses here, as for an add.
        await source_ops._require_free(row.org, row.namespace, request.name)
        plan = _Plan(request.name, row, created=True, changed=True, wide_mail=request.wide_mail)
        return await _with_contract(request, plan)
    switch: _Switch | None = None
    if assigned.access != row.access:
        await machines.require_fleet(ch.get_client(), domain.ACCESS_SWITCH_MIGRATION)
        with sequential_reads():
            if await source_ops._retirement_pending(assigned):
                raise SourceRetiringError(
                    "copies of this source are still being retired; switch it once the "
                    "retirement finishes"
                )
        switch = _Switch(assigned, "narrow" if row.access == MIRRORED_ACCESS else "widen")
    made_mail = request.mail_shape and switch is None and row.access == NAMESPACE_ACCESS
    # `_change` refused a held row this build does not decode.
    approves = decode_assigned_source(assigned)[0].profile_digest != request.config.profile_digest
    # The card the source holds, read once for every step below that weighs it.
    card = (
        await catalog_admin.stored_card(assigned)
        if made_mail or approves or request.contract
        else None
    )
    plan = _Plan(
        request.name,
        changed or assigned,
        created=False,
        changed=changed is not None,
        switch=switch,
        held=assigned,
        card=card,
    )
    if made_mail:
        plan = _made_mail(plan)
    if approves:
        return await _approval(request, plan, assigned)
    return await _with_contract(request, plan, held=assigned)


async def _require_asked(
    request: _Request, row: KnowledgeSource, assigned: KnowledgeSource | None
) -> None:
    """The refusals and fleet gates of what an assignment asks for over the held source
    `assigned`, `row` as it would store it: a mirrored source where mirrored sources are
    off or with `changed_since`, access lists, discovery and a push reader."""
    if row.access == MIRRORED_ACCESS:
        # A resent mirrored assignment is taken, so its worker keeps its turns.
        if assigned is None or assigned.access != MIRRORED_ACCESS:
            what = _MAIL_DEFAULT if request.mail_default else "access: mirrored"
            if refused := source_ops.mirror_refusal(what):
                raise refused
        if request.config.changed_since:
            raise BadConfigError(
                "changed_since: a mirrored source lists every document on each pass, to "
                "read each access list again"
            )
        await machines.require_fleet(ch.get_client(), domain.ACCESS_LISTS_MIGRATION)
    if row.discover_org_wide and not (assigned is not None and assigned.discover_org_wide):
        await machines.require_fleet(ch.get_client(), DISCOVERABILITY_MIGRATION)
    if request.config.reader == PUSH_READER:
        # An older build makes a push turn full by the age of the source's last full
        # listing, and would record an incremental session as its whole set.
        await machines.require_fleet(ch.get_client(), OWNER_WEBHOOK_MIGRATION)


def _made_mail(plan: _Plan) -> _Plan:
    """`plan` of a call that sends `shape` to a source every reader of the namespace reads
    and keeps reading, by the card it holds (`plan.card`): one whose card holds no mail
    fields yet becomes a mail source every reader reads, which is confirmed as a new one
    sent `access: namespace` is (`wide_mail`), since a new mail source is read per thread.
    A source that is a mail source already keeps how it is read."""
    made = mail_guard.stored_config(plan.card["mail"] if plan.card else "") is None
    return dataclasses.replace(plan, wide_mail=made)


async def _with_contract(
    request: _Request, plan: _Plan, *, held: KnowledgeSource | None = None
) -> _Plan:
    """`plan` with the card columns the call's contract fields change, checked against the
    source as the plan leaves it, the card it holds (`plan.card`) and its sync state (none
    for a new source)."""
    if not request.contract:
        return plan
    await catalog_admin.require_cards_fleet()
    detail = await source_ops.sync_detail(held) if held is not None else {}
    changes = contract_admin.changes(
        CardContext(plan.row, plan.card, detail=detail), request.contract
    )
    return dataclasses.replace(plan, card_changes=changes, detail=detail)


async def _approval(request: _Request, plan: _Plan, held: KnowledgeSource) -> _Plan:
    """`plan` approving the revision of `held`'s spec the call's digest names: refused
    with the revision's own reason (`conformance.revision_refusal`), then for the first
    rung the revision's record does not prove of those an admin chose on the card it holds
    (`plan.card`) for a data set it declares and those the call sends
    (`contract_admin.changes`); otherwise with the card columns the call's contract fields
    change and the sync detail the approval leaves."""
    digest = request.config.profile_digest
    if request.contract:
        await catalog_admin.require_cards_fleet()
    detail = await source_ops.sync_detail(held)
    if (refused := conformance.revision_refusal(detail, digest)) is not None:
        raise BadConfigError(str(refused), reason=refused.reason, **refused.extra)
    carried = conformance.approved(detail, digest)
    changes = contract_admin.changes(
        CardContext(plan.row, plan.card, detail=carried), request.contract, kept_rungs=True
    )
    return dataclasses.replace(plan, card_changes=changes, detail=carried, approves=digest)


async def _sync_detail(plan: _Plan) -> Mapping[str, Any]:
    """The sync state the assignment `plan` is decided on: the one the plan read, which
    carries the approval of a revision it approves, so an answer's terms and its contract
    come from one detail; else the stored one, none for a source the assignment makes."""
    if plan.detail is not None:
        return plan.detail
    return {} if plan.created else await source_ops.sync_detail(plan.row)


async def _approve(row: KnowledgeSource, digest: str) -> dict[str, Any]:
    """Write the approval of the revision `digest` of `row`'s spec into its sync state,
    read again under the sources lease the caller holds, so it keeps what the call wrote
    before it, the full turn an access switch asks for among them
    (`conformance.approved`); the detail written."""
    state = await source_ops._read_state(row)
    detail = conformance.approved(domain.json_object(state.get("detail", "")), digest)
    await store.write_state(
        row.org,
        row.namespace,
        row.name,
        source_id=row.source_id,
        state_value=state.get("state_value", ""),
        detail=detail,
    )
    return detail


def _hash_of(held: KnowledgeSource, row: KnowledgeSource, grants: list[tuple[str, str]]) -> str:
    """The `preview_sha256` of the switch of `held` to `row`'s access: the source, the
    version it switches from, the access it takes and `grants`, the live grants made on
    the namespace itself (`direct_roles.namespace_grants`), whose holders then read its
    copies. Who reads by another path is not in it: a group's members, a grant on a
    collection the namespace sits under, a service account that inherits its creator's
    grants, a token's own claims. No count either: ingestion moves the counts between the
    preview and the confirm."""
    return widening.decision_hash(
        {
            "op": "knowledge.source.worker_assign",
            "org": held.org,
            "namespace": held.namespace,
            "name": held.name,
            "source_id": held.source_id,
            "version": held.version,
            "access": row.access,
        },
        grants=grants,
    )


def _wide_mail_hash(
    row: KnowledgeSource, mail: Mapping[str, Any], grants: list[tuple[str, str]]
) -> str:
    """The `preview_sha256` of a mail source every reader of the namespace reads that the
    call makes (`_Plan.wide_mail`), over what its preview showed: the source's place,
    name, worker subject, spec digest and access, the mailboxes (sorted) and sender fields
    of the call's mail fields `mail`, and `grants`, as for a switch (`_hash_of`). It names
    no id or version, which a new source has not yet."""
    config, _items = decode_assigned_source(row)
    mailboxes = {str(m).strip().lower() for m in mail.get("mailboxes") or ()}
    return widening.decision_hash(
        {
            "op": "knowledge.source.worker_assign",
            "org": row.org,
            "namespace": row.namespace,
            "name": row.name,
            "worker_subject": row.worker_subject,
            "profile_digest": config.profile_digest,
            "shape": mail_rules.SHAPE,
            "access": row.access,
            "mailboxes": sorted(mailboxes),
            **{f: mail[f] for f in mail_rules.SENDER_FIELDS if f in mail},
        },
        grants=grants,
    )


async def _require_confirmed(plan: _Plan, preview_sha256: str, mail: Mapping[str, Any]) -> None:
    """Refuse a widening sent without the `preview_sha256` of its preview, or with one
    that no longer matches what the switch does now. A mail source every reader of the
    namespace reads that the call makes, new or held, is a widening too: a new one's
    threads are otherwise read per thread, and its hash binds the call's mail fields
    `mail`."""
    if plan.wide_mail:
        row = plan.row
        grants = (
            await direct_roles.namespace_grants(row.org, row.namespace) if preview_sha256 else []
        )
        widening.require_preview(
            preview_sha256,
            _wide_mail_hash(row, mail, grants),
            needs="a mail source every reader of the namespace reads needs the "
            "preview_sha256 of knowledge.source.worker_assign_preview",
        )
        return
    switch = plan.switch
    if switch is None or switch.way != "widen":
        return
    held = switch.held
    # A confirm sent without the hash is refused before anything is read.
    grants = await direct_roles.namespace_grants(held.org, held.namespace) if preview_sha256 else []
    widening.require_preview(
        preview_sha256,
        _hash_of(held, plan.row, grants),
        needs="widening a source to every reader of the namespace needs the preview_sha256 "
        "of knowledge.source.worker_assign_preview for the switch",
    )


async def _owner_card(plan: _Plan, sent: Mapping[str, Any]) -> CardRow | None:
    """The card the owner and mail fields `sent` are written over, with the contract's
    columns: the card the plan read, or the source's stored row, read only when the call
    sent an owner or mail field and the plan read none; none for a source the assignment
    makes."""
    if plan.card is not None or not sent or plan.created:
        return plan.card
    return await catalog_admin.stored_card(plan.row)


def _bound_on(held: KnowledgeSource | None, digest: str) -> TypeGuard[KnowledgeSource]:
    """Whether `held` is an assignment of the worker profile `digest`."""
    return (
        held is not None
        and domain.is_assigned(held)
        and decode_assigned_source(held)[0].profile_digest == digest
    )


async def assign_person_fields(input: KnowledgeSourceWorkerAssignInput) -> tuple[str, ...]:
    """The fields of an assignment only a person gives (`Operation.person_fields`):
    `profile_digest`, unless the source is already assigned exactly that digest, and
    `upstream_rights` `none`, unless the source already declares it. Binding a worker
    profile is a person's act and changing another field of an assignment is not; a name
    with no assigned source is a new binding. Declaring that the upstream restricts no
    items per reader lets every reader of the namespace read the source with no
    acknowledgement, so it is a person's act too; `per_item` only restricts. The
    registration is read as the handler reads it, sequentially, so a replica that has not
    seen a person's rebinding does not admit the digest it replaced. One that cannot be
    read answers as another digest and declaration, so the call is refused, never
    admitted. A reader that runs a mapped spec takes no declaration, so it asks no person
    for one. The read takes no lease, so the handler compares again under it
    (`_require_bound_over_mcp`, `_require_declarer`)."""
    declares = input.upstream_rights == "none" and input.reader not in MAPPED_READERS
    try:
        name = domain.normalize_name(input.name)
        with sequential_reads(), ch.decision_reads():
            held = await store.get_source(input.org, input.namespace, name)
        bound = _bound_on(held, input.profile_digest)
    except Exception as e:  # noqa: BLE001 — an unread registration refuses the call, never admits it
        log.warning("worker_assign person check unread: %s", type(e).__name__)
        return ("profile_digest", "upstream_rights") if declares else ("profile_digest",)
    fields: tuple[str, ...] = () if bound else ("profile_digest",)
    if declares and (held is None or held.upstream_rights.get("value") != "none"):
        fields += ("upstream_rights",)
    return fields


class _Mail(NamedTuple):
    """What an assignment's mail fields write: the card's `mail` column, the journal records
    before and after that write, the mailboxes answered, and the mail fields after the
    call with the sync state they were decided on (None for a call that sends none)."""

    changes: dict[str, Any]
    restrictive: list[governance_journal.Change]
    widening: list[governance_journal.Change]
    mailboxes: list[KnowledgeSourceMailbox] | None
    after: MailConfig | None = None
    detail: Mapping[str, Any] = MappingProxyType({})

    def terms(self, src: KnowledgeSource, admin: Terms | None) -> dict[str, Any]:
        """The Terms line and the outside senders' rule a mail source's answer carries,
        under the admin's terms `admin`, of `src` as the call stores it (its access after
        a switch); {} for a call that sends no mail field."""
        if self.after is None:
            return {}
        return mail_access.terms_answer(
            self.after,
            conformance.declared_terms(src, self.detail),
            admin,
            mirrored=mining.window_refuses(src),
        )


async def _mail(
    plan: _Plan, stored: CardRow | None, sent: Mapping[str, Any], *, write: bool
) -> _Mail:
    """The mail fields `sent` merged over the card `stored` and each mailbox decided on its
    evidence in the sync state the plan is decided on (`_sync_detail`) and fresh facts, 503
    when a person store cannot be read; for a `write`, the 422 of a refused mailbox and the
    journal records. Nothing for no mail field."""
    if not sent:
        return _Mail({}, [], [], None)
    row = plan.row
    detail = await _sync_detail(plan)
    mail = await mail_guard.decide_sent(row.org, stored, sent, detail)
    changes = {"mail": mail.after.as_json()}
    shown = mail_guard.shown(mail.after, mail.entries, mail.verdicts)
    if not write:
        return _Mail(changes, [], [], shown, mail.after, detail)
    mail_guard.require_none_refused(mail.after, mail.verdicts)
    restrictive, widening = mail_guard.journal_changes(row, mail.before, mail.after)
    return _Mail(changes, restrictive, widening, shown, mail.after, detail)


async def _mail_gates(sent: Mapping[str, Any], terms: TermsInput | None, *, person: bool) -> None:
    """Before any read: with `person`, an attestation or an acknowledgement only from a
    person over HTTP; then any mail field only once every live process reads mail sources,
    and a sender field or terms that state `outside_bodies` once every one reads those."""
    if person and mail_guard.person_acts(sent):
        document_rules.require_person("mailbox_attestation")
    if sent:
        await mail_guard.require_fleet(sent)
    await mail_guard.require_terms_fleet(terms)


async def handle_knowledge_source_worker_assign(
    input: KnowledgeSourceWorkerAssignInput,
) -> KnowledgeSourceWorkerAssignOutput:
    request = _request(input)
    sent = catalog_admin.card_fields_sent(input, mail_guard.FIELDS)
    await _mail_gates(sent, input.terms, person=True)
    owner = await source_push_turns.card_fields(input)
    async with source_ops.sources_lease(input.org, input.namespace):
        # Under the lease nothing else writes this namespace's sources, and an agent's
        # share waits for it, so the checks hold until the insert.
        plan = await _planned(request, over_mcp=call_transport() == "mcp")
        await _require_confirmed(plan, input.preview_sha256, sent)
        stored = await _owner_card(plan, {**owner, **sent})
        # Before any write: a refused mailbox, or a switch the fleet cannot store yet,
        # writes nothing.
        mail = await _mail(plan, stored, sent, write=True)
        mined = await _mining_of(input, plan)
        merged = await _merged_switch(plan, mined.switch)
        held = await _held_card(plan, stored)
        plan, ack = await _acknowledged(
            plan, input, card=_card_after(held, mail.after), held_card=held
        )
        if plan.created:
            # A new source starts with a full listing, never on the stamp an earlier
            # source of this name left; reset before the row goes active.
            await store.write_state(
                input.org,
                input.namespace,
                plan.name,
                source_id=plan.row.source_id,
                state_value="",
                detail={},
            )
        queued_at = ""
        if plan.switch is not None:
            queued_at = await _switch_from(plan.switch, plan.row)
        elif plan.held is not None:
            # A declaration or an acknowledgement that ends the withhold asks for the full
            # turn that sends what the turns kept out meanwhile; a switch asked for one.
            await collection_wide_ack.resume(plan.held, plan.row)
        # Before the registry row: a controls row of a source id the registry never held
        # is read as no row.
        switched = await _write_mining(plan, mined, merged)
        if plan.changed:
            await store.insert_assigned_source(plan.row)
        if plan.approves:
            # After the row: a write that fails leaves the new digest with no report,
            # which proves nothing, never the revision's report on the replaced spec.
            plan = dataclasses.replace(plan, detail=await _approve(plan.row, plan.approves))
        # After the registry row: a card row of a source id the registry never held is
        # ignored, while one written before a failed registry write would be read. The
        # contract's columns and the owner and mail fields go in one row. A withdrawn
        # attestation is recorded before the card stops naming it, an added one after.
        await governance_journal.record(mail.restrictive)
        written = await catalog_admin.write_changes(
            plan.row, stored, {**plan.card_changes, **owner, **mail.changes}
        )
        await governance_journal.record(mail.widening)
        if plan.switch is not None:
            # This replica withholds the copies a narrowing left at once; every other
            # within `copy_freshness.STAMP_CACHE_SECONDS`.
            copy_freshness.forget(plan.row.org, plan.row.namespace)
    if ack.acknowledged:
        # After the lease: a grant that landed since the readers were counted stamps it.
        await collection_wide_ack.recheck(plan.row)
    if not plan.created and plan.row.access == NAMESPACE_ACCESS:
        await _move_decisions(plan.row)
    elif plan.switch is not None and plan.switch.way == "narrow":
        await _narrow_decisions(plan.row, queued_at)
    contract = (
        contract_view.view(
            plan.row,
            await _sync_detail(plan),
            contract_choice.card_contract(written or stored),
            admin=True,
        )
        if request.contract or plan.approves
        else None
    )
    # Whether an owner or mail field changed the card: a contract change shows in
    # `contract`.
    owned = catalog_admin.changes_card(stored, {**owner, **mail.changes})
    if input.reader == PUSH_READER and (plan.changed or owned):
        # The owner fields the call sent, '-' for one it left out; of a webhook, whether
        # one is named, never its id.
        log.info(
            "push source registered: namespace=%s name=%s owner_webhook=%s derived=%s",
            plan.row.namespace,
            plan.name,
            bool(owner["owner_webhook"]) if "owner_webhook" in owner else "-",
            owner.get("derived", "-"),
        )
    return KnowledgeSourceWorkerAssignOutput(
        name=plan.name,
        source_id=plan.row.source_id,
        created=plan.created,
        changed=plan.changed or owned or switched,
        mailboxes=mail.mailboxes,
        switch=plan.switch.way if plan.switch is not None else "",
        contract=contract,
        applied=[*mined.applied, *ack.applied],
        mining_origin=mined.origin,
        **mail.terms(plan.row, contract_choice.card_contract(written or stored).terms),
    )


@dataclasses.dataclass(frozen=True)
class _Mining:
    """What an assignment stores of its source's mining: the mining options of a source it
    makes or the switch a later call sends (None for none), the answer's `applied` and the
    origin of a source it made."""

    keys: dict[str, Any] | None = None
    switch: bool | None = None
    applied: list[Applied] = dataclasses.field(default_factory=list)
    origin: str = ""


def _require_minable(input: WorkerAssignFields, plan: _Plan) -> None:
    """Refuse `mine_decisions: true` for a source whose documents are never mined
    (`mining.refuse`, with `mining.refusal`'s sentence). An assignment of its namespace or
    a mirrored one mines: of the per-item sources only a person's connected account is
    never mined, and no assignment is one."""
    mining.refuse(mining.refusal(plan.row), input.mine_decisions)


async def _refuse_windowed(input: WorkerAssignFields, plan: _Plan) -> None:
    """Refuse `mine_decisions: true` for a source a window keeps from ever being mined once
    the assignment is made (`mining.window_refuses`, under `_window_after`), with
    `mining.WINDOWED_NOT_MINED`: checked before any write, at the preview too."""
    if input.mine_decisions and mining.window_refuses(plan.row):
        if await _window_after(plan) is not None:
            mining.refuse(mining.WINDOWED_NOT_MINED, input.mine_decisions)


def _later_switch(input: WorkerAssignFields, plan: _Plan) -> bool | None:
    """The switch a later call sends to a source that may mine; None for the call that
    makes the source, a call that sends none, and a source whose documents are never
    mined."""
    if plan.created or mining.refusal(plan.row):
        return None
    return input.mine_decisions


async def _window_after(plan: _Plan) -> rolling.Rolling | None:
    """The window the held source of `plan` keeps its copies under once the assignment is
    made (`source_windows.window`): under the sync state and card the plan read, with the
    card columns the call changes, when it approves a revision or sends contract fields,
    which change its terms in force; else as stored."""
    if not (plan.approves or plan.card_changes):
        return (await source_windows.windows([plan.row]))[plan.row.source_id]
    card = contract_choice.card_contract({**(plan.card or {}), **plan.card_changes})
    return source_windows.window(plan.row, await _sync_detail(plan), card)


async def _mining_of(input: KnowledgeSourceWorkerAssignInput, plan: _Plan) -> _Mining:
    """The switch the assignment stores in its source's controls, checked before any
    write. The call that makes the source stores the switch sent, else the default for the
    origin of the shape it declares (`mining_defaults.choose`), with the reason; a later
    call stores only a switch it sends that the source does not hold, or holds on by a
    default while a window then bounds its copies (`_window_after`), set by an admin
    (`source_ops.merged_mining`). A sent switch waits for every live process to mine the
    source (503 `rollout_incomplete`, `_mining_gate`); a default is stored once this
    process last saw every live one do so (`fleet_at_cached`, false too when the fleet is
    unread) and before then stores nothing, so the source reads off, and the answer names
    `mining_default_unset` in `degraded`. A source whose documents are never mined stores
    none, and a switch on for a per-item one whose terms bound its copies is refused
    (`mining.WINDOWED_NOT_MINED`); a default it stores is held off (`mining.window_holds`)."""
    _require_minable(input, plan)
    await _refuse_windowed(input, plan)
    sent = input.mine_decisions
    gate = _mining_gate(plan.row)
    if not plan.created or mining.refusal(plan.row):
        later = _later_switch(input, plan)
        if later is not None:
            await machines.require_fleet(ch.get_client(), gate)
        return _Mining(switch=later)
    origin = mining_defaults.source_origin(plan.row.kind, input.shape)
    if sent is not None:
        await machines.require_fleet(ch.get_client(), gate)
    elif not await instances.fleet_at_cached(gate):
        degradations.partial("knowledge.source.worker_assign", "mining_default_unset")
        return _Mining(origin=origin)
    choice = mining_defaults.choose(
        origin,
        sent,
        refused=False,
        listed=mining_defaults.listed_origins(settings.knowledge_mine_decisions_default_origins),
    )
    return _Mining(
        keys=mining_defaults.switch_options(choice),
        applied=mining_defaults.applied(choice),
        origin=origin,
    )


def _mining_gate(row: KnowledgeSource) -> int:
    """The migration every live process runs before `row`'s switch is stored: the one that
    mines assigned sources, and for a mirrored assignment (`mining.mines_per_item`) the
    latest of it and the one that mines a per-item document into the mirror, which an
    older build refuses and never mines (`DECISION_SCOPE_MIGRATION`). A fleet at the
    latest is at each, so one read answers both."""
    if mining.mines_per_item(row):
        return max(mining.DECISION_MINING_MIGRATION, DECISION_SCOPE_MIGRATION)
    return mining.DECISION_MINING_MIGRATION


async def _write_mining(
    plan: _Plan, mined: _Mining, merged: source_ops.MergedMining | None
) -> bool:
    """Store `mined` in the mining options of `plan`'s source under the sources lease, and
    whether that wrote: a new controls row of the defaults with its keys for a source the
    assignment makes, else `merged`, a later call's switch over the controls the call read
    before its first write (`_merged_switch`)."""
    row = plan.row
    if mined.keys is not None:
        defaults = controls_domain.defaults(row.kind, row.source_id)
        mining_json = json.dumps(mined.keys, sort_keys=True)
        await source_ops.insert_add_controls(
            row, (dataclasses.replace(defaults, mining_json=mining_json), "")
        )
        return True
    return await source_ops.write_mining(row, merged)


async def _merged_switch(plan: _Plan, switch: bool | None) -> source_ops.MergedMining | None:
    """The controls `plan`'s held source stores with a later call's `switch` merged into
    their mining options (`source_ops.merged_mining`), judged as the source the call
    leaves, under the window it is then kept under (`_window_after`); None for no switch,
    the case of every source the assignment makes (`_later_switch`), and for one the
    source holds. Controls this build cannot read refuse the call, with the step the held
    source takes (`stored_as`): a refused switch leaves its access stored. An assignment
    reads them here once, before its first write, and `_write_mining`, which runs after
    the retirement an access change queues, stores this answer: the sources lease the
    assignment holds keeps every other write of the row out until then."""
    if switch is None:
        return None
    return await source_ops.merged_mining(
        plan.row, None, switch, lambda: _window_after(plan), stored_as=plan.held
    )


async def _held_card(plan: _Plan, stored: CardRow | None) -> collection_wide_ack.CardSays:
    """What the card the source holds says (`collection_wide_ack.card_says`): `stored`, the
    card the call read, or else the stored one, read only for a source read
    collection-wide once assigned, where its mail fields and the access columns its worker
    reported decide whether the source needs the acknowledgement, and its mailboxes what
    it exposes. Nothing for a source the assignment makes. An assignment writes the
    card's mail fields, never its access columns."""
    if stored is not None:
        return collection_wide_ack.card_says(stored)
    return (
        collection_wide_ack.CardSays()
        if plan.created
        else await collection_wide_ack.stored_says(plan.row)
    )


def _card_after(
    held: collection_wide_ack.CardSays, mail: MailConfig | None
) -> collection_wide_ack.CardSays:
    """What the source's card says after an assignment, `held` before it: the mail fields
    the call writes (`mail`), else those `held` names, and the access columns as `held`
    records them, which an assignment never writes."""
    return held._replace(mail=mail or held.mail)


def _carried(plan: _Plan) -> KnowledgeSource:
    """The plan's row with the held source's acknowledgement, declaration and due stamp,
    which an assignment encoded again from what it sends does not carry."""
    held = plan.held
    if held is None or not plan.changed:
        return plan.row
    return exposure.with_ack(
        plan.row, ack=held.collection_wide_ack, rights=held.upstream_rights, due=held.ack_due_at
    )


async def _acknowledged(
    plan: _Plan,
    input: WorkerAssignFields,
    *,
    card: collection_wide_ack.CardSays,
    held_card: collection_wide_ack.CardSays,
) -> tuple[_Plan, collection_wide_ack.Registered]:
    """`plan` with the acknowledgement rule applied (`collection_wide_ack.register`) where
    the assignment asks for it (`_asks`): the row carries the held source's
    acknowledgement fields, the declaration sent, and the acknowledgement or the due stamp
    the rule decides. `card` and `held_card` are what the source's card says after the
    assignment and before it (`collection_wide_ack.CardSays`, `_card_after`): its mail
    fields, and whether it records a table profile that ignores the access columns, which
    an assignment never changes. A source that needs neither an acknowledgement nor a
    declaration (its declaration, its card or its access changed) drops the
    acknowledgement it holds, and the due stamp only on a person's call
    (`_unneeded_cleared`). A source that runs a mapped spec stores no declaration, and
    `applied` names the one sent as ignored (`mapped_spec`). A changed field makes the
    plan write the row."""
    carried = _carried(plan)
    row = collection_wide_ack.declared(carried, input.upstream_rights)
    ignored = (
        [
            Applied(
                field="upstream_rights",
                requested=input.upstream_rights,
                served=None,
                reason="mapped_spec",
            )
        ]
        if input.upstream_rights is not None and runs_mapped_spec(carried)
        else []
    )
    _require_declarer(carried, row)
    sent = input.collection_wide_ack
    asks = _asks(plan, carried, row, sent=sent, card=card, held_card=held_card)
    row = _unneeded_cleared(row, by_card=card.needs, person=document_rules.person_over_http())
    registered = (
        await collection_wide_ack.register(
            row,
            sent=sent,
            needs=exposure.needs_ack(row, {}, by_card=card.needs),
            declaration_missing=exposure.needs_declaration(row),
            mailboxes=named_mailboxes(card.mail),
        )
        if asks
        else collection_wide_ack.Registered(row, [])
    )
    if ignored:
        registered = dataclasses.replace(registered, applied=[*ignored, *registered.applied])
    return (
        dataclasses.replace(
            plan, row=registered.src, changed=plan.changed or _ack_moved(plan, registered.src)
        ),
        registered,
    )


def _ack_moved(plan: _Plan, row: KnowledgeSource) -> bool:
    """Whether the assignment of `plan` writes `row` for its acknowledgement fields
    (`collection_wide_ack.ack_fields`): it makes the source, or `row` holds another
    acknowledgement, declaration or due stamp than the held source. The assignment and its
    preview both answer `changed` by it."""
    held = plan.held
    return held is None or (
        collection_wide_ack.ack_fields(row) != collection_wide_ack.ack_fields(held)
    )


def _require_declarer(carried: KnowledgeSource, row: KnowledgeSource) -> None:
    """403 `person_only` unless a person over HTTP makes the declaration `row` holds and
    `carried`, the source as it stands, does not, when it declares `none`: every reader of
    the namespace then reads the source with no acknowledgement. Checked under the lease,
    after MCP's person check (`assign_person_fields`) read the source without it."""
    if row is not carried and row.upstream_rights.get("value") == "none":
        document_rules.require_person("upstream_rights")


def _asks(
    plan: _Plan,
    carried: KnowledgeSource,
    row: KnowledgeSource,
    *,
    sent: str | None,
    card: collection_wide_ack.CardSays,
    held_card: collection_wide_ack.CardSays,
) -> bool:
    """Whether the assignment of `plan` asks for the acknowledgement rule on `row`,
    `carried` with the declaration sent made: where it makes the source, widens who reads
    it, changes its declaration, sends an acknowledgement (`sent`), adds a root to what an
    acknowledged source exposes (`collection_wide_ack.outgrown`, a mailbox for a mail
    source) or makes it need the acknowledgement the held source did not (the mail it
    adds). `card` and `held_card` are what the source's card says after the assignment
    and before it. A declaration the source holds already asks nothing, so a re-send
    keeps its state."""
    if plan.created or row is not carried or sent is not None:
        return True
    if plan.switch is not None and plan.switch.way == "widen":
        return True
    held = plan.held
    if held is not None and collection_wide_ack.outgrown(
        held,
        _unneeded_cleared(row, by_card=card.needs),
        held_mailboxes=named_mailboxes(held_card.mail),
        mailboxes=named_mailboxes(card.mail),
    ):
        return True
    needed = held is not None and exposure.needs_ack(held, {}, by_card=held_card.needs)
    return exposure.needs_ack(row, {}, by_card=card.needs) and not needed


def _unneeded_cleared(
    row: KnowledgeSource, *, by_card: bool, person: bool = False
) -> KnowledgeSource:
    """`row` less the acknowledgement and due stamp it holds when it needs neither an
    acknowledgement nor a declaration, its card saying it needs one (`by_card`) or not.
    Only a call a `person` makes over HTTP (`document_rules.person_over_http`) drops the
    due stamp: a stamp withholds the source until a person acts, so a bot's, a service
    account's or an agent's re-send of its assignment leaves it as it stands. A mirrored
    source keeps it too, since it withholds nothing there (`exposure.takes_ack`), and a
    call that switches the source back to namespace access would otherwise serve it with
    no stamp and no person having acted."""
    if exposure.needs_ack(row, {}, by_card=by_card) or exposure.needs_declaration(row):
        return row
    return exposure.with_ack(row, ack={}, due="" if person else None)


async def _as_stored(
    plan: _Plan,
    carried: KnowledgeSource,
    row: KnowledgeSource,
    *,
    card: collection_wide_ack.CardSays,
    held_card: collection_wide_ack.CardSays,
) -> KnowledgeSource:
    """`row`, `carried` with the declaration sent made, as the assignment stores it for a
    call that sends no hash, which a preview's `access_rule` states and its `changed`
    weighs (`_ack_moved`): cleared of what it no longer needs as the caller's assignment
    clears it (`_unneeded_cleared`), and, where the assignment asks for the
    acknowledgement rule (`_asks`, a mailbox added to a mail source's card, which says
    `card` after the call and `held_card` before) and the source needs an acknowledgement
    or a declaration, stored due as the rule stores it for any call but a person's with
    the hash (`collection_wide_ack.stored_due`)."""
    cleared = _unneeded_cleared(row, by_card=card.needs, person=document_rules.person_over_http())
    if not _asks(plan, carried, row, sent=None, card=card, held_card=held_card):
        return cleared
    needs = exposure.needs_ack(cleared, {}, by_card=card.needs)
    if not needs and not exposure.needs_declaration(cleared):
        return cleared
    return collection_wide_ack.stored_due(cleared, kept=await collection_wide_ack.keeping())


async def _who_reads(
    row: KnowledgeSource, *, card: collection_wide_ack.CardSays, readers: _Readers
) -> dict[str, Any]:
    """A preview's Who reads answer for `row`, the declaration sent made, its card saying
    `card` after the assignment: the offers (`paths`) and, when an offer needs the
    acknowledgement, what the source exposes (a mail source's mailboxes), its readers and
    the hash that acknowledges both."""
    mirrors_on = source_ops.mirror_refusal("access: mirrored") is None
    offers = await collection_wide_ack.assign_paths(row, by_card=card.needs, mirrors_on=mirrors_on)
    answer: dict[str, Any] = {"paths": collection_wide_ack.wire_paths(offers)}
    if any(o.needs_ack for o in offers):
        shown = await collection_wide_ack.preview(
            row, adding=True, mailboxes=named_mailboxes(card.mail), readers=await readers()
        )
        answer |= shown.answer()
    return answer


class _Readers:
    """The readers of a preview's namespace (`collection_readers.readers`), read at most
    once however many of its answers show them."""

    def __init__(self, org: str, namespace: str) -> None:
        self._where = (org, namespace)
        self._found: collection_readers.Readers | None = None

    async def __call__(self) -> collection_readers.Readers:
        if self._found is None:
            self._found = await collection_readers.readers(*self._where)
        return self._found


async def _require_bound_over_mcp(request: _Request) -> KnowledgeSource:
    """The source an assignment over MCP changes, read under the lease; refused when it
    is no longer bound to the digest the call sends. MCP's person check
    (`assign_person_fields`) admitted the call on the source it read before the lease,
    and a person may have rebound or removed the source since: writing the call then
    would put back the digest that person moved away from. The plan reads the source
    from here, before its checks of a new digest's revision, which would otherwise
    answer for a field MCP never serves. Its read is a decision statement, as the person
    check's is."""
    with sequential_reads(), ch.decision_reads():
        held = await store.get_source(request.row.org, request.row.namespace, request.name)
    if _bound_on(held, request.config.profile_digest):
        return held
    # The MCP transport adds the `instead` text its own person-field check answers
    # (`person_field_instead`).
    raise AuthInsufficientError(
        "knowledge.source.worker_assign with profile_digest is not callable on this MCP "
        "connection: the source was bound to another digest or removed while the call "
        "waited.",
        code="OP_NOT_ON_MCP",
        fields=["profile_digest"],
    )


async def _switch_from(switch: _Switch, row: KnowledgeSource) -> str:
    """Before the row that switches the held source to `row`'s access is written, under
    the sources lease: queue the retirement of the copies at the previous home, filed with
    the held row so it names that home, and ask for a full turn, which starts once the
    entry is cleared and sends every document to the new home. Written first, so a row
    write that fails leaves copies retired and sent again to the home they had, never
    copies a narrowing left in the namespace with no entry that withholds them. A
    narrowing's request marks, in the same state write, the split of its kept decisions
    owed (`source_narrowing.SPLIT_OWED`), so the copy age scan splits what the runs leave
    whichever build retires the copies; a narrowing also cancels the pending retention
    change of a source that takes retention no more. The time the entry was queued, which
    names the switch's change (`source_narrowing`)."""
    held = switch.held
    queued_at = source_ops._now_iso()
    await source_ops._queue_retirement(held, reason=ACCESS_CHANGED, queued_at=queued_at)
    owed = {source_narrowing.SPLIT_OWED: queued_at} if switch.way == "narrow" else None
    await source_ops.request_full_turn(row, changes=owed)
    if domain.retention_governed(held) and not domain.retention_governed(row):
        await source_controls.cancel_pending_retention(held)
    return queued_at


async def _move_decisions(row: KnowledgeSource) -> None:
    """After an assignment of `row`, a collection-wide source, is stored: the decisions
    mined from its copies in the namespace's mirror, while it was per item, retire, or,
    when a person stood behind them, move into the namespace with their ids and keys
    (`decision_moves.widen`), so a widening moves them and a later assignment moves what
    an earlier one left. The widening starts its retires and moves within a budget
    (`decision_moves.SWITCH_BUDGET_S`) and leaves the rest `later`, as it does a decision
    whose documents may still be on their way to the namespace (`_copies_in_transit`).
    One left, for that or any other reason, the mirror unread included, is logged and
    named `decisions_left` in `degraded`: the assignment stands, and the next one tries
    it again."""
    try:
        mirror = await mirrors.live_mirror(row.org, row.namespace)
        # The moves read and write the mirror's rows: only on a request marked as one
        # that does.
        if not mirror or not request_work.mark_mirrored():
            return
        # Read before the widening reads the copies, so a switch still sending them is
        # never taken for one that has sent them.
        in_transit = await _copies_in_transit(row)
        with private_work():
            out = await decision_moves.widen(
                row.org,
                mirror=mirror,
                collection=row.namespace,
                source_name=row.name,
                source_id=row.source_id,
                in_transit=in_transit,
            )
    except Exception as e:  # noqa: BLE001 — the assignment is stored; its decisions stay put
        log.warning("source %s: decisions not moved: %s", row.name, e)
        degradations.partial("knowledge.source.worker_assign", "decisions_left", e)
        return
    if out.left:
        log.warning("source %s: decisions left in the mirror: %s", row.name, sorted(out.left))
        degradations.partial("knowledge.source.worker_assign", "decisions_left")


async def _copies_in_transit(row: KnowledgeSource) -> bool:
    """Whether `row`'s copies may still be on their way to its namespace: the retirement
    of those at its previous home is queued, which the full turn a switch asks for waits
    for, or that turn has not completed its listing (`schedule.full_listing_owed`).
    Until then a document with a copy in neither store may be one not sent yet, not one
    that left the source."""
    with sequential_reads():
        if await source_ops._retirement_pending(row):
            return True
    return schedule.full_listing_owed(schedule.turn_state(await source_ops.sync_detail(row)))


async def _narrow_decisions(row: KnowledgeSource, queued_at: str) -> None:
    """After a narrowing to `row` is stored, under the switch queued at `queued_at`: its
    unreviewed decisions retire, and each decision a person stood behind is split, the
    versions only its documents support moving to decisions of the namespace's mirror
    (`source_narrowing.split_decisions`), starting none after
    `decision_moves.SWITCH_BUDGET_S`, as a widening does. One that could not, or had no
    time to, is named `decisions_left` in `degraded`, and so is every one while not every
    live server reads a scoped decision key (`waiting`): the switch stands, and the
    retirement of the copies the switch left runs the split again before it retires them,
    and the copy age scan after, while the switch's mark says it is owed (`_switch_from`).
    The note names each decision left for a person, not a rerun, whose reason the
    namespace's own rows decide (`_named_for_a_person`), which stays readable to the
    whole namespace once the copies retire, and names none the mirror's rows leave.
    The other sources' documents the run took off a decision and left unasked to be mined
    again (`Narrowed.unasked`) are counted as `documents_unasked`: their edges left with
    the decision, so no later run finds them. A split another run holds is left to it
    (`running`). The notes are the run's one report: the split marks the request as one
    that reads a mirror, whose log lines are dropped."""
    deadline = time.monotonic() + decision_moves.SWITCH_BUDGET_S
    try:
        out = await source_narrowing.split_decisions(
            row, queued_at, lambda: time.monotonic() >= deadline
        )
    except Exception as e:  # noqa: BLE001 — the switch is stored; the retirement splits them
        degradations.partial("knowledge.source.worker_assign", "decisions_left", e)
        return
    if out.waiting:
        degradations.partial("knowledge.source.worker_assign", "decisions_left")
    elif out.left:
        degradations.partial(
            "knowledge.source.worker_assign", "decisions_left", _named_for_a_person(out.left)
        )
    if out.unasked:
        n = out.unasked
        degradations.partial(
            "knowledge.source.worker_assign",
            "documents_unasked",
            f"{n} {'document' if n == 1 else 'documents'}",
        )


def _named_for_a_person(left: Mapping[str, str]) -> str:
    """The decisions of `left` (key: why it was left) that wait for a person, not a rerun,
    whose reason the namespace's own rows decide (`decision_narrowing.NAMED_REASONS`), by
    reason: `edited: <key>, <key>; unread: <key>`; '' for none. One left `refused` is
    named no more than one left `busy`: what the mirror holds at its copy's key refused
    it, rows the admin who made the switch may not be admitted to."""
    by_reason: dict[str, list[str]] = {}
    for key, why in sorted(left.items()):
        if why in decision_narrowing.NAMED_REASONS:
            by_reason.setdefault(why, []).append(key)
    return "; ".join(f"{why}: {', '.join(keys)}" for why, keys in sorted(by_reason.items()))


async def _previewed(request: _Request) -> _Plan:
    """`_planned` with no lease held: an assignment can make the source between the read
    that found none and the checks that its name is free and the namespace has room, so a
    call either check refuses is planned again against what is stored now. A name another
    kind of source holds, or a full namespace, is refused again."""
    try:
        return await _planned(request)
    except ValidationError as e:
        if e.to_detail()["code"] not in ("SOURCE_EXISTS", "SOURCE_QUOTA"):
            raise
    return await _planned(request)


async def handle_knowledge_source_worker_assign_preview(
    input: KnowledgeSourceWorkerAssignPreviewInput,
) -> KnowledgeSourceWorkerAssignPreviewOutput:
    """What the assignment `input` would do, by the assignment's own checks. It takes no
    lease and writes nothing, so it describes the moment it read: a change made between
    a preview and the assignment is found by the assignment, under the lease."""
    request = _request(input)
    sent = catalog_admin.card_fields_sent(input, mail_guard.FIELDS)
    # Any admin may preview attestations: the preview writes nothing.
    await _mail_gates(sent, input.terms, person=False)
    owner = await source_push_turns.card_fields(input)
    plan = await _previewed(request)
    _require_minable(input, plan)
    await _refuse_windowed(input, plan)
    stored = await _owner_card(plan, {**owner, **sent})
    mail = await _mail(plan, stored, sent, write=False)
    card = catalog_admin.changes_card(stored, {**owner, **mail.changes})
    switched = await _merged_switch(plan, _later_switch(input, plan)) is not None
    # The held source's acknowledgement fields with the declaration sent made, and what its
    # card says after the assignment: what the stored row then holds.
    carried = _carried(plan)
    declared = collection_wide_ack.declared(carried, input.upstream_rights)
    held = await _held_card(plan, stored)
    after = _card_after(held, mail.after)
    # The row the assignment stores: the rule list and inspect answer for it, so the source
    # then shows it, and the assignment writes it where its acknowledgement fields differ
    # from the held source's (`_ack_moved`).
    as_stored = await _as_stored(plan, carried, declared, card=after, held_card=held)
    config, _items = decode_assigned_source(plan.row)
    rule = source_ops._access_rule(
        as_stored,
        items_shown=True,
        assignment=config,
        by_card=after.needs,
    )
    limits: dict[str, Any] = (
        {
            "permission_lag_bound_min_s": bound_floor_s(),
            "permission_lag_bound_max_s": int(settings.knowledge_source_permission_lag_max_seconds),
            "permission_lag_bound_default_s": default_bound_s(),
        }
        if plan.row.access == MIRRORED_ACCESS
        else {}
    )
    specs = await spec_summaries(
        input.org, input.namespace, [config.profile_digest], judged_on=plan.row
    )
    readers = _Readers(plan.row.org, plan.row.namespace)
    who_reads = await _who_reads(declared, card=after, readers=readers)
    return KnowledgeSourceWorkerAssignPreviewOutput(
        name=plan.name,
        # A new source's id is made by the assignment.
        source_id="" if plan.created else plan.row.source_id,
        created=plan.created,
        # A declaration the source does not hold, or an acknowledgement or due stamp the
        # caller's assignment clears (`_ack_moved`), is a change the assignment writes.
        changed=plan.changed or card or switched or _ack_moved(plan, as_stored),
        access_rule=rule,
        stores_copy=rule.stores_copy is True,
        includes_later_matches=request.config.selection == "listed",
        item_count=len(input.items),
        mailboxes=mail.mailboxes,
        # Under the terms the call sends, else the card's.
        **mail.terms(
            plan.row,
            input.terms.terms()
            if input.terms is not None
            else contract_choice.card_contract(stored).terms,
        ),
        **limits,
        **(await _switch_preview(plan, sent, readers)),
        spec=specs.get(config.profile_digest),
        **who_reads,
    )


async def _switch_preview(
    plan: _Plan, mail: Mapping[str, Any], readers: _Readers
) -> dict[str, Any]:
    """What a preview answers of the switch `plan` makes, as of this read: which way, the
    copies the source holds where they live now (in the namespace, those the caller is
    served: `sources.served_copies`) and, of a mirrored source's, those whose list is past
    its bound, the decisions mined from them that move or retire
    (`decision_moves.dry_run`, of a narrowing `decision_narrowing.preview`, none for a
    caller whose labels may hide a row of the namespace) and the kept decisions a
    narrowing splits that have a version that moves or is stated again, and
    who reads them (`_switch_readers`, the namespace's `readers` the preview reads once).
    {} for no switch. The counts and the list are not in the hash: mining changes them
    while the preview is open. A mail source every reader of the namespace reads that the
    call makes answers its readers and the hash alone, a hash over the call's mail fields
    `mail`: who reads the copies a held one holds does not change."""
    if plan.wide_mail:
        row = plan.row
        grants = await direct_roles.namespace_grants(row.org, row.namespace)
        sha = _wide_mail_hash(row, mail, grants)
        return {"readers": (await readers()).count, "preview_sha256": sha}
    switch = plan.switch
    if switch is None:
        return {}
    held = switch.held
    mirrored = held.access == MIRRORED_ACCESS
    # A mirror's copies are counted only on a request that is marked as reading one.
    if mirrored and not request_work.mark_mirrored():
        return {"switch": switch.way, **(await _switch_readers(switch, plan.row, readers))}
    with sequential_reads(), private_answer(mirrored):
        home = await mirrors.assigned_home(held)
        # In the namespace, those the caller is served; a mirror's, read privately, whole.
        copies = await source_ops.served_copies(held, home) if home else 0
        kept: decision_moves.MoveCounts | None = decision_moves.MoveCounts()
        affected: list[decision_narrowing.Affected] = []
        if home and switch.way == "narrow":
            narrowed = await decision_narrowing.preview(held.org, home, held.name)
            kept, affected = narrowed if narrowed is not None else (None, [])
        elif home:
            kept = await decision_moves.dry_run(
                held.org, home, held.name, source_id=held.source_id if mirrored else ""
            )
        stale = 0
        if home and mirrored:
            cutoff = utc_now() - timedelta(
                seconds=assigned_bound_s(decode_assigned_source(held)[0])
            )
            stale = (await store.count_stale_lists(held.org, home, {held.source_id: cutoff})).get(
                held.source_id, 0
            )
    return {
        "switch": switch.way,
        "copies": copies,
        "access_stale": stale,
        # None where the narrowing's preview withholds the decisions from the caller.
        "decisions": None
        if kept is None
        else DecisionSwitchPreview(
            move=kept.move,
            retire=kept.retire,
            affected=[
                AffectedDecision(
                    memory_key=a.memory_key,
                    scenario=a.scenario,
                    moving=list(a.moving),
                    staying=list(a.staying),
                    rederive=list(a.rederive),
                )
                for a in affected[:AFFECTED_DECISIONS_MAX]
            ],
            affected_total=len(affected),
        ),
        **(await _switch_readers(switch, plan.row, readers)),
    }


async def _switch_readers(
    switch: _Switch, row: KnowledgeSource, readers: _Readers
) -> dict[str, Any]:
    """Who a switch to `row`'s access concerns: the people who read the copies now (a
    narrowing) or will (a widening), the count a collection-wide source's acknowledgement
    records (`readers`, as `collection_readers.readers` reads them). A widening adds the
    hash over the live grants on the namespace that confirms it; a narrowing the grant
    subjects who lose reach (`_losing_reach`), from the same one read of the lineage's
    grants."""
    held = switch.held
    org, namespace = held.org, held.namespace
    if switch.way == "widen":
        grants = await direct_roles.namespace_grants(org, namespace)
        return {"readers": (await readers()).count, "preview_sha256": _hash_of(held, row, grants)}
    line = await collection_readers.lineage(org, namespace)
    granted = await collection_readers.grants_on(org, line)
    found = await collection_readers.readers_in(org, [namespace], grants_read=granted)
    losing, truncated = await _losing_reach(org, line, granted)
    return {
        "readers": found[namespace].count,
        "losing_reach": losing,
        "losing_reach_truncated": truncated,
    }


async def _losing_reach(
    org: str, line: list[str], granted: Sequence[collection_readers.Grant]
) -> tuple[list[str], bool]:
    """The grant subjects who lose reach when a source's copies leave the namespace that
    heads `line`, its lineage as `collection_readers.lineage` reads it: the distinct
    subjects of `granted`, the live grants on it, sorted, at most LOSING_REACH_MAX; and
    whether more read it than are listed. A collection above the namespace is listed only
    where the caller holds viewer there, as `grants.list` needs
    (`collection_readers.listed_to_caller`), and with no request bound every one is; one
    the caller may not list whose grants name a subject not listed marks the list
    truncated, as the cut does."""
    shown = {line[0], *await collection_readers.listed_to_caller(org, line[1:])}
    listed = {subject for place, subject, _rank in granted if place in shown}
    hidden = {subject for place, subject, _rank in granted if place not in shown}
    names = sorted(listed)
    return names[:LOSING_REACH_MAX], len(names) > LOSING_REACH_MAX or bool(hidden - listed)


async def set_paused(src: KnowledgeSource, paused: bool) -> KnowledgeSourceUpdateOutput:
    """Pause or resume the assigned source `src`, for `knowledge.source.update`: the stored
    assignment with the flag changed, under the checks and the rule a re-sent assignment
    has (`_change`), so only the subject that assigned it changes it and a value it
    already holds writes nothing. A resume also needs namespace administration, the role
    a re-sent assignment needs; a pause needs the writer role alone. A pause answers what
    becomes of the copies (`_pause_answer`), read before it is stored, so no read fails a
    pause after its commit and a retry finds the same answer. A resume keeps them."""
    registrant = caller_in(src.org)
    trust = _trust_of(src.namespace, src.worker_subject)
    async with source_ops.sources_lease(src.org, src.namespace):
        with sequential_reads():
            await _require_place(src.org, src.namespace, src.worker_subject, trust)
            await _require_fleet()
            held = await source_ops._source_or_404(src.org, src.namespace, src.name)
        if held.source_id != src.source_id:
            raise SourceReplacedError(
                f"source {src.name!r} was removed and added again; call "
                "knowledge.source.update again for the current source"
            )
        try:
            config, items = decode_assigned_source(held)
        except AssignedSourceRefused:
            # A worker row this build does not read as an assignment is not changed.
            source_ops._require_native(held)
            raise
        row = encode_assigned_source(
            org=held.org,
            namespace=held.namespace,
            name=held.name,
            source_id=held.source_id,
            worker_subject=held.worker_subject,
            registrant=held.registrant_subject,
            access=held.access,
            config=config.model_copy(update={"paused": paused}),
            items=items,
            discover_org_wide=held.discover_org_wide,
            reads_as=held.reads_as,
            identity_stream=held.identity_stream,
            identity_kind=held.identity_kind,
            org_identity=held.org_identity,
            group_evidence=held.group_evidence,
        )
        changed = _change(held, row, registrant)
        if paused:
            answer = await _pause_answer(held)
        else:
            # A resume restarts the worker subject's writes, so it needs the role a
            # re-sent assignment needs, whatever the flag holds now.
            await source_ops.require_source_admin(held.org, held.namespace)
            answer = KnowledgeSourceUpdateOutput(name=held.name, copies="kept")
        if changed is not None:
            await store.insert_assigned_source(changed)
    return answer


async def _pause_answer(held: KnowledgeSource) -> KnowledgeSourceUpdateOutput:
    """What a pause of the assigned source `held` answers of its copies, read before the
    pause is stored, which changes no copy. Nothing verifies a paused source, so the copies
    it holds are withheld and then deleted at the two times its list entry shows
    (`expiring`), and `none` when it holds no copy the caller is served
    (`sources.served_copies`). Of copies that carry their uploads' labels, a caller whose
    labels may hide a document of the namespace, or could not be read
    (`served_counts.counts_whole`, which notes an unread scope and never raises), is
    answered `expiring` with the two times, with no count read and `counts_withheld`, as a
    removal answers `retiring`: whether it holds a copy the caller reads would tell of the
    hidden ones."""
    with sequential_reads():
        home = await mirrors.assigned_home(held)
        counted = not copies_labelled(held) or await served_counts.counts_whole(
            held.org, held.namespace, op="knowledge.source.update"
        )
        # A caller not counted is not told whether it holds a copy it is served.
        holds = bool(home) and (not counted or await source_ops.served_copies(held, home) > 0)
        state = await source_ops._read_state(held) if holds else {}
    if not holds:
        return KnowledgeSourceUpdateOutput(name=held.name, copies="none")
    # The times of the source's list entry, which a pause does not move.
    sync = source_ops._assigned_sync(held, source_ops._state_detail(state), utc_now())
    return KnowledgeSourceUpdateOutput(
        name=held.name,
        copies="expiring",
        copies_withheld_at=sync.copies_withheld_at,
        copies_delete_at=sync.copies_delete_at,
        counts_withheld=not counted,
    )


async def set_discovery(src: KnowledgeSource, on: bool) -> None:
    """Set the assigned source `src`'s `discover_org_wide`, for `knowledge.source.update`:
    the stored assignment with the switch changed, under the rule a re-sent assignment
    has (`_change`), so only the subject that assigned it changes it and a value it
    already holds writes nothing. The caller checks the role and, to turn it on, the
    fleet."""
    async with source_ops.sources_lease(src.org, src.namespace):
        with sequential_reads():
            await _require_fleet()
        held = await source_ops.fresh_under_lease(src, "knowledge.source.update")
        changed = registrant_change(held, discover_org_wide=on)
        if changed is not None:
            await store.insert_assigned_source(changed)


async def set_audience_admission(held: KnowledgeSource, enrolments: tuple[Enrolment, ...]) -> None:
    """Store `enrolments` as the assigned source `held`'s audience admission, in its
    history options, for `knowledge.source.update`, under the rule `set_reads_as` has: the
    caller holds the sources lease, read `held` under it and checked the namespace
    administrator role."""
    try:
        decode_assigned_source(held)
    except AssignedSourceRefused:
        # A worker row this build does not read as an assignment is not changed.
        source_ops._require_native(held)
        raise
    await store.insert_assigned_source(with_audience_admission(held, enrolments))


async def set_reads_as(held: KnowledgeSource, mapping: dict[str, tuple[str, ...]]) -> None:
    """Store `mapping` as the assigned source `held`'s `reads_as`, in its history options,
    for `knowledge.source.update`. The caller holds the sources lease, read `held` under
    it and checked the namespace administrator role: any administrator of the namespace
    maps, not only the subject that assigned it, since the mapping is no part of the
    assignment that subject sends."""
    try:
        decode_assigned_source(held)
    except AssignedSourceRefused:
        # A worker row this build does not read as an assignment is not changed.
        source_ops._require_native(held)
        raise
    await store.insert_assigned_source(with_reads_as(held, mapping))


def registrant_change(held: KnowledgeSource, **options: Any) -> KnowledgeSource | None:
    """The version row that sets `options` (`with_options`) on the assigned source `held`,
    read under the sources lease the caller holds, under the rule a re-sent assignment has
    (`_change`): only the subject that assigned it changes it, and None when it already
    holds them. A worker row this build does not read as an assignment is not changed."""
    registrant = caller_in(held.org)
    try:
        decode_assigned_source(held)
    except AssignedSourceRefused:
        source_ops._require_native(held)
        raise
    return _change(held, with_options(held, **options), registrant)


async def holds_assigned_source(org: str, namespace: str) -> bool:
    """Whether the namespace holds an active source assigned to a worker subject, read
    so that one written on another replica is found."""
    with sequential_reads():
        return await store.holds_assigned(org, namespace)


def worker_assign_audit_subject(
    input: KnowledgeSourceWorkerAssignInput, response: Any
) -> dict[str, Any]:
    """Which source was assigned to whom and whether a row was written; the items and
    the connection stay in the registry. `access`, `permission_lag_bound_s`,
    `discover_org_wide`, `identity_stream`, `identity_kind`, `derived`, `mine_decisions`
    and `upstream_rights` (whose row the source card names its declarer from) are named
    only when the call sent them: a call that leaves one out keeps the held
    source's value, which the registry, the card or the controls hold, but a new source's
    `mine_decisions` is named as its default stored it; of a sent `owner_webhook`, whether
    it names a webhook; of the mail fields, the shape, how many mailboxes, attestations and
    withdrawals were sent, whether `[]` withdrew them all and the acknowledgement, never an
    address (the journal holds each act). A switch of the source's access is named, and
    whether a `preview_sha256` was sent, never its value."""
    sent = {
        field: value
        for field in (
            "access",
            "permission_lag_bound_s",
            "discover_org_wide",
            "identity_stream",
            "identity_kind",
            "derived",
            "mine_decisions",
            "upstream_rights",
        )
        if (value := getattr(input, field)) is not None
    }
    # The contract values an admin set; of the terms' note, only whether one was sent.
    sent |= contract_admin.audited(
        catalog_admin.card_fields_sent(input, contract_admin.CONTRACT_FIELDS)
    )
    for taken in response.get("applied") or ():
        if taken.get("field") == "mine_decisions":
            sent["mine_decisions"] = taken.get("served")
    if input.owner_webhook is not None:
        sent["owner_webhook_set"] = bool(input.owner_webhook)
    if input.shape is not None:
        sent["shape"] = input.shape
    if input.mailboxes is not None:
        sent["mailboxes"] = len(input.mailboxes)
    if input.mailbox_attestations is not None:
        acts = input.mailbox_attestations
        sent["attested"] = sum(not a.withdraw for a in acts)
        sent["withdrawn"] = sum(a.withdraw for a in acts)
        sent["withdrew_all"] = not acts
    if input.mailbox_credential_ack is not None:
        sent["mailbox_credential_ack"] = input.mailbox_credential_ack
    switch = response.get("switch") or ""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "name": response["name"],
        "source_id": response["source_id"],
        "worker_subject": input.worker_subject,
        **sent,
        **({"switch": switch} if switch else {}),
        "preview_sha256_sent": bool(input.preview_sha256),
        "created": response["created"],
        "changed": response["changed"],
    }


__all__ = [
    "access_lists_stored",
    "handle_knowledge_source_worker_assign",
    "handle_knowledge_source_worker_assign_preview",
    "holds_assigned_source",
    "registrant_change",
    "set_discovery",
    "set_paused",
    "set_reads_as",
    "worker_assign_audit_subject",
]
