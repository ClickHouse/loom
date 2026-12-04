"""Resolve a worker source setup from current Loom authority, and carry its selection
evidence from the preview to the registration.

The preview proves the selection through the caller's own linked account. Any server
process may answer the registration, so the preview returns the proof's grant sealed
under the deployment's root secret, and the registration opens it and checks it against
authority it resolves again; the grant binds the source ID, which the preview mints."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, ValidationError

from server.core import pg
from server.core.errors import ErasureRunningError
from server.core.errors import ValidationError as RequestError
from server.core.secrets_at_rest import open_sealed, seal
from server.knowledge.app import sources as source_ops
from server.knowledge.app.mcp_worker_approval import (
    WorkerSetupRefused,
    namespace_erasing,
    require_worker_writer,
)
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.app.mcp_worker_selection import SelectionAuthority
from server.knowledge.domain.mcp_worker_setup import (
    ApprovedWorkerAccount,
    SetupCaller,
    SetupDestination,
    SetupIntent,
    SetupState,
    VerifiedSelectionGrant,
)
from server.knowledge.domain.mcp_worker_source import ReaderConnection, WorkerMode
from server.knowledge.store import pg_mcp_worker_approvals as approvals
from server.knowledge.store import pg_mcp_worker_enrollment as accounts

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.knowledge.api.models_worker_setup import WorkerSourceSetup
    from server.knowledge.app.mcp_worker_routes import WorkerRoutes

_EVIDENCE_PURPOSE = "knowledge_sources.worker_setup_evidence"
# Loom keeps no generation of a collection, its grants or its source policy; the
# registration checks the caller's role afresh under the source lease instead.
_UNVERSIONED = 1
_FIRST_SELECTION = 1  # a new registration's selection generation

type SetupStatus = Literal["denied", "name_taken", "unavailable"]


class SetupRefused(Exception):
    """A setup step's answer other than `ok`."""

    def __init__(self, status: SetupStatus) -> None:
        super().__init__(status)
        self.status: SetupStatus = status


class EvidenceStale(Exception):
    """The registration carries no evidence this deployment sealed for its source name."""


def caller_agent(auth: AuthInfo) -> str:
    """The calling agent a preview is bound to; a person's own session names none, so
    the person stands for it."""
    return auth.agent_principal.removeprefix("agent:") or auth.subject


def destination_id(org: str, namespace: str) -> UUID:
    """A stable ID for the collection, which Loom names only by org and namespace."""
    return uuid.uuid5(uuid.NAMESPACE_URL, "loom:collection:" + json.dumps([org, namespace]))


def intent_of(setup: WorkerSourceSetup) -> SetupIntent:
    return SetupIntent(tuple(setup.selection), setup.mode, share_with_team=setup.team_access)


def servable(setup: WorkerSourceSetup) -> bool:
    """Only a live registration is served. A snapshot or selected refresh needs a stored
    copy and its refresh, and team access a linked team reader, none of which ships."""
    return setup.mode == "live" and not setup.team_access


@dataclass(frozen=True, repr=False)
class SetupAuthority:
    """The caller's approved, linked account as one setup step read it."""

    org: str
    namespace: str
    account: ApprovedWorkerAccount
    team_approved: bool

    def selection(self, source_id: UUID) -> SelectionAuthority:
        return SelectionAuthority(
            self.org,
            self.namespace,
            destination_id(self.org, self.namespace),
            source_id,
            _FIRST_SELECTION,
            self.account.approval_generation,
            self.account.connection,
        )

    def state(
        self, agent: str, source_id: UUID, grant: VerifiedSelectionGrant | None, now: int
    ) -> SetupState:
        caller = SetupCaller(self.org, self.account.connection.owner, agent)
        destination = SetupDestination(
            self.org,
            self.namespace,
            destination_id(self.org, self.namespace),
            # A person's own place takes no source (`require_registrable`), so the
            # destination is a shared one the caller writes, as the caller check proved.
            "team",
            _UNVERSIONED,
            _UNVERSIONED,
            caller,
            ordinary=True,
            can_write=True,
            team_approved=self.team_approved,
        )
        return SetupState(
            caller,
            destination,
            self.account,
            grant,
            source_id,
            _FIRST_SELECTION,
            _UNVERSIONED,
            now,
        )


async def resolve(setup: WorkerSourceSetup, owner: str, routes: WorkerRoutes) -> SetupAuthority:
    """The collection's current approval within the routes file, and the caller's own
    account linked under it; `unavailable` without the approval, `denied` without the
    account."""
    if current_routes() is not routes:
        raise SetupRefused("unavailable")
    org, worker, digest = setup.org, setup.worker_id, setup.profile_digest
    approval = await approvals.current(approvals.ApprovalKey(org, setup.namespace, worker, digest))
    modes: frozenset[WorkerMode] = frozenset(
        mode
        for mode, bit in approvals.MODE_BITS.items()
        if approval is not None
        and approval.modes & bit
        and routes.permits(worker, org, digest, mode, False)
    )
    if approval is None or not approval.active or "live" not in modes:
        raise SetupRefused("unavailable")
    row = await accounts.current_reader_account(
        org, setup.namespace, owner, worker, setup.connection_id
    )
    if row is None or row[0] != digest or not row[1].active:
        raise SetupRefused("denied")
    state = row[1]
    account = ApprovedWorkerAccount(
        org,
        ReaderConnection(owner, worker, setup.connection_id, state.generation, digest),
        approval.generation,
        active=True,
        modes=modes,
        verified_resource_space=state.resource_space,
        # No operation links a team reader, so no registration checks one.
        exact_reader_checks=False,
    )
    return SetupAuthority(org, setup.namespace, account, approval.team_access)


async def recheck(
    setup: WorkerSourceSetup, auth: AuthInfo, owner: str, routes: WorkerRoutes
) -> SetupAuthority:
    """`resolve` after the caller check again, which must find the same caller."""
    try:
        if await require_worker_writer(auth, setup.org, setup.namespace) != owner:
            raise SetupRefused("denied")
    except WorkerSetupRefused:
        raise SetupRefused("denied") from None
    return await resolve(setup, owner, routes)


async def require_registrable(org: str, namespace: str, name: str) -> None:
    """The checks `knowledge.source.add` makes of a new source: a collection that takes
    sources, no erasure that may still reach it, and a free name. A held name answers
    `name_taken`, an erasure `denied`; any other refusal is the add's own error."""
    try:
        await source_ops._require_source_namespace(org, namespace)
        await source_ops._require_no_erasure(org, namespace)
        if pg.enabled():
            # The worker account rows a namespace erasure deletes live in Postgres.
            async with pg.connection() as conn:
                if await namespace_erasing(conn, org, namespace):
                    raise SetupRefused("denied")
        await source_ops._require_free(org, namespace, name)
    except ErasureRunningError:
        raise SetupRefused("denied") from None
    except RequestError as error:
        # An active source of the name, or a removed worker source that keeps it.
        if error.to_detail()["code"] in ("SOURCE_EXISTS", "SOURCE_WORKER_OWNED"):
            raise SetupRefused("name_taken") from None
        raise


class _Evidence(BaseModel):
    """A sealed selection grant and the source name it was previewed for."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    org: str
    namespace: str
    owner: str
    worker_id: UUID
    connection_id: UUID
    connection_generation: int
    profile_digest: str
    approval_generation: int
    resources_sha256: str
    confirmed_at: int
    expires_at: int
    destination_id: UUID
    source_id: UUID
    selection_generation: int


def seal_evidence(name: str, grant: VerifiedSelectionGrant) -> str:
    account = grant.connection
    evidence = _Evidence(
        name=name,
        org=grant.org,
        namespace=grant.namespace,
        owner=account.owner,
        worker_id=account.worker_id,
        connection_id=account.connection_id,
        connection_generation=account.connection_generation,
        profile_digest=account.profile_digest,
        approval_generation=grant.approval_generation,
        resources_sha256=grant.resources_sha256,
        confirmed_at=grant.confirmed_at,
        expires_at=grant.expires_at,
        destination_id=grant.destination_id,
        source_id=grant.source_id,
        selection_generation=grant.selection_generation,
    )
    return seal(_EVIDENCE_PURPOSE, evidence.model_dump_json())


def open_evidence(setup: WorkerSourceSetup, token: str) -> VerifiedSelectionGrant:
    """The grant the preview sealed for this source name; any other token, including one
    sealed before the root secret rotated, is stale."""
    plain = open_sealed(_EVIDENCE_PURPOSE, token)
    if plain is None:
        raise EvidenceStale()
    try:
        evidence = _Evidence.model_validate_json(plain)
    except ValidationError:
        raise EvidenceStale() from None
    if evidence.name != setup.name:
        raise EvidenceStale()
    account = ReaderConnection(
        evidence.owner,
        evidence.worker_id,
        evidence.connection_id,
        evidence.connection_generation,
        evidence.profile_digest,
    )
    return VerifiedSelectionGrant(
        evidence.org,
        account,
        evidence.approval_generation,
        evidence.resources_sha256,
        evidence.confirmed_at,
        evidence.expires_at,
        evidence.namespace,
        evidence.destination_id,
        evidence.source_id,
        evidence.selection_generation,
    )
