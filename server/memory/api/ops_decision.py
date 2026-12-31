"""Operations over the wire models in `server.memory.api.models_decision`."""

from __future__ import annotations

from typing import Any

from server.memory.api.models_decision import (
    DecisionOutcomeInput,
    DecisionOutcomeOutput,
    DecisionPrecedentsInput,
    DecisionPrecedentsOutput,
    DecisionPurgeOrphanedInput,
    DecisionPurgeOrphanedOutput,
    DecisionRecordInput,
    DecisionRecordOutput,
    DecisionReviewInput,
    DecisionReviewOutput,
    DecisionReviewQueueInput,
    DecisionReviewQueueOutput,
)
from server.memory.api.models_pr_block import DecisionPrBlockInput, DecisionPrBlockOutput
from server.memory.app.decision import (
    handle_decision_outcome,
    handle_decision_precedents,
    handle_decision_record_op,
)
from server.memory.app.decision_orphans import (
    handle_decision_purge_orphaned,
    purge_audit_subject,
)
from server.memory.app.decision_review import handle_decision_review, review_audit_subject
from server.memory.app.pr_block import handle_decision_pr_block
from server.memory.app.read_receipts import pr_block_items, records_receipts, resting_items
from server.memory.app.review_queue import handle_decision_review_queue
from server.memory.domain.read_receipts import RECEIPT_COVERAGE_MIGRATION
from server.operations.base import Operation, Role
from server.operations.reply_shape import ReplyShape

decision_record = Operation(
    name="decision.record",
    maturity="experimental",
    input_model=DecisionRecordInput,
    output_model=DecisionRecordOutput,
    # The write has landed when its receipts are built, so it queues them (`writes`): with
    # no dry run, it never commits them first, and no gate migration applies.
    handler=records_receipts(resting_items, writes=True)(handle_decision_record_op),
    # Same category+scenario → supersedes; the record plane is versioned.
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
    # A coding plugin records a decision its person made in the session, as memory.set is
    # dual-use: deployment session protection admits the call.
    session_content=True,
    # Only the server sets a people field's basis: one sent is served unread, never refused
    # as a misspelled `decision_maker`, `owner` or `due`.
    discarded_args=frozenset({"decision_maker_basis", "owner_basis", "due_basis"}),
)

decision_precedents = Operation(
    name="decision.precedents",
    maturity="experimental",
    input_model=DecisionPrecedentsInput,
    output_model=DecisionPrecedentsOutput,
    handler=handle_decision_precedents,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    # A call ranks through a memory search, which may ask a model, so a cut never replays
    # it: the transport parks the hits of the precedents it leaves out as a page its
    # `page` reads by key (`search_pages.hit_list_parker`).
    reply_shape=ReplyShape(kind="items", paths=("precedents",), narrow=("top_k",)),
)

decision_outcome = Operation(
    name="decision.outcome",
    maturity="experimental",
    input_model=DecisionOutcomeInput,
    output_model=DecisionOutcomeOutput,
    handler=handle_decision_outcome,
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
)


def _review_namespace(inp: DecisionReviewInput, out: dict[str, Any] | None) -> str:
    """The decision's own namespace, where its review's audit row is filed."""
    return str((out or {}).get("namespace") or inp.namespace)


decision_review = Operation(
    name="decision.review",
    maturity="experimental",
    input_model=DecisionReviewInput,
    output_model=DecisionReviewOutput,
    handler=handle_decision_review,
    # A repeat by the same caller (a confirm at the same content, a mark that stands at
    # the content it marked, a withdraw already made) writes no record and answers
    # changed=false, finishing what an earlier attempt left. A correction's retry meets the
    # content it wrote and answers 409.
    idempotent=True,
    required_role=Role.VIEWER,
    audit=True,
    audit_subject=review_audit_subject,
    audit_namespace=_review_namespace,
    # Addressed by an org-wide id: the handler authorizes the row's own namespace and
    # answers a row the caller cannot read as missing. The transport checks the role only,
    # on no namespace (as memory.verify): `row_scoped` alone would still check VIEWER on
    # the `namespace` the body names.
    skip_namespace_authz=True,
    row_scoped=True,
)

decision_review_queue = Operation(
    name="decision.review_queue",
    maturity="experimental",
    input_model=DecisionReviewQueueInput,
    output_model=DecisionReviewQueueOutput,
    handler=handle_decision_review_queue,
    idempotent=True,
    required_role=Role.VIEWER,
    # A read: nothing is stored. The rows a caller may not review still list, with the
    # reason each action is refused.
    audit=False,
)

decision_pr_block = Operation(
    name="decision.pr_block",
    maturity="experimental",
    input_model=DecisionPrBlockInput,
    output_model=DecisionPrBlockOutput,
    handler=records_receipts(pr_block_items, required_from=RECEIPT_COVERAGE_MIGRATION)(
        handle_decision_pr_block
    ),
    # Equal inputs and decision versions answer the same block, byte for byte.
    idempotent=True,
    required_role=Role.VIEWER,
    # A read: nothing is stored, and the logs hold counts and ids, never body text.
    audit=False,
)

decision_purge_orphaned = Operation(
    name="decision.purge_orphaned",
    maturity="experimental",
    input_model=DecisionPurgeOrphanedInput,
    output_model=DecisionPurgeOrphanedOutput,
    handler=handle_decision_purge_orphaned,
    # The dry run answers the same hash for the same set; a confirmed call marks the set,
    # so its repeat finds none of it and is refused `preview_changed`.
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=purge_audit_subject,
)

OPERATIONS: list[Operation] = [
    decision_record,
    decision_precedents,
    decision_outcome,
    decision_review,
    decision_review_queue,
    decision_pr_block,
    decision_purge_orphaned,
]
