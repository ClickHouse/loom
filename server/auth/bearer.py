"""The bearer credential of a request, read and verified one way.

`bearer_token` reads an `Authorization` header for every route and both
transports: absent or blank is no credential, `Bearer <token>` or `DPoP <token>`
(the scheme is case-insensitive) is the token, and anything else is a credential
Loom cannot read, refused like a bad token. Which scheme was sent, and the proof a
DPoP token needs, are checked where the token is verified (`server.auth.dpop`).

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

from typing import ClassVar, Literal, TypedDict, Unpack

from fastapi import HTTPException, Request

from server.auth import bot_flags, dpop
from server.auth.context import quota_key_for
from server.auth.gateway import is_end_user
from server.auth.jwt import (
    AuthInfo,
    AuthUnavailable,
    BotFlagsPending,
    TokenError,
    authenticate_token,
)
from server.auth.reach import header_names_audience
from server.core.ch import set_quota_key
from server.core.errors import AuthInsufficientError
from server.observability.metrics import auth_refusal_reason, record_auth_refusal

# The schemes a token is sent under: a bearer token, and one bound to a proof key.
_SCHEMES = frozenset({"bearer", "dpop"})


def bearer_token(authorization: str | None) -> str | None:
    """The token an `Authorization` header carries, None when it carries no
    credential. Raises TokenError for a header that is neither blank nor
    `Bearer <token>` or `DPoP <token>` (another scheme, or the scheme with no token)."""
    text = (authorization or "").strip()
    if not text:
        return None
    scheme, _, token = text.partition(" ")
    token = token.strip()
    if scheme.lower() not in _SCHEMES or not token:
        raise TokenError(
            "authorization header must be `Bearer <token>` or `DPoP <token>`", reason="malformed"
        )
    return token


# What a request with no token is told: the header to send and where a token comes from.
MISSING_BEARER = (
    "missing bearer token: send `Authorization: Bearer <token>`; `loom login` signs a "
    "terminal in, and the dashboard's Settings → Tokens makes a token"
)


def refused_token(error: TokenError | None) -> HTTPException:
    """The 401 for a refused bearer: its message and the bounded `reason` the refusal
    is counted under (`missing` for none), never a claim value; for a proof reason, a
    `DPoP` challenge."""
    message = MISSING_BEARER if error is None else str(error)
    reason = auth_refusal_reason(error)
    # A token bound to a proof key, sent without a valid proof, is told the scheme it needs.
    challenge = {"WWW-Authenticate": dpop.CHALLENGE} if reason in dpop.PROOF_REASONS else None
    return HTTPException(
        status_code=401,
        detail={"code": "AUTH_INVALID", "message": message, "reason": reason},
        headers=challenge,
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
    serves_delegation: bool = False,
    audience: Literal["refuse", "route"] = "refuse",
    serves_content: bool = False,
) -> AuthInfo | None:
    """The principal an `Authorization` header names, None when it carries
    no credential; HTTPException 401 / 503 as `verify_bearer`, and 403 for an
    end-user token unless the route serves end users (`acts_for_end_users`:
    the op endpoint and downloads, which gate every read by grant). `surface`
    labels the refusals: `op` on a route whose calls write a counted ledger row.
    `op_gate`: the op endpoint, whose gate answers a grants-only bot per op; every
    other route refuses it 403 `grants_only`. `serves_delegation`: a route that gates
    every call by the token's grants, so a delegation token's consent and its bot's roles
    bound it; every other route refuses one 403 `delegation_route`, since it would act
    there as the person with no bound. `audience`: `route` on a route that keeps its
    answer to an audience or refuses one itself (the op endpoint, downloads, the chat
    route); `refuse` refuses 403 `audience_unsupported` a token with an `aud_principal`
    claim. Every other route calls `verify_request_bearer`, which refuses the
    `X-Loom-Audience` header too. A route that serves content (`serves_content`, the
    task-watch stream) also refuses a bot that requires an audience, since the route
    takes none."""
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
    if info is not None and not op_gate and bot_flags.refuses(info):
        raise grants_only_refused(surface=surface)
    if info is not None and not serves_delegation and info.act:
        raise delegation_refused(surface=surface)
    if audience == "refuse" and info is not None:
        if info.aud_principal:
            raise audience_refused(surface=surface)
        if serves_content and info.bot_flags.require_audience:
            raise audience_refused(surface=surface, message=_NO_AUDIENCE_HERE)
    return info


class RouteFlags(TypedDict, total=False):
    """What a route outside the op endpoint serves, as `verify_bearer_header` reads it."""

    acts_for_end_users: bool
    fallback_org: str | None
    serves_delegation: bool
    serves_content: bool


async def verify_request_bearer(request: Request, **flags: Unpack[RouteFlags]) -> AuthInfo | None:
    """`verify_bearer_header` of the request's `Authorization` on a route that keeps no
    answer to an audience: an audience-bound token, and an `X-Loom-Audience` header that
    names an audience, with a token or without, are refused 403 `audience_unsupported`
    once the token is verified."""
    info = await verify_bearer_header(request.headers.get("Authorization"), **flags)
    if header_names_audience(request.headers):
        raise audience_refused()
    return info


# The refusal of an audience where no answer can be kept to it.
_UNSUPPORTED = "this route cannot keep its answer to an audience; call the op endpoint"
# The refusal of a bot that requires an audience on a route that serves content and takes
# none.
_NO_AUDIENCE_HERE = (
    "this bot must name an audience on content reads, and this route cannot take one; "
    "read through the op endpoint with an audience"
)


def audience_refused(*, surface: str = "other", message: str = _UNSUPPORTED) -> HTTPException:
    """The 403 for an audience on a route that cannot keep its answer to it, counted in
    `loom.auth.refusals` as `audience_unsupported`."""
    refused = audience_unsupported(message)
    record_auth_refusal(refused, transport="http", surface=surface)
    return HTTPException(status_code=403, detail=refused.to_detail())


def audience_unsupported(message: str = _UNSUPPORTED) -> AuthInsufficientError:
    """The refusal where a route cannot keep its answer to an audience: a token's or a
    header's, or a bot's that must name an audience (`message`)."""
    return AuthInsufficientError(message, reason="audience_unsupported")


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
    refused = bot_flags.route_refusal(transport="http", surface=surface)
    return HTTPException(
        status_code=403,
        detail={"code": "AUTH_INSUFFICIENT", "message": str(refused), "reason": refused.reason},
    )


# What a delegation token is told on any other route than those that pass
# `serves_delegation` and whoami, which reads the token itself; this names them all.
NOT_FOR_DELEGATION = (
    "a delegation token is served by the op endpoint over HTTP and MCP, downloads, uploads,"
    " the chat route, the task-watch stream and /v1/whoami only"
)


class DelegationRouteRefused(PermissionError):
    """A delegation token on a route that its consent and its bot's roles do not bound."""

    reason: ClassVar[str] = "delegation_route"


def delegation_refused(*, surface: str = "other") -> HTTPException:
    """The 403 for a delegation token on a route that does not serve one, counted in
    `loom.auth.refusals` as `delegation_route`."""
    refused = DelegationRouteRefused(NOT_FOR_DELEGATION)
    record_auth_refusal(refused, transport="http", surface=surface)
    return HTTPException(
        status_code=403,
        detail={"code": "AUTH_INSUFFICIENT", "message": str(refused), "reason": refused.reason},
    )


def refused_acting_for(e: PermissionError, *, surface: str = "other") -> HTTPException:
    """The 403 for an `X-Loom-On-Behalf-Of` the bearer may not send
    (`gateway.effective_auth`'s refusal, whose fixed text names why), counted in
    `loom.auth.refusals`."""
    record_auth_refusal(e, transport="http", surface=surface)
    return HTTPException(status_code=403, detail={"code": "AUTH_INSUFFICIENT", "message": str(e)})


def auth_unavailable(e: AuthUnavailable) -> HTTPException:
    """503 AUTH_UNAVAILABLE with Retry-After: the token may be good, try again. A bot
    whose flags this server does not enforce is told its reason, `bot_flags_pending`."""
    return HTTPException(
        status_code=503,
        detail={"code": "AUTH_UNAVAILABLE", "message": str(e), **unavailable_reason(e)},
        headers={"Retry-After": str(e.retry_after_s)},
    )


def unavailable_reason(e: AuthUnavailable) -> dict[str, str | int]:
    """`{"reason": "bot_flags_pending", "retry_after_s": …}` for a bot whose flags this
    server does not enforce, the wait `Retry-After` names in the body too, so the reason's
    step says it (`server.core.refusals`); none for any other wait (the revocation list,
    the keyring, provisioning)."""
    if isinstance(e, BotFlagsPending):
        return {"reason": e.reason, "retry_after_s": e.retry_after_s}
    return {}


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
