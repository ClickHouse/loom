"""The end users of a service in front of Loom (a chat app) and its agents.

The service signs a short-lived token per request for the user it serves, with
a key registered for it as an end-user issuer (`jwt_end_user_issuers_json`):
`sub: user:<id>`, one `org`, and, when the request runs inside one of its
agents, that agent (`agent: agent:<id>`). `server.auth.jwt` verifies it into
the user's identity: an org member with no claim, whose reads are pinned to
the user's rows (`own_user`), and who reaches what grants give `user:<id>`,
the user's groups, the agent and everyone in the org. The service decides who
may use which agent before it signs one in, so Loom keeps no copy of that.

An end-user key verifies only its own issuer's tokens, and only as an end
user. Ids are lowercase (server/core/principals.py).
"""

from __future__ import annotations

import dataclasses

from server.auth.jwt import AuthInfo, AuthorizationClaims
from server.core.principals import USER, personal_name, principal_id, subject_refusal

__all__ = ["effective_auth", "is_end_user", "personal_namespace"]


def is_end_user(auth: AuthorizationClaims | None) -> bool:
    """True when the request runs as an end user an issuer signed in."""
    return auth is not None and bool(principal_id(auth.subject, USER))


def effective_auth(auth: AuthInfo, on_behalf_of: str) -> AuthInfo:
    """The identity an HTTP request runs as: the Loom subject a trusted caller
    names in `X-Loom-On-Behalf-Of`, else the bearer's own. PermissionError for
    a header the bearer may not send: a trusted caller acts for a subject a
    Loom token may carry (`subject_refusal`), so never for a grant principal
    (only an end-user issuer signs those) and never for `-`, which stands for
    no caller: read as no header, the call would run with the bearer's own reach.

    A bot whose flags read `acting_for: strict` acts for the subject as a token the
    subject delegated would: its own roles stay the ceiling and the subject's live
    grants decide inside it (`authz._check_delegated`), where no grant is no access but
    for an org-readable code repository inside those roles, read with no grant as anyone
    in the org reads it. `ceiling_bound` keeps every repository read inside the roles. It
    does so with its own token only, never a delegated one."""
    from server.settings import settings

    on_behalf_of = on_behalf_of.strip()
    if not on_behalf_of or auth.subject not in settings.trusted_callers_set:
        return auth
    refused = subject_refusal(on_behalf_of)
    if refused:
        raise PermissionError(f"a trusted caller acts for a Loom subject: {refused}")
    if auth.bot_flags.acting_for != "strict":
        return dataclasses.replace(auth, subject=on_behalf_of, impersonated_by=auth.subject)
    if auth.creator:
        raise PermissionError(
            "a strict caller acts for a person with its own token, not a delegated one"
        )
    # Mirrors read as nobody: `reader_subject` sees `impersonated_by`.
    return dataclasses.replace(
        auth,
        subject=on_behalf_of,
        impersonated_by=auth.subject,
        creator=on_behalf_of,
        ceiling_bound=True,
    )


def personal_namespace(auth: AuthInfo | None, org: str, namespace: str) -> str:
    """`namespace`, with `@me` read as the end user's personal collection (no
    read: the name is derived from the user). ValueError for `@me` from any
    caller that is not an end user."""
    from server.auth.sharing import PERSONAL_ALIAS

    if namespace != PERSONAL_ALIAS:
        return namespace
    if auth is None or not is_end_user(auth):
        raise ValueError(f"{PERSONAL_ALIAS!r} names an end user's personal collection")
    return personal_name(org, auth.subject)
