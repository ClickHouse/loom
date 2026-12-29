"""The `org.owner.*` operations: an org admin reads and sets its own org's owner address.
Wire models are in models_org_owner.py."""

from __future__ import annotations

from server.identity.api.models_org_owner import (
    OrgOwner,
    OrgOwnerGetInput,
    OrgOwnerSet,
    OrgOwnerSetInput,
)
from server.identity.app import org_owner as h
from server.operations.base import Operation, Role

OPERATIONS: list[Operation] = [
    # The admin of the org the input names, never a namespace's admin.
    Operation(
        name="org.owner.get",
        input_model=OrgOwnerGetInput,
        output_model=OrgOwner,
        handler=h.handle_get,
        required_role=Role.ORG_ADMIN,
        skip_namespace_authz=True,
        maturity="experimental",
        idempotent=True,
        # The answer names a person's address, which the replay cache would keep a copy of.
        replays=False,
    ),
    # An org admin's own token (`authz.holds_org_admin`): a platform admin's is refused.
    Operation(
        name="org.owner.set",
        input_model=OrgOwnerSetInput,
        output_model=OrgOwnerSet,
        handler=h.handle_set,
        required_role=Role.ORG_ADMIN,
        skip_namespace_authz=True,
        maturity="experimental",
        idempotent=True,
        audit=True,
        audit_subject=h.audit_subject,
        retains_no_payload=True,
        # The answer names a person's address, which the replay cache would keep a copy of.
        replays=False,
    ),
]
