"""Wire models of `org.platform_grants`: an org admin lists the live platform grants of its
own org, the grants whose subject is `platform:<subject>`, through which an operator of the
deployment reads or writes one namespace of the org until the grant ends."""

from __future__ import annotations

from datetime import datetime
from typing import Final

from pydantic import BaseModel, Field

from server.operations.base import GrantRoleStr

# not a setting: the op's wire bound, stated in its input schema and the SDKs
PLATFORM_GRANTS_MAX: Final = 500


class OrgPlatformGrantsInput(BaseModel):
    org: str = Field(
        min_length=1,
        max_length=2048,
        description="The org whose platform grants are listed: the caller's own.",
    )
    limit: int = Field(
        default=100,
        ge=1,
        le=PLATFORM_GRANTS_MAX,
        description="The most grants answered, soonest expiry first; 1 to 500.",
    )


class PlatformGrantEntry(BaseModel):
    namespace: str = Field(description="The namespace the grant admits the operator to.")
    subject: str = Field(description="The operator, spelled `platform:<subject>`.")
    role: GrantRoleStr = Field(description="`viewer` or `writer`.")
    granted_by: str = Field(description="The org admin who gave the grant.")
    granted_at: datetime = Field(description="When the grant was written (UTC).")
    expires_at: datetime | None = Field(
        default=None, description="When the grant ends (UTC), at most 30 days after it began."
    )
    reason: str = Field(default="", description="Why the grant was given.")


class OrgPlatformGrantsOutput(BaseModel):
    org: str = Field(description="The org.")
    grants: list[PlatformGrantEntry] = Field(
        default_factory=list,
        description="The live platform grants; `grants.revoke` ends one at once.",
    )
    truncated: bool = Field(
        default=False, description="Whether more live grants exist than `limit` answered."
    )
