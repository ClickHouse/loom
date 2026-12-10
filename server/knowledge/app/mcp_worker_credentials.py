"""Ask a source worker to delete the credential of an account Loom has revoked.

Loom's half of a revocation is its own account row, written before this is called. The
worker's half is the token in its secret mount, which only the worker can delete and
which may be out of reach: an answer that is not exactly the expected one is `pending`,
never `deleted`."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, ValidationError

from server.core.diagnostics import private_work
from server.knowledge.app.mcp_worker_authorize import admitted
from server.knowledge.app.mcp_worker_enrollment import (
    AuthorizationBinding,
    EnrollmentRefused,
    issue_authorization_grant,
)
from server.knowledge.app.mcp_worker_read import WorkerReadRefused

if TYPE_CHECKING:
    from server.knowledge.app.mcp_worker_routes import WorkerRoutes
    from server.knowledge.store.pg_mcp_worker_enrollment import AccountKey

# `unreached`: the routes file no longer names the worker or the profile, so the
# credential is the operator's to remove.
type WorkerCredential = Literal["deleted", "kept", "pending", "unreached"]


class _RevokeAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    status: Literal["ok"]
    credential: Literal["deleted", "kept"]


async def revoke_at_worker(
    routes: WorkerRoutes, account: AccountKey, generation: int, *, until: float
) -> WorkerCredential:
    """What became of `account`'s credential on its worker. The grant names the owner,
    organization and generation of Loom's account row. A worker that answers
    `overloaded` is asked again with a fresh grant until the loop time `until`; any
    other refusal, shape or transport failure is `pending`. Never raises for a worker
    failure, and holds no Postgres connection."""
    with private_work():
        channel = routes.get(account.worker_id)
        profile = routes.profile(account.worker_id, account.org, account.profile_digest)
        if channel is None or profile is None:
            return "unreached"
        # Every record of a profile no person authorizes is the operator's.
        if not profile.person_authorization:
            return "kept"
        signer = routes.grant_signer(account.worker_id)
        if signer is None or asyncio.get_running_loop().time() >= until:
            return "pending"
        issuer, key = signer

        async def ask() -> bytearray:
            binding = AuthorizationBinding(
                account.org,
                account.requester,
                account.worker_id,
                account.profile_digest,
                uuid4(),
                account.connection_id,
                generation,
            )
            grant = issue_authorization_grant(binding, "authorize_revoke", issuer=issuer, key=key)
            return await channel.request_authorization(account.worker_id, "authorize_revoke", grant)

        try:
            async with asyncio.timeout_at(until):
                answer = await admitted(ask, until)
            return _RevokeAnswer.model_validate_json(answer).credential
        except (WorkerReadRefused, EnrollmentRefused, ValidationError, TimeoutError):
            return "pending"
