"""memory.copy_rule.set / list / delete / run.

A copy rule is stored in the namespace it writes into, so that namespace's role checks
govern it and its administrators can list and delete it. It names a source namespace of
the same org, typed conditions and the person who owns it, and is paused until enabled.
Saving and deleting run under one deployment-wide claim a namespace, so the ceiling on
live rules holds and two saves of one id are ordered: the second sees the first's row.

`run` evaluates a rule memory by memory. It reads the rule, the source memories the
conditions select, the destination's rows at their keys and the copies the rule's runs
proposed. A preview writes nothing. A run writes each new match as a proposal under the
owner's name (`copy_ops.copy_one`), up to the rule's bounds of undecided proposals, so
the destination's review decides every copy, and the owner accepts their own only where
its review rule is off, on their own call (`reviewers.reviews_own`). On a
single-user server only this machine reaches, the one user saves and runs rules
(`server.auth.single_user.single_user_subject`) and, with no second person, decides the
copies too (`reviewers.Reviewer.single_user`). Runs of one rule write one at a time,
under a claim on the rule.

Two callers run a rule. Its owner, signed in, runs the revision they previewed. A
service account that writes the destination asks for a run of a rule whose schedule is
live (`copy_rule_unattended.run_unattended`): the run is made on the owner's standing,
reads the source in both the owner's label scope and the account's, so it leaves out the
memories either leaves out (a removal that lapsed for it), and the account's own reach of
the source decides what the answer shows it.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from contextvars import ContextVar
from datetime import datetime
from typing import Any, NamedTuple

from fastapi import HTTPException

import server.memory.store as memory_repo
from server.auth.authz import row_in_scope
from server.auth.context import caller_in, current_auth
from server.auth.machines import fleet_at
from server.auth.namespace_labels import LabelStateUnavailable
from server.auth.own_namespace import person_behind
from server.auth.single_user import acting_subject, single_user_subject
from server.core import audit_label, label_scope, leases, naming, org_quota, request_work
from server.core.ch import get_client
from server.core.datetimes import as_aware_utc, naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import LabelScope
from server.core.listed_names import quoted_name, quoted_scope
from server.core.logging_config import request_id_var
from server.core.principals import subject_in
from server.identity.app.namespace import namespace_is_own, refuse_unwritable_name
from server.identity.app.request_scope import request_scope
from server.identity.app.restricted_access import named_namespaces, note_restricted_access
from server.identity.app.reviewers import person
from server.identity.domain.read_scope import ReadFilters
from server.memory.api.models_copy_rules import (
    CopyRule,
    CopyRuleLastRun,
    CopyRuleRow,
    CopyRuleSchedule,
    MemoryCopyRuleDeleteInput,
    MemoryCopyRuleDeleteOutput,
    MemoryCopyRuleListInput,
    MemoryCopyRuleListOutput,
    MemoryCopyRuleRunInput,
    MemoryCopyRuleRunOutput,
    MemoryCopyRuleSetInput,
    MemoryCopyRuleSetOutput,
)
from server.memory.app.apply import _REFUSED_STATUS
from server.memory.app.copy_ops import (
    Proposed,
    copy_one,
    judged_as_served,
    refuse_blacklisted,
    waits_for_label,
)
from server.memory.app.copy_rule_standing import standing
from server.memory.app.provenance import acting_actor
from server.memory.app.search import pg_validation
from server.memory.domain import team_contribution
from server.memory.domain.copy_outcome import (
    Outcome,
    deciding_copy,
    outcome_with,
    source_exclusion,
    without_hidden_rows,
)
from server.memory.domain.copy_rules import (
    MAX_CANDIDATES,
    MAX_PENDING,
    MAX_RULES,
    RUN_SUBJECT_WITHHELD,
    STOPPED_LISTED,
    CopyRuleConditions,
    LabelBound,
    LabelKey,
    canonical,
    counted_run,
    holds_people_tag,
    matches,
    next_due,
    rules_claim,
    schedule_live,
    served_since,
    served_to_enough,
    stored_conditions,
)
from server.memory.domain.delete_marks import copy_rule_trace
from server.memory.domain.sensitivity import HIGH
from server.memory.domain.trust import hash_is_set
from server.memory.store import copy_rule_runs as run_repo
from server.memory.store import copy_rules as repo
from server.memory.store import receipt_reads
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

# The migration that made loom.memory_copy_rules: a build below it has no erasure step
# for a rule, so none is stored while such a build can run an erasure.
COPY_RULES_MIGRATION = 134  # tests/unit/test_copy_rule_ops.py ties it to the file
# The migration that made loom.memory_copy_rule_runs: a build below it has no erasure
# step for a run row, so a writer of the table checks `fleet_at` with it first.
COPY_RULE_RUNS_MIGRATION = 161  # tests/unit/test_copy_rule_ops.py ties it to the file
# Earlier workers can send a project lesson through another team's generic rule.
PROJECT_ROUTING_MIGRATION = 531


_BUSY = "another change to this namespace's copy rules is being saved; retry shortly"

# The reason of a copy of a decision's or another kind's row whose label would store it
# apart (`label_too_wide` with cause `record`, `labels.label_for_copy`). The owner narrows
# the rule's type, key prefix or tags, or has the destination's default label cover the
# source.
KIND_ROW_APART = "kind_row_apart"
# The label rules' refusals of a copy, each reported as the row's reason.
_LABEL_REFUSALS = frozenset({"label_too_wide", "derived_from_mirror", KIND_ROW_APART})
# Refusals every run makes before any label's bound is judged, of the row and its copy's
# label or of the destination's blacklist, which hand their place on whatever the copy's
# label (`_hands_on`).
_REFUSED_BEFORE_ANY_BOUND = frozenset({KIND_ROW_APART, "blacklisted"})

# How many times a run hands the place of a refused write to the next deferred candidate
# (`_proposals`), so it attempts at most twice `MAX_PENDING` writes.
# not a setting: it follows from the bound of proposals one run writes
HANDED_ON_MAX = MAX_PENDING

# A run's claim on its rule. The evaluation and at most `MAX_PENDING` proposals and
# `HANDED_ON_MAX` refused writes, four statements each, end within the share of the TTL a
# claim's work gets (48 s), and one statement within 18 s.
# not a setting: it follows from the bound of proposals one run writes
RUN_CLAIM_TTL_S = 120


# The refusal of a rule that holds `served_to` while read receipts are off: its save,
# its preview and its run. The dashboard places it on the field by these words.
USAGE_UNAVAILABLE = (
    "a served_to condition needs read receipts, which are turned off on this deployment"
)


def _refuse_without_receipts(conditions: CopyRuleConditions) -> None:
    """Refuse `conditions` that hold `served_to` while read receipts are off, before a
    save stores them or an evaluation reads a memory: with no receipt recorded the
    condition would read as one nothing matches."""
    if conditions.served_to is not None and not settings.read_receipts_enabled:
        raise ValidationError(USAGE_UNAVAILABLE, reason="usage_unavailable")


def _run_claim(org: str, namespace: str, rule_id: str) -> str:
    return "copy-rule-run:" + json.dumps([org, namespace, rule_id])


def _run_busy() -> OverloadedError:
    return OverloadedError("another run of this copy rule is writing; retry shortly")


def run_outcome(made: Evaluated) -> tuple[str, str]:
    """The outcome and reason of a run that evaluated its rule: `waiting` when the rule
    held its bound of the undecided proposals every reader of the destination reads when
    the run started (`Evaluated.bound_full`), so nothing could be proposed, else `ran`.
    The outcome is the same for every viewer, and turns on no proposal a viewer does not
    read: a labelled proposal takes no place under that bound, only under its own label's
    (`LabelBound`). A run that proposed nothing because every place went to a write it
    refused, that failed or whose label held its bound is `ran`: its rows and `reasons`
    say why."""
    if made.bound_full:
        return "waiting", "deferred"
    return "ran", ""


async def store_run(
    stored: dict[str, Any],
    made: Evaluated,
    *,
    trigger: str,
    started_at: datetime,
    outcome: str,
    reason: str,
) -> None:
    """Insert the row of a run of the rule `stored` whose evaluation is `made` into
    `loom.memory_copy_rule_runs`, where it replaces the rule's previous run. The caller
    holds the rule's run claim."""
    org, namespace, rule_id = str(stored["org"]), str(stored["namespace"]), str(stored["rule_id"])
    output = made.whole
    await run_repo.insert(
        run_repo.run_row(
            org=org,
            namespace=namespace,
            rule_id=rule_id,
            from_namespace=str(stored["from_namespace"]),
            revision=int(stored["revision"]),
            trigger=trigger,
            started_at=started_at,
            finished_at=naive_utc_now(),
            outcome=outcome,
            reason=reason,
            # The proposals every reader of the destination reads, whoever ran it or
            # reads the row: a labelled one is counted for none.
            applied=made.applied_shared,
            # The failed writes of the candidates every reader of the source reads, unless
            # a write of the run labelled a copy of a memory of the same name and label
            # columns for some readers of the destination.
            failed=made.failed_plain,
            # After the run: the undecided proposals it found that every reader reads
            # (`output` is the whole answer), and the ones it wrote that every reader
            # reads, each once: a proposal written over one it found is not counted twice.
            pending=output.pending + made.applied_shared - made.replaced,
            version=await run_repo.next_run_version(org, namespace, rule_id),
        )
    )


# The audit subject of the preview or run this request made, which `run_audit_subject`
# requires in place of the answer served: that may withhold the source's counts from its
# caller, and the stored row holds them for the readers of the source. Of the destination it
# holds what the caller was answered (`Evaluated.told`). It lives for one request.
_RUN_SUBJECT: ContextVar[dict[str, Any] | None] = ContextVar("copy_rule_run_subject", default=None)


async def handle_copy_rule_set(input: MemoryCopyRuleSetInput) -> MemoryCopyRuleSetOutput:
    """Store the rule, or replace the caller's own, with the schedule the save leaves
    (`_schedule_left`). A refusal stores nothing. Conditions that hold `served_to` are
    not stored while read receipts are off; a save that leaves a stored rule's
    conditions as they are is not refused for them."""
    if input.from_namespace == input.namespace:
        raise ValidationError("a copy rule reads another namespace than the one it writes into")
    refuse_unwritable_name(input.namespace)
    if input.from_namespace != "*":  # rows stored under `*` may be copied out
        refuse_unwritable_name(input.from_namespace)
    owner = _rule_person(input.org)
    if not owner:
        raise AuthInsufficientError("a person saves a copy rule")
    project = input.enabled and any(
        tag.startswith("project-team:") for tag in input.conditions.tags_all
    )
    floor = PROJECT_ROUTING_MIGRATION if project else COPY_RULES_MIGRATION
    if not await fleet_at(get_client(), floor):
        raise OverloadedError(
            "not every replica serves copy rules yet; retry once the rollout is done",
            retry_after_s=30,
        )
    # The same answer whether the source exists or not.
    if not await row_in_scope(input.org, input.from_namespace, Role.VIEWER):
        raise AuthInsufficientError(
            f"{quoted_name(owner)} cannot read "
            f"{quoted_scope(input.org, input.from_namespace)}; cannot copy from it"
        )
    conditions = canonical(input.conditions)
    # A save is three reads and one insert, four reads for a new rule, which also counts
    # the namespace's live rules; a consent adds the reads of the owner's standing. The
    # TTL is margin for a slow insert.
    async with leases.holding(
        rules_claim(input.org, input.namespace), ttl_s=30, wait_s=5.0
    ) as held:
        if not held:
            raise OverloadedError(_BUSY)
        stored = await repo.find(input.org, input.namespace, input.rule_id)
        now = naive_utc_now()
        if stored is not None and stored["tombstoned_at"] is None:
            if stored["owner"] != owner:
                raise AuthInsufficientError("another person owns this copy rule")
            if stored["from_namespace"] != input.from_namespace:
                raise PreconditionFailedError("a rule keeps its source: delete it and save another")
            revised = stored["conditions"] != conditions
            if revised:
                # A pause, a resume or a schedule change stores no conditions and passes,
                # so the owner can stop the recorded runs of a rule nothing can evaluate.
                _refuse_without_receipts(input.conditions)
            revision, created_at = int(stored["revision"]) + int(revised), stored["created_at"]
            kept = _Schedule() if revised else _stored_schedule(stored)
            schedule = _schedule_left(input, kept, revised=revised, revision=revision, now=now)
            if not revised and bool(stored["enabled"]) == input.enabled and schedule == kept:
                return MemoryCopyRuleSetOutput(rule=_view(stored), revised=False)
        else:
            _refuse_without_receipts(input.conditions)
            if await repo.live_count(input.org, input.namespace) >= MAX_RULES:
                raise PreconditionFailedError(
                    f"a namespace holds at most {MAX_RULES} copy rules: delete one first"
                )
            # Above a deleted rule's revision: a number names one body for the id's life.
            revised, kept = True, _Schedule()
            revision, created_at = (int(stored["revision"]) if stored else 0) + 1, now
            schedule = _schedule_left(input, kept, revised=revised, revision=revision, now=now)
        if schedule.hours and schedule != kept:
            # A new consent time: a pause, a resume or the same consent again stores none.
            await _refuse_without_standing(input, owner, now)
        await repo.insert(
            repo.rule_row(
                org=input.org,
                namespace=input.namespace,
                rule_id=input.rule_id,
                revision=revision,
                owner=owner,
                enabled=input.enabled,
                from_namespace=input.from_namespace,
                conditions=conditions,
                created_at=created_at,
                updated_at=now,
                tombstoned_at=None,
                version=await repo.next_rule_version(input.org, input.namespace, input.rule_id),
                schedule_hours=schedule.hours,
                schedule_revision=schedule.revision,
                schedule_consented_at=schedule.consented_at,
            )
        )
        saved = await repo.find(input.org, input.namespace, input.rule_id)
    if saved is None or saved["tombstoned_at"] is not None:
        raise OverloadedError("the rule was removed while it was being saved; save it again")
    return MemoryCopyRuleSetOutput(rule=_view(saved), revised=revised)


async def _refuse_without_standing(
    input: MemoryCopyRuleSetInput, owner: str, now: datetime
) -> None:
    """Refuse a consent stored at `now` unless `owner` may leave the rule to run with
    nobody present (`standing`). Each refusal names its cause as `reason`."""
    org, source, destination = input.org, input.from_namespace, input.namespace
    if not settings.auth_actually_required():
        # `standing` answers `unverified` here too, but no retry changes this one.
        raise PreconditionFailedError(
            "a schedule needs a deployment that requires sign-in: nothing vouches for its "
            "owner here",
            reason="unverified",
        )
    reason = await standing(org, owner, source, destination, now)
    if reason == "ok":
        return
    if reason == "restricted":
        raise ValidationError("a scheduled run never reads a restricted namespace", reason=reason)
    if reason == "owner_lost_access":
        raise AuthInsufficientError(
            # No apostrophe of its own before the last name: the ledger row's quoted-span
            # rule would pair one with the quote of a name.
            f"a scheduled run reads with the grants of its owner: {quoted_name(owner)} needs "
            f"a viewer grant on {quoted_scope(org, source)} and a writer grant on "
            f"{quoted_scope(org, destination)}; access from the claims of a token or a role "
            "is not enough",
            reason=reason,
        )
    if reason == "owner_revoked":
        raise AuthInsufficientError(
            "the owner's sign-in is revoked or deactivated: a schedule cannot be consented to",
            reason=reason,
        )
    unchecked = BackendUnavailableError(
        "the owner's access could not be checked: nothing was stored"
    )
    unchecked.extra["reason"] = reason
    raise unchecked


class _Schedule(NamedTuple):
    """The three schedule columns of a rule row; the defaults are no schedule."""

    hours: int = 0
    revision: int = 0
    consented_at: datetime | None = None


def _stored_schedule(row: dict[str, Any]) -> _Schedule:
    return _Schedule(
        int(row["schedule_hours"]), int(row["schedule_revision"]), row["schedule_consented_at"]
    )


def _schedule_left(
    input: MemoryCopyRuleSetInput, kept: _Schedule, *, revised: bool, revision: int, now: datetime
) -> _Schedule:
    """The schedule a save leaves on a rule that it leaves at `revision`. `kept` is the
    stored schedule of a live rule whose conditions the save does not change, and none
    otherwise. A consent is stored only for a revision that existed before the call: a
    save that stores a new revision carries none, so the owner saves the revision,
    previews it, then consents to it."""
    if input.schedule_hours is None:
        return kept
    if input.schedule_hours == 0:
        return _Schedule()
    if revised:
        # The refusal stores nothing, so the revision it names does not exist yet.
        raise PreconditionFailedError(
            f"revision {revision} is not stored: save the rule without a schedule, "
            f"preview revision {revision}, then consent to it"
        )
    if input.schedule_revision != revision:
        raise PreconditionFailedError(
            f"the rule is at revision {revision}: preview that revision and consent to it"
        )
    # The same consent sent again keeps the time it was given.
    same = (kept.hours, kept.revision) == (input.schedule_hours, revision)
    return (
        kept
        if same and kept.consented_at is not None
        else _Schedule(input.schedule_hours, revision, now)
    )


async def handle_copy_rule_list(input: MemoryCopyRuleListInput) -> MemoryCopyRuleListOutput:
    """The namespace's live rules by id, or the one named, each with its last
    run and when it is next due. One read of the run rows serves the call,
    by the ids listed, and a namespace with no rule makes none. A run read that fails
    fails the call: a rule whose run state could not be read is never answered as one
    that never ran."""
    if input.rule_id is None:
        rows = await repo.list_live(input.org, input.namespace, MAX_RULES)
    else:
        row = await repo.find(input.org, input.namespace, input.rule_id)
        rows = [row] if row is not None and row["tombstoned_at"] is None else []
    enabled = settings.copy_rule_runs_enabled
    if not rows:
        return MemoryCopyRuleListOutput(unattended_runs_enabled=enabled)
    ids = [str(row["rule_id"]) for row in rows]
    stored = {
        str(run["rule_id"]): run
        for run in await run_repo.for_namespace(input.org, input.namespace, ids)
    }
    runs = [counted_run(stored.get(str(row["rule_id"])), row["created_at"]) for row in rows]
    # One viewer check for each distinct source (`named_namespaces`), which decides both
    # what the source's name and the reason of a rule's last run are told to.
    named = await named_namespaces(
        input.org,
        (str(row["from_namespace"]) for row in rows),
        op="memory.copy_rule.list",
        transport="copy_rule",
    )
    caller = caller_in(input.org)
    rules = []
    for row, run in zip(rows, runs, strict=True):
        source = str(row["from_namespace"])
        # A reason can say that the source is restricted or what the owner can no
        # longer reach: it is the owner's and the source's readers' to read.
        own = bool(caller) and row["owner"] == caller
        rule = _listed(
            row, run, reason_served=own or source in named, source_served=source in named
        )
        if source not in named:
            rule.from_namespace = ""
        rules.append(rule)
    project = ""
    if enabled and input.rule_id is None and settings.auth_actually_required():
        project = await _project_rule_id(input.org, input.namespace, rules)
    return MemoryCopyRuleListOutput(
        rules=rules, unattended_runs_enabled=enabled, project_rule_id=project
    )


async def _project_rule_id(org: str, team: str, rules: list[CopyRule]) -> str:
    """A team's other rules, even those reading the same source, confer no consent."""
    active = [
        rule
        for rule in rules
        if rule.readable
        and rule.enabled
        and rule.schedule
        and rule.schedule.live
        and team_contribution.project_rule(team, rule.rule_id, rule.conditions)
    ]
    if not active:
        return ""
    owner = person_behind(current_auth(), org)
    mine = [rule for rule in active if owner and rule.owner == owner]
    if len(mine) != 1 or not await fleet_at(get_client(), PROJECT_ROUTING_MIGRATION):
        return ""
    rule = mine[0]
    if (
        not rule.from_namespace
        or not rule.schedule
        or not await row_in_scope(org, team, Role.WRITER)
        or not await row_in_scope(org, rule.from_namespace, Role.WRITER)
        or not await namespace_is_own(org, rule.from_namespace)
        or await standing(org, rule.owner, rule.from_namespace, team, rule.schedule.consented_at)
        != "ok"
    ):
        return ""
    return rule.rule_id


async def handle_copy_rule_delete(input: MemoryCopyRuleDeleteInput) -> MemoryCopyRuleDeleteOutput:
    """Tombstone the rule: its owner may, and so may an administrator of the namespace,
    a service account included, since stopping a feed needs no person."""
    async with leases.holding(
        rules_claim(input.org, input.namespace), ttl_s=30, wait_s=5.0
    ) as held:
        if not held:
            raise OverloadedError(_BUSY)
        stored = await repo.find(input.org, input.namespace, input.rule_id)
        if stored is None:
            raise NotFoundError(f"no copy rule {input.rule_id!r} in this namespace")
        if stored["tombstoned_at"] is not None:
            return MemoryCopyRuleDeleteOutput(rule_id=input.rule_id, deleted=False)
        caller = caller_in(input.org)
        owns = bool(caller) and caller == stored["owner"]
        if not owns and not await row_in_scope(input.org, input.namespace, Role.ADMIN):
            raise AuthInsufficientError(
                "a copy rule is deleted by its owner or an administrator of the namespace"
            )
        version = await repo.next_rule_version(input.org, input.namespace, input.rule_id)
        await repo.insert(repo.tombstoned(stored, at=naive_utc_now(), version=version))
    return MemoryCopyRuleDeleteOutput(rule_id=input.rule_id, deleted=True)


async def handle_copy_rule_run(input: MemoryCopyRuleRunInput) -> MemoryCopyRuleRunOutput:
    """Evaluate the rule and answer what a run would propose; with `dry_run: false`,
    propose each new match. A preview evaluates a paused rule as an enabled one. Four
    reads: the rule, the source memories its conditions select, the destination's rows
    at their keys and the copies the rule's runs proposed. A service account's run is
    `_run_on_request`."""
    _RUN_SUBJECT.set(None)
    stored = await repo.find(input.org, input.namespace, input.rule_id)
    if stored is None or stored["tombstoned_at"] is not None:
        raise NotFoundError(f"no copy rule {input.rule_id!r} in this namespace")
    caller = current_auth()
    if not input.dry_run and caller is not None and caller.subject and caller.is_service_account:
        return await _run_on_request(stored, input, subject_in(caller, input.org))
    text = str(stored["conditions"])
    body, readable = stored_conditions(text)
    if not readable:
        # Never the conditions this build does know: they would select more.
        raise ValidationError(
            f"this server cannot evaluate the conditions of copy rule {input.rule_id!r}; "
            "a newer server saved it"
        )
    if not input.dry_run:
        _admit_run(stored, input)
    conditions = CopyRuleConditions.model_validate(body)
    source = str(stored["from_namespace"])
    # On every call: the grant that let the owner save the rule may be gone, and the
    # caller need not be the owner.
    if not await row_in_scope(input.org, source, Role.VIEWER):
        # The source is named only to a reader of it.
        raise AuthInsufficientError(
            f"the caller cannot read the source of copy rule {input.rule_id!r}"
        )
    await note_restricted_access(
        caller, op="memory.copy_rule.run", org=input.org, namespace=source, transport="op"
    )
    # Runs of one rule write one at a time: each counts the undecided proposals after
    # the run before it wrote, so two runs at once cannot both fill the rule's bound. A
    # second run does not wait. A preview writes nothing and takes no claim.
    claim = (
        nullcontext(True)
        if input.dry_run
        else leases.holding(
            _run_claim(input.org, input.namespace, input.rule_id), ttl_s=RUN_CLAIM_TTL_S
        )
    )
    now = naive_utc_now()
    async with claim as held:
        if not held:
            raise _run_busy()
        made = await evaluated(
            stored,
            conditions,
            dry_run=input.dry_run,
            scope=request_scope(),
            actor=acting_actor(),
            audit_actor=acting_subject(input.org),
            trigger="manual",
            now=now,
            ch=get_client(),
        )
        # The owner's run is recorded as the rule's last run, the same row a scheduled or
        # requested run stores.
        if not input.dry_run and await fleet_at(get_client(), COPY_RULE_RUNS_MIGRATION):
            outcome, reason = run_outcome(made)
            try:
                await store_run(
                    stored,
                    made,
                    trigger="manual",
                    started_at=now,
                    outcome=outcome,
                    reason=reason,
                )
            except Exception as e:  # noqa: BLE001 — the run's proposals are written; its record must not fail the answer
                log.warning(
                    "copy rule %s: the owner's run was not recorded: %s",
                    input.rule_id,
                    type(e).__name__,
                )
    # The audit row keeps the source's counts and what the caller was told of the
    # destination.
    if input.dry_run:
        subject = _answer_subject(made.told.model_dump(mode="json"))
        _RUN_SUBJECT.set(_labelled_subject(subject, stored, made.told_labels))
    else:
        _RUN_SUBJECT.set(_run_subject(made.told, stored, "manual", made.told_labels))
    return made.served.model_copy(update={"rows": _listed_rows(made.served.rows, input.limit)})


async def _run_on_request(
    stored: dict[str, Any], input: MemoryCopyRuleRunInput, requester: str
) -> MemoryCopyRuleRunOutput:
    """The run a service account asks for, of a rule whose owner consented to a
    schedule. The account is what started the run and no authority for it: the run
    proposes on the owner's standing (`run_unattended`) and reads only the source rows
    the owner's label scope and the account's both admit, and is refused unless the
    rule's schedule is live and due. A run that was made answers 200
    whatever it was recorded as. The account's own reach of the source decides what the
    answer shows: without it the source's counts, the reason and every row but the
    proposals written are withheld (`_withheld`)."""
    from server.memory.app.copy_rule_unattended import run_unattended  # it imports this module

    revision = int(stored["revision"])
    if input.revision is not None and input.revision != revision:
        raise PreconditionFailedError(f"the rule changed: preview revision {revision} and run that")
    if not settings.copy_rule_runs_enabled:
        raise PreconditionFailedError(
            "scheduled and requested runs of copy rules are turned off on this deployment"
        )
    if not await fleet_at(get_client(), COPY_RULE_RUNS_MIGRATION):
        raise OverloadedError(
            "not every replica records copy rule runs yet; retry once the rollout is done",
            retry_after_s=30,
        )
    run = await run_unattended(stored, trigger="request", requester=requester, now=naive_utc_now())
    if run.state == "not_scheduled":
        raise AuthInsufficientError(
            f"copy rule {input.rule_id!r} has no live schedule: its owner consents to one "
            "before a service account runs it"
        )
    if run.state == "not_due" and run.next_due is not None:
        due = as_aware_utc(run.next_due).isoformat()
        raise PreconditionFailedError(
            f"copy rule {input.rule_id!r} is not due before {due}", next_due=due
        )
    if run.output is None or run.made is None or run.rule is None:
        raise _run_busy()
    whole, made = run.output, run.made
    # The rule read under the claim: the one that ran, whatever `stored` held.
    _RUN_SUBJECT.set(_run_subject(made.told, run.rule, "request", made.told_labels))
    # The run is made and recorded: this check decides what the answer shows, not
    # whether it is given, and one that cannot be made withholds.
    source = whole.from_namespace
    if source not in await named_namespaces(
        input.org, [source], op="memory.copy_rule.run", transport="op"
    ):
        return _withheld(whole, made.shared_copies)
    # The answer takes the outcome and reason the run was recorded with.
    return made.served.model_copy(
        update={
            "outcome": run.outcome,
            "reason": run.reason,
            "rows": _listed_rows(made.served.rows, input.limit),
        }
    )


def _listed_rows(rows: Sequence[CopyRuleRow], limit: int) -> list[CopyRuleRow]:
    """The first `limit` of `rows`, and every proposal written past them: a run's
    answer names each one, whatever the limit."""
    return [row for n, row in enumerate(rows) if n < limit or row.status == "applied"]


def _withheld(whole: MemoryCopyRuleRunOutput, shared: frozenset[str]) -> MemoryCopyRuleRunOutput:
    """`whole` for a caller who does not read the rule's source: what the run did in
    the destination. The source's name is blank, the counts over the source and the
    reason are null, and the rows are the proposals written whose copy ids are in
    `shared`, each of which every reader of the destination reads, without the agent and
    session the source files the memory under; `applied` counts them. A proposal stored
    under a label is read only by readers of its label, which such a caller is not known
    to be, so no answer names or counts it, as the run record counts none. `failed` counts
    source memories with no copy behind them, so it is 0, as the rule list answers it
    (`_listed`)."""
    rows = [
        row.model_copy(update={"agent": "", "session_id": ""})
        for row in whole.rows
        if row.status == "applied" and row.target_memory_id in shared
    ]
    hidden: dict[str, Any] = dict.fromkeys(RUN_SUBJECT_WITHHELD)
    return whole.model_copy(
        update={
            **hidden,
            "from_namespace": "",
            "source_counts": "withheld",
            "rows": rows,
            "applied": len(rows),
            "failed": 0,
            "reason": None,
        }
    )


async def evaluated(
    stored: Mapping[str, Any],
    conditions: CopyRuleConditions,
    *,
    dry_run: bool,
    scope: ReadFilters,
    actor: str,
    audit_actor: str,
    trigger: str,
    now: datetime,
    ch: Any,
    owner_label: LabelScope | None = None,
) -> Evaluated:
    """The one evaluation every preview and run of the rule `stored` makes, and, unless
    `dry_run`, its proposals: the answer whole, as the request is served it and as its
    audit row keeps it (`Evaluated`). A run's caller holds the rule's claim. The caller
    names who the run is for: the source is read in `scope` and the request's label scope,
    and for a run with nobody present in `owner_label` too, what the rule's owner reads of
    the source (`copy_rule_standing.owner_scope`); each proposal is stored under `actor`, and
    each proposal's audit row is written under `audit_actor` with `trigger`. The request's
    label scope decides what the caller is answered of the destination: a person's preview
    and the owner's run judge it less the rows the caller is not served, which are no rows
    for them (`copy_ops.judged_as_served`), and a run with nobody present and a service
    account's preview judge every row and answer what a copy the caller is not served
    decided as a collision (`_as_served`)."""
    org, namespace = str(stored["org"]), str(stored["namespace"])
    rule_id, source = str(stored["rule_id"]), str(stored["from_namespace"])
    judged = await _evaluate(
        org,
        namespace,
        rule_id,
        source,
        conditions,
        dry_run=dry_run,
        scope=scope,
        owner_label=owner_label,
        caller_view=judged_as_served(trigger),
        now=now,
        ch=ch,
    )
    # Each outcome the evaluation judged, with the copy that decided it: the copy that
    # answers for the candidate, but for a new match and a deferral. An excluded candidate
    # has no copy, and the later of two candidates of one key answers `collision` whoever
    # decided it.
    made = [
        Proposed(o, None if o.status == "would_apply" or o.reason == "deferred" else copy)
        for o, copy in zip(judged.outcomes, judged.deciding, strict=True)
    ]
    # The bound of each label but the one every reader reads, which the writes hold.
    bound = LabelBound(judged.labelled, judged.shared_ids)
    if not dry_run:
        # Each proposal is a new key in the destination: a run past the org's memories
        # limit is refused whole before the first, not cut off partway.
        proposals = sum(1 for m in made if m.outcome.status == "would_apply")
        await org_quota.refuse(org, org_quota.MEMORIES, proposals, read=True)
        made = await _proposals(
            judged.rows,
            made,
            judged.order,
            namespace=namespace,
            origin=copy_rule_trace(rule_id, int(stored["revision"])),
            selects=lambda src: (
                matches(conditions, src, now)
                and team_contribution.routed_to(src, namespace, rule_id)
            ),
            scope=scope,
            source_label=judged.label,
            label_bound=bound,
            actor=actor,
            audit_actor=audit_actor,
            trigger=trigger,
            now=now,
            ch=ch,
        )
    outcomes = [m.outcome for m in made]
    shown: list[Outcome] = []
    counted: list[Mapping[str, Any]] = []
    read: list[Mapping[str, Any]] = []
    for m, first in zip(made, judged.deciding, strict=True):
        outcome, decider = m.outcome, m.decided_by
        # The caller is told nothing of the copy that answered for the candidate when it
        # does not read it, nor of one a write found in its place, written since the
        # evaluation, which it is not known to read.
        hidden = (first is not None and not first["served"]) or (
            decider is not None and not _same_row(decider, first)
        )
        shown.append(_as_served(outcome, hidden=hidden, by_copy=decider is not None))
        # An answer counts the state of each copy that decided an outcome, a collision
        # aside, which tells nothing of a copy: its audit row carries the label of each
        # labelled one, and of each stopped copy it counts (`_labelled_subject`).
        if decider is not None and outcome.reason != "collision":
            counted.append(decider)
            if not hidden:
                read.append(decider)
    field = audit_label.FIELD
    # Every label a write computed for a copy some reader of the destination does not
    # read, whether its bound deferred a match or not: the audit row carries each, so
    # which readers it is served to turns on no label's bound.
    computed = bound.entries()
    served = _answer(stored, judged, shown, dry_run=dry_run, pending=judged.pending)
    shared = frozenset(
        m.outcome.target_memory_id for m in made if m.outcome.status == "applied" and m.everyone
    )
    # The failed writes of the candidates that carry no removal entry, which every reader
    # of the source reads, unless a write of the run, before or after the failure,
    # labelled the copy of a memory of the same name and label columns as a copy some
    # reader of the destination does not read: the run record counts only those.
    failed_plain = sum(
        1
        for row, m in zip(judged.rows, made, strict=True)
        if m.outcome.status == "failed"
        and audit_label.label_of(row) is None
        and not _labelled_apart(row, bound)
    )
    return Evaluated(
        whole=_answer(stored, judged, outcomes, dry_run=dry_run, pending=judged.shared),
        served=served,
        told=served.model_copy(update={"pending": judged.shared}),
        labels=audit_label.subject_field(*counted, *computed, *judged.stopped_labels)[field],
        told_labels=audit_label.subject_field(*read, *computed, *judged.stopped_labels)[field],
        applied_shared=len(shared),
        replaced=sum(
            1
            for outcome in outcomes
            if outcome.status == "applied" and outcome.target_memory_id in judged.shared_ids
        ),
        shared_copies=shared,
        failed_plain=failed_plain,
        bound_full=judged.bound_full,
    )


def _labelled_apart(row: Any, bound: LabelBound) -> bool:
    """Whether a write of the run labelled the copy of a source memory of `row`'s name and
    label columns as one some reader of the destination does not read
    (`LabelBound.copy_of`). Until a write computes such a label no match of those columns
    waits for a label's bound, so which of them the run attempts turns on none."""
    copy = bound.copy_of(row)
    return copy is not None and copy[0] is not None


def _same_row(row: Mapping[str, Any], other: Mapping[str, Any] | None) -> bool:
    """Whether `row` is `other`: the same id under the same name."""
    return other is not None and (str(row["memory_id"]), row["namespace"]) == (
        str(other["memory_id"]),
        other["namespace"],
    )


class Evaluated(NamedTuple):
    """The answer of one evaluation, every row listed, three times. `whole`, which the run
    record and a scheduled run's audit row keep, counts what each copy decided, its
    `pending` the undecided proposals every reader of the destination reads. `served` is
    what its caller is answered: the counts and rows of the copies it reads
    (`_as_served`), its `pending` the undecided proposals it reads. `told`, which the audit
    row of a call with a caller keeps, is `served` with the `pending` of `whole`: the row
    names no copy the caller does not read and counts no labelled proposal it carries no
    label of.

    `labels` and `told_labels` hold the label entry of each labelled copy whose state
    `whole` and `told` count, a copy that decided an outcome other than a collision or a
    stopped copy, and of each label a write of the run computed for a copy some reader of
    the destination does not read (`LabelBound.entries`), which the audit row carries
    (`_labelled_subject`). A write computes a copy's label before it judges that label's
    bound, so the row carries the label whether the bound deferred a match or not, and
    which readers it is served to turns on no label's bound. So no copy the caller does
    not read withholds the row from the caller's own `audit.list`, but a label a write
    computed, which the caller may not read, does. It carries no candidate's label: its
    counts over the source are answered only to a reader of the source who holds every
    removal entry of it (`copy_rule_audit.counted_sources`).
    `shared_copies` holds the copy ids of the proposals written that every reader of the
    destination reads, which a requester who does not read the source is named
    (`_withheld`); `applied_shared` counts them, which the run record keeps, and
    `replaced` the proposals written over an undecided one `whole.pending` counts.
    `failed_plain` counts the failed writes of the candidates that carry no removal
    entry, which every reader of the source reads, and the run record keeps it: no write
    of a memory that carries a removal is counted there, nor one of a candidate whose
    copy, or the copy of a candidate of the same name and label columns, a write of the
    run labelled as one some reader of the destination does not read (`_labelled_apart`).
    A plain match takes its key and its place in the bound ahead of any match that carries
    a removal (`_plain_first`), so neither count depends on a memory some reader of the
    source does not read. Nor does either depend on a labelled proposal earlier runs
    wrote: the bound counts only the proposals every reader of the destination reads, a
    write of a copy some reader does not read is counted in neither, and which plain
    matches a run attempts turns on no label's bound until a write labels their copy so.
    `replaced` does not either: a write that replaces an undecided proposal every reader
    reads waits for no label's bound (`LabelBound.waits`), and no place a refusal hands on
    turns on one (`_hands_on`). `bound_full` holds when the rule held that bound as the
    run started (`run_outcome`)."""

    whole: MemoryCopyRuleRunOutput
    served: MemoryCopyRuleRunOutput
    told: MemoryCopyRuleRunOutput
    labels: list[dict[str, Any]]
    told_labels: list[dict[str, Any]]
    applied_shared: int
    replaced: int
    shared_copies: frozenset[str] = frozenset()
    failed_plain: int = 0
    bound_full: bool = False


def _as_served(outcome: Outcome, *, hidden: bool, by_copy: bool) -> Outcome:
    """`outcome`, what the call did with a candidate, as its caller is answered; `hidden`
    when the copy that answered for the candidate is a row the caller does not read, or a
    write judged the key again beside a copy written since the evaluation, which it is not
    known to read, and `by_copy` when that copy decided the outcome. Such a copy tells the
    caller nothing: an outcome it decided answers as a live row of another identity at the
    key does, `refused` with `collision` and no id, and any other outcome, which the
    source, the caller's own labels or the write decided and which would be the same with
    no copy, keeps its status and reason and names no copy. A proposal written names its
    copy."""
    if not hidden or outcome.status == "applied":
        return outcome
    if by_copy:
        return Outcome("refused", "collision", "")
    return outcome._replace(target_memory_id="")


def _answer(
    stored: Mapping[str, Any],
    judged: _Evaluation,
    outcomes: Sequence[Outcome],
    *,
    dry_run: bool,
    pending: int,
) -> MemoryCopyRuleRunOutput:
    """The answer of an evaluation `judged` whose candidates ended as `outcomes`, with
    `pending` undecided proposals: the counts, the reasons and every row listed."""
    counts = Counter(outcome.status for outcome in outcomes)
    reasons = Counter(o.reason for o in outcomes if o.reason)
    if judged.stopped:
        reasons["stopped_matching"] = judged.stopped
    listed = [
        _row(row, outcome)
        for row, outcome in zip(judged.rows, outcomes, strict=True)
        if outcome.status != "already_copied"
    ] + [_stopped_row(*copy) for copy in judged.stopped_rows]
    return MemoryCopyRuleRunOutput(
        rule_id=str(stored["rule_id"]),
        revision=int(stored["revision"]),
        from_namespace=str(stored["from_namespace"]),
        conditions_sha256=conditions_sha256(stored),
        matched=len(judged.rows),
        would_apply=counts["would_apply"],
        noop=counts["noop"] + judged.stopped,
        refused=counts["refused"],
        already_copied=counts["already_copied"],
        truncated=judged.truncated,
        reasons=dict(reasons),
        rows=listed,
        dry_run=dry_run,
        applied=counts["applied"],
        failed=counts["failed"],
        pending=pending,
    )


def conditions_sha256(stored: Mapping[str, Any]) -> str:
    """The hash an answer and an audit row name the stored conditions of a rule by."""
    return hashlib.sha256(str(stored["conditions"]).encode()).hexdigest()


def _rule_person(org: str) -> str:
    """The person who saves or runs a rule in `org`: who a person's token is there
    (`subject_in`), else the single user of a single-user server only this machine
    reaches; '' for neither."""
    owner = person()
    return subject_in(owner, org) if owner is not None else single_user_subject()


def _admit_run(stored: dict[str, Any], input: MemoryCopyRuleRunInput) -> None:
    """Refuse a run that writes, before a memory is read: the caller is the person who
    owns the rule, names the revision the rule is at, and the rule is enabled."""
    caller = _rule_person(input.org)
    if not caller:
        raise AuthInsufficientError("a person runs a copy rule")
    if caller != stored["owner"]:
        raise AuthInsufficientError("only its owner runs a copy rule")
    revision = int(stored["revision"])
    if input.revision is None:
        raise ValidationError(
            "a run names the revision it previewed: preview the rule and send its `revision`"
        )
    if input.revision != revision:
        raise PreconditionFailedError(f"the rule changed: preview revision {revision} and run that")
    if not stored["enabled"]:
        raise PreconditionFailedError("the rule is paused")


class _Evaluation(NamedTuple):
    # The source memories evaluated and each one's outcome, in candidate order.
    rows: list[Any]
    outcomes: list[Outcome]
    truncated: bool
    # The rule's undecided proposals in the destination the caller reads.
    pending: int
    # The rule's accepted copies the caller reads whose source memory is not among
    # `rows`: how many, and the first of them as (memory_key, memory_id, source memory id).
    stopped: int
    stopped_rows: list[tuple[str, str, str]]
    # The rule's undecided proposals every reader of the destination reads, whoever asks.
    shared: int
    # The row of the destination that answers for each candidate (`deciding_copy`), None
    # for none, in `outcomes`' order, with `served`, whether the caller reads it.
    deciding: list[Mapping[str, Any] | None]
    # The name each stopped copy counted is stored under and its label columns.
    stopped_labels: list[dict[str, Any]]
    # The ids of the undecided proposals `shared` counts.
    shared_ids: frozenset[str]
    # The label scope the source's own rows were read in, which a write reads its source
    # again in.
    label: LabelScope
    # Whether the rule held its bound of the undecided proposals every reader of the
    # destination reads when the destination was read: no match could be proposed.
    bound_full: bool
    # The rule's other undecided proposals under each label (`repo.copies`), whatever the
    # caller reads: the bound of each label (`LabelBound`).
    labelled: Mapping[LabelKey, int]
    # The positions of `rows` in the order they take a key and a place in the bound
    # (`_plain_first`).
    order: list[int]


async def _evaluate(
    org: str,
    namespace: str,
    rule_id: str,
    source: str,
    conditions: CopyRuleConditions,
    *,
    dry_run: bool,
    scope: ReadFilters,
    owner_label: LabelScope | None,
    caller_view: bool,
    now: datetime,
    ch: Any,
) -> _Evaluation:
    """The one evaluation a preview and a run share, reading the source's own rows in
    `scope` and the request's label scope, and in `owner_label` too for a run with nobody
    present: a row either label scope leaves out is no candidate. Such a run whose label
    scope of the source is `removals_unverified` (removals unread or a gate check
    unverified) raises `LabelStateUnavailable`: it would read fewer rows and be recorded
    as a run that ended, so it fails. A run that would cover only a part of what the rule
    selects is refused before the destination is read. A rule that holds `served_to` is
    refused before any statement while read receipts are off, and otherwise keeps the
    candidates whose current content enough readers besides the writer were served
    (`_served`). Conditions that name a people tag select no `high` memory
    (`holds_people_tag`), and the answer of such an evaluation reports no store figures.
    With `caller_view` the destination is judged less the rows the caller is not served
    (`_outcomes`)."""
    _refuse_without_receipts(conditions)
    if holds_people_tag(conditions):
        # A read that names a person reports no store figures.
        request_work.withhold_store_parts()
    # A row of the source's derived shadow is never a candidate: a rule never copies it.
    label = label_scope.without_shadows(await label_scope.scope(org, [source]))
    if owner_label is not None:
        label = label_scope.with_removals_of(label, owner_label)
        if label.removals_unverified:
            raise LabelStateUnavailable(
                "The run's label scope of the source is unverified: its removals went unread"
                " or a gate check could not be verified."
            )

    def still(_: Any, head: Any) -> bool:
        # The authority's newer head is judged as the row it replaces was read.
        return (
            head.tombstoned_at is None
            and matches(conditions, head, now)
            and label_scope.admits(head, label)
        )

    # Under the Postgres authority ClickHouse holds what both namespaces committed, the
    # destination's shadow included, where a labelled copy is stored, or the call fails:
    # no answer comes from a projection that is behind, and a run's bound is exact for
    # what is published. Every revision, whatever the caller reads: the evaluation decides
    # over every row of the destination and its shadow.
    async with pg_validation.published_reads(org, [source, namespace, naming.shadow_of(namespace)]):
        read = await repo.candidates(
            org,
            source,
            conditions,
            team=namespace,
            rule_id=rule_id,
            now=now,
            scope=scope,
            label=label,
            limit=MAX_CANDIDATES + 1,
            ch=ch,
        )
        heads = await memory_repo.current_heads(read, still)
        rows = heads[:MAX_CANDIDATES]
        truncated = len(read) > MAX_CANDIDATES
        if truncated and not dry_run:
            raise ValidationError(
                f"copy rule {rule_id!r} selects more than {MAX_CANDIDATES} memories: "
                "narrow its conditions",
                reason="rule_too_wide",
            )
        rows = [r for r in rows if team_contribution.routed_to(r, namespace, rule_id)]
        rows = await _served(org, source, conditions, rows, now=now, ch=ch)
        excluded = [source_exclusion(row, now=now) for row in rows]
        keys = [row.memory_key for row, why in zip(rows, excluded, strict=True) if why is None]
        # A labelled copy is stored in the destination's shadow: a key held under
        # either name is the destination's. Each row says whether the caller reads it,
        # which decides whether it is judged for the caller and what the answer names.
        # rows_at_keys holds the figures back too, but not for an empty list; repo.copies
        # below reads every row of both names.
        await request_work.withhold_store_parts_in(org)
        held = await memory_repo.rows_at_keys(
            org,
            namespace,
            keys,
            label=label_scope.every_row(namespace, naming.shadow_of(namespace)),
            served=await label_scope.scope(org, [namespace]),
            ch=ch,
        )
        mine = await repo.copies(
            org,
            namespace,
            rule_id,
            source,
            [str(row.memory_id) for row in rows],
            listed=STOPPED_LISTED,
            ch=ch,
        )
    # A source past the first 1000 is not known to have stopped matching.
    stopped, stopped_rows = (0, []) if truncated else (mine["stopped"], mine["stopped_rows"])
    # The bound counts the undecided proposals every reader of the destination reads, so no
    # outcome turns on one some reader does not read; each labelled one counts under its
    # own label, which a write judges once it knows the copy's label (`LabelBound`). The
    # answer counts the ones the caller reads in `pending`.
    order = _plain_first(rows)
    judged, deciding = _outcomes(rows, excluded, held, order, caller_view=caller_view)
    outcomes = _bounded(judged, MAX_PENDING - mine["shared"], order)
    return _Evaluation(
        rows,
        outcomes,
        truncated,
        mine["pending"],
        stopped,
        stopped_rows,
        shared=mine["shared"],
        deciding=deciding,
        stopped_labels=mine["stopped_labels"] if stopped else [],
        shared_ids=mine["shared_ids"],
        label=label,
        bound_full=mine["shared"] >= MAX_PENDING,
        labelled=mine["labelled"],
        order=order,
    )


async def _served(
    org: str,
    source: str,
    conditions: CopyRuleConditions,
    rows: list[Any],
    *,
    now: datetime,
    ch: Any,
) -> list[Any]:
    """The candidates `rows` that meet the rule's `served_to`, in their order: one keyed
    read of the source's receipts names the readers of each candidate's key and current
    content hash, and a candidate whose readers besides its writer are too few is
    dropped. A rule without the condition reads nothing and keeps every row."""
    since = served_since(conditions, now)
    if since is None:
        return rows
    pairs = sorted({(row.memory_key, row.content_sha256) for row in rows})
    readers = await receipt_reads.readers_by_key(org, source, pairs, since=since, ch=ch)
    return [
        row
        for row in rows
        if served_to_enough(
            conditions, row, readers.get((row.memory_key, row.content_sha256), frozenset())
        )
    ]


def _plain_first(rows: Sequence[Any]) -> list[int]:
    """The positions of `rows`, the candidates, those of the rows that carry no removal
    entry (`audit_label.label_of`) first, each part in candidate order: the order the
    candidates take a key (`_outcomes`) and a place in the bound (`_bounded`) in. Every
    reader of the source reads a plain row, so what a run decides of one does not depend
    on a row some reader does not read, within the run: a plain match takes its key and
    its place ahead of any that carries a removal."""
    return sorted(range(len(rows)), key=lambda n: audit_label.label_of(rows[n]) is not None)


def _bounded(outcomes: list[Outcome], room: int, order: Sequence[int]) -> list[Outcome]:
    """`outcomes` with every new match after the first `room` in `order` deferred
    (`_plain_first`), each in its own place: a rule holds at most `MAX_PENDING` undecided
    proposals that every reader of the destination reads, and a run writes at most
    `room`."""
    out = list(outcomes)
    for n in order:
        if out[n].status == "would_apply":
            if room <= 0:
                out[n] = Outcome("noop", "deferred", out[n].target_memory_id)
            room -= 1
    return out


async def _proposals(
    rows: list[Any], made: list[Proposed], order: Sequence[int], **write: Any
) -> list[Proposed]:
    """Each candidate's outcome once a run wrote, and the copy that decided it: every
    `would_apply` row proposed in `order`, the order the candidates take a place in the
    bound (`_plain_first`), by `_propose`. A write refused stores no proposal, so its place
    goes to the next row in `order` the bound deferred, at most `HANDED_ON_MAX` times a
    run (`_hands_on`): rows every run refuses, such as a kind's rows whose label stores
    them apart or blacklisted ones, then take no place a later candidate needs. A plain
    row is written, and handed a place, ahead of any row that carries a removal, so what a
    run decides of one does not depend on a row some reader of the source does not read.
    A failed write keeps its place, for the next run to try again.

    A row whose copy's label holds its bound (`LabelBound`) is `noop` with `deferred` and
    keeps its place too: the write that computes the label finds it full, and a later row
    whose copy the run knows carries that label waits with no write
    (`copy_ops.waits_for_label`), keeping the copy the evaluation judged it beside, once
    the destination's blacklist passed it. The copies of the plain rows carry one label,
    so a rule whose plain rows' label is full makes one write attempt a run, not one a
    row. A write of a copy some reader of the destination does not read is attempted only
    while its label has room, so one refused past the blacklist and the kind's rows keeps
    its place as well: every place handed on is the same whatever a label's bound holds,
    and which rows a run writes turns on no label's bound but their own. The cost is that
    such a refusal holds its place for the rest of the run, and in every run where it
    repeats. Whether a proposal every reader of the destination reads is written turns on
    no label's bound: either each plain row's copy is such a proposal, or none is. Nor
    does whether a write replaces one: it waits for no label's bound
    (`LabelBound.waits`)."""
    bound: LabelBound = write["label_bound"]
    out = list(made)
    free = handed = 0
    for i in order:
        row, outcome = rows[i], made[i].outcome
        if outcome.status != "would_apply":
            if outcome.reason != "deferred" or not free:
                continue
            free -= 1
            outcome = outcome._replace(status="would_apply", reason="")
        waits = waits_for_label(row, bound, outcome.target_memory_id)
        out[i] = await _propose(row, outcome, waits=waits, **write)
        if _hands_on(row, out[i].outcome, bound) and handed < HANDED_ON_MAX:
            free, handed = free + 1, handed + 1
    return out


def _hands_on(row: Any, outcome: Outcome, bound: LabelBound) -> bool:
    """Whether the write of `row`, which ended as `outcome`, hands its place to the next
    row the bound deferred: it was refused, and either the run knows no label some reader
    of the destination does not read for a copy of a memory of `row`'s name and label
    columns (`_labelled_apart`), or the refusal is one every run makes before any label's
    bound is judged: the destination's blacklist, or a copy's label that stores `row`
    apart as a kind's or a decision's row. Any other refusal of a write of a copy so
    labelled keeps its place. That write was attempted only because its label had room,
    so handing its place on would let that label's bound decide which later row is
    written, a copy of another label among them. Such a refusal that repeats every run
    then holds its place in every run, and enough of them stop the rule's later matches
    until its conditions are narrowed: a collision at the write with a memory the caller
    does not read, a lock or a pin on a copy the write would replace, or a value an
    earlier deletion in the destination refuses (`removed`). None can be judged before
    the label's bound: the collision and the lock turn on rows the caller may not read,
    and the deletion's refusal is judged inside the insert's fence."""
    if outcome.status != "refused":
        return False
    return outcome.reason in _REFUSED_BEFORE_ANY_BOUND or not _labelled_apart(row, bound)


async def _propose(row: Any, judged: Outcome, *, waits: bool, **write: Any) -> Proposed:
    """`row`, judged new, proposed (`copy_ops.copy_one`), and the row that decided the
    outcome: the copy the write judged the key again beside, or the locked or pinned copy
    it would replace or supersede. With `waits`, the run knows the copy's label holds its
    bound (`copy_ops.waits_for_label`): the destination's blacklist, which `copy_one`
    judges before any label's bound too, refuses the row or it is `noop` with `deferred`,
    keeping the copy the evaluation judged it beside, with nothing else read. A source
    that changed, a refusal or a failure of the write is decided by no copy. A refusal or
    a failure is the row's outcome and never fails the run: a 403, 409, 422 or 423 is
    `refused` with a code, and anything else is `failed` with the error's code, for the
    next run to try again."""
    try:
        if waits:
            await refuse_blacklisted(row, write["namespace"])
            return Proposed(Outcome("noop", "deferred", judged.target_memory_id))
        done = await copy_one(row, replaces=judged.target_memory_id, **write)
        outcome = done.outcome
        target = outcome.target_memory_id or judged.target_memory_id
        return done._replace(outcome=outcome._replace(target_memory_id=target))
    except HTTPException as e:
        detail: dict[str, Any] = e.detail if isinstance(e.detail, dict) else {}
        status, code, why = e.status_code, str(detail.get("code") or ""), ""
    except LoomServerError as e:
        status, code, why = e.status_code, e.code, str(e.extra.get("reason") or "")
        if why == "label_too_wide" and e.extra.get("cause") == "record":
            why = KIND_ROW_APART
    except Exception:  # one row's failure must not fail the run
        log.exception("memory.copy_rule.run: the copy of %s failed", row.memory_key)
        status, code, why = 500, "INTERNAL_ERROR", ""
    # An error that names no code is reported by its HTTP status.
    code = code or str(status)
    if status not in _REFUSED_STATUS:
        log.warning(
            "memory.copy_rule.run: the copy of %s failed with %s (request %s)",
            row.memory_key,
            code,
            request_id_var.get() or "-",
        )
        return Proposed(Outcome("failed", code.lower(), judged.target_memory_id))
    # A deleted value's refusal is the removal it records; a 423 is a lock on the key;
    # a copy whose label cannot be stored names the label rule that refused it, and a
    # kind's row whose label stores it apart says so.
    if why == "forgotten":
        reason = "removed"
    elif why in _LABEL_REFUSALS:
        reason = why
    else:
        reason = "held" if status == 423 else code.lower()
    return Proposed(Outcome("refused", reason, judged.target_memory_id))


def _outcomes(
    rows: list[Any],
    excluded: Sequence[str | None],
    held: list[dict[str, Any]],
    order: Sequence[int],
    *,
    caller_view: bool,
) -> tuple[list[Outcome], list[Mapping[str, Any] | None]]:
    """Each candidate's outcome, in candidate order, and the row of `held` that answers for
    it (`deciding_copy`), None for none. With `caller_view` a row the caller is not served
    is no row (`copy_outcome.without_hidden_rows`): a copy of the candidate answers for
    nothing, and no row holds the key against it, so the outcome is the one beside no such
    row. Of two candidates with one key the first in `order` (`_plain_first`) a run would
    write keeps the key, and every later one collides with it."""
    at_key: dict[str, list[dict[str, Any]]] = {}
    for h in held:
        at_key.setdefault(str(h["memory_key"]), []).append(h)
    taken: set[str] = set()
    judged: dict[int, tuple[Outcome, Mapping[str, Any] | None]] = {}
    for n in order:
        row, why = rows[n], excluded[n]
        if why is not None:
            judged[n] = Outcome("refused", why, ""), None
            continue
        rows_at_key = at_key.get(row.memory_key, [])
        if caller_view:
            rows_at_key = without_hidden_rows(row, rows_at_key, _admitted)
        copy = deciding_copy(row, rows_at_key)
        outcome = outcome_with(row, rows_at_key, copy)
        if row.memory_key in taken:
            outcome = Outcome("refused", "collision", outcome.target_memory_id)
        elif outcome.status == "would_apply":
            taken.add(row.memory_key)
        judged[n] = outcome, copy
    return [judged[n][0] for n in range(len(rows))], [judged[n][1] for n in range(len(rows))]


def _admitted(row: Mapping[str, Any]) -> bool:
    """Whether the caller's label scope of the destination admits `row`, as the read of
    the rows at the candidates' keys says (`memory_repo.rows_at_keys`)."""
    return bool(row["served"])


def _row(row: Any, outcome: Outcome) -> CopyRuleRow:
    assert outcome.status != "already_copied"  # counted, never listed
    # A `high` memory's hash is withheld, as a proposals listing withholds it.
    shown = row.sensitivity != HIGH and hash_is_set(row.content_sha256)
    return CopyRuleRow(
        memory_key=row.memory_key,
        agent=row.agent,
        session_id=row.session_id,
        memory_id=str(row.memory_id),
        content_sha256=row.content_sha256 if shown else "",
        status=outcome.status,
        reason=outcome.reason,
        target_memory_id=outcome.target_memory_id,
    )


def _stopped_row(memory_key: str, memory_id: str, source_id: str) -> CopyRuleRow:
    """A copy this rule proposed whose source memory the rule no longer selects. The
    source was not read, so the row names it by id alone."""
    return CopyRuleRow(
        memory_key=memory_key,
        agent="",
        session_id="",
        memory_id=source_id,
        content_sha256="",
        status="noop",
        reason="stopped_matching",
        target_memory_id=memory_id,
    )


_SUBJECT_FIELDS = (
    "rule_id",
    "revision",
    "conditions_sha256",
    "from_namespace",
    "dry_run",
    "matched",
    "would_apply",
    "applied",
    "failed",
    "noop",
    "refused",
    "already_copied",
    "pending",
    "truncated",
    "reasons",
)


def _answer_subject(response: Mapping[str, Any]) -> dict[str, Any]:
    receipt = ("memory_key", "target_memory_id", "content_sha256")
    applied = [
        {name: row[name] for name in receipt}
        for row in response["rows"]
        if row["status"] == "applied"
    ]
    return {**{name: response[name] for name in _SUBJECT_FIELDS}, "applied_rows": applied}


def _run_subject(
    answer: MemoryCopyRuleRunOutput,
    stored: Mapping[str, Any],
    trigger: str,
    labels: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """The audit subject of a run that was made, from `answer`, its whole answer for a
    scheduled run and what its caller was told for any other (`Evaluated`): the subject
    of `run_audit_subject`, and what started the run (`manual`, `request` or `schedule`),
    the trace its proposals carry and the owner on whose authority it ran, with `labels`
    (`_labelled_subject`)."""
    subject = {
        **_answer_subject(answer.model_dump(mode="json")),
        "trigger": trigger,
        "executed_as": copy_rule_trace(str(stored["rule_id"]), int(stored["revision"])),
        "authorized_by": str(stored["owner"]),
    }
    return _labelled_subject(subject, stored, labels)


def _labelled_subject(
    subject: dict[str, Any], stored: Mapping[str, Any], labels: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """`subject`, the audit subject of a call of the rule `stored`, carrying `labels`, the
    label entries of the labelled copies whose state it counts and of the labels the run's
    writes computed for a copy (`Evaluated.labels`, `Evaluated.told_labels`), beside those
    the request noted of the rows the subject names (`audit_label.noted_labels`): the row
    counts what each such copy or label decided, so it is served only to a reader whose
    label scope admits every one (`audit_label.served`), as any audit row of a labelled
    row is. A call with a caller counts no copy the caller does not read, so no such copy
    withholds its row from the caller; the entry of a label a write computed is carried
    whether or not the caller reads it, so it withholds the row from a caller who does
    not. With no such entry the subject is as given, and the row takes the
    labels the request noted (`audit_label.stored_subject`)."""
    org, namespace = str(stored["org"]), str(stored["namespace"])
    return audit_label.with_labels(org, namespace, subject, labels)


def run_audit_subject(input: MemoryCopyRuleRunInput, response: dict[str, Any]) -> dict[str, Any]:
    """What a call's audit row records: the rule, the revision and hash of the
    conditions evaluated, the source, whether the call wrote, and the counts. A preview
    names no memory. A run names each proposal it wrote by the source's key, the copy's
    id and the content hash copied, and holds no memory text: `loom.audit_log` outlives
    the memories.

    The row of a preview or a run holds the source's counts, whoever asked for it: the
    subject the handler kept for this request, not the answer, which may withhold them
    from its caller. Of the destination it holds what the caller was told
    (`Evaluated.told`): an outcome a copy the caller does not read decided is a collision
    with no id, as in the answer, so the row names no such copy and no such copy
    withholds it from its caller's `audit.list`. The label of each labelled copy it
    counts rides the row (`_labelled_subject`), so `audit.list` serves it only to a
    reader whose label scope admits every one. Its count of copies that stopped matching
    is the caller's, as the answer's is. Every call that answers keeps its subject; with
    none kept this raises, and the row is stored with an empty subject
    (`audit.op_subject`), never one built from the answer. A scheduled run's row is not
    built here (`run_unattended`)."""
    kept = _RUN_SUBJECT.get()
    if kept is None:
        # `audit.op_subject` drops the error for an empty subject: this line is its trace.
        log.error(
            "memory.copy_rule.run answered with no audit subject kept: org=%s namespace=%s rule=%s",
            input.org,
            input.namespace,
            input.rule_id,
        )
        raise RuntimeError("memory.copy_rule.run answered with no audit subject kept")
    return kept


def _view(row: dict[str, Any]) -> CopyRule:
    conditions, readable = stored_conditions(str(row["conditions"]))
    stored = _stored_schedule(row)
    # Hours without a consent time are no schedule.
    schedule = (
        CopyRuleSchedule(
            every_hours=stored.hours,
            revision=stored.revision,
            consented_at=stored.consented_at,
            live=schedule_live(row),
        )
        if stored.hours > 0 and stored.consented_at is not None
        else None
    )
    return CopyRule(
        rule_id=str(row["rule_id"]),
        from_namespace=str(row["from_namespace"]),
        conditions=conditions,
        enabled=bool(row["enabled"]),
        revision=int(row["revision"]),
        owner=str(row["owner"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        readable=readable,
        schedule=schedule,
        executed_as=copy_rule_trace(str(row["rule_id"]), int(row["revision"])),
    )


def _listed(
    row: dict[str, Any],
    run: Mapping[str, Any] | None,
    *,
    reason_served: bool,
    source_served: bool,
) -> CopyRule:
    """`row` as the list answers it: with `run`, its last run, and when it
    is next due. Every viewer of the destination reads the run's outcome, times and
    `applied` and `pending`, which are the destination's; the reason only when
    `reason_served`. `failed` counts source memories with no copy behind them, so a viewer
    who does not read the source (not `source_served`) is answered 0, as a withheld run
    answer is (`_withheld`)."""
    last = None
    if run is not None:
        last = CopyRuleLastRun(
            revision=int(run["revision"]),
            trigger=str(run["trigger"]),
            started_at=run["started_at"],
            finished_at=run["finished_at"],
            outcome=str(run["outcome"]),
            reason=str(run["reason"]) if reason_served else None,
            applied=int(run["applied"]),
            failed=int(run["failed"]) if source_served else 0,
            pending=int(run["pending"]),
        )
    due = next_due(
        live=schedule_live(row),
        every_hours=int(row["schedule_hours"]),
        consented_at=row["schedule_consented_at"],
        last_started_at=run["started_at"] if run is not None else None,
        last_outcome=str(run["outcome"]) if run is not None else "",
    )
    return _view(row).model_copy(update={"last_run": last, "next_due": due})
