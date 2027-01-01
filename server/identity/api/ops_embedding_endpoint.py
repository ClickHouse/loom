"""The `org` embedding route operations the registry serves; wire models are in
models_embedding_endpoint.py."""

from __future__ import annotations

from server.identity.api.models_embedding_endpoint import (
    OrgEmbeddingEndpointInput,
    OrgEmbeddingEndpointOutput,
    OrgSetEmbeddingEndpointInput,
)
from server.identity.app.embedding_endpoint import (
    handle_org_embedding_endpoint,
    handle_org_set_embedding_endpoint,
    set_audit_subject,
)
from server.operations.base import Operation, Role

# Org-wide: the org admin of the org named, on a token it uses itself (the handlers
# check `authz.org_reach`), never a namespace's admin or a platform admin.
org_set_embedding_endpoint = Operation(
    name="org.set_embedding_endpoint",
    maturity="experimental",
    input_model=OrgSetEmbeddingEndpointInput,
    output_model=OrgEmbeddingEndpointOutput,
    handler=handle_org_set_embedding_endpoint,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=True,
    audit_subject=set_audit_subject,
    skip_namespace_authz=True,
)

org_embedding_endpoint = Operation(
    name="org.embedding_endpoint",
    maturity="experimental",
    input_model=OrgEmbeddingEndpointInput,
    output_model=OrgEmbeddingEndpointOutput,
    handler=handle_org_embedding_endpoint,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=False,
    skip_namespace_authz=True,
)


OPERATIONS: list[Operation] = [org_set_embedding_endpoint, org_embedding_endpoint]
