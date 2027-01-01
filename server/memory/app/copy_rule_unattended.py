"""A copy rule's run with nobody signed in.

A rule's owner consents to a schedule for one revision. `run_unattended` makes one run
of such a rule on that consent: it reads the source as the owner reads it now, in the
owner's label scope (`copy_rule_standing.owner_scope`), and writes each new match as a
proposal under the owner's name, for another administrator of the destination to decide.
What asked for the run, a service account or the schedule, is named on the audit rows
and is no authority for it: the run copies what the rule selects at the consented
revision and nothing a caller names.

The function reads no token. A requested run also reads the request's label scope, of
the source for its candidates and of the destination for the copies it answers. It names
and counts every proposal it wrote to a requester who reads the source, whatever that
requester reads, and to any other requester only those every reader of the destination
reads; a scheduled run has no request and reads the owner's label scope alone. Either
judges every row at a candidate's key, one its caller is not served included
(`copy_ops.judged_as_served`), and a proposal written over a copy the requester is not
served takes a new id. Whoever asks, the bound counts the undecided copies of the rule
that every reader reads and each label's bound counts the others
(`copy_rules.run_outcome`), and the run record counts the undecided copies and the
proposals written that every reader reads, a proposal written over one of those once.
What is left of the owner's authority is checked at every run
(`copy_rule_standing.standing`), and a run that is not allowed, or whose owner's reads of
the source cannot be checked, is recorded and proposes nothing. Each run that was made
leaves one row in `loom.memory_copy_rule_runs`, written under the rule's run claim when
the run ends.

The transport writes a requested run's `memory.copy_rule.run` audit row when the
request ends, with what the request was told of the destination. No request ends a
scheduled run, so `run_unattended` writes that row, with the whole answer.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Any, Literal, NamedTuple

from server.auth.namespace_labels import LabelStateUnavailable
from server.core import leases
from server.core.ch import get_client
from server.core.errors import ValidationError
from server.core.principals import actor_for
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_copy_rules import MemoryCopyRuleRunOutput
from server.memory.app import copy_rules
from server.memory.app.copy_rule_standing import owner_scope, owner_standing
from server.memory.domain.copy_rules import (
    RUN_EVENT,
    UNATTENDED_TRIGGERS,
    CopyRuleConditions,
    counted_run,
    next_due,
    schedule_live,
    stored_conditions,
)
from server.memory.store import copy_rule_runs as run_repo
from server.memory.store import copy_rules as repo

log = logging.getLogger(__name__)

# The wait before an attempt that failed is made again inside one call.
# not a setting: it only spaces two attempts made under one claim
RETRY_WAIT_S = 1.0


class UnattendedRun(NamedTuple):
    """What `run_unattended` did. `recorded`: a run was made and its row stored, with
    the whole answer, the outcome and reason stored, `rule`, the rule row that ran, and
    `made`, its evaluation, from which a requested run is answered and audited.
    The other three made no run and stored nothing: `not_scheduled` (the rule is gone
    or its schedule is not live), `not_due` (with `next_due`, when it is) and `busy`
    (another run holds the rule's claim)."""

    state: Literal["recorded", "not_scheduled", "not_due", "busy"]
    output: MemoryCopyRuleRunOutput | None = None
    outcome: str = ""
    reason: str = ""
    next_due: datetime | None = None
    rule: dict[str, Any] | None = None
    made: copy_rules.Evaluated | None = None


async def run_unattended(
    rule: dict[str, Any], *, trigger: str, requester: str, now: datetime, retries: int = 0
) -> UnattendedRun:
    """Run the rule `rule` names once, on its owner's consent, if it is due at `now`.
    `trigger` is what started the run (`UNATTENDED_TRIGGERS`) and `requester` the subject its
    audit rows are written under. An attempt that ends `failed` is made again after
    `RETRY_WAIT_S`, up to `retries` times, before anything is recorded: a run leaves one
    row however many attempts it took. Another attempt is made only while the claim's
    work time leaves room for it and the row.

    Everything is decided under the claim a manual run takes, from the rule and the run
    row read there: `rule` only names the rule, and the copy of it the caller holds is
    never run. A run that was made stores its row before the claim is released, so the
    next caller finds the rule not due. A row that cannot be stored raises: the earlier
    row stays, the rule is due again, and the next run finds this run's proposals in
    the destination and writes none of them twice. A scheduled run then writes its
    `RUN_EVENT` audit row under `requester`, from the whole answer: no caller was told
    of it, and its count of copies that stopped matching covers the stopped copies under
    the destination's own name, with the label of each labelled one."""
    from server.observability import audit

    if trigger not in UNATTENDED_TRIGGERS:
        raise ValueError(f"an unattended run's trigger is one of {UNATTENDED_TRIGGERS}")
    org, namespace, rule_id = str(rule["org"]), str(rule["namespace"]), str(rule["rule_id"])
    claim = copy_rules._run_claim(org, namespace, rule_id)
    async with leases.holding(claim, ttl_s=copy_rules.RUN_CLAIM_TTL_S) as held:
        if not held:
            return UnattendedRun("busy")
        held_at = time.monotonic()
        stored = await repo.find(org, namespace, rule_id)
        if stored is None or not schedule_live(stored):
            return UnattendedRun("not_scheduled")
        last = counted_run(await run_repo.find(org, namespace, rule_id), stored["created_at"])
        due = next_due(
            live=True,
            every_hours=int(stored["schedule_hours"]),
            consented_at=stored["schedule_consented_at"],
            last_started_at=last["started_at"] if last is not None else None,
            last_outcome=str(last["outcome"]) if last is not None else "",
        )
        if due is not None and now < due:
            return UnattendedRun("not_due", next_due=due)
        made, outcome, reason = await _made(stored, trigger=trigger, requester=requester, now=now)
        # The row below is stored under this claim, whose work time is bounded. Another
        # attempt starts only in the first statement's bound of it and gets one more,
        # which leaves the row its room; cut there, the failure already made is recorded.
        bound = leases.statement_bound(copy_rules.RUN_CLAIM_TTL_S)
        for _ in range(retries):
            if outcome != "failed" or time.monotonic() - held_at > bound:
                break
            await asyncio.sleep(RETRY_WAIT_S)
            try:
                async with asyncio.timeout(bound):
                    made, outcome, reason = await _made(
                        stored, trigger=trigger, requester=requester, now=now
                    )
            except TimeoutError:
                break
        await copy_rules.store_run(
            stored, made, trigger=trigger, started_at=now, outcome=outcome, reason=reason
        )
    stated = {"outcome": outcome, "reason": reason}
    answer = made.whole.model_copy(update=stated)
    if trigger == "schedule":
        await audit.emit(
            RUN_EVENT,
            org=org,
            namespace=namespace,
            actor=requester,
            subject=copy_rules._run_subject(answer, stored, trigger, made.labels),
        )
    return UnattendedRun("recorded", answer, outcome, reason, rule=stored, made=made)


async def _made(
    stored: dict[str, Any], *, trigger: str, requester: str, now: datetime
) -> tuple[copy_rules.Evaluated, str, str]:
    """One run of `stored`, a rule whose schedule is live: its answer (`Evaluated`), and the
    outcome and reason to record (`RUN_REASONS`). Conditions this build cannot evaluate and
    an owner whose standing is not `ok` end the run before a memory is read, and so does an
    owner's label scope of the source that cannot be checked: the run would read fewer rows
    and record `ran`, so it fails as an unverified standing does. A run whose requester's
    label scope of the source or whose destination's label state is unverified
    (`LabelStateUnavailable`) fails the same way. A rule that selects more than one
    evaluation judges is refused, and so is one that holds `served_to` while read receipts
    are off. Any other failure of the evaluation is the run's, recorded `failed` for the
    next run to try again: `usage_unavailable` for a rule that holds `served_to`, whose
    candidates are read through the receipts, so the run never falls back to the conditions
    that remain."""
    body, readable = stored_conditions(str(stored["conditions"]))
    if not readable:
        # Never the conditions this build does know: they would select more.
        return _nothing(stored), "refused", "conditions_unreadable"
    org, owner, source = str(stored["org"]), str(stored["owner"]), str(stored["from_namespace"])
    verdict, claims = await owner_standing(
        org, owner, source, str(stored["namespace"]), stored["schedule_consented_at"]
    )
    if verdict == "unverified":
        return _nothing(stored), "failed", "standing_unverified"
    if verdict != "ok":
        return _nothing(stored), "refused", verdict
    # What the owner reads of the source now; one that cannot be checked fails the run.
    owner_label = await owner_scope(org, source, claims)
    if owner_label is None or owner_label.removals_unverified:
        return _nothing(stored), "failed", "standing_unverified"
    conditions = CopyRuleConditions.model_validate(body)
    try:
        made = await copy_rules.evaluated(
            stored,
            conditions,
            dry_run=False,
            scope=WHOLE_NAMESPACE,
            owner_label=owner_label,
            # The proposal names who authorized the copy, so the review that decides it
            # is never the owner's own.
            actor=actor_for(owner, is_service_account=False),
            audit_actor=requester,
            trigger=trigger,
            now=now,
            ch=get_client(),
        )
    except LabelStateUnavailable as e:
        # A label scope or label state the run reads, of the source or the destination, is
        # unverified: what the run reads could not be checked, as for an unverified standing.
        log.warning(
            "copy rule %s: the unattended run's label state went unread or a gate check"
            " was unverified (%s)",
            stored["rule_id"],
            type(e).__name__,
        )
        return _nothing(stored), "failed", "standing_unverified"
    except Exception as e:  # a run that fails is recorded, so the rule is due again in an hour
        refusal = e.extra.get("reason") if isinstance(e, ValidationError) else None
        if refusal == "rule_too_wide":
            return _nothing(stored, truncated=True), "refused", "rule_too_wide"
        if refusal == "usage_unavailable":
            return _nothing(stored), "refused", "usage_unavailable"
        log.exception("copy rule %s: the unattended run failed", stored["rule_id"])
        code = "usage_unavailable" if conditions.served_to is not None else "error"
        return _nothing(stored), "failed", code
    return made, *copy_rules.run_outcome(made)


def _nothing(stored: dict[str, Any], *, truncated: bool = False) -> copy_rules.Evaluated:
    """The answer of a run that read no memory, or whose evaluation did not end: zeros
    and no rows, the same whole, served and told."""
    answer = MemoryCopyRuleRunOutput(
        rule_id=str(stored["rule_id"]),
        revision=int(stored["revision"]),
        from_namespace=str(stored["from_namespace"]),
        conditions_sha256=copy_rules.conditions_sha256(stored),
        matched=0,
        would_apply=0,
        noop=0,
        refused=0,
        already_copied=0,
        truncated=truncated,
        dry_run=False,
    )
    return copy_rules.Evaluated(
        whole=answer,
        served=answer,
        told=answer,
        labels=[],
        told_labels=[],
        applied_shared=0,
        replaced=0,
    )
