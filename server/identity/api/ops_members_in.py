"""The `identity.members_in` operation: a bot registered with audience groups checks a
conversation's members before it answers under a group's audience. Wire models are in
models_members_in.py."""

from __future__ import annotations

from server.identity.api.models_members_in import (
    IdentityMembersInInput,
    IdentityMembersInOutput,
)
from server.identity.app import members_in as h
from server.operations.base import Operation, Role

OPERATIONS: list[Operation] = [
    # Any member of the org reaches the handler, which answers only a bot's own token and
    # only for the groups the bot is registered for. The call names no namespace, and a
    # bot's token holds namespace roles alone, so the gate admits it on its best role in its
    # own org (`deployment_scoped`) rather than refusing it IDENTITY_INCOMPLETE.
    Operation(
        name="identity.members_in",
        input_model=IdentityMembersInInput,
        output_model=IdentityMembersInOutput,
        handler=h.handle_members_in,
        required_role=Role.VIEWER,
        skip_namespace_authz=True,
        deployment_scoped=True,
        maturity="experimental",
        idempotent=True,
    ),
]
