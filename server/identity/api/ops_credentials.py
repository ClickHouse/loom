"""The `credentials.list` operation: every credential the caller answers for, cut to its
view, with each one's age and uses and never its value. Wire models are in
models_credentials.py."""

from __future__ import annotations

from server.identity.api.models_credentials import CredentialsListInput, CredentialsListOutput
from server.identity.app.credentials import handle_credentials_list
from server.operations.base import Operation, Role

OPERATIONS: list[Operation] = [
    Operation(
        name="credentials.list",
        input_model=CredentialsListInput,
        output_model=CredentialsListOutput,
        handler=handle_credentials_list,
        # A namespace's or an org's admin: the handler lists each one what its view holds. A
        # platform admin lists the deployment's through /v1/admin/credentials.list.
        required_role=Role.ADMIN,
        skip_namespace_authz=True,
        # A namespace admin's token names no namespace here; the handler asks the gate
        # for each namespace a row names.
        row_scoped=True,
        maturity="experimental",
        idempotent=True,
        # No stored answer: the listing is a read under the caller's access now, and the
        # handler notes no single namespace a repeat could be checked on.
        replays=False,
    ),
]
