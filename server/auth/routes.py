"""The token-introspection routes outside the op registry: the JWKS an
RS256 verifier reads, the OIDC discovery document of the identity tokens Loom
signs for an inference gateway, and `/v1/whoami`, which answers what a bearer
token verifies as."""

from __future__ import annotations

import base64
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import jwt as pyjwt
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.auth import agents, authz, bot_flags, namespace_labels, reach, sharing
from server.auth.bearer import auth_unavailable, bearer_token, refused_acting_for
from server.auth.ceiling_access import ceiling_access as read_ceiling_access
from server.auth.context import reads_past_claims
from server.auth.gateway import effective_auth
from server.auth.jwt import AuthInfo, AuthUnavailable, TokenError, authenticate_token
from server.auth.route_models import WhoamiAnswer
from server.core.datetimes import iso_utc_ms
from server.observability.metrics import record_auth_refusal
from server.settings import settings

log = logging.getLogger(__name__)
auth_router = APIRouter()

PrivateNotesCheck = Callable[[AuthInfo, str], Awaitable[dict[str, object]]]

# Whether a caller can keep notes private in an org: the memory plane's answer
# (`server.memory.app.private_notes.availability`), which this package may not import.
_private_notes_check: PrivateNotesCheck | None = None


def use_private_notes(check: PrivateNotesCheck) -> None:
    """Hand in the check behind whoami's `private_notes` (`server.wiring.wire`)."""
    global _private_notes_check
    _private_notes_check = check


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
async def whoami(
    request: Request, ceiling_access: bool = False, delegation: bool = False
) -> dict[str, Any]:
    """Service-account self-introspection.

    When the request carries a valid bearer token, returns the verified
    claims (sub, org, namespaces, roles, kid, exp) and `wielded_roles`, the
    flat roles the checks count (`AuthorizationClaims.wielded_roles`).
    `wielded_roles` describes the call this request's headers make: a `platform_admin` that
    call does not wield (on any call acting for a subject) is not listed, and where it is
    listed it counts only at a platform check: a sign-in carries the member role beside it.
    A token with `ns_roles` acts by those instead, and the answer lists them (namespace ->
    role; the gate caps each at a grant the subject holds there).
    `roles` and `ns_roles` are listed as minted, but at viewer for a token whose
    `bot_flags` claim sets `read_only` (`AuthorizationClaims.bot_flags`). `saves_to`:
    where a call that names no namespace saves, when the token records one.
    `delegated`: the token carries a `creator`, so it acts within that account's live
    grants.
    `reads_org`: the gate admits that call in the token's own org past the namespaces
    its claim names and its grants.
    `org_reach`: that call holds an org admin's own reach over its org (`authz.org_reach`).
    `effective_subject` and `impersonated_by`: the subject a call sent with this
    request's `X-Loom-On-Behalf-Of` runs as, resolved as the op transports resolve the
    header, and the trusted caller acting for it: `""` when the header is ignored, and
    for an end user's token the service that signed it. Resolving the header refuses no
    subject for its state, so any subject may be named (`acted_for_active` says whether a
    call for it would be refused), and the answer names none of its roles, groups or
    grants; only `holds_own_grant`, for a trusted caller, says whether it holds a grant of
    its own.
    `bot_flags`: whether every replica enforces bot flags (`pending` or `enforced`),
    never the token's claim of that name. `write_labels`: whether a write is labelled with
    the namespaces its caller read (`pending` or `enforced`). `declassifies`: the token's
    own subject has labelled outputs to review (it holds the declassify role of a label
    namespace in use, or answers for a target with a shadow or `declassify_review`).
    `publication_requests`: the open publication requests naming the token's own subject
    as one who could publish a kept row, at most 100.
    `flags`: for a bot's token (an `sa:`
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
    read. `client_kind`: on a delegation token, `public` when its bot is a client on the
    person's device that holds no key, else `confidential`, read from the bot's row; a
    row that cannot be read answers 503.
    `sender_constrained`: the token is bound to a proof key, so it is served only with
    `Authorization: DPoP` and a proof of that key (`server.auth.dpop`).
    `audience`: who a content read of this request would be answered for, as a content op
    echoes it: the token's `aud_principal`, else the `X-Loom-Audience` header (a malformed
    one answers 422 `audience_unresolved`), else null. It is never resolved here.
    `holds_own_grant`: for a trusted caller acting for a subject, whether that subject
    holds a grant of its own (not through a group, everyone or public) of at least viewer
    on a namespace of the caller's token, or on a collection above one; null when a read
    it needs fails. The answer names none of the subject's groups or grants.
    `acted_for_active`: for a trusted caller acting for a subject, whether a call for it
    passes the acted-for check (false for a subject revoked outright, deprovisioned or an
    ended bot); a check that cannot be read answers 503.
    `ceiling_access`: for a trusted caller that sends `?ceiling_access=true`, each
    namespace of its own namespace roles with `open` (`everyone` holds a grant there or on
    a collection above, or the public principal holds one there) and `granted` (a person
    or a group holds a live grant there or on a collection above;
    `server.auth.ceiling_access`). A restricted namespace the restricted gate does not
    admit the caller to read is left out, and one it does is never `open`. One grant read
    on each such call, and a read that fails answers 503. It describes the bearer's own
    ceiling, never the subject it acts for.
    `private_notes`: whether the caller can keep a note private (`memory.set` or
    `memory.pin` with `private: true`): `available`, and when it is false `why`
    (`no_person`, `no_reach`, `no_sign_in`, `rollout` or `absorb`) and in `fix` what is
    missing and the step; null when a read it needs fails.
    `delegation`: for a bot's own token (`agents.root_bot`) that sends
    `?delegation=true`, its registration for consented delegation as
    `delegation.consent_link` checks it (`_delegation_registration`); any other caller
    gets no such key, whatever it sends.
    When no token is present (auth_required=False dev mode), returns
    {"authenticated": false}.
    Every answer is `route_models.WhoamiAnswer`, whose fields are pinned at its contract
    (`server.operations.route_contracts`).

    Useful for SDK clients to debug "which kid is signing my tokens?" and
    for ops to verify a rolled-out kid is being accepted.
    """
    # A refused token is counted in loom.auth.refusals; no token is a signed-out
    # caller asking, not a refusal.
    try:
        token = bearer_token(request.headers.get("Authorization"))
    except TokenError as e:
        record_auth_refusal(e, transport="http")
        return WhoamiAnswer.answered({"authenticated": False, "reason": str(e)})
    if token is None:
        return WhoamiAnswer.answered({"authenticated": False})
    try:
        info = await authenticate_token(token)
    except TokenError as e:
        record_auth_refusal(e, transport="http")
        if not isinstance(e, AuthUnavailable):
            # 200 + authenticated=false (not an error) so the SPA drops a stale
            # token and shows login rather than erroring the welcome screen.
            return WhoamiAnswer.answered({"authenticated": False, "reason": str(e)})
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
        # Counted for the identity a call sent with this request's header runs as.
        "wielded_roles": [r.name for r in acting.wielded_roles],
        "is_service_account": info.is_service_account,
        "delegated": bool(info.creator),
        "reads_org": reads_past_claims(acting),
        "org_reach": authz.org_reach(acting, info.org),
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
        # Whether the caller has labelled outputs to review: the dashboard lists Review
        # queue → Labelled outputs and polls its count only then.
        "declassifies": await namespace_labels.declassifies(info),
        # The open publication requests naming the caller: the dashboard lists Review queue
        # → Labelled outputs → Requests while it is above 0.
        "publication_requests": await namespace_labels.publication_requests(info),
        "audience": (
            reach.parse_audience(
                acting.aud_principal or request.headers.get(reach.AUDIENCE_HEADER) or ""
            )
        ).echo(),
        "private_notes": await _private_notes(acting),
    }
    if info.subject.startswith("sa:"):
        body["flags"] = bot_flags.flags_out(info.bot_flags, row=False)
    if acting is not info:  # the header applied: a trusted caller acts for `acting`
        body.update(await _acting_for(info, acting))
    if ceiling_access and info.subject in settings.trusted_callers_set:
        body["ceiling_access"] = await _ceiling_access(info)
    if read_as.mode == "delegated":  # the person's consent the bot reads under
        body.update(
            delegation_id=info.delegation_id,
            client_kind=(
                "public"
                if await bot_flags.is_public_client(info.org, read_as.bot)
                else "confidential"
            ),
            **_consent_expiry(info, unverified_claims.get("consent_exp")),
        )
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
    if delegation and (bot := agents.root_bot(acting)):
        body["delegation"] = await _delegation_registration(info.org, bot)
    # The pinned answer (`server.operations.route_contracts`): a key or a type the model
    # does not declare fails here, before any client reads it.
    return WhoamiAnswer.answered(body)


async def _private_notes(acting: AuthInfo) -> dict[str, object] | None:
    """Whether the caller can keep a note private; None when a read it needs fails."""
    if _private_notes_check is None:
        log.error("whoami: the private notes check is not wired; answered as unknown")
        return None
    try:
        return await _private_notes_check(acting, acting.org)
    except Exception as e:  # noqa: BLE001 — unknown is answered as unknown, never as available
        log.warning("whoami: private notes were not judged (%s)", type(e).__name__)
        return None


async def _delegation_registration(org: str, bot: str) -> dict[str, object]:
    """Whether bot `bot` of `org` may ask for consent links, as `delegation.consent_link`
    checks it, each cause apart: the deployment can issue them (`deployment_enabled`:
    delegation on and an address for the consent page, `consent.page_origin`), and the
    bot's active row says `delegation: consented` (`registered`), with that row's
    `redirect_uris`, which only the bot's own token is told. The row is read only while
    the deployment can issue links. A row that cannot be read answers `unread` and not
    registered, so a caller falls back as for a bot with no registration."""
    from server.auth import consent

    enabled = bool(settings.auth_delegation_enabled) and bool(consent.page_origin(org))
    answer: dict[str, object] = {
        "registered": False,
        "deployment_enabled": enabled,
        "redirect_uris": [],
        "unread": False,
    }
    if not enabled:
        return answer
    try:
        flags = await bot_flags.for_subject(org, bot)
    except Exception as e:  # noqa: BLE001 — whoami must answer; an unread row registers nothing
        log.warning("whoami: the bot's delegation registration was not read (%s)", type(e).__name__)
        return {**answer, "unread": True}
    if flags.delegation == "consented":
        answer.update(registered=True, redirect_uris=list(flags.redirect_uris))
    return answer


async def _acting_for(info: AuthInfo, acting: AuthInfo) -> dict[str, object]:
    """What trusted caller `info` is told of the subject `acting` it acts for: whether
    that subject holds a grant of its own on a namespace of the caller's token (null when
    unknown) and whether a call for it passes the acted-for check."""
    try:
        held = await sharing.holds_own_grant(acting.org, acting.subject, info.namespaces)
    except Exception:  # noqa: BLE001 — unknown is answered as unknown, never as true
        held = None
    return {"holds_own_grant": held, "acted_for_active": await _acted_for_active(acting)}


async def _acted_for_active(acting: AuthInfo) -> bool:
    """Whether a call for the subject `acting` acts for passes the acted-for check, as an
    op's gate runs it. A check that cannot be read is no answer: 503, never true."""
    try:
        await authz.check_acted_for(acting, acting.org)
    except PermissionError:  # the subject is refused: revoked, deprovisioned or ended
        return False
    except Exception as e:  # an unread check must not read as active
        log.warning("whoami: the acted-for check was not read (%s)", type(e).__name__)
        raise auth_unavailable(AuthUnavailable("the acted-for check cannot be read")) from e
    return True


async def _ceiling_access(info: AuthInfo) -> list[dict[str, object]]:
    """The bearer's own ceiling as `ceiling_access` answers it; 503 when a read fails."""
    try:
        found = await read_ceiling_access(info)
    except Exception as e:  # an unread grant must not read as open or held
        log.warning("whoami: the ceiling's grants were not read (%s)", type(e).__name__)
        raise auth_unavailable(AuthUnavailable("the ceiling's grants cannot be read")) from e
    return [{"namespace": a.namespace, "open": a.open, "granted": a.granted} for a in found]


def _consent_expiry(info: AuthInfo, claim: object) -> dict[str, object]:
    """A delegation token's `consent_expires_at` from its `consent_exp` claim, and within
    the renewal notice its `renewal_link`: signing only, no read."""
    from server.auth import consent

    if isinstance(claim, bool) or not isinstance(claim, int):
        return {"consent_expires_at": None}
    expires_at = datetime.fromtimestamp(claim, UTC)
    body: dict[str, object] = {"consent_expires_at": iso_utc_ms(expires_at)}
    now = datetime.now(UTC)
    # A group consent is renewed by its org admin, never through the person's link.
    if consent.renewal_due(expires_at, now) and not info.delegation_group:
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
