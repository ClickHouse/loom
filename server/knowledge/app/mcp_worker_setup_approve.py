"""Set or revoke a collection's approval of one provisioned worker profile."""

from typing import Any

from server.core.errors import ValidationError
from server.knowledge.api.models_worker_setup import WorkerApproveInput, WorkerApproveOutput
from server.knowledge.app.mcp_worker_approval import (
    ApprovalChange,
    WorkerApprovalRefused,
    WorkerApprovalStale,
    WorkerSetupUnavailable,
    apply_worker_approval,
)
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.store import pg_mcp_worker_approvals as approvals

_MAX_GENERATION = 2**63 - 1  # not a setting: the approval table's bigint


async def handle_worker_approve(input: WorkerApproveInput) -> WorkerApproveOutput:
    expected = int(input.expected_generation)
    if expected > _MAX_GENERATION:
        raise ValidationError("expected_generation is beyond any approval generation")
    modes = 0
    for mode in input.modes:
        modes |= approvals.MODE_BITS[mode]
    key = approvals.ApprovalKey(input.org, input.namespace, input.worker_id, input.profile_digest)
    change = ApprovalChange(key, expected, modes, input.team_access)
    try:
        saved = await apply_worker_approval(
            change, routes=current_routes(), not_erasing=_not_erasing
        )
    except WorkerSetupUnavailable:
        return WorkerApproveOutput(status="unavailable")
    except WorkerApprovalStale:
        return WorkerApproveOutput(status="stale")
    except WorkerApprovalRefused:
        return WorkerApproveOutput(status="denied")
    return WorkerApproveOutput(status="ok", approval_generation=str(saved.generation))


async def _not_erasing(org: str, namespace: str, subject: str, conn: Any) -> bool:
    """Namespace erasure deletes a collection's approvals; an owner's or a user's erasure
    holds none of them, so the approving subject does not narrow the check."""
    # Imported here: the erasure saga imports the knowledge plane.
    from server.erasure.app import ledger_reads

    return not await ledger_reads.namespace_erasure_open_on(conn, org, namespace)
