"""Show the operator's provision and current approval to a collection administrator."""

from uuid import UUID

from server.auth.context import current_auth
from server.core.diagnostics import private_work
from server.knowledge.api.models_worker_setup import (
    WorkerProfileChoice,
    WorkerProfileCursor,
    WorkerProfilesInput,
    WorkerProfilesOutput,
)
from server.knowledge.app.mcp_worker_approval import (
    WorkerApprovalRefused,
    require_worker_setup_admin,
)
from server.knowledge.app.mcp_worker_routes import WorkerProfile
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.store import pg_mcp_worker_approvals as approvals


async def handle_worker_profiles(input: WorkerProfilesInput) -> WorkerProfilesOutput:
    with private_work():
        auth = current_auth()
        if auth is None:
            return WorkerProfilesOutput(status="denied")
        try:
            subject = await require_worker_setup_admin(auth, input.org, input.namespace)
            routes = current_routes()
            if routes is None:
                return WorkerProfilesOutput(status="unavailable")
            after = (input.after.worker_id, input.after.profile_digest) if input.after else None
            items, cursor = routes.provisioned_page(input.org, after=after, limit=input.limit)
            keys = tuple((worker, profile.digest) for worker, profile, _ in items)
            current = await approvals.page(input.org, input.namespace, keys)
            # The approvals read may outlast a revocation or a routes reload: answer only
            # what the caller could still read when it ended.
            if (
                await require_worker_setup_admin(auth, input.org, input.namespace) != subject
                or current_routes() is not routes
            ):
                raise WorkerApprovalRefused()
        except WorkerApprovalRefused:
            return WorkerProfilesOutput(status="denied")
    if current is None:
        return WorkerProfilesOutput(status="unavailable")
    return WorkerProfilesOutput(
        status="ok",
        profiles=[
            _choice(worker, profile, enrollment, current.get((worker, profile.digest)))
            for worker, profile, enrollment in items
        ],
        next_page=WorkerProfileCursor(worker_id=cursor[0], profile_digest=cursor[1])
        if cursor
        else None,
    )


def _choice(
    worker: UUID,
    profile: WorkerProfile,
    enrollment: bool,
    approval: approvals.WorkerApproval | None,
) -> WorkerProfileChoice:
    """An approval shows only what the current provision still allows of it."""
    approved = approval.modes if approval is not None and approval.active else 0
    provisioned = [mode for mode in approvals.MODE_BITS if mode in profile.modes]
    approved_modes = [mode for mode in provisioned if approved & approvals.MODE_BITS[mode]]
    return WorkerProfileChoice(
        worker_id=worker,
        profile_digest=profile.digest,
        provisioned_modes=provisioned,
        approved_modes=approved_modes,
        provisioned_team_access=profile.team_access,
        approved_team_access=bool(
            approved_modes and approval and approval.team_access and profile.team_access
        ),
        enrollment_configured=enrollment,
        approval_generation=str(approval.generation) if approval is not None else "0",
    )
