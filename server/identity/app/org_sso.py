"""org.sso.set / org.sso.get / org.sso.delete handlers: an org's admin connects the org's own
OIDC identity provider (`server.auth.org_connections`).

The set refuses (409) where the org's connection could not serve: a ClickHouse-only
deployment, one without org hosts, and a cell that requires SCIM provisioning for every
person while the org holds no SCIM token of its own (org.scim.issue). It refuses the
deployment's own issuer, so a link the deployment's IdP made is never taken for one a
connection made, and an issuer that is not https at a public host. A change keeps every
field it leaves out. An enabled connection needs an admin group: it closes the org's other
ways in, so without one nobody could sign in able to change it. The client secret is
sealed at rest and never answered or logged.
"""

from __future__ import annotations

import json
from typing import Any

from server.auth import org_connections
from server.core import mail_domains, pg
from server.core.errors import NotFoundError, PreconditionFailedError, ValidationError
from server.identity.api.models_org_sso import (
    OrgSsoConnection,
    OrgSsoDeleteInput,
    OrgSsoDeleteOutput,
    OrgSsoGetInput,
    OrgSsoOutput,
    OrgSsoSetInput,
    OrgSsoSetOutput,
)
from server.identity.app.org_admin import answer_after_write, one_org, own_authority
from server.observability import audit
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
    refusal = await org_connections.serve_refusal(org)
    found = await org_connections.rows(org)
    return OrgSsoOutput(
        org=org,
        connections=[_view(c, refusal) for c in found],
        takes_effect_within_s=settings.org_identity_cache_s,
    )


async def _refuse_issuer(issuer: str) -> None:
    if issuer == settings.oidc_issuer.rstrip("/"):
        raise PreconditionFailedError(
            "the issuer is the deployment's own sign-in; an org connects another identity provider"
        )
    from server.core import webhooks

    url = f"{issuer}/.well-known/openid-configuration"
    refusal, *_ = await webhooks.pinned_target(url, schemes=("https",))
    if refusal:
        raise PreconditionFailedError(f"the issuer is refused: {refusal}")


async def handle_set(input: OrgSsoSetInput) -> OrgSsoSetOutput:
    org = input.org
    one_org(org)
    own_authority(org)
    _require_postgres()
    if refusal := await org_connections.serve_refusal(org):
        raise PreconditionFailedError(refusal)
    issuer = None if input.issuer is None else input.issuer.rstrip("/")
    if issuer is not None:
        await _refuse_issuer(issuer)
    domains = None
    if input.email_domains is not None:
        domains = sorted({d.strip().lower().lstrip("@") for d in input.email_domains if d.strip()})
    jit_role, admin_group, enabled = input.jit_role, input.admin_group, input.enabled
    if not input.connection_id:  # a new connection: what is left out takes its default
        if not (issuer and input.client_id and input.client_secret):
            raise ValidationError(
                "issuer, client_id and client_secret are required to create a connection"
            )
        domains = domains if domains is not None else []
        jit_role, admin_group = jit_role or "writer", admin_group or ""
        enabled = True if enabled is None else enabled
    try:
        written = await org_connections.write(
            org,
            input.connection_id,
            issuer=issuer,
            client_id=input.client_id,
            client_secret=input.client_secret,
            email_domains=domains,
            jit_role=jit_role,
            admin_group=admin_group,
            enabled=enabled,
        )
    except org_connections.Taken as e:
        raise PreconditionFailedError(
            "the org has a connection for this issuer; change that one"
            if e.issuer
            else "another connection of the org is enabled; disable it first"
        ) from None
    except org_connections.NoAdminGroup:
        raise ValidationError(
            "an enabled connection needs admin_group: the org's admins sign in through it, "
            "and without that group nobody could sign in able to change it"
        ) from None
    if written is None:
        raise NotFoundError(f"the org has no connection {input.connection_id!r}")
    # For the audit row, as the answer lists a connection. No refusal: the check above passed.
    input._written = _view(written, "")
    out = await answer_after_write(_output(org))
    return OrgSsoSetOutput(**dict(out), connection_id=written.connection_id)


async def handle_get(input: OrgSsoGetInput) -> OrgSsoOutput:
    one_org(input.org)
    _require_postgres()
    return await _output(input.org)


async def handle_delete(input: OrgSsoDeleteInput) -> OrgSsoDeleteOutput:
    one_org(input.org)
    own_authority(input.org)
    _require_postgres()
    input._removed = await org_connections.delete(input.org, input.connection_id)
    return OrgSsoDeleteOutput(
        deleted=input._removed is not None,
        takes_effect_within_s=settings.org_identity_cache_s,
    )


# The label of the keyed hash an org.sso.set row holds an email-domain entry that is no
# domain as (`audit.keyed`): a protocol constant, since another label gives every stored
# entry another value.
SSO_AUDIT_LABEL = b"org-sso-audit"


def entry_hmac(org: str, entry: str) -> str:
    """The keyed hash an org.sso.set row holds an email-domain entry that is no domain as:
    `audit.keyed` of the compact JSON `[org, entry]`. The row is filed under the org's `-`
    and outlives an erasure, so an unkeyed hash would let any reader confirm a guessed
    address. The org is in the hashed value because only an org admin makes the server
    hash a chosen entry there, by writing it into a connection, which writes a row naming
    them; a guess hashed in another org matches no row of this one."""
    scoped = json.dumps([org, entry], separators=(",", ":"), ensure_ascii=False)
    return audit.keyed(SSO_AUDIT_LABEL, scoped)


def _domains(org: str, stored: list[str]) -> list[Any]:
    """A connection's email domains for its audit row: an entry that is a domain name
    (`mail_domains.normalized`) in clear as stored, the text a sign-in's address is matched
    against, and any other entry (an address typed there, text past `audit.NAMED_CHARS`)
    as `{"hmac"}` (`entry_hmac`)."""
    return [
        d
        if len(d) <= audit.NAMED_CHARS and mail_domains.normalized(d)
        else {"hmac": entry_hmac(org, d)}
        for d in stored
    ]


def set_audit_subject(input: OrgSsoSetInput, _response: Any) -> dict[str, Any]:
    """What org.sso.set's audit row records: the connection as the call's own statement
    wrote it, which `handle_set` keeps on the input as the answer lists a connection; the
    answer is read after the commit and can list a later change, or nothing once a delete
    landed. So the id a create made and each field's value, set, kept or defaulted, with
    the issuer, the client id and the email domains in clear and bounded; `secret_changed`;
    `created`, false for a change of a stored connection; never the secret, which the
    connection kept does not hold."""
    written = input._written
    return {
        **written.model_dump(mode="json"),
        "issuer": audit.named_url(written.issuer),
        "client_id": audit.named(written.client_id),
        "email_domains": _domains(input.org, written.email_domains),
        "secret_changed": bool(input.client_secret),
        "created": not input.connection_id,
    }


def delete_audit_subject(input: OrgSsoDeleteInput, response: Any) -> dict[str, Any]:
    """What org.sso.delete's audit row records: whether the org had the connection the call
    named, and the id, the issuer and the client id of the one removed, in clear, the last
    two of which the answer does not hold. The id is the removed row's, as the set's row
    holds it: the store reads an upper-case or dashless spelling as the same id. An id
    that named no connection is null, as every name that matched nothing is
    (`audit.named_if`): it is text the caller typed (the input admits any 64 characters)."""
    subject = {"org": input.org, "deleted": response.get("deleted")}
    if input._removed is None:
        return subject | {"connection_id": None}
    connection_id, issuer, client_id = input._removed
    return subject | {
        "connection_id": connection_id,
        "issuer": audit.named_url(issuer),
        "client_id": audit.named(client_id),
    }
