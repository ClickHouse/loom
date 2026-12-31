"""The `org.*` operations: a platform admin creates, reads, lists, renames, suspends and
deletes the orgs in the org directory: the router's, or with no router under the ClickHouse
authority the deployment's own. An org admin deletes its own org. Wire models are in
models_org.py."""

from __future__ import annotations

from typing import Any

from server.identity.api.models_org import (
    OrgClaimed,
    OrgCreateInput,
    OrgDeleted,
    OrgDeleteInput,
    OrgGetInput,
    OrgListInput,
    OrgListOutput,
    OrgUpdateInput,
    OrgWithDeletion,
)
from server.identity.app import orgs as h
from server.operations.base import Operation, Role


def _op(name: str, inp: Any, out: Any, handler: Any, **kw: Any) -> Operation:
    # Each is a platform admin's (org.delete also its org admin's, `own_org_admin`), on no
    # namespace, and names its target in `name`, so the transport authorizes it in the
    # caller's own org.
    return Operation(
        name=name,
        input_model=inp,
        output_model=out,
        handler=handler,
        required_role=Role.PLATFORM_ADMIN,
        skip_namespace_authz=True,
        maturity="experimental",
        **kw,
    )


OPERATIONS: list[Operation] = [
    # The directory answers a resent create with the org it made, at any age, so the
    # replay cache keeps no copy filed under the caller's org. Its answer carries the owner
    # claim, a secret.
    _op(
        "org.create",
        OrgCreateInput,
        OrgClaimed,
        h.handle_create,
        idempotent=True,
        replays=False,
        audit=True,
        audit_subject=h.audit_subject,
        retains_no_payload=True,
    ),
    _op("org.get", OrgGetInput, OrgWithDeletion, h.handle_get, idempotent=True),
    _op("org.list", OrgListInput, OrgListOutput, h.handle_list, idempotent=True),
    # At a version: a resend after a lost answer is refused as stale, never applied twice.
    _op(
        "org.update",
        OrgUpdateInput,
        OrgClaimed,
        h.handle_update,
        idempotent=True,
        replays=False,
        audit=True,
        audit_subject=h.audit_subject,
        retains_no_payload=True,
    ),
    # A resend of a delete answers the deletion under way, never a second one. The first
    # answer and a reissue carry the receipt, a secret the replay cache must not keep. An
    # org admin deletes its own org.
    _op(
        "org.delete",
        OrgDeleteInput,
        OrgDeleted,
        h.handle_delete,
        idempotent=True,
        replays=False,
        audit=True,
        retains_no_payload=True,
        own_org_admin=True,
    ),
]
