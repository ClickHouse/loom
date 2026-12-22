"""The token-introspection routes outside the op registry: the JWKS an
RS256 verifier reads, the OIDC discovery document of the identity tokens Loom
signs for an inference gateway, and `/v1/whoami`, which answers what a bearer
token verifies as."""

from __future__ import annotations

import base64
import contextlib
from datetime import UTC, datetime
from typing import Any

import jwt as pyjwt
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.auth import bot_flags, namespace_labels, reach, sharing
from server.auth.bearer import auth_unavailable, bearer_token, refused_acting_for
from server.auth.context import reads_past_claims
from server.auth.gateway import effective_auth
from server.auth.jwt import AuthInfo, AuthUnavailable, TokenError, authenticate_token
from server.core.datetimes import iso_utc_ms
from server.observability.metrics import record_auth_refusal
from server.settings import settings

auth_router = APIRouter()


@auth_router.get("/v1/.well-known/openid-configuration")
async def v1_openid_configuration() -> JSONResponse:
    """The issuer of the identity tokens Loom signs for an inference gateway
    (`LOOM_INFERENCE_TOKEN_AUDIENCE`), and where its keys are; 404 when Loom
    signs none. It issues nothing to people: no authorization endpoint."""
    if not settings.inference_token_audience:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    iss = settings.inference_issuer()
    return JSONResponse(
        {
            "issuer": iss,
            "jwks_uri": f"{iss}/.well-known/jwks.json",
            "id_token_signing_alg_values_supported": ["RS256"],
            "subject_types_supported": ["public"],
            "response_types_supported": ["id_token"],
        },
        headers={"Cache-Control": "no-store"},
    )


@auth_router.get("/v1/.well-known/jwks.json")
async def v1_jwks() -> dict[str, object]:
    """JWKS (JSON Web Key Set) for RS256 verifiers.

    One JWK per RS256 key in the signing keyring (`loom signing-key rotate
    --algorithm RS256`), so external services verify Loom-issued tokens
    without holding any private material. Empty while every key is HS256.
    """
    from server.auth import keyring

    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
    except ImportError:
        return {"keys": [], "error": "cryptography library not installed"}

    def _b64(n: int) -> str:
        b = n.to_bytes((n.bit_length() + 7) // 8, "big")
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")

    keys: list[dict[str, object]] = []
    for kid, pem in keyring.public_keys().items():
        try:
            pub = serialization.load_pem_public_key(pem.encode())
            # JWKS publishes only RSA signing keys (kty=RSA below); narrow so the
            # public_numbers().n/.e access is typed instead of union-attr-erroring.
            if not isinstance(pub, rsa.RSAPublicKey):
                continue
            nums = pub.public_numbers()
            keys.append(
                {
                    "kty": "RSA",
                    "kid": kid,
                    "use": "sig",
                    "alg": "RS256",
                    "n": _b64(nums.n),
                    "e": _b64(nums.e),
                }
            )
        except Exception:  # noqa: BLE001 — one bad key must not drop the JWKS
            continue
    return {"keys": keys}


@auth_router.get("/v1/whoami")
async def whoami(request: Request) -> dict[str, object]:
    """Service-account self-introspection.

    When the request carries a valid bearer token, returns the verified
    claims (sub, org, namespaces, roles, kid, exp) and `wielded_roles`, the
    flat roles the checks count (`AuthorizationClaims.wielded_roles`): `roles`
    with a `platform_admin` the token does not wield counted as `writer`. A
    token with `ns_roles` acts by those instead, and the answer lists them
    (namespace -> role; the gate caps each at a grant the subject holds there).
    `roles` and `ns_roles` are listed as minted, but at viewer for a token whose
    `bot_flags` claim sets `read_only` (`AuthorizationClaims.bot_flags`). `saves_to`:
    where a call that names no namespace saves, when the token records one.
    `delegated`: the token carries a `creator`, so it acts within that account's live
    grants.
    `reads_org`: the gate admits it in its own org past the namespaces its claim names
    and its grants.
    `effective_subject` and `impersonated_by`: the subject a call sent with this
    request's `X-Loom-On-Behalf-Of` runs as, resolved as the op transports resolve the
    header, and the trusted caller acting for it: `""` when the header is ignored, and
    for an end user's token the service that signed it. The acted-for subject is not
    checked, so any subject may be named, and the answer names none of its roles, groups
    or grants; only `holds_own_grant`, for a trusted caller, says whether it holds a grant
    of its own.
    `bot_flags`: whether every replica enforces bot flags (`pending` or `enforced`),
    never the token's claim of that name. `write_labels`: whether a write is labelled with
    the namespaces its caller read (`pending` or `enforced`). `flags`: for a bot's token (an `sa:`
    subject), the flags it carries, in the shape `bots.list` answers.
    `act` and `acting_for_mode`: who acts in the request and how, as the op endpoint
    resolves the token and the header (`reach.resolve`): `""` and `own` for a caller
    reading as itself; the bot (`sa:<bot>`) and `delegated` for a delegation token, which
    reads as the person in `subject`; `impersonated_by` and `strict` (it reads only what
    the subject may read, within the caller's roles) or `attribution` for a request that
    acts for a subject.
    `ceiling`: for a bot's token, or one acting strictly, that carries namespace roles,
    those roles, which bound every call (`[{"namespace", "role"}]`).
    `delegation_id`: on a delegation token, the consent it reads under;
    `consent_expires_at`, when that consent ends (null for a token minted before the
    claim existed), and within `auth_delegation_renew_notice_days` of it `renewal_link`,
    a link for the person alone that extends it, signed from the token's claims with no
    read.
    `sender_constrained`: the token is bound to a proof key, so it is served only with
    `Authorization: DPoP` and a proof of that key (`server.auth.dpop`).
    `audience`: who a content read of this request would be answered for, as a content op
    echoes it: the token's `aud_principal`, else the `X-Loom-Audience` header (a malformed
    one answers 422 `audience_unresolved`), else null. It is never resolved here.
    `holds_own_grant`: for a trusted caller acting for a subject, whether that subject
    holds a grant of its own (not through a group, everyone or public) of at least viewer
    on a namespace of the caller's token, or on a collection above one; null when it
    cannot be read. The answer names none of the subject's groups or grants.
    When no token is present (auth_required=False dev mode), returns
    {"authenticated": false}.

    Useful for SDK clients to debug "which kid is signing my tokens?" and
    for ops to verify a rolled-out kid is being accepted.
    """
    # A refused token is counted in loom.auth.refusals; no token is a signed-out
    # caller asking, not a refusal.
    try:
        token = bearer_token(request.headers.get("Authorization"))
    except TokenError as e:
        record_auth_refusal(e, transport="http")
        return {"authenticated": False, "reason": str(e)}
    if token is None:
        return {"authenticated": False}
    try:
        info = await authenticate_token(token)
    except TokenError as e:
        record_auth_refusal(e, transport="http")
        if not isinstance(e, AuthUnavailable):
            # 200 + authenticated=false (not an error) so the SPA drops a stale
            # token and shows login rather than erroring the welcome screen.
            return {"authenticated": False, "reason": str(e)}
        # Transient: the token may be fine. authenticated=false would make the SPA
        # drop it, so answer 503 and let the client retry.
        raise auth_unavailable(e) from e
    try:
        acting = effective_auth(info, request.headers.get("X-Loom-On-Behalf-Of") or "")
    except PermissionError as e:  # a subject no trusted caller may act for
        raise refused_acting_for(e) from e
    # Who the request reads as, from the token and the header alone: no audience read.
    read_as = reach.for_token(acting, info.org)

    try:
        header = pyjwt.get_unverified_header(token)
    except pyjwt.PyJWTError:
        header = {}

    # exp/iat surfaced without re-verifying (authenticate_token already passed)
    try:
        unverified_claims = pyjwt.decode(
            token,
            options={"verify_signature": False},
        )
    except pyjwt.PyJWTError:
        unverified_claims = {}

    body: dict[str, object] = {
        "authenticated": True,
        "subject": info.subject,
        "org": info.org,
        "namespaces": list(info.namespaces),
        "roles": [r.name for r in info.roles],
        "wielded_roles": [r.name for r in info.wielded_roles],
        "is_service_account": info.is_service_account,
        "delegated": bool(info.creator),
        "reads_org": reads_past_claims(info),
        "kid": header.get("kid"),
        "exp": unverified_claims.get("exp"),
        "iat": unverified_claims.get("iat"),
        "effective_subject": acting.subject,
        "impersonated_by": acting.impersonated_by,
        # The principal behind the mode, a delegation's bot else the trusted caller: the
        # reach's `bot` is a bot's name alone.
        "act": acting.act or acting.impersonated_by,
        "acting_for_mode": read_as.mode,
        "bot_flags": await bot_flags.state(),
        "sender_constrained": bool(info.bound_key),
        "write_labels": await namespace_labels.capability(),
        "audience": (
            reach.parse_audience(
                acting.aud_principal or request.headers.get(reach.AUDIENCE_HEADER) or ""
            )
        ).echo(),
    }
    if info.subject.startswith("sa:"):
        body["flags"] = bot_flags.flags_out(info.bot_flags, row=False)
    if acting is not info:  # the header applied: a trusted caller acts for `acting`
        try:
            held = await sharing.holds_own_grant(acting.org, acting.subject, info.namespaces)
        except Exception:  # noqa: BLE001 — unknown is answered as unknown, never as true
            held = None
        body["holds_own_grant"] = held
    if read_as.mode == "delegated":  # the person's consent the bot reads under
        body["delegation_id"] = info.delegation_id
        body.update(_consent_expiry(info, unverified_claims.get("consent_exp")))
    if acting.ns_roles and (info.subject.startswith("sa:") or acting.ceiling_bound):
        body["ceiling"] = [{"namespace": ns, "role": role} for ns, role in acting.ns_roles]
    if info.ns_roles:
        body["ns_roles"] = dict(info.ns_roles)
    if info.saves_to:
        body["saves_to"] = info.saves_to
    # A proxy can supply the token. The dashboard needs to know which IDs to ask for.
    pinned = bool(info.read_user_id.strip())
    if pinned or info.read_scope in ("own_user", "own_session"):
        body["read_scope"] = "own_session" if info.read_scope == "own_session" else "own_user"
        body["read_user_pinned"] = pinned
    return body


def _consent_expiry(info: AuthInfo, claim: object) -> dict[str, object]:
    """A delegation token's `consent_expires_at` from its `consent_exp` claim, and within
    the renewal notice its `renewal_link`: signing only, no read."""
    from server.auth import consent

    if isinstance(claim, bool) or not isinstance(claim, int):
        return {"consent_expires_at": None}
    expires_at = datetime.fromtimestamp(claim, UTC)
    body: dict[str, object] = {"consent_expires_at": iso_utc_ms(expires_at)}
    now = datetime.now(UTC)
    if consent.renewal_due(expires_at, now):
        bot = info.act.removeprefix("sa:")
        # A link too long for a sign-in to carry is left out, as the exchange leaves it.
        with contextlib.suppress(consent.LinkTooLong):
            if url := consent.renewal_link(
                info.org, bot, info.subject, info.delegation_id, now=now
            ):
                body["renewal_link"] = url
    return body


def attach(app: Any) -> None:
    app.include_router(auth_router)
