"""org.set_identity_source / org.identity_source handlers: the org's identity source
(`server.knowledge.app.org_identity`).

A designation trusts a source's directory for every source that declares
`group_evidence: org`, so only an org admin makes it, as a person in their own sign-in
session: a bot, a service token, a delegated or an acting-for call is refused.
"""

from __future__ import annotations

from server.auth.context import current_auth
from server.auth.sessions import is_primary_session
from server.core.errors import AuthInsufficientError
from server.identity.api.models_org_identity import (
    OrgIdentitySourceInput,
    OrgIdentitySourceOutput,
    OrgSetIdentitySourceInput,
)
from server.identity.app.org_admin import one_org
from server.knowledge.app import org_identity

_NOT_A_PERSON = (
    "only an org admin designates the org's identity source, in their own sign-in session "
    "(Settings → Identity)"
)


async def _answer(org: str) -> OrgIdentitySourceOutput:
    found = await org_identity.answer(org)
    return OrgIdentitySourceOutput(
        org=org,
        namespace=found.namespace,
        name=found.name,
        last_complete_turn_at=found.last_complete_turn_at,
        kept_out=found.kept_out,
        depth_cut=found.depth_cut,
        cycle_cut=found.cycle_cut,
    )


async def handle_set_identity_source(input: OrgSetIdentitySourceInput) -> OrgIdentitySourceOutput:
    one_org(input.org)
    if not is_primary_session(current_auth()):
        raise AuthInsufficientError(_NOT_A_PERSON)
    if input.clear:
        await org_identity.clear(input.org)
    else:
        await org_identity.designate(input.org, input.namespace, input.name)
    return await _answer(input.org)


async def handle_identity_source(input: OrgIdentitySourceInput) -> OrgIdentitySourceOutput:
    one_org(input.org)
    return await _answer(input.org)
