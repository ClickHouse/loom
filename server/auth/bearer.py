"""The bearer credential of a request, read and verified one way.

`bearer_token` reads an `Authorization` header for every route and both
transports: absent or blank is no credential, `Bearer <token>` (the scheme
is case-insensitive) is the token, and anything else is a credential Loom
cannot read, refused like a bad token.

The op endpoint (`server.transport.http`) and the routes outside the
registry (`/v1/me/*`, `/v1/admin/*`, the task-watch stream) answer a bad
token the same way: 401 AUTH_INVALID with the refusal's `reason`, and 503
AUTH_UNAVAILABLE with Retry-After while the revocation list has not loaded
yet — a 401 then would tell the client to discard a good token — or while this
server cannot enforce the bot's flags (`bot_flags_pending`). Every
refusal here is counted in `loom.auth.refusals` under the same `reason`: the
op ledger has no row for it (a `/v1/me/*` route writes its own `me.*` row)
and the SLI rollup none at all.
"""

from __future__ import annotations

from typing import Literal

from fastapi import HTTPException

from server.auth.bot_flags import NOT_ON_ROUTE, BotFlagRefusal
from server.auth.context import quota_key_for
from server.auth.gateway import is_end_user
from server.auth.jwt import AuthInfo, AuthUnavailable, TokenError, authenticate_token
from server.core.ch import set_quota_key
from server.core.errors import AuthInsufficientError
from server.observability.metrics import auth_refusal_reason, record_auth_refusal


def bearer_token(authorization: str | None) -> str | None:
    """The token an `Authorization` header carries, None when it carries no
    credential. Raises TokenError for a header that is neither blank nor
    `Bearer <token>` (another scheme, or the scheme with no token)."""
    text = (authorization or "").strip()
    if not text:
        return None
    scheme, _, token = text.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise TokenError("authorization header must be `Bearer <token>`", reason="malformed")
    return token


# What a request with no token is told: the header to send and where a token comes from.
MISSING_BEARER = (
    "missing bearer token: send `Authorization: Bearer <token>`; `loom login` signs a "
    "terminal in, and the dashboard's Settings → Tokens makes a token"
)


def refused_token(error: TokenError | None) -> HTTPException:
    """The 401 for a refused bearer: its message and the bounded `reason` the refusal
    is counted under (`missing` for none), never a claim value."""
    message = MISSING_BEARER if error is None else str(error)
    reason = auth_refusal_reason(error)
    return HTTPException(
        status_code=401,
        detail={"code": "AUTH_INVALID", "message": message, "reason": reason},
    )


def missing_bearer(*, surface: str = "other") -> HTTPException:
    """The 401 for a request that carries no bearer where one is required,
    counted in `loom.auth.refusals` as `missing`."""
    record_auth_refusal(None, transport="http", surface=surface)
    return refused_token(None)


async def verify_bearer_header(
    authorization: str | None,
    *,
    acts_for_end_users: bool = False,
    fallback_org: str | None = None,
    surface: str = "other",
    op_gate: bool = False,
    audience: Literal["refuse", "route"] = "refuse",
) -> AuthInfo | None:
    """The principal an `Authorization` header names, None when it carries
    no credential; HTTPException 401 / 503 as `verify_bearer`, and 403 for an
    end-user token unless the route serves end users (`acts_for_end_users`:
    the op endpoint and downloads, which gate every read by grant). `surface`
    labels the refusals: `op` on a route whose calls write a counted ledger row.
    `op_gate`: the op endpoint, whose gate answers a grants-only bot per op; every
    other route refuses it 403 `grants_only`. `audience`: `route` on a route that keeps its
    answer to the token's `aud_principal` claim (the op endpoint, downloads, the chat
    route); every other route refuses such a token 403 `audience_unsupported`."""
    try:
        token = bearer_token(authorization)
    except TokenError as e:
        record_auth_refusal(e, transport="http", surface=surface)
        raise refused_token(e) from e
    info = None
    if token is not None:
        info = (
            await verify_bearer(token, fallback_org=fallback_org, surface=surface)
            if fallback_org is not None
            else await verify_bearer(token, surface=surface)
        )
    if info is not None and not acts_for_end_users and is_end_user(info):
        raise gateway_refused()
    if info is not None and not op_gate and info.bot_flags.grants_only:
        raise grants_only_refused(surface=surface)
    if info is not None and audience == "refuse" and info.aud_principal:
        raise audience_refused(surface=surface)
    return info


def audience_refused(*, surface: str = "other") -> HTTPException:
    """The 403 for an audience-bound token on a route that cannot keep its answer to the
    audience, counted in `loom.auth.refusals` as `audience_unsupported`."""
    refused = audience_unsupported()
    record_auth_refusal(refused, transport="http", surface=surface)
    return HTTPException(status_code=403, detail=refused.to_detail())


def audience_unsupported() -> AuthInsufficientError:
    """The refusal of an audience-bound token where no answer can be kept to its audience."""
    return AuthInsufficientError(
        "this route cannot keep its answer to the token's audience; call the op endpoint",
        reason="audience_unsupported",
    )


def gateway_refused() -> HTTPException:
    """The 403 for an end-user token on a route that serves no end user,
    counted in `loom.auth.refusals`."""
    message = "an end-user token is served by the op endpoint and downloads only"
    record_auth_refusal(PermissionError(message), transport="http")
    return HTTPException(
        status_code=403,
        detail={
            "code": "AUTH_INSUFFICIENT",
            "message": message,
        },
    )


def grants_only_refused(*, surface: str = "other") -> HTTPException:
    """The 403 for a grants-only bot's token on a route outside the op endpoint,
    counted in `loom.auth.refusals` as `grants_only`."""
    record_auth_refusal(
        BotFlagRefusal(NOT_ON_ROUTE, reason="grants_only"), transport="http", surface=surface
    )
    return HTTPException(
        status_code=403,
        detail={"code": "AUTH_INSUFFICIENT", "message": NOT_ON_ROUTE, "reason": "grants_only"},
    )


def refused_acting_for(e: PermissionError, *, surface: str = "other") -> HTTPException:
    """The 403 for an `X-Loom-On-Behalf-Of` the bearer may not send
    (`gateway.effective_auth`'s refusal, whose fixed text names why), counted in
    `loom.auth.refusals`."""
    record_auth_refusal(e, transport="http", surface=surface)
    return HTTPException(status_code=403, detail={"code": "AUTH_INSUFFICIENT", "message": str(e)})


def auth_unavailable(e: AuthUnavailable) -> HTTPException:
    """503 AUTH_UNAVAILABLE with Retry-After: the token may be good, try again. A
    refusal with a reason of its own (`bot_flags_pending`) names it."""
    return HTTPException(
        status_code=503,
        detail={"code": "AUTH_UNAVAILABLE", "message": str(e), **unavailable_reason(e)},
        headers={"Retry-After": str(e.retry_after_s)},
    )


def unavailable_reason(e: AuthUnavailable) -> dict[str, str]:
    """`{"reason": ...}` for a 503 with a reason of its own; none for the plain wait."""
    return {} if e.reason == AuthUnavailable.reason else {"reason": e.reason}


async def verify_bearer(
    token: str, *, fallback_org: str | None = None, surface: str = "other"
) -> AuthInfo:
    """The principal `token` names; HTTPException 401 / 503 otherwise. The
    rest of the request's ClickHouse queries carry its quota key, so routes
    outside the op registry draw the caller's bucket too."""
    try:
        info = (
            await authenticate_token(token, fallback_org=fallback_org)
            if fallback_org is not None
            else await authenticate_token(token)
        )
    except TokenError as e:
        record_auth_refusal(e, transport="http", surface=surface)
        if isinstance(e, AuthUnavailable):
            raise auth_unavailable(e) from e
        raise refused_token(e) from e
    set_quota_key(quota_key_for(info))
    return info
