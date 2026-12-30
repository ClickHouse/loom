"""The `person.remove` operation: an org admin removes a person from its own org in one
call. Wire models are in models_person.py."""

from __future__ import annotations

from server.identity.api.models_person import PersonRemoveInput, PersonRemoveOutput
from server.identity.app import person_remove as h
from server.operations.base import Operation, Role

OPERATIONS: list[Operation] = [
    # Its own token only (`authz.org_reach`): a platform admin, a delegated or scoped
    # token and one of another org are refused. A resend repeats each step harmlessly and
    # starts new erasures, so no replay keeps an answer whose ids would be stale. Not
    # idempotent, so no SDK resends a 503 on its own: a resend after a release that was cut
    # off answers 404 or `released: []`, and the 503 naming how to finish it is lost.
    Operation(
        name="person.remove",
        input_model=PersonRemoveInput,
        output_model=PersonRemoveOutput,
        handler=h.handle_remove,
        required_role=Role.ORG_ADMIN,
        skip_namespace_authz=True,
        maturity="experimental",
        idempotent=False,
        replays=False,
        audit=True,
        audit_subject=h.audit_subject,
    ),
]
