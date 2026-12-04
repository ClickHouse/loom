"""Operations a collection sets up source workers with: an administrator's profile list
and approval, and a member's link of their own worker account."""

from server.knowledge.api.models_worker_setup import (
    WorkerApproveInput,
    WorkerApproveOutput,
    WorkerEnrollInput,
    WorkerEnrollOutput,
    WorkerProfilesInput,
    WorkerProfilesOutput,
)
from server.knowledge.app.mcp_worker_setup_approve import handle_worker_approve
from server.knowledge.app.mcp_worker_setup_enroll import handle_worker_enroll
from server.knowledge.app.mcp_worker_setup_profiles import handle_worker_profiles
from server.operations.base import Operation, Role

knowledge_source_worker_profiles = Operation(
    name="knowledge.source.worker_profiles",
    input_model=WorkerProfilesInput,
    output_model=WorkerProfilesOutput,
    handler=handle_worker_profiles,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=False,
    maturity="experimental",
)

# Not idempotent: a retry after a lost answer reads `stale`, since the first call moved
# the generation it names.
knowledge_source_worker_approve = Operation(
    name="knowledge.source.worker_approve",
    input_model=WorkerApproveInput,
    output_model=WorkerApproveOutput,
    handler=handle_worker_approve,
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
    maturity="experimental",
)

# A viewer, as for the live read the linked account serves: the link writes only the
# caller's own account row. Not idempotent: a retry while the first call still runs
# answers `overloaded`, since that call's challenge is live.
knowledge_source_worker_enroll = Operation(
    name="knowledge.source.worker_enroll",
    input_model=WorkerEnrollInput,
    output_model=WorkerEnrollOutput,
    handler=handle_worker_enroll,
    idempotent=False,
    required_role=Role.VIEWER,
    audit=True,
    maturity="experimental",
)

OPERATIONS = [
    knowledge_source_worker_profiles,
    knowledge_source_worker_approve,
    knowledge_source_worker_enroll,
]
