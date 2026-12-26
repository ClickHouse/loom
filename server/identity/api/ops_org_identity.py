"""The org identity source operations the registry serves; wire models are in
models_org_identity.py."""

from __future__ import annotations

from server.identity.api.models_org_identity import (
    OrgIdentitySourceInput,
    OrgIdentitySourceOutput,
    OrgSetIdentitySourceInput,
)
from server.identity.app.org_identity import (
    handle_identity_source,
    handle_set_identity_source,
    set_audit_subject,
)
from server.operations.base import Operation, Role

# Org-wide: the org admin of the org named, as a person over HTTP (the handler refuses
# every other caller), never a namespace's admin.
org_set_identity_source = Operation(
    name="org.set_identity_source",
    maturity="experimental",
    input_model=OrgSetIdentitySourceInput,
    output_model=OrgIdentitySourceOutput,
    handler=handle_set_identity_source,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=True,
    audit_subject=set_audit_subject,
    skip_namespace_authz=True,
)

org_identity_source = Operation(
    name="org.identity_source",
    maturity="experimental",
    input_model=OrgIdentitySourceInput,
    output_model=OrgIdentitySourceOutput,
    handler=handle_identity_source,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=False,
    skip_namespace_authz=True,
)


OPERATIONS: list[Operation] = [org_set_identity_source, org_identity_source]
