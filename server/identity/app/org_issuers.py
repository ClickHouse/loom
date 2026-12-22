"""org.issuers.set / org.issuers.get / org.issuers.delete handlers: an org's admin registers
the org's own end-user token issuers (`server.auth.org_issuers`).

The ops answer 409 on a ClickHouse-only deployment, which has no table: its end-user
issuers are the deployment's (`LOOM_JWT_END_USER_ISSUERS_JSON`). The set refuses an issuer
the deployment already accepts tokens of (Loom's own, a federated or a platform end-user
issuer), so one `iss` never names two key sets, a `jwks_url` that is not https at a public
host, and a new issuer past `MAX_PER_ORG`. A change keeps every field it leaves out. A set
naming required claim conditions waits until every live process enforces them.
"""

from __future__ import annotations

from typing import Any

from server.auth import machines, org_issuers
from server.core import pg
from server.core.ch import get_client
from server.core.errors import NotFoundError, PreconditionFailedError
from server.identity.api.models_org_issuers import (
    OrgIssuer,
    OrgIssuersDeleteInput,
    OrgIssuersDeleteOutput,
    OrgIssuersGetInput,
    OrgIssuersOutput,
    OrgIssuersSetInput,
)
from server.identity.app.org_admin import answer_after_write, one_org, own_authority
from server.observability import audit
from server.settings import settings


def _require_postgres() -> None:
    if not pg.enabled():  # no table: ClickHouse alone has the deployment's issuers only
        raise PreconditionFailedError(org_issuers.NEEDS_POSTGRES)


def _view(i: org_issuers.OrgIssuer) -> OrgIssuer:
    return OrgIssuer(
        issuer=i.issuer,
        jwks_url=i.jwks_url,
        audiences=list(i.audiences),
        enabled=i.enabled,
        version=i.version,
        required_claims=None if i.required_claims is None else dict(i.required_claims),
    )


async def _output(org: str) -> OrgIssuersOutput:
    return OrgIssuersOutput(
        org=org,
        issuers=[_view(i) for i in await org_issuers.rows(org)],
        takes_effect_within_s=settings.org_identity_cache_s,
    )


async def _refuse(issuer: str, jwks_url: str | None) -> None:
    if org_issuers.deployment_accepts(issuer):
        raise PreconditionFailedError(
            "the deployment already accepts tokens of this issuer; an org registers its own"
        )
    if jwks_url is None:
        return
    from server.core import webhooks

    refusal, *_ = await webhooks.pinned_target(jwks_url, schemes=("https",))
    if refusal:
        raise PreconditionFailedError(f"the jwks_url is refused: {refusal}")


async def _require_enforced() -> None:
    """503 `rollout_incomplete` until every live process runs a build that enforces an
    issuer's required claims: an older one would accept a token they refuse."""
    await machines.require_fleet(get_client(), org_issuers.ISSUER_CONDITIONS_MIGRATION)


def set_audit_subject(input: OrgIssuersSetInput, response: Any) -> dict[str, Any]:
    """What org.issuers.set's audit row records: the issuer as the call's own statement
    wrote it, which `handle_set` keeps on the input; the answer is read after the commit
    and can list a later change. So its key URL, audiences, switch and version, sent or
    kept, in clear (`audit.named`: they are configuration, no secret), the key URL without
    the userinfo and the query that can hold a credential (`audit.named_url`); `created`,
    false for a change of a stored issuer; and the names of the required claims the call
    sent, never their values. On an input no handler ran on, the issuer is a digest:
    nothing says the org has it."""
    subject = {
        "org": input.org,
        "required_claims": None if input.required_claims is None else sorted(input.required_claims),
    }
    written = input._written
    if written is None:
        return subject | {"issuer": audit.digest(input.issuer)}
    return subject | {
        "issuer": audit.named(written.issuer),
        "jwks_url": audit.named_url(written.jwks_url),
        "audiences": [audit.named(a) for a in written.audiences],
        "enabled": written.enabled,
        "version": written.version,
        "created": written.version == 1,
    }


def delete_audit_subject(input: OrgIssuersDeleteInput, response: Any) -> dict[str, Any]:
    """What org.issuers.delete's audit row records: whether the org had the issuer the call
    named, and that issuer in clear when the call deleted it (`audit.named`). An issuer the
    org did not have is text the caller typed, which the row holds as a digest."""
    deleted = response.get("deleted")
    return {
        "org": input.org,
        "issuer": audit.named(input.issuer) if deleted is True else audit.digest(input.issuer),
        "deleted": deleted,
    }


async def handle_set(input: OrgIssuersSetInput) -> OrgIssuersOutput:
    one_org(input.org)
    own_authority(input.org)
    _require_postgres()
    await _refuse(input.issuer, input.jwks_url)
    if input.required_claims:  # {} clears them, which an older build reads the same way
        await _require_enforced()
    audiences = None if input.audiences is None else sorted(set(input.audiences))
    try:
        written = await org_issuers.write(
            input.org,
            input.issuer,
            jwks_url=input.jwks_url,
            audiences=audiences,
            enabled=input.enabled,
            required_claims=input.required_claims,
        )
    except org_issuers.TooMany:
        raise PreconditionFailedError(
            f"the org has {org_issuers.MAX_PER_ORG} token issuers, the most it may have; "
            "delete one first"
        ) from None
    if written is None:
        raise NotFoundError(
            f"the org has no issuer {input.issuer!r}; jwks_url is required to create one"
        )
    input._written = _view(written)
    return await answer_after_write(_output(input.org))


async def handle_get(input: OrgIssuersGetInput) -> OrgIssuersOutput:
    one_org(input.org)
    _require_postgres()
    return await _output(input.org)


async def handle_delete(input: OrgIssuersDeleteInput) -> OrgIssuersDeleteOutput:
    one_org(input.org)
    own_authority(input.org)
    _require_postgres()
    return OrgIssuersDeleteOutput(
        deleted=await org_issuers.delete(input.org, input.issuer),
        takes_effect_within_s=settings.org_identity_cache_s,
    )
