"""`knowledge.corrections.apply`: an independent admin accepts a change plan by its hash.

The reviewer administers the namespace, signs in under their own name, did not prepare
the plan and filed no report an item rests on alone: the rule of a memory proposal
(`server.identity.app.reviewers`). They name the plan's hash, so they approve the text
they read. Under the correction's claim each item is published through its record's
own path as the reviewer's own write, under the target row's identity, with the
correction and the item as its trace, and its outcome is stored before the next item
begins: a memory item through `memory.set`; a definition item through `memory.set` and
then the promotion that names the written hash; a procedure item through
`procedure.revise`.

Nothing is published twice. Before any judgment the head of every item that has no
`applied` outcome is read: one that carries the item's trace and the hash of its value
is this plan's own write, and is recorded; a definition is recorded only when the shared
layer holds that content, and is promoted otherwise; a procedure that serves the item's
graph is recorded. The targets and the citations of the rest are then checked again
under the reviewer's token, all of them before any of their writes: a moved target or an
edited source stores the plan `stale`, which is final. Rules live in
`server.knowledge.domain.correction_plan` (docs/architecture/corrections.md).
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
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
from server.memory.api.models_crud import MemoryGetOutput
from server.memory.api.models_lifecycle import MemoryPromoteInput
from server.memory.api.models_procedure import ProcedureReviseInput
from server.memory.app.provenance import writer_actor
from server.memory.domain.delete_marks import correction_trace
from server.memory.domain.grounding import CITED
from server.memory.domain.procedure_graph import graph_digest
from server.observability import audit

# One accept holds the correction's claim for the resume read, the recheck and every
# item's write and outcome: ten items, each one memory write and one row version, with
# one promotion for a definition.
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


class _Refused(Exception):
    """The path that publishes an item refused it; `outcome` is what the plan stores."""

    def __init__(self, outcome: dict[str, Any]) -> None:
        super().__init__(outcome["code"])
        self.outcome = outcome


def _own_write(correction_id: str, item: dict[str, Any], head: MemoryGetOutput) -> bool:
    """Whether `head` is the row this plan published for `item`: it carries the item's
    trace and the hash of the item's value. An update that keeps the row's text keeps the
    trace; the hash holds the match to the plan's own text. A procedure is the item's
    when it serves the item's graph, whoever revised it to that graph."""
    if item["value"] is None:
        return False
    if item["action"] == plan_rules.PROCEDURE:
        return plans.serving_digest(head) == graph_digest(plans.proposed_graph(item))
    return head.source_trace == correction_trace(
        correction_id, item["item"]
    ) and head.content_sha256 == served_content_sha256(item["value"])


def _applied(item: dict[str, Any], written: Any, **promotion: Any) -> dict[str, Any]:
    """The `applied` outcome of an item `written` as a memory row; `promotion` holds
    what a definition item's promotion adds."""
    return plan_rules.outcome(
        item["item"],
        plan_rules.ITEM_APPLIED,
        memory_id=str(written.memory_id),
        version=int(written.version or 0),
        content_sha256=str(written.content_sha256),
        **promotion,
    )


def _revised(
    item: dict[str, Any], *, version: int, revision: int, digest: str, under_test: bool
) -> dict[str, Any]:
    """The `applied` outcome of a procedure item: the row version and the revision that
    serve its graph, and whether that revision is under test."""
    return plan_rules.outcome(
        item["item"],
        plan_rules.ITEM_APPLIED,
        version=version,
        memory_key=item["target"]["memory_key"],
        revision=revision,
        digest=digest,
        under_test=under_test,
    )


async def _found_again(
    row: dict[str, Any], item: dict[str, Any], head: MemoryGetOutput | None
) -> tuple[dict[str, Any] | None, bool]:
    """The resume read of one item: (its `applied` outcome when this plan already
    published it, whether its row is written and only its promotion is left). A
    definition's row is published once the shared layer holds its content."""
    from server.memory.app import definition_review
    from server.memory.app.procedure_evolve import pending_revision

    if head is None or not _own_write(row["correction_id"], item, head):
        return None, False
    if item["action"] == plan_rules.PROCEDURE:
        value: dict[str, Any] = dict(head.value)  # type: ignore[arg-type]
        return _revised(
            item,
            version=int(head.version or 0),
            revision=int(value.get("revision") or 1),
            digest=graph_digest(plans.proposed_graph(item)),
            under_test=pending_revision(value) is not None,
        ), False
    if not plan_rules.is_definition(item["target"]):
        return _applied(item, head), False
    served = await definition_review.shared_holds(
        row["org"], row["namespace"], item["target"]["memory_key"], str(head.content_sha256)
    )
    # The accept that promoted stopped before it stored the outcome: its event is not known.
    return (
        (_applied(item, head, promoted=True, promotion_event=""), False) if served else (None, True)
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
    """The recheck of the items still to publish, all of it before any of their writes:
    the `stale` outcome of each item whose target moved or whose source changed. Refuses
    with 403 an item one of whose citations the reviewer's check could not read, naming
    the item and never the document, and with 503 a check that ran out of budget: the
    plan is as the resume read left it after either."""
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
        at: dict[str, Any] | None
        if item["action"] == plan_rules.PROCEDURE:
            serving = plans.serving_digest(head)
            at = None if serving is None else {"graph_digest": serving}
        elif head is None:
            at = None
        else:
            at = {"version": head.version, "content_sha256": head.content_sha256}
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


@contextmanager
def _refusals(item: dict[str, Any]) -> Iterator[None]:
    """Raises as `_Refused`, with the item's `refused` outcome, a refusal of the call
    made inside; an error that is no refusal leaves as it is."""
    try:
        yield
    except LoomServerError as e:
        refused = _refusal(e.status_code, e.code, str(e.extra.get("reason") or ""), item)
        if refused is None:
            raise
        raise _Refused(refused) from e
    except HTTPException as e:
        detail: dict[str, Any] = e.detail if isinstance(e.detail, dict) else {}
        # The code alone: a blacklist refusal's `reason` is the pattern author's words.
        refused = _refusal(e.status_code, str(detail.get("code") or ""), "", item)
        if refused is None or not refused["code"]:
            raise
        raise _Refused(refused) from e


async def _promote(row: dict[str, Any], item: dict[str, Any], written: Any) -> dict[str, Any]:
    """Promote the definition row `written` for `item`, naming the hash of the written
    content, as the review of a definition draft promotes one, and answer the item's
    outcome: `applied` once the promotion answered, `refused` with its code when it
    refused. The row stays either way, carrying the trace: the next accept promotes it."""
    from server.memory.app import promote

    org, namespace, key = row["org"], row["namespace"], item["target"]["memory_key"]
    approved = str(written.content_sha256)
    try:
        with _refusals(item):
            out = await promote.handle_memory_promote(
                MemoryPromoteInput(
                    org=org,
                    namespace=namespace,
                    agent="-",
                    memory_key=key,
                    approved_sha256=approved,
                    rationale=correction_trace(row["correction_id"], item["item"]),
                )
            )
    except _Refused as refused:
        return refused.outcome
    await audit.emit(
        "memory.promote",
        org=org,
        namespace=namespace,
        actor=writer_actor(),
        request_id=out.promotion_event,
        subject={
            "memory_key": key,
            "promotion_event": out.promotion_event,
            "approved_sha256": approved,
        },
    )
    return _applied(item, written, promoted=True, promotion_event=out.promotion_event)


async def _revise(row: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    """Publish a procedure item as the reviewer's own `procedure.revise`, never forced,
    and answer its outcome. The revision's reason and the row version's trace name the
    correction and the item. The revision serves at once and stays under test until the
    procedure's own evaluation accepts it or restores the graph before it; a graph that
    withdraws the revision under test leaves none. The revision compares the item's
    digest on the read its write is conditioned on, so a procedure that serves another
    graph by then is refused `target_changed`: the next accept finds the moved target."""
    from server.memory.app.procedure_evolve import handle_procedure_revise

    target = item["target"]
    revision = ProcedureReviseInput(
        org=row["org"],
        namespace=row["namespace"],
        agent=target["agent"],
        user_id=target["user_id"],
        session_id=target["session_id"],
        memory_key=target["memory_key"],
        graph=item["value"],
        reason=correction_trace(row["correction_id"], item["item"]),
    )
    revision._trace = revision.reason
    revision._if_digest = target["graph_digest"]
    with _refusals(item):
        out = await handle_procedure_revise(revision)
    return _revised(
        item,
        version=out.version,
        revision=out.revision,
        digest=out.digest,
        under_test=out.outcome != "withdrawn",
    )


async def _publish(
    row: dict[str, Any], item: dict[str, Any], head: MemoryGetOutput | None
) -> dict[str, Any]:
    """Publish one item through its record's own path and answer its outcome: a
    procedure item as a revision; a definition item as the memory write and then its
    promotion, once the refusals a promotion makes before it writes have passed again;
    any other item as the memory write."""
    from server.memory.app import definition_review

    try:
        if item["action"] == plan_rules.PROCEDURE:
            return await _revise(row, item)
        if not plan_rules.is_definition(item["target"]):
            return _applied(item, await _write(row, item, head))
        with _refusals(item):
            await definition_review.preflight(
                row["org"], row["namespace"], item["target"]["memory_key"], item["value"]
            )
        return await _promote(row, item, await _write(row, item, head))
    except _Refused as refused:
        return refused.outcome


async def _write(row: dict[str, Any], item: dict[str, Any], head: MemoryGetOutput | None) -> Any:
    """Write one item as the reviewer's own `memory.set` and answer what it wrote. The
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
    with _refusals(item):
        written = await handle_memory_set(write)
    if written.noop:
        raise _Refused(
            plan_rules.outcome(
                item["item"],
                plan_rules.ITEM_REFUSED,
                code=PreconditionFailedError.code,
                reason="already_stated",
            )
        )
    return written


async def _accept(
    row: dict[str, Any], caller: corrections.Caller, started_s: int
) -> tuple[dict[str, Any], list[list[citation_passage.Passage]]]:
    """Under the claim: the resume read, which makes the promotion a written definition
    lacks; the recheck; then each write with its outcome. Answers the row as last stored
    and the quote check made, per item of the plan."""
    org, namespace = row["org"], row["namespace"]
    items = plan_rules.stored_items(row["plan"])
    done = plan_rules.applied_names(json.loads(row["outcomes"]))
    todo = [item for item in items if item["item"] not in done]
    heads = await plans.each([partial(plans.exact_row, row, item["target"]) for item in todo])
    people = {*row["people"], caller.person or ""}
    # In plan order: the items this plan has not published, each with its head.
    pending = []
    for item, head in zip(todo, heads, strict=True):
        applied, written = await _found_again(row, item, head)
        if written:
            # The row this plan wrote is not judged again: its promotion is made here,
            # before a stale item of the plan can end the accept. An erasure reaching
            # the record refuses the outcome write, so it refuses the promotion too.
            await record_writes.refuse_erased(org, namespace, started_s, people)
            applied = await _promote(row, item, head)
        if applied is not None:
            row = await _store(row, caller, started_s, [applied])
        else:
            pending.append((item, head))
    held = [plan_rules.references(item, namespace) for item in items]
    made = iter(await citation_passage.passages(org, namespace, [r for refs in held for r in refs]))
    checks = [[next(made) for r in refs for _ in r["recheck"]] for refs in held]
    by_item = {item["item"]: own for item, own in zip(items, checks, strict=True)}
    stale = _judged(pending, by_item)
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
    if pending:
        await record_writes.refuse_erased(org, namespace, started_s, people)
    for item, head in pending:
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
