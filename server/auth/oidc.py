"""OIDC client for brokered login.

When `settings.oauth_login_provider == "oidc"`, loom delegates the human
sign-in at `/oauth/authorize` to an external identity provider (Okta, Auth0,
Google, Azure AD, Keycloak, …) instead of its own password form. loom stays
the authorization server the MCP client talks to — only the human-login step
redirects to the IdP. loom is a confidential client (client_secret) and sends
PKCE too; `state` guards CSRF and `nonce` guards id_token replay. The verified
email is mapped to a loom account by `server.auth.login.resolve_identity_for_email`.

When the IdP advertises `offline_access`, loom asks for it and keeps the IdP's
refresh token (sealed). Every Loom refresh spends it at the IdP first, so a
user the IdP has deactivated loses Loom at their next refresh.

Loom's own calls to the IdP (discovery, token, revocation, UserInfo, its
signing keys) follow no redirect, and with `LOOM_OIDC_BACKCHANNEL_BASE_URL`
those to the issuer's host go to that base instead, the issuer's host in
`Host` and its scheme and host as `X-Forwarded-Proto` and `X-Forwarded-Host`,
which an IdP behind a TLS-terminating proxy builds its issuer and endpoint
URLs from (`_route`).
A bot trust's keys never do (`signing_key`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from typing import Any, NamedTuple
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
import jwt
from jwt import PyJWKClient

from server.settings import settings

log = logging.getLogger(__name__)

# issuer -> (expiry_epoch, openid-configuration document)
_discovery_cache: dict[str, tuple[float, dict[str, Any]]] = {}
# (jwks_uri, through the back-channel base) -> its client and key cache
_jwk_clients: dict[tuple[str, bool], PyJWKClient] = {}

# What an id_token may be signed with, whichever the IdP lists: asymmetric
# algorithms only, never `none`, nor an HMAC, whose key is the client secret.
ID_TOKEN_ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "ES256", "ES384", "ES512")


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    return scheme, (parts.hostname or ""), parts.port or {"http": 80, "https": 443}.get(scheme)


def _route(url: str) -> tuple[str, dict[str, str]]:
    """Route sign-in calls on the issuer's origin through the configured back channel.

    The headers name the issuer as the browser reaches it: `Host`, and the
    forwarded scheme and host that an IdP behind a TLS-terminating proxy builds
    its issuer and endpoint URLs from. The host carries the issuer's port when
    the URL has one, as Loom's own router sends it, and there is no
    `X-Forwarded-Port`: a provider that appends that header's port to the host
    would otherwise name the port twice.
    """
    base = settings.oidc_backchannel_base_url
    if not base or _origin(url) != _origin(settings.oidc_issuer):
        return url, {}
    to, target = urlsplit(base), urlsplit(url)
    issuer = urlsplit(settings.oidc_issuer)
    host = issuer.netloc.rpartition("@")[2]
    headers = {
        "Host": host,
        "X-Forwarded-Proto": issuer.scheme.lower(),
        "X-Forwarded-Host": host,
    }
    return urlunsplit((to.scheme, to.netloc, target.path, target.query, "")), headers


def _client() -> httpx.AsyncClient:
    # A redirect is never followed: a reply naming another place is the IdP's error.
    return httpx.AsyncClient(timeout=settings.identity_provider_timeout_s, follow_redirects=False)


async def _discover() -> dict[str, Any]:
    """Fetch + cache the IdP's OpenID configuration (endpoints + jwks_uri).

    The document must name the configured issuer (OpenID Discovery §4.3):
    its `issuer` is what id_tokens are checked against, and its endpoints are
    where loom sends the client secret and fetches signing keys.
    """
    issuer = settings.oidc_issuer.rstrip("/")
    cached = _discovery_cache.get(issuer)
    now = time.time()
    if cached and cached[0] > now:
        return cached[1]
    url, headers = _route(f"{issuer}/.well-known/openid-configuration")
    async with _client() as c:
        r = await c.get(url, headers=headers)
        r.raise_for_status()
        doc: dict[str, Any] = r.json()
    if str(doc.get("issuer") or "").rstrip("/") != issuer:
        raise ValueError(f"discovery issuer {doc.get('issuer')!r} is not {issuer!r}")
    _discovery_cache[issuer] = (now + settings.auth_oidc_discovery_ttl_s, doc)
    return doc


# The whole IdP leg of a Loom refresh (discovery and the token call): the
# SDK waits longer than this for a refresh, so it never gives up on one the
# server is still answering. A platform-admin group check's key fetch and
# UserInfo read run after it, under `oauth._REFRESH_DEADLINE_S`.
_REFRESH_DEADLINE_S = 20


class UpstreamRefused(Exception):
    """The IdP answered a refresh with `invalid_grant`: the user's IdP session
    is gone (deactivated, signed out everywhere, token revoked)."""


class UpstreamUnavailable(Exception):
    """The IdP could not answer a refresh (down, a 5xx, a rejected client
    secret, a malformed reply): Loom's or the IdP's problem, not the user's."""


async def build_authorize_url(
    *, redirect_uri: str, state: str, nonce: str, code_challenge: str, offline: bool
) -> str:
    """The IdP authorize URL loom redirects the browser to (auth-code flow).
    `offline` asks for an IdP refresh token, for a sign-in whose Loom session
    refreshes. With `LOOM_OIDC_PLATFORM_ADMIN_GROUP` set it asks for `groups` too,
    which a provider may need before it puts the claim in the ID token. Some IdPs
    reject a scope they don't list, so each only where the discovery document
    advertises it."""
    doc = await _discover()
    listed = doc.get("scopes_supported") or []
    scope = "openid email profile"
    if offline and "offline_access" in listed:
        scope += " offline_access"
    if settings.oidc_platform_admin_group and "groups" in listed:
        scope += " groups"
    params = {
        "response_type": "code",
        "client_id": settings.oidc_client_id,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{doc['authorization_endpoint']}?{urlencode(params)}"


async def _token_request(form: dict[str, str]) -> dict[str, Any]:
    doc = await _discover()
    url, headers = _route(doc["token_endpoint"])
    async with _client() as c:
        r = await c.post(
            url,
            headers=headers,
            data={
                **form,
                "client_id": settings.oidc_client_id,
                "client_secret": settings.oidc_client_secret,
            },
        )
    r.raise_for_status()
    tokens = r.json()
    # A success is an object naming the token it issued (RFC 6749 §5.1).
    if (
        not isinstance(tokens, dict)
        or not tokens.get("access_token")
        or not tokens.get("token_type")
    ):
        raise ValueError("the identity provider's token response is not a token response")
    return tokens


async def exchange_code(*, code: str, redirect_uri: str, code_verifier: str) -> dict[str, Any]:
    """Exchange the IdP authorization code for tokens (confidential client)."""
    return await _token_request(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        }
    )


class Refreshed(NamedTuple):
    """What spending an IdP refresh token returns."""

    refresh_token: str  # the one to keep next (the IdP may rotate it)
    id_token: str  # the ID token the IdP issued with it, unverified; '' when it sent none
    access_token: str  # the access token issued with it, for `with_userinfo`


async def refresh(refresh_token: str) -> Refreshed:
    """Spend the IdP refresh token. Raises UpstreamRefused for `invalid_grant` and
    UpstreamUnavailable for anything else that goes wrong."""
    try:
        async with asyncio.timeout(_REFRESH_DEADLINE_S):
            tokens = await _token_request(
                {"grant_type": "refresh_token", "refresh_token": refresh_token}
            )
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 400 and error_code(e.response) == "invalid_grant":
            raise UpstreamRefused from e
        raise UpstreamUnavailable(f"HTTP {e.response.status_code}") from e
    except (httpx.HTTPError, ValueError, KeyError, TimeoutError) as e:
        raise UpstreamUnavailable(type(e).__name__) from e
    return Refreshed(
        str(tokens.get("refresh_token") or refresh_token),
        str(tokens.get("id_token") or ""),
        str(tokens["access_token"]),
    )


def error_code(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    return str(body.get("error") or "") if isinstance(body, dict) else ""


async def revoke(refresh_token: str) -> bool:
    """Revoke the IdP refresh token at the IdP's revocation endpoint (RFC 7009)
    when it has one. Best effort: logout has already ended the Loom session.
    False when the IdP could not be asked or did not accept the request, so a
    caller can ask again."""
    if not refresh_token:
        return True
    try:
        endpoint = (await _discover()).get("revocation_endpoint")
        if not endpoint:
            return True  # nothing to ask, now or later
        url, headers = _route(str(endpoint))
        async with _client() as c:
            response = await c.post(
                url,
                headers=headers,
                data={
                    "token": refresh_token,
                    "token_type_hint": "refresh_token",
                    "client_id": settings.oidc_client_id,
                    "client_secret": settings.oidc_client_secret,
                },
            )
    except (httpx.HTTPError, ValueError) as e:
        log.warning("oidc: revoking the identity provider's token failed: %s", type(e).__name__)
        return False
    if not response.is_success:
        log.warning("oidc: the identity provider refused a revocation: %s", response.status_code)
    return response.is_success


async def check_callback_issuer(iss: str) -> bool:
    """RFC 9207: an IdP that names itself on the callback must be the one loom
    sent the user to. Absent is fine (not every IdP sends it)."""
    if not iss:
        return True
    doc = await _discover()
    return iss.rstrip("/") == str(doc["issuer"]).rstrip("/")


# What verifying an ID token raises when discovery or the provider's keys cannot be fetched,
# rather than a token that fails, and what `with_userinfo` raises when the provider's UserInfo
# endpoint is away. PyJWT wraps only URLError, TimeoutError and http.client's errors, so a
# reset or TLS error while it reads the body comes through raw.
PROVIDER_AWAY = (jwt.PyJWKClientConnectionError, httpx.HTTPError, OSError)


def signing_key(jwks_uri: str, id_token: str, *, sign_in: bool = False) -> Any:
    """Cache rotating keys per endpoint; only sign-in uses the back channel. Sign-in's ID
    tokens come from Loom's own token request, so no caller picks their key id: a key the
    cache lacks is fetched at once, with no cooldown, and a key rotated in just now verifies."""
    client = _jwk_clients.get((jwks_uri, sign_in))
    if client is None:
        url, headers = _route(jwks_uri) if sign_in else (jwks_uri, {})
        client = _jwk_clients[(jwks_uri, sign_in)] = PyJWKClient(
            url,
            headers=headers,
            timeout=settings.identity_provider_timeout_s,
            cooldown_duration=0 if sign_in else 30,  # 30: PyJWT's own
        )
    try:
        return client.get_signing_key_from_jwt(id_token).key
    # A key set cut short or a proxy's page; only the fetch raises these, since the token's
    # own header errors come out as jwt.DecodeError.
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise jwt.PyJWKClientConnectionError(f"the key set is not JSON: {type(e).__name__}") from e


def id_token_algorithms(doc: dict[str, Any]) -> list[str]:
    """Accept advertised asymmetric algorithms, defaulting to RS256 when none are listed."""
    listed = doc.get("id_token_signing_alg_values_supported")
    if not isinstance(listed, list) or not listed:
        return ["RS256"]
    accepted = [a for a in ID_TOKEN_ALGORITHMS if a in listed]
    if not accepted:
        raise ValueError(
            "the identity provider signs id_tokens with none of " + ", ".join(ID_TOKEN_ALGORITHMS)
        )
    return accepted


async def verify_id_token(id_token: str, *, nonce: str) -> dict[str, Any]:
    """Verify the IdP id_token (signature against JWKS with an algorithm the IdP
    lists, iss, aud, exp) and the nonce, returning the claims. Raises on any
    failure."""
    claims = await verify_id_token_without_nonce(id_token)
    if not nonce or not secrets.compare_digest(str(claims.get("nonce") or ""), nonce):
        raise ValueError("id_token nonce mismatch")
    return claims


async def verify_id_token_without_nonce(id_token: str) -> dict[str, Any]:
    """The claims of an IdP ID token whose signature, issuer, audience and expiry hold;
    `verify_id_token` adds the nonce. A refresh's ID token is checked with this alone: it
    carries the sign-in's nonce or none (OpenID Connect Core 12.2), and it answers Loom's
    own back-channel token request, so no browser can replay one into it."""
    doc = await _discover()
    algorithms = id_token_algorithms(doc)
    key = await asyncio.to_thread(signing_key, doc["jwks_uri"], id_token, sign_in=True)
    claims: dict[str, Any] = jwt.decode(
        id_token,
        key,
        algorithms=algorithms,
        audience=settings.oidc_client_id,
        issuer=doc["issuer"],
        leeway=settings.jwt_leeway_seconds,  # the provider's clock may run ahead of Loom's
        options={"require": ["exp", "iat", "aud", "iss"]},
    )
    return claims


async def with_userinfo(claims: dict[str, Any], access_token: str) -> dict[str, Any]:
    """Verified ID token `claims`, completed from the provider's UserInfo endpoint when they
    lack `email_verified`, or `groups` while `LOOM_OIDC_PLATFORM_ADMIN_GROUP` is set: in the
    code flow a provider may serve the scope claims only there (OpenID Connect Core 5.4), as
    Okta does with `email_verified`. The reply counts only for the ID token's `sub`
    (5.3.2). Where the ID token has no `email_verified`, UserInfo's `email` and
    `email_verified` replace the ID token's address together, so its verification applies
    only to the address it names; `groups` is filled only where the ID token has none. An
    ID token's own `email_verified` or `groups` is never overridden. No subject, no
    endpoint, a refused read or a reply that is not the subject's claims leaves `claims`
    as they are, logged; an unreachable endpoint, a 5xx or a 429 raises one of
    PROVIDER_AWAY."""
    wanted = "email_verified" not in claims or (
        bool(settings.oidc_platform_admin_group) and "groups" not in claims
    )
    if not wanted:
        return claims
    if not claims.get("sub"):  # nothing to bind a reply to: the token is not sent
        log.warning("oidc: the ID token names no subject; its claims stand")
        return claims
    endpoint = (await _discover()).get("userinfo_endpoint")
    if not endpoint:
        log.warning("oidc: the provider lists no UserInfo endpoint; the ID token's claims stand")
        return claims
    url, headers = _route(str(endpoint))
    async with _client() as c:
        r = await c.get(url, headers={**headers, "Authorization": f"Bearer {access_token}"})
    if r.status_code >= 500 or r.status_code == 429:  # away or throttled: raised, not a refusal
        r.raise_for_status()
    if r.status_code != 200:
        log.warning("oidc: UserInfo answered %s; the ID token's claims stand", r.status_code)
        return claims
    try:
        info = r.json()
    except ValueError:  # a signed (JWT) reply or a proxy's page
        log.warning("oidc: UserInfo's reply is not JSON; the ID token's claims stand")
        return claims
    if not isinstance(info, dict) or info.get("sub") != claims["sub"]:
        log.warning("oidc: UserInfo's reply is not the ID token subject's; its claims stand")
        return claims
    merged = dict(claims)
    if "email_verified" not in claims and "email" in info:
        merged["email"], merged["email_verified"] = info["email"], info.get("email_verified")
    if "groups" not in claims and "groups" in info:
        merged["groups"] = info["groups"]
    return merged


def in_platform_admin_group(claims: dict[str, Any]) -> bool:
    """Whether verified ID token `claims`, completed from UserInfo, list
    `LOOM_OIDC_PLATFORM_ADMIN_GROUP` in their `groups` claim, exactly. A `groups` that
    is not a list lists nothing."""
    group = settings.oidc_platform_admin_group
    groups = claims.get("groups")
    return bool(group) and isinstance(groups, list) and group in groups


def verified_email(claims: dict[str, Any]) -> str:
    """The email of verified ID token `claims`, completed from UserInfo, when the IdP
    asserts it verified it, else ''.
    `email_verified` must be the boolean true (or the string "true" some IdPs
    send): a truthiness test would take the string "false" as verified."""
    flag = claims.get("email_verified")
    if flag is True or (isinstance(flag, str) and flag.strip().lower() == "true"):
        return str(claims.get("email") or "").strip()
    return ""


def validate_config() -> None:
    """Fail fast at boot when provider=oidc but the IdP config is incomplete."""
    if settings.oauth_login_provider != "oidc":
        return
    missing = [
        name
        for name, value in {
            # Required: loom's own stable public base URL. The IdP callback /
            # redirect_uri MUST come from trusted config, not the request Host
            # header — otherwise a spoofed Host could send an attacker-domain
            # callback to the IdP.
            "LOOM_OAUTH_ISSUER": settings.oauth_issuer,
            "LOOM_OIDC_ISSUER": settings.oidc_issuer,
            "LOOM_OIDC_CLIENT_ID": settings.oidc_client_id,
            "LOOM_OIDC_CLIENT_SECRET": settings.oidc_client_secret,
        }.items()
        if not value
    ]
    if missing:
        raise RuntimeError(f"oauth_login_provider='oidc' requires {', '.join(missing)}")
    # JIT provisioning needs a target org to create accounts in.
    if settings.oidc_jit_provision and not settings.oidc_jit_org:
        raise RuntimeError("oidc_jit_provision=true requires LOOM_OIDC_JIT_ORG")
