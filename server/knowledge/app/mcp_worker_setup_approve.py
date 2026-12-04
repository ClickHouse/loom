"""Set or revoke a collection's approval of one provisioned worker profile."""

from typing import Any

from server.knowledge.api.models_worker_setup import WorkerApproveInput, WorkerApproveOutput
from server.knowledge.app.mcp_worker_approval import (
    ApprovalChange,
    WorkerApprovalStale,
    WorkerSetupRefused,
    WorkerSetupUnavailable,
    apply_worker_approval,
    namespace_erasing,
)
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.store import pg_mcp_worker_approvals as approvals


async def handle_worker_approve(input: WorkerApproveInput) -> WorkerApproveOutput:
    expected = int(input.expected_generation)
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
    except WorkerSetupRefused:
        return WorkerApproveOutput(status="denied")
    return WorkerApproveOutput(status="ok", approval_generation=str(saved.generation))


async def _not_erasing(org: str, namespace: str, subject: str, conn: Any) -> bool:
    """Namespace erasure deletes a collection's approvals; an owner's or a user's erasure
    holds none of them, so the approving subject does not narrow the check."""
    return not await namespace_erasing(conn, org, namespace)
