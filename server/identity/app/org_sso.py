"""org.sso.set / org.sso.get / org.sso.delete handlers: an org's admin connects the org's own
OIDC identity provider (`server.auth.org_connections`).

The set refuses (409) where no connection could serve: a ClickHouse-only deployment, one
without org hosts, and a cell that requires SCIM provisioning for every person. It refuses
the deployment's own issuer, so a link the deployment's IdP made is never taken for one a
connection made, and an issuer that is not https at a public host. The client secret is
sealed at rest and never answered or logged.
"""

from __future__ import annotations

from typing import Any

from server.auth import org_connections
from server.core import pg
from server.core.errors import NotFoundError, PreconditionFailedError, ValidationError
from server.identity.api.models_org_sso import (
    OrgSsoConnection,
    OrgSsoDeleteInput,
    OrgSsoDeleteOutput,
    OrgSsoGetInput,
    OrgSsoOutput,
    OrgSsoSetInput,
)
from server.identity.app.org_admin import one_org
from server.settings import settings


def _view(c: org_connections.Connection, refusal: str) -> OrgSsoConnection:
    return OrgSsoConnection(
        connection_id=c.connection_id,
        issuer=c.issuer,
        client_id=c.client_id,
        email_domains=list(c.email_domains),
        jit_role=c.jit_role,
        admin_group=c.admin_group,
        enabled=c.enabled,
        version=c.version,
        serving=c.enabled and not refusal,
        not_serving_reason=refusal if c.enabled else "",
    )


def _require_postgres() -> None:
    if not pg.enabled():  # no table: ClickHouse alone signs in through the deployment's IdP
        raise PreconditionFailedError(org_connections.NEEDS_POSTGRES)


async def _output(org: str) -> OrgSsoOutput:
    refusal = org_connections.serve_refusal()
    found = await org_connections.rows(org)
    return OrgSsoOutput(
        org=org,
        connections=[_view(c, refusal) for c in found],
        takes_effect_within_s=settings.org_identity_cache_s,
    )


async def _refuse_issuer(issuer: str) -> None:
    if issuer.rstrip("/") == settings.oidc_issuer.rstrip("/"):
        raise PreconditionFailedError(
            "the issuer is the deployment's own sign-in; an org connects another identity provider"
        )
    from server.core import webhooks

    url = f"{issuer.rstrip('/')}/.well-known/openid-configuration"
    refusal, *_ = await webhooks.pinned_target(url, schemes=("https",))
    if refusal:
        raise PreconditionFailedError(f"the issuer is refused: {refusal}")


async def handle_set(input: OrgSsoSetInput) -> OrgSsoOutput:
    org = input.org
    one_org(org)
    _require_postgres()
    if refusal := org_connections.serve_refusal():
        raise PreconditionFailedError(refusal)
    await _refuse_issuer(input.issuer)
    if not input.connection_id and not input.client_secret:
        raise ValidationError("client_secret is required to create a connection")
    domains = sorted({d.strip().lower().lstrip("@") for d in input.email_domains if d.strip()})
    try:
        written = await org_connections.write(
            org,
            input.connection_id,
            issuer=input.issuer.rstrip("/"),
            client_id=input.client_id,
            client_secret=input.client_secret,
            email_domains=domains,
            jit_role=input.jit_role,
            admin_group=input.admin_group,
            enabled=input.enabled,
        )
    except org_connections.Taken as e:
        raise PreconditionFailedError(
            "the org has a connection for this issuer; change that one"
            if e.issuer
            else "another connection of the org is enabled; disable it first"
        ) from None
    if written is None:
        raise NotFoundError(f"the org has no connection {input.connection_id!r}")
    return await _output(org)


async def handle_get(input: OrgSsoGetInput) -> OrgSsoOutput:
    one_org(input.org)
    _require_postgres()
    return await _output(input.org)


async def handle_delete(input: OrgSsoDeleteInput) -> OrgSsoDeleteOutput:
    one_org(input.org)
    _require_postgres()
    return OrgSsoDeleteOutput(
        deleted=await org_connections.delete(input.org, input.connection_id),
        takes_effect_within_s=settings.org_identity_cache_s,
    )


def set_audit_subject(input: OrgSsoSetInput, output: Any) -> dict[str, Any]:
    """What org.sso.set's audit row records: the connection, never its secret."""
    return {
        "connection_id": input.connection_id,
        "issuer": input.issuer,
        "client_id": input.client_id,
        "secret_changed": bool(input.client_secret),
        "email_domains": input.email_domains,
        "jit_role": input.jit_role,
        "admin_group": input.admin_group,
        "enabled": input.enabled,
    }
