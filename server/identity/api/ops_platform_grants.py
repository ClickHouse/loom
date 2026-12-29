"""The `org.platform_grants` operation; wire models are in models_platform_grants.py."""

from __future__ import annotations

from server.identity.api.models_platform_grants import (
    OrgPlatformGrantsInput,
    OrgPlatformGrantsOutput,
)
from server.identity.app.platform_grants import handle_org_platform_grants
from server.operations.base import Operation, Role

# Org-wide: the org admin of the org named, never a namespace's admin; the handler holds it
# to the caller's own org.
org_platform_grants = Operation(
    name="org.platform_grants",
    maturity="experimental",
    input_model=OrgPlatformGrantsInput,
    output_model=OrgPlatformGrantsOutput,
    handler=handle_org_platform_grants,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=False,
    skip_namespace_authz=True,
)


OPERATIONS: list[Operation] = [org_platform_grants]
