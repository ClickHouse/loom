"""`knowledge.corrections.apply`: an independent admin accepts a change plan by its hash.

The reviewer administers the namespace, signs in under their own name, did not prepare
the plan and filed no report an item rests on alone: the rule of a memory proposal
(`server.identity.app.reviewers`). They name the plan's hash, so they approve the text
they read. Under the correction's claim each item is published through the ordinary
memory write as the reviewer's own write, under the target row's identity, with the
correction and the item as its trace, and its outcome is stored before the next item
begins.

Nothing is published twice. Before any judgment the head of every item that has no
`applied` outcome is read: one that carries the item's trace and the hash of its value
is this plan's own write, and is recorded. The targets and the citations of the rest are
then checked again under the reviewer's token, all of them before any write: a moved
target or an edited source stores the plan `stale`, which is final. Rules live in
`server.knowledge.domain.correction_plan` (docs/architecture/corrections.md).
"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from functools import partial
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException

from server.core import leases
from server.core.errors import (
    AuthInsufficientError,
    LoomServerError,
    OverloadedError,
    PreconditionFailedError,
)
from server.core.hashing import served_content_sha256
from server.identity.app.reviewers import NotAReviewer, reviewer_subjects
from server.knowledge.api.models_corrections import (
    KnowledgeCorrectionsApplyInput,
    KnowledgeCorrectionsApplyOutput,
)
from server.knowledge.app import citation_passage, corrections, record_writes
from server.knowledge.app import correction_plan as plans
from server.knowledge.domain import citation_pointer
from server.knowledge.domain import correction_plan as plan_rules
from server.knowledge.domain import corrections as rules
from server.knowledge.store import corrections as corrections_store
from server.memory.api.models_crud import MemoryGetInput, MemoryGetOutput
from server.memory.app.provenance import writer_actor
from server.memory.domain.delete_marks import correction_trace
from server.memory.domain.grounding import CITED

# One accept holds the correction's claim for the resume read, the recheck and every
# item's write and outcome: ten items, each one memory write and one row version.
CLAIM_TTL_S = 120.0  # not a setting: one accept's bound, not a capacity
CLAIM_WAIT_S = 5.0  # not a setting: how long a second reviewer waits their turn

# Why a caller may not accept, by the reason code `get` serves in `action_reasons`.
_WHO = {
    "signed_out": "a plan is accepted by a signed-in person",
    "service_account": "a plan is accepted by a person, not a service account",
    "role": "a plan is accepted by an admin of the namespace",
    "actor": "a plan is accepted by someone who did not prepare it",
    "filer": "a plan that rests on your own report is accepted by someone else",
}
# What a row a `revise` writes carries over from the row it changes.
_CARRIED = (
    "agent",
    "user_id",
    "session_id",
    "memory_type",
    "tags",
    "entities",
    "confidence",
    "char_limit",
    "pinned",
    "valid_at",
    "valid_to",
)


def _not_a_reviewer(reason: str) -> AuthInsufficientError:
    return AuthInsufficientError(_WHO[reason], reason=reason)


def _check_plan(row: dict[str, Any], approved_sha256: str) -> None:
    """Refuses a plan that takes no decision with its state and the outcomes it holds,
    and a hash that is not the stored plan's with the current one."""
    if not rules.decidable(row):
        named = {"plan_state": row["plan_state"]} if row["plan_state"] else {}
        raise PreconditionFailedError(
            "the correction holds no plan that awaits review",
            reason="state",
            state=row["state"],
            outcomes=[o.model_dump(mode="json") for o in corrections.served_outcomes(row)],
            **named,
        )
    if approved_sha256 != row["plan_sha256"]:
        raise PreconditionFailedError(
            "approved_sha256 is not the plan's hash; read the plan again",
            reason="plan_sha256",
            current_sha256=row["plan_sha256"],
        )


async def _head(row: dict[str, Any], item: dict[str, Any]) -> MemoryGetOutput | None:
    """The served row at the item's key under exactly the item's identity, read with
    sequential consistency as the reviewer reads it; None when the key holds none there.
    `memory.get` falls back to the same user's row under another agent: that row is not
    the item's."""
    from server.memory.app.handlers import handle_memory_get

    target = item["target"]
    scope = {part: target[part] for part in ("agent", "user_id", "session_id")}
    key = MemoryGetInput(
        org=row["org"], namespace=row["namespace"], memory_key=target["memory_key"], **scope
    )
    key._strong_read = True
    out = await handle_memory_get(key)
    exact = out.found and all(getattr(out, part) == value for part, value in scope.items())
    return out if exact else None


def _own_write(correction_id: str, item: dict[str, Any], head: MemoryGetOutput) -> bool:
    """Whether `head` is the row this plan published for `item`: it carries the item's
    trace and the hash of the item's value. An update that keeps the row's text keeps the
    trace; the hash holds the match to the plan's own text."""
    return (
        item["value"] is not None
        and head.source_trace == correction_trace(correction_id, item["item"])
        and head.content_sha256 == served_content_sha256(item["value"])
    )


def _applied(item: dict[str, Any], written: Any) -> dict[str, Any]:
    return plan_rules.outcome(
        item["item"],
        plan_rules.ITEM_APPLIED,
        memory_id=str(written.memory_id),
        version=int(written.version or 0),
        content_sha256=str(written.content_sha256),
    )


async def _store(
    row: dict[str, Any],
    caller: corrections.Caller,
    started_s: int,
    results: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """The next version of `row` with `results`, items' outcomes, stored: the plan's
    state and applied count follow them, and `decided_by` is the reviewer whose accept
    stores them, as a cancel stores its person: the version's writer is the person its
    erasure finds."""
    order = [item["item"] for item in plan_rules.stored_items(row["plan"])]
    outcomes = json.loads(row["outcomes"])
    for result in results:
        outcomes = plan_rules.with_outcome(outcomes, result, order)
    state, applied = plan_rules.plan_state_after(len(order), outcomes)
    changed = {
        **row,
        "version": int(row["version"]) + 1,
        "outcomes": json.dumps(outcomes),
        "plan_state": state,
        "applied_items": applied,
        "decided_by": caller.person or "-",
        "updated_at": corrections.now_ms(),
    }
    changed = record_writes.stamped(changed, caller.opener)
    await record_writes.fenced_insert(
        changed,
        started_s,
        {*changed["people"], changed["decided_by"]},
        lease=rules.writer_lease_name(row["org"]),
        insert=corrections_store.insert_version,
    )
    return changed


def _judged(
    remaining: Sequence[tuple[dict[str, Any], MemoryGetOutput | None]],
    checks: dict[str, list[citation_passage.Passage]],
) -> list[dict[str, Any]]:
    """The recheck of the items still to publish, all of it before any write: the
    `stale` outcome of each item whose target moved or whose source changed. Refuses
    with 403 an item one of whose citations the reviewer's check could not read, naming
    the item and never the document, and with 503 a check that ran out of budget: the
    plan is unchanged by either."""
    stale = []
    for item, head in remaining:
        answers = [(c.answer.verdict, c.answer.reason) for c in checks[item["item"]]]
        kinds = {plan_rules.citation_blocks(*answer)[0] for answer in answers}
        if "unreadable" in kinds:
            raise AuthInsufficientError(
                f"item {item['item']!r} cites a document you cannot read; a reviewer who "
                "reads it accepts the plan",
                reason="citation_unreadable",
                item=item["item"],
            )
        if "over_budget" in kinds:
            raise OverloadedError("the citations could not all be checked; retry", retry_after_s=5)
        at = (
            None
            if head is None
            else {"version": head.version, "content_sha256": head.content_sha256}
        )
        why = plan_rules.stale_reason(item, at, answers)
        if why:
            stale.append(plan_rules.outcome(item["item"], plan_rules.ITEM_STALE, reason=why))
    return stale


def _refusal(status: int, code: str, reason: str, item: dict[str, Any]) -> dict[str, Any] | None:
    """The `refused` outcome of a write the memory path refused; None for an error that
    is no refusal (a store failure, a timeout, a rate limit), which ends the call."""
    if not 400 <= status < 500 or status in (408, 429):
        return None
    return plan_rules.outcome(item["item"], plan_rules.ITEM_REFUSED, code=code, reason=reason)


async def _publish(
    row: dict[str, Any], item: dict[str, Any], head: MemoryGetOutput | None
) -> dict[str, Any]:
    """Publish one item as the reviewer's own `memory.set` and answer its outcome. The
    row's `actor` is the reviewer, stamped by the server; its class is `derived`, since
    the reviewer did not write the text; its trace names the correction and the item;
    and it carries the item's references as its evidence, graded `cited`. A write
    answered as a merge into another key stored no row with the trace: it is refused."""
    from server.memory.app.write import handle_memory_set

    target = item["target"]
    existing = None
    if head is not None:
        carried = {field: getattr(head, field) for field in _CARRIED}
        existing = SimpleNamespace(memory_key=target["memory_key"], **carried)
    write = plans.item_write(row, item, existing, dry_run=False)
    references = plan_rules.references(item, row["namespace"])
    write.source_class = "derived"
    write.source_resource_id = str(references[0]["key"]) if references else ""
    write._trace = correction_trace(row["correction_id"], item["item"])
    if references:
        write._grounding = CITED
        write._evidence = citation_pointer.wrap(references)
    try:
        written = await handle_memory_set(write)
    except LoomServerError as e:
        refused = _refusal(e.status_code, e.code, str(e.extra.get("reason") or ""), item)
        if refused is None:
            raise
        return refused
    except HTTPException as e:
        detail: dict[str, Any] = e.detail if isinstance(e.detail, dict) else {}
        # The code alone: a blacklist refusal's `reason` is the pattern author's words.
        refused = _refusal(e.status_code, str(detail.get("code") or ""), "", item)
        if refused is None or not refused["code"]:
            raise
        return refused
    if written.noop:
        return plan_rules.outcome(
            item["item"],
            plan_rules.ITEM_REFUSED,
            code=PreconditionFailedError.code,
            reason="already_stated",
        )
    return _applied(item, written)


async def _accept(
    row: dict[str, Any], caller: corrections.Caller, started_s: int
) -> tuple[dict[str, Any], list[list[citation_passage.Passage]]]:
    """Under the claim: the resume read, the recheck, then each write with its outcome.
    Answers the row as last stored and the quote check made, per item of the plan."""
    org, namespace = row["org"], row["namespace"]
    items = plan_rules.stored_items(row["plan"])
    done = plan_rules.applied_names(json.loads(row["outcomes"]))
    todo = [item for item in items if item["item"] not in done]
    heads = await plans.each([partial(_head, row, item) for item in todo])
    remaining = []
    for item, head in zip(todo, heads, strict=True):
        if head is not None and _own_write(row["correction_id"], item, head):
            row = await _store(row, caller, started_s, [_applied(item, head)])
        else:
            remaining.append((item, head))
    held = [plan_rules.references(item, namespace) for item in items]
    made = iter(await citation_passage.passages(org, namespace, [r for refs in held for r in refs]))
    checks = [[next(made) for r in refs for _ in r["recheck"]] for refs in held]
    by_item = {item["item"]: own for item, own in zip(items, checks, strict=True)}
    stale = _judged(remaining, by_item)
    if stale:
        row = await _store(row, caller, started_s, stale)
        raise PreconditionFailedError(
            "the plan is stale: a target or a cited document changed since it was written; "
            "open the next attempt",
            reason="stale",
            plan_state=plan_rules.STALE,
            items=[{"item": o["item"], "reason": o["reason"]} for o in stale],
        )
    # An erasure reaching the record refuses each outcome write: it refuses here too,
    # before the first item is published.
    if remaining:
        people = {*row["people"], caller.person or ""}
        await record_writes.refuse_erased(org, namespace, started_s, people)
    for item, head in remaining:
        row = await _store(row, caller, started_s, [await _publish(row, item, head)])
    return row, checks


async def handle_knowledge_corrections_apply(
    input: KnowledgeCorrectionsApplyInput,
) -> KnowledgeCorrectionsApplyOutput:
    await record_writes.require_rollout(corrections.every_replica_stores_corrections, "corrections")
    started_s = int(time.time())
    org, namespace, correction_id = input.org, input.namespace, input.correction_id
    try:
        reviewers = await reviewer_subjects(org, namespace, writer_actor())
    except NotAReviewer as e:
        raise _not_a_reviewer(e.reason) from e
    caller = await corrections.token_caller(org, namespace, reads=False)

    async def admitted() -> dict[str, Any]:
        """The correction as stored now, once the reviewer and the plan pass."""
        row = await corrections_store.latest(org, namespace, correction_id)
        if row is None:
            raise corrections.absent()
        refusal = await corrections.not_independent(row, reviewers, caller.person)
        if refusal:
            raise _not_a_reviewer(refusal)
        _check_plan(row, input.approved_sha256)
        return row

    await admitted()
    name = rules.claim_name(org, namespace, rules.base_of(correction_id))
    try:
        async with leases.holding(name, ttl_s=CLAIM_TTL_S, wait_s=CLAIM_WAIT_S) as held:
            if not held:
                raise OverloadedError(
                    "another change of this correction is running; retry", retry_after_s=1
                )
            # What the block judges is what its inserts replace.
            row, checks = await _accept(await admitted(), caller, started_s)
    except leases.ClaimExpired as e:
        # The outcomes stored so far stay; the same call goes on from the resume read.
        raise OverloadedError(
            "the accept ran out of its time; send it again to go on", retry_after_s=1
        ) from e
    return KnowledgeCorrectionsApplyOutput(
        correction=await corrections.served_to(row, caller, checks),
        outcomes=corrections.served_outcomes(row),
    )
