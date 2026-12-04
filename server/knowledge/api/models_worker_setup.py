"""Source worker setup: for a collection administrator, the operator's provisioned
profiles and the collection's approval of one; for a collection member, linking their
own worker account."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from server.knowledge.domain.mcp_worker_setup import MAX_WORKER_PROFILE_PAGE
from server.knowledge.domain.mcp_worker_source import WorkerMode

_ScopeName = Annotated[str, StringConstraints(min_length=1, max_length=255)]
_ProfileDigest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
_MAX_GENERATION = 2**63 - 1  # not a setting: the approval and account tables' bigint


def _bigint(value: str) -> str:
    if int(value) > _MAX_GENERATION:
        raise ValueError("beyond any generation")
    return value


# A Postgres bigint as exact decimal text, which a JSON number cannot carry past 2**53.
_Generation = Annotated[
    str, StringConstraints(pattern=r"^(0|[1-9][0-9]{0,18})$"), AfterValidator(_bigint)
]
_PositiveGeneration = Annotated[
    str, StringConstraints(pattern=r"^[1-9][0-9]{0,18}$"), AfterValidator(_bigint)
]


class WorkerProfileCursor(BaseModel):
    """Position in an organization's ordered profile list."""

    worker_id: UUID = Field(description="Worker of the last profile on the previous page.")
    profile_digest: _ProfileDigest = Field(description="Digest of that profile.")


class WorkerProfilesInput(BaseModel):
    """List provisioned source worker profiles and their current collection approval."""

    model_config = ConfigDict(hide_input_in_errors=True)

    org: _ScopeName = Field(description="Organization that owns the collection.")
    namespace: _ScopeName = Field(description="Collection whose approvals are read.")
    limit: Annotated[int, Field(ge=1, le=MAX_WORKER_PROFILE_PAGE, strict=True)] = Field(
        default=20, description="Profiles per page, 1 to 50; 20 by default."
    )
    after: WorkerProfileCursor | None = Field(
        default=None, description="The previous page's `next_page`; omit for the first page."
    )


class WorkerProfileChoice(BaseModel):
    worker_id: UUID = Field(description="Opaque worker identifier.")
    profile_digest: _ProfileDigest = Field(description="Opaque profile digest.")
    provisioned_modes: list[WorkerMode] = Field(
        description="Modes the operator allows; empty for an approval of a removed profile."
    )
    approved_modes: list[WorkerMode] = Field(description="Modes the collection approves.")
    provisioned_team_access: bool = Field(description="Whether the operator allows team reads.")
    approved_team_access: bool = Field(description="Whether the collection approves team reads.")
    enrollment_configured: bool = Field(description="Whether the worker can enroll accounts.")
    approval_active: bool = Field(
        description="Whether a stored approval is active, even if the provision allows none of it."
    )
    approval_generation: _Generation = Field(
        description="Exact decimal approval generation to send when changing it; 0 is none."
    )


class WorkerProfilesOutput(BaseModel):
    status: Literal["ok", "denied", "unavailable"] = Field(
        description=(
            "`ok` carries the page; `denied` when the caller cannot set up this collection;"
            " `unavailable` when the deployment provisions no source workers."
        )
    )
    profiles: list[WorkerProfileChoice] = Field(
        default_factory=list,
        description="Provisioned profiles and approvals of removed ones, by worker and digest.",
    )
    next_page: WorkerProfileCursor | None = Field(
        default=None, description="Cursor of the next page; none on the last."
    )


class WorkerApproveInput(BaseModel):
    """Set or revoke the collection's approval of one provisioned worker profile."""

    model_config = ConfigDict(hide_input_in_errors=True)

    org: _ScopeName = Field(description="Organization that owns the collection.")
    namespace: _ScopeName = Field(description="Collection the approval belongs to.")
    worker_id: UUID = Field(description="Worker of the profile, as the profile list names it.")
    profile_digest: _ProfileDigest = Field(description="Digest of the profile.")
    modes: list[WorkerMode] = Field(
        max_length=3, description="Modes to approve; an empty list revokes the approval."
    )
    team_access: bool = Field(
        default=False, description="Approve team reads; needs at least one mode."
    )
    expected_generation: _Generation = Field(
        description="The `approval_generation` last read; 0 creates the first approval."
    )


class WorkerApproveOutput(BaseModel):
    status: Literal["ok", "denied", "stale", "unavailable"] = Field(
        description=(
            "`ok` carries the new generation; `stale`: the approval changed since it was"
            " read, so read it again and retry; `denied`: the caller cannot make this"
            " change; `unavailable`: no source workers are provisioned."
        )
    )
    approval_generation: _Generation | None = Field(
        default=None, description="The approval's new generation when `status` is `ok`."
    )


class WorkerEnrollInput(BaseModel):
    """Link the caller's own operator-provisioned worker account to an approved profile."""

    model_config = ConfigDict(hide_input_in_errors=True)

    org: _ScopeName = Field(description="Organization that owns the collection.")
    namespace: _ScopeName = Field(description="Collection whose approval the account serves.")
    worker_id: UUID = Field(description="Worker of the approved profile, as the operator names it.")
    profile_digest: _ProfileDigest = Field(description="Digest of the approved profile.")
    connection_id: UUID = Field(
        description="Opaque ID of the caller's worker account, as the operator gave it."
    )
    connection_generation: _PositiveGeneration = Field(
        description="Exact decimal generation of that account, as the operator gave it."
    )


class WorkerEnrollOutput(BaseModel):
    status: Literal["ok", "denied", "overloaded", "timeout", "unavailable"] = Field(
        description=(
            "`ok`: the account is linked; `denied`: it cannot be linked here; `overloaded`"
            " (enrollment busy) and `timeout` may be retried; `unavailable`: this"
            " collection's profile cannot enroll accounts now."
        )
    )
    connection_id: UUID | None = Field(
        default=None, description="The linked account's opaque ID when `status` is `ok`."
    )
    connection_generation: _Generation | None = Field(
        default=None, description="Its exact decimal generation when `status` is `ok`."
    )
