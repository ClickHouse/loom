"""Operations a collection administrator sets up source workers with."""

from server.knowledge.api.models_worker_setup import (
    WorkerApproveInput,
    WorkerApproveOutput,
    WorkerProfilesInput,
    WorkerProfilesOutput,
)
from server.knowledge.app.mcp_worker_setup_approve import handle_worker_approve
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

OPERATIONS = [knowledge_source_worker_profiles, knowledge_source_worker_approve]
