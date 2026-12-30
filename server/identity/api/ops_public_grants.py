"""The `org` public-grant operations the registry serves; wire models are in
models_public_grants.py."""

from __future__ import annotations

from server.identity.api.models_public_grants import (
    OrgPublicGrantsInput,
    OrgPublicGrantsOutput,
    OrgSetPublicGrantsInput,
)
from server.identity.app.org_public_grants import (
    handle_org_public_grants,
    handle_org_set_public_grants,
)
from server.operations.base import Operation, Role

# Org-wide: the org admin of the org named, never a namespace's admin.
org_set_public_grants = Operation(
    name="org.set_public_grants",
    maturity="experimental",
    input_model=OrgSetPublicGrantsInput,
    output_model=OrgPublicGrantsOutput,
    handler=handle_org_set_public_grants,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=True,
    skip_namespace_authz=True,
)

org_public_grants = Operation(
    name="org.public_grants",
    maturity="experimental",
    input_model=OrgPublicGrantsInput,
    output_model=OrgPublicGrantsOutput,
    handler=handle_org_public_grants,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=False,
    skip_namespace_authz=True,
)


OPERATIONS: list[Operation] = [org_set_public_grants, org_public_grants]
