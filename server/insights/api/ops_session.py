"""The session reads: `session.receipt`, what one coding session cost and what memory it was
served; and `session.list`, the sessions the caller may see.

Both are org-level: a session's rows lie in every namespace it worked in, so the handler
checks each and scopes every statement to those it admits. The transport checks the role
alone (`skip_namespace_authz`) and gates a scoped token on its best namespace role
(`deployment_scoped`)."""

from __future__ import annotations

from server.insights.api.models_session import (
    SessionListInput,
    SessionListOutput,
    SessionReceiptInput,
    SessionReceiptOutput,
)
from server.insights.app.session_list import handle_session_list
from server.insights.app.session_receipt import handle_session_receipt
from server.operations.base import Operation, Role

OPERATIONS: list[Operation] = [
    Operation(
        name="session.receipt",
        input_model=SessionReceiptInput,
        output_model=SessionReceiptOutput,
        handler=handle_session_receipt,
        idempotent=True,
        required_role=Role.VIEWER,
        skip_namespace_authz=True,
        deployment_scoped=True,
        audit=False,
        maturity="experimental",
    ),
    Operation(
        name="session.list",
        input_model=SessionListInput,
        output_model=SessionListOutput,
        handler=handle_session_list,
        idempotent=True,
        required_role=Role.VIEWER,
        skip_namespace_authz=True,
        deployment_scoped=True,
        audit=False,
        maturity="experimental",
    ),
]
