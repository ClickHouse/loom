"""OAuth 2.1 Authorization Server: sign-in for the CLI, the SDK and MCP clients.

`router` (mounted whenever auth is on) serves the device grant (device.py), the token and
revocation endpoints, the IdP callback and the dashboard's SSO sign-in; `connect_router`
adds MCP one-click connect when `LOOM_OAUTH_ENABLED=true`. Loom issues its own JWTs; under
`LOOM_OAUTH_LOGIN_PROVIDER=oidc` the IdP authenticates the person (oidc.py), and members of
one of its groups (`LOOM_OIDC_PLATFORM_ADMIN_GROUP`) sign in with platform_admin beside
their member role. On an org's host, an org with its own sign-in connection
(`org_connections`) signs in through its IdP instead, which calls back on that host and
confers no platform role. State lives in oauth_store.py. The flows, sessions and threat
model are in docs/architecture/security.md ("OIDC and OAuth").
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import secrets
import time
from collections.abc import Callable, Coroutine, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from server.auth import (
    agents,
    attempts,
    bot_flags,
    claims,
    client_metadata,
    dpop,
    machines,
    org_connections,
    org_host,
    scim,
    scim_people,
    sign_in_client,
    sso_links,
)
from server.auth.attempts import (
    Attempts,
    Busy,
    address_key,
    admit,
    allow_all_or_busy,
    client_address,
    known_over,
    slot,
)
from server.auth.jwt import AuthInfo, mint_token, new_jti
from server.auth.oauth_store import (
    PENDING_TTL,
    UPSTREAM_PURPOSE,
    ClickHouseStore,
    CodeReplayed,
    Device,
    FamilyEnd,
    Grant,
    OAuthStore,
    SessionEnded,
    SessionRetired,
    token_id,
)
from server.auth.route_models import OAuthErrorBody, TokenExchangeAnswer
from server.core import admission, instances, pg, shielded
from server.core.errors import (
    BackendUnavailableError,
    GrantBusyError,
    LoomServerError,
    OrgNotFoundError,
    OrgSuspendedError,
)
from server.core.hashing import sha256_b64url
from server.core.listed_names import quoted_name
from server.core.naming import sent_name_refusal
from server.core.secrets_at_rest import (
    SealingUnavailable,
    open_sealed,
    require_sealable,
    seal,
    seal_handle,
    unseal_or_lost,
)
from server.core.ttl_cache import RECENT_USE_S, TtlCache
from server.observability import audit
from server.settings import Settings, settings

if TYPE_CHECKING:
    from server.auth import oidc
    from server.auth.login import Identity

log = logging.getLogger(__name__)

router = APIRouter()
connect_router = APIRouter()


class OAuthError(Exception):
    """An OAuth error answer: `{"error": …, "error_description": …}` at the top
    of the body (RFC 6749 §5.2, RFC 8628 §3.5), which OAuth clients read to
    tell "keep polling" from "stop". `extra` adds fields beside them, only strings the
    server built, never a client's value: a refusal's `reason`, and with
    `delegation_required` its `consent_link` (`OAuthErrorBody`)."""

    def __init__(
        self,
        error: str,
        status_code: int = 400,
        *,
        description: str = "",
        headers: dict[str, str] | None = None,
        extra: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(error)
        if extra and {"error", "error_description"} & extra.keys():
            raise ValueError("extra never replaces error or error_description")
        self.error = error
        self.status_code = status_code
        self.description = description
        self.headers = headers or {}
        self.extra = dict(extra or {})


# On every token and device sign-in answer of a build that keeps sessions: a
# client that has seen it, told invalid_grant without it, heard a previous
# build mid-upgrade, which knows none, and keeps its session to ask again.
SESSIONS_HEADER = "Loom-Sessions"


def oauth_error_response(request: Request, exc: Exception) -> JSONResponse:
    """The OAuth error body, checked against its pinned model (`OAuthErrorBody`)."""
    assert isinstance(exc, OAuthError)
    body = {"error": exc.error, **exc.extra}
    if exc.description:
        body["error_description"] = exc.description
    headers = {"Cache-Control": "no-store", SESSIONS_HEADER: "1", **exc.headers}
    return JSONResponse(OAuthErrorBody.answered(body), status_code=exc.status_code, headers=headers)


_CODE_TTL = 60  # auth code: short-lived, single-use
# 30d refresh token; each refresh issues a new one.
_REFRESH_TTL = 30 * 86400  # not a setting: a refresh reads the issue time back as exp minus this
# schemas/migrations/478_oauth_state_consent.sql: a public client gets and refreshes a
# refresh token only while every live process runs it. An older one finds no such token, so
# its logout and its replay check would leave the session refreshing.
PUBLIC_REFRESH_MIGRATION = 478
store: OAuthStore = ClickHouseStore()


# --------------------------------------------------------------------------
# Pure helpers (unit-tested)
# --------------------------------------------------------------------------
def verify_pkce_s256(verifier: str, challenge: str) -> bool:
    """S256: challenge == base64url(sha256(verifier)), no padding."""
    if not verifier or not challenge:
        return False
    expected = sha256_b64url(verifier.encode("ascii"))
    return secrets.compare_digest(expected, challenge)


def own_issuer(request: Request) -> str:
    """LOOM_OAUTH_ISSUER, else the address every other client-facing URL uses
    (LOOM_PUBLIC_BASE_URL, then the proxy's forwarded scheme and host)."""
    from server.auth.public_url import public_base_url

    return settings.oauth_issuer.rstrip("/") or public_base_url(request)


def issuer(request: Request) -> str:
    """The issuer of this request's host, and the base of its MCP resource and
    protected-resource metadata: an org host's own origin, so the resource a client is
    told is the URL it called (RFC 9728 3.3); elsewhere `own_issuer`. An org host signs in
    itself, through the deployment's IdP by the hand-off (`start_oidc_login`)."""
    org = org_host.current()
    return org_host.origin(org) if org else own_issuer(request)


def idp_return_issuer() -> str:
    """`issuer()` for an identity provider's callback page, which has no request in hand."""
    org = org_host.current()
    return org_host.origin(org) if org else settings.oauth_issuer.rstrip("/")


async def host_connection() -> org_connections.Connection | None:
    """The org's own sign-in connection a sign-in on this host goes through: on an org
    host whose org has one serving; None elsewhere."""
    org = org_host.current()
    return await org_connections.serving(org) if org else None


async def sso_offered() -> bool:
    """Whether this host's sign-in pages send people to an identity provider: the org's
    own connection on its host, else the deployment's `oauth_login_provider`."""
    return settings.oauth_login_provider == "oidc" or await host_connection() is not None


async def form_body(request: Request) -> dict[str, str]:
    """Parse an application/x-www-form-urlencoded body (the OAuth wire format)
    without pulling in python-multipart — last value wins per key. A body
    that is not UTF-8 is the client's error (400 invalid_request), not a 500."""
    try:
        raw = (await request.body()).decode("utf-8")
    except UnicodeDecodeError as e:
        raise OAuthError("invalid_request", description="body is not UTF-8") from e
    return {k: v[-1] for k, v in parse_qs(raw, keep_blank_values=True).items()}


def authorization_server_metadata(issuer: str) -> dict[str, Any]:
    """Authorization-server metadata — what the client needs to drive the flow.
    The authorize and registration endpoints exist only with MCP connect on; the
    `authorization_code` grant also with delegation on, whose bots redeem a code; and the
    DPoP proof algorithms only with `auth_sender_constrained_tokens` on, whether or not
    every replica binds yet (`dpop.binding_open`): until then a proof gets a bearer token,
    which RFC 9449 lets a server answer, and this public page reads no store."""
    from server.auth.device import DEVICE_GRANT

    grants = [DEVICE_GRANT, "refresh_token", "client_credentials", machines.TOKEN_EXCHANGE]
    if settings.oauth_enabled or settings.auth_delegation_enabled:
        grants.insert(0, "authorization_code")
    meta: dict[str, Any] = {
        "issuer": issuer,
        "token_endpoint": f"{issuer}/oauth/token",
        "device_authorization_endpoint": f"{issuer}/oauth/device_authorization",
        "revocation_endpoint": f"{issuer}/oauth/revoke",
        "grant_types_supported": grants,
        "response_types_supported": [],  # required by RFC 8414; "code" with MCP connect
        "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
        "token_endpoint_auth_signing_alg_values_supported": sorted(machines.KEY_ALGORITHMS),
        "revocation_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": ["loom"],
    }
    if settings.oauth_enabled:
        meta |= {
            "authorization_endpoint": f"{issuer}/oauth/authorize",
            "registration_endpoint": f"{issuer}/oauth/register",
            "response_types_supported": ["code"],
            "code_challenge_methods_supported": ["S256"],
            "authorization_response_iss_parameter_supported": True,
        }
    if settings.auth_sender_constrained_tokens == "on":
        meta["dpop_signing_alg_values_supported"] = list(dpop.ALGORITHMS)
    return meta


# The sign-in pages run no script and may not be framed: a page that cannot be
# put under another site's overlay cannot be clickjacked into approving. Pinned
# here too, so the sign-in pages keep frame denial and their referrer policy
# whatever the middleware sends.
_PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    # same-origin, not no-referrer: under no-referrer a form POST carries `Origin: null`,
    # which web_refusal refuses. No other site receives this URL.
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}


# The dashboard's dark theme (Click UI's tokens) and its mark, inline: the pages' CSP admits
# inline styles and markup, and no stylesheet, script or image.
_PAGE_STYLE = """:root{color-scheme:dark}
body{margin:0;background:#151515;color:#fff;font:14px/1.5 Inter,"SF Pro Display",-apple-system,
BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:26rem;margin:4rem auto;padding:1.5rem;background:#1f1f1c;border:1px solid #323232;
border-radius:.25rem}
header{display:flex;align-items:center;gap:.6rem;margin-bottom:1.25rem;font-size:1.25rem;
font-weight:600}
h1,h2{font-size:1.125rem;font-weight:600;margin:0 0 .75rem}
a{color:#faff69}
input,select{display:block;width:100%;padding:.5rem .75rem;margin:.4rem 0;box-sizing:border-box;
background:#2d2d2d;color:#e6e7e9;border:1px solid #3c3c3c;border-radius:.25rem;font:inherit}
input::placeholder{color:#808080}
button{width:100%;padding:.5rem 1rem;margin:.3rem 0;background:#faff69;color:#1f1f1c;
border:1px solid #faff69;border-radius:.25rem;font:inherit;font-weight:600;cursor:pointer}
button.secondary{background:#1f1f1c;color:#fff;border-color:#414141}
:focus-visible{outline:1px solid #faff69;outline-offset:1px}
code{font-family:Inconsolata,Consolas,"SF Mono",ui-monospace,monospace;font-size:1.4rem;
letter-spacing:.15rem}
.error{color:#ffbaba}"""
# frontend/public/favicon.svg: the ClickHouse bars the dashboard's rail draws.
_MARK = (
    '<svg aria-hidden="true" width="28" height="28" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#1d1d1d"/>'
    '<g transform="translate(12 12) scale(0.625)" fill="#fff">'
    '<rect x="5" y="5" width="6" height="54" rx="1.46"/>'
    '<rect x="17" y="5" width="6" height="54" rx="1.46"/>'
    '<rect x="29" y="5" width="6" height="54" rx="1.46"/>'
    '<rect x="41" y="5" width="6" height="54" rx="1.46"/>'
    '<rect x="53" y="26" width="6" height="12" rx="1.46"/></g></svg>'
)


def html_page(
    title: str, body: str, status_code: int = 200, headers: dict[str, str] | None = None
) -> HTMLResponse:
    """One of the server-rendered sign-in pages. `body` is trusted HTML: every
    value in it must already be escaped."""
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>{html.escape(title)}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>{_PAGE_STYLE}</style></head>
<body><main><header>{_MARK}Loom</header>{body}</main></body></html>""",
        status_code=status_code,
        headers={**_PAGE_HEADERS, **(headers or {})},
    )


def protected_resource_metadata(issuer: str, resource: str) -> dict[str, Any]:
    """Protected-resource metadata — points the MCP client at this server."""
    return {
        "resource": resource,
        "authorization_servers": [issuer],
        "bearer_methods_supported": ["header"],
    }


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------
@router.get("/.well-known/oauth-authorization-server")
async def as_metadata(request: Request) -> JSONResponse:
    return JSONResponse(authorization_server_metadata(issuer(request)))


@connect_router.get("/.well-known/oauth-protected-resource")
async def prm_metadata(request: Request) -> JSONResponse:
    resource = f"{issuer(request)}/mcp"
    return JSONResponse(protected_resource_metadata(issuer(request), resource))


# The bounds of a client's redirect URIs and name, registered dynamically or named by its
# client ID metadata document (`client_metadata`).
MAX_REDIRECT_URIS = 10
CLIENT_NAME_MAX = 120  # not a setting: the length a client's name is cut to for display
_MAX_URI_CHARS = 2048
# Schemes a browser would execute or read locally instead of handing a code
# to a client.
_BAD_SCHEMES = frozenset({"javascript", "data", "file", "vbscript", "blob", "about"})
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def shown_client_name(name: str) -> str:
    """A client's own name as a consent page shows it: printable characters only, cut to
    `CLIENT_NAME_MAX`."""
    return "".join(c for c in name if c.isprintable())[:CLIENT_NAME_MAX]


def destination(redirect_uri: str) -> str:
    """Where an authorization goes, as a consent page names it: the host, or
    the app scheme of a native client."""
    return urlsplit(redirect_uri).netloc or redirect_uri.split(":", 1)[0]


def with_query(redirect_uri: str, params: dict[str, str], state: str) -> str:
    """`redirect_uri` with `params` and the client's `state`, when it sent one, added to
    its query."""
    if state:
        params = {**params, "state": state}
    sep = "&" if "?" in redirect_uri else "?"
    return f"{redirect_uri}{sep}{urlencode(params)}"


def back_to_client(
    redirect_uri: str, params: dict[str, str], state: str, *, iss: str
) -> RedirectResponse:
    """Send the browser back to the MCP client with `params`, its state and `iss`: the
    issuer this host's discovery names, on a code and on an error alike (RFC 9207), so a
    client talking to several servers can tell which one answered."""
    url = with_query(redirect_uri, {**params, "iss": iss}, state)
    return RedirectResponse(url=url, status_code=302)


def valid_redirect_uri(uri: str) -> bool:
    """OAuth 2.1 redirect URIs: absolute, no fragment; https, http only to a
    loopback host (native apps, RFC 8252 §7.3), or a private-use app scheme
    (`cursor://…`, RFC 8252 §7.1). The code goes to this URI, so a scheme the
    browser would run (`javascript:`) or a plain-http remote host is refused."""
    if not uri or len(uri) > _MAX_URI_CHARS or any(c.isspace() for c in uri):
        return False
    parts = urlsplit(uri)
    scheme = parts.scheme.lower()
    if not scheme or parts.fragment or "#" in uri or scheme in _BAD_SCHEMES:
        return False
    if scheme == "https":
        return bool(parts.hostname)
    if scheme == "http":
        return (parts.hostname or "") in LOOPBACK_HOSTS
    return True


# --------------------------------------------------------------------------
# Dynamic client registration — public clients, no secret
# --------------------------------------------------------------------------
# Under the Postgres authority: registrations per address (an IPv6 /64) in 15 minutes, and
# the slots-only kind every registration also takes one admission of, bounded
# deployment-wide by `oauth_registrations_per_window`.
_registrations_by_address = Attempts("oauth.register", 60, 900)
REGISTRATIONS = "oauth.register.all"


async def _registration_admitted(request: Request) -> bool:
    """Under the Postgres authority, whether a registration from this address may write
    its client row: within its address's limit, then within the deployment's. A client row
    is kept a day unless a sign-in uses it, so these bound the rows nobody signed in
    through. ClickHouse-only admits every registration."""
    if not pg.enabled():
        return True
    if not await _registrations_by_address.allow(address_key(client_address(request))):
        return False
    return await attempts.admit_new(
        REGISTRATIONS, _registrations_by_address.window_s, settings.oauth_registrations_per_window
    )


@connect_router.post("/oauth/register")
async def register(request: Request) -> JSONResponse:
    try:
        body = await admission.json_body(request)
    except ValueError as e:  # JSONDecodeError and UnicodeDecodeError both are
        raise OAuthError(
            "invalid_client_metadata", description="the registration body must be a JSON object"
        ) from e
    redirect_uris = body.get("redirect_uris") if isinstance(body, dict) else None
    if (
        not isinstance(redirect_uris, list)
        or not 0 < len(redirect_uris) <= MAX_REDIRECT_URIS
        or not all(isinstance(u, str) and valid_redirect_uri(u) for u in redirect_uris)
    ):
        raise OAuthError(
            "invalid_redirect_uri",
            description="redirect_uris: 1-10 absolute URIs without a fragment; "
            "https, http to a loopback host, or an app scheme",
        )
    if not await _registration_admitted(request):
        raise OAuthError(
            "temporarily_unavailable",
            429,
            description="too many client registrations; try again in 15 minutes",
            headers={"Retry-After": "900"},
        )
    client_id = "loom-" + secrets.token_urlsafe(16)
    uris = list(redirect_uris)
    name = shown_client_name(str(body.get("client_name") or "MCP client"))
    await store.save_client(client_id, uris, name or "MCP client")
    return JSONResponse(
        {
            "client_id": client_id,
            "redirect_uris": uris,
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
        status_code=201,
    )


# --------------------------------------------------------------------------
# Authorization endpoint
# --------------------------------------------------------------------------
async def _validate_authorize_params(
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    code_challenge_method: str,
    *,
    iss: str,
) -> dict[str, Any]:
    """The client an authorization names, for `redirect_uri`, with a PKCE S256 challenge: one
    that registered dynamically, or a public client named by its client ID URL
    (`_public_client`). `iss`: the issuer this host's discovery names."""
    if client_metadata.is_url_client(client_id):
        client = await _public_client(client_id, redirect_uri, iss=iss)
    else:
        found: dict[str, Any] | None = await store.get_client(client_id)
        if found is None:
            raise OAuthError("invalid_client")
        if redirect_uri not in found["redirect_uris"]:
            raise OAuthError("invalid_redirect_uri")
        client = found
    if code_challenge_method != "S256" or not code_challenge:
        # PKCE S256 is mandatory — no plaintext / no missing challenge.
        raise OAuthError("invalid_request", description="S256 PKCE required")
    return client


async def _public_client(client_id: str, redirect_uri: str, *, iss: str) -> dict[str, Any]:
    """The public client whose client ID URL is `client_id`, as its metadata document names
    it, for an authorization that sends the person back to `redirect_uri`: delegation
    admitted (`_delegation_admitted`), an active registration of the URL in some org, since
    no document is fetched for a URL none registers, the document resolved
    (`client_metadata.resolve`, its refusal answered `invalid_client` with the reason), and
    `redirect_uri` one it names, or a loopback one that differs only by its port. The bot
    is picked from the person's own org once they sign in (`delegation_page`), never
    here."""
    await _delegation_admitted()
    try:
        registered = await machines.client_id_url_registered(client_id)
    except LoomServerError as e:
        raise _unavailable() from e
    if not registered:
        raise OAuthError("invalid_client")
    try:
        document = await client_metadata.resolve(client_id, issuer=iss)
    except client_metadata.ClientMetadataRefused as e:
        raise OAuthError("invalid_client", description=e.message) from None
    if not client_metadata.redirect_allowed(document, redirect_uri):
        raise OAuthError("invalid_redirect_uri")
    return {
        "client_id": client_id,
        "redirect_uris": list(document.redirect_uris),
        "client_name": document.client_name or urlsplit(client_id).hostname or client_id,
    }


@connect_router.get("/oauth/authorize", response_class=HTMLResponse)
async def authorize_form(
    request: Request,
    client_id: str = "",
    redirect_uri: str = "",
    response_type: str = "code",
    code_challenge: str = "",
    code_challenge_method: str = "",
    state: str = "",
    scope: str = "",
    resource: str = "",
) -> Response:
    if response_type != "code":
        raise OAuthError("unsupported_response_type")
    client = await _validate_authorize_params(
        client_id, redirect_uri, code_challenge, code_challenge_method, iss=issuer(request)
    )
    # Delegate the human sign-in to an external IdP when configured; loom still
    # mints the token after the callback maps the verified email to an account.
    connection = await host_connection()
    if connection is not None or settings.oauth_login_provider == "oidc":
        return await start_oidc_login(
            "mcp",
            client_address(request),
            connection=connection,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            mcp_state=state,
        )
    client_name = html.escape(client["client_name"])
    # Dynamic registration lets anyone name a client anything, so the page
    # also says where the authorization goes — the part a phisher cannot fake.
    sent_to = html.escape(destination(redirect_uri))
    # Carry the OAuth params through the consent POST as hidden fields.
    hidden = "".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
        for k, v in {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge,
            "code_challenge_method": code_challenge_method,
            "state": state,
            "scope": scope,
            "resource": resource,
        }.items()
    )
    return html_page(
        "Connect Loom",
        f"""<h2>Connect <b>{client_name}</b> to Loom</h2>
<p>Sign in to authorize this client to access your memories.
After you sign in, Loom sends the authorization to <b>{sent_to}</b>.</p>
<form method="post" action="/oauth/authorize">{hidden}{org_field()}
<input name="identifier" placeholder="email or namespace"
       autocomplete="username" required>
<input name="password" type="password" placeholder="password"
       autocomplete="current-password" required>
<button type="submit">Authorize</button>
</form>""",
    )


def org_field() -> str:
    """The org a password sign-in on the deployment's own host names; an org host names
    its own."""
    if org_host.current():
        return ""
    return (
        '\n<input name="org" placeholder="org (empty: the default org)" '
        'autocomplete="organization">'
    )


@connect_router.post("/oauth/authorize")
async def authorize_submit(request: Request) -> Response:
    f = await form_body(request)
    client_id = f.get("client_id", "")
    redirect_uri = f.get("redirect_uri", "")
    code_challenge = f.get("code_challenge", "")
    code_challenge_method = f.get("code_challenge_method", "S256")
    state = f.get("state", "")
    await _validate_authorize_params(
        client_id, redirect_uri, code_challenge, code_challenge_method, iss=issuer(request)
    )
    from server.auth.login import (
        LoginThrottled,
        SignInUnavailable,
        password_org,
        refuse_unadmitted_org,
        resolve_user_credentials,
        sso_only_refusal,
    )

    sent = f.get("org", "")
    # Measured as /v1/auth/login measures it, before any account is read.
    if refusal := sent_name_refusal("org", sent):
        raise OAuthError("invalid_request", 400, description=refusal)
    org = password_org(sent)
    if refusal := await sso_only_refusal(org):
        # The GET sends people to the IdP; a password posted here would skip it.
        raise OAuthError("password_sign_in_disabled", 404, description=refusal)

    # The code's issue time is taken before the revocations are read at its
    # exchange, so a revocation landing after that read postdates it. Its 60 s
    # lifetime counts from here, so the password check comes out of it.
    issued_at = int(time.time())
    address = client_address(request)
    try:
        resolved = await resolve_user_credentials(
            f.get("identifier", ""), f.get("password", ""), address=address, org=org
        )
    except LoginThrottled as e:
        raise OAuthError("temporarily_unavailable", 429, headers={"Retry-After": "900"}) from e
    if resolved is None:
        # Bounce back to the form with an error (don't leak which field).
        raise OAuthError("access_denied", 401)
    try:
        await refuse_unadmitted_org(resolved[1])
    except (OrgSuspendedError, OrgNotFoundError) as e:
        raise OAuthError("access_denied", 403, description=e.message) from None
    # Before the consent page or the code: either leads to a session.
    await admit_password_session(resolved, address=address)
    if client_metadata.is_url_client(client_id):
        # A public client reads as the person: they approve what it reads before any code.
        pending = {
            "kind": "mcp",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge,
            "mcp_state": state,
        }
        return await _connect_consent(pending, resolved, "", provider="password")
    try:
        return await _redirect_with_code(
            {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": code_challenge,
            },
            resolved,
            upstream_refresh="",
            state=state,
            since=issued_at,
            iss=issuer(request),
        )
    except SignInUnavailable as e:  # the provisioning read failed: a retry may pass it
        raise _unavailable() from e
    except OAuthError as e:  # the provisioning policy refused the person
        await signin_denied(resolved[0], e.description, provider="password")
        raise


async def _redirect_with_code(
    client: dict[str, str],
    identity: Identity,
    *,
    upstream_refresh: str,
    state: str,
    since: int,
    iss: str,
    verified_email: str = "",
    via: org_connections.Via = org_connections.DEPLOYMENT_IDP,
) -> RedirectResponse:
    """Mint the MCP client's single-use code for a signed-in user and send the
    browser back to the client with it. `since` is when the identity was
    resolved: a subject revoked after it gets no tokens for the code. `iss`: the issuer
    the client discovered (`back_to_client`). `via`: the IdP the sign-in came through."""
    subject, org, namespaces, roles = identity
    if await scim.refuses_subject(subject, org=org, verified_email=verified_email):
        raise _invalid_grant("this person cannot sign in under the cell's provisioning policy")
    code = secrets.token_urlsafe(32)
    await store.save_code(
        code,
        {
            "client_id": client["client_id"],
            "redirect_uri": client["redirect_uri"],
            "code_challenge": client["code_challenge"],
            "subject": subject,
            "org": org,
            "namespaces": namespaces,
            "roles": roles,
            "exp": int(time.time()) + _CODE_TTL,
            "since": since,
            "family": new_jti(),
            "upstream_refresh": upstream_refresh,
            "verified_email": scim.normalized(verified_email),
            "connection_id": via.connection_id,
            "connection_issuer": via.issuer,
        },
    )
    return back_to_client(client["redirect_uri"], {"code": code}, state, iss=iss)


# --------------------------------------------------------------------------
# OIDC-brokered login: delegate the human sign-in to an external IdP, then map
# the verified email to a loom account. Three things start one: MCP connect
# (`mcp`), the device approval page (`device`) and the dashboard (`dashboard`);
# the callback finishes each its own way.
# --------------------------------------------------------------------------
def _oidc_callback_url(org: str = "") -> str:
    # From trusted config only (validate_config requires oauth_issuer under
    # oidc), never the request Host header — this URL is registered at the IdP
    # and a spoofed Host must not be able to redirect the code elsewhere. An org's own
    # connection calls back on the org's host, which its admin registers at their IdP.
    if org:
        return f"{org_host.origin(org)}/oauth/callback"
    return f"{settings.oauth_issuer.rstrip('/')}/oauth/callback"


# The browser that starts an IdP sign-in carries a cookie named after its
# `state`, and the callback requires it: a sign-in started in one browser
# cannot be finished in another, so nobody can sign a victim into their own
# account by sending them a callback link. One cookie per sign-in, so two
# tabs signing in at once don't undo each other.
def _state_cookie(state: str) -> str:
    """The cookie carrying one IdP sign-in in flight."""
    return f"loom_oidc_{token_id(state)[:16]}"


_PENDING_PURPOSE = "oidc sign-in in flight"
COOKIE_MAX = 3800  # not a setting: browsers drop a cookie past 4 KB
_starts_by_address = Attempts("oidc.start", 300, 900)
# Callbacks that failed (cancelled, or a code the IdP would not exchange): a
# flood of them costs audit rows and calls to the IdP.
_failed_callbacks_by_address = Attempts("oidc.failed_callback", 30, 900)
# Good passwords whose provisioning read answered, per account and per address in an hour,
# whatever became of the session (`admit_password_session`, on every password sign-in and
# sign-up): each session holds a sign-in state key for 30 days (docs/operations/sso.md), so
# a loop of good passwords cannot fill the store.
_password_sessions_by_account = Attempts("signin.session.account", 20, 3600)
_password_sessions_by_address = Attempts("signin.session.address", 100, 3600)


def seal_pending(record: dict[str, Any]) -> str:
    return seal_handle(_PENDING_PURPOSE, json.dumps(record))


def _pending_from(request: Request, state: str) -> dict[str, Any] | None:
    """The sign-in this browser started under `state`: sealed in its cookie,
    so a callback URL without the starting browser finishes nothing."""
    raw = open_sealed(_PENDING_PURPOSE, request.cookies.get(_state_cookie(state), ""))
    record: dict[str, Any] | None = json.loads(raw) if raw else None
    if record is None or record.get("state") != state or record["exp"] < int(time.time()):
        return None
    return record


async def start_oidc_login(
    kind: str,
    address: str,
    *,
    connection: org_connections.Connection | None = None,
    prompt: str = "",
    **data: str,
) -> Response:
    """Send the browser to the IdP, the org's own `connection`'s or the deployment's;
    `data` comes back to the callback. The round trip rides the browser's own cookie,
    sealed, so starting a sign-in writes nothing on the server: only a callback the IdP
    sent back does. It names the connection at its version, so the callback exchanges
    its code only at the IdP the sign-in started at. On an org host with no connection the
    round trip runs on the cell host and its answer is handed back
    (`platform_signin.start_hand_off`).
    `prompt`: the IdP's `prompt` parameter, if any; a hand-off carries `login` on."""
    from server.auth import oidc

    if not await _starts_by_address.allow(address_key(address)):
        log_refused("start", address)
        return html_page(
            "Sign in to Loom",
            "<h2>Too many sign-ins from here</h2><p>Try again in 15 minutes.</p>",
            429,
            headers={"Retry-After": "900"},
        )
    if org_host.current() and connection is None:
        from server.auth import platform_signin

        return platform_signin.start_hand_off(org_host.current(), kind, data, prompt)
    oidc_state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    via = (
        org_connections.Via.from_connection(connection)
        if connection
        else org_connections.DEPLOYMENT_IDP
    )
    record = {
        **data,
        **via.pending_fields(),
        "kind": kind,
        "nonce": nonce,
        "code_verifier": verifier,
        "state": oidc_state,
        "exp": int(time.time()) + PENDING_TTL,
        **({"prompt": prompt} if prompt else {}),
    }
    cookie = seal_pending(record)
    if len(cookie) > COOKIE_MAX:
        raise OAuthError("invalid_request", description="sign-in parameters too long")
    callback = _oidc_callback_url(connection.org if connection else "")
    url = await oidc.build_authorize_url(
        redirect_uri=callback,
        state=oidc_state,
        nonce=nonce,
        code_challenge=sha256_b64url(verifier.encode("ascii")),
        offline=refreshes(kind, data),
        provider=connection.provider() if connection else oidc.env(),
        prompt=prompt,
    )
    response = RedirectResponse(url=url, status_code=302)
    response.set_cookie(
        _state_cookie(oidc_state),
        cookie,
        max_age=PENDING_TTL,
        path="/oauth/callback",
        secure=callback.startswith("https://"),
        httponly=True,
        samesite="lax",  # sent on the IdP's top-level redirect back
    )
    return response


def refreshes(kind: str, data: dict[str, str]) -> bool:
    """Whether a sign-in of `kind` keeps an IdP refresh token: a dashboard's, an owner
    claim's, an alias proof's, a delegation approval's and a public client's `mcp` sign-in
    (its `client_id` a client ID URL) never refresh; a hand-off's round trip asks as its org
    host's sign-in does."""
    if kind == "org_host":
        return data.get("offline") == "1"
    if kind == "mcp" and client_metadata.is_url_client(data.get("client_id", "")):
        return False
    return kind not in ("dashboard", "org_claim", "alias_confirm", "delegation")


_refused_logged_at: dict[str, float] = {}


def log_refused(what: str, address: str) -> None:
    _warn_once_a_minute(what, "oauth: too many sign-in %ss from %s; refused", what, address)


def _warn_once_a_minute(kind: str, message: str, *args: object) -> None:
    """At most once a minute per kind, so a flood shows up without filling
    the log."""
    if time.monotonic() - _refused_logged_at.get(kind, -60.0) > 60:
        _refused_logged_at[kind] = time.monotonic()
        log.warning(message, *args)


# The dashboard tab's own mark for one sign-in (`?n=`), sealed with the sign-in and handed
# back with the token (`/me?n=<mark>#token=<jwt>`): the tab stores a token without asking
# only when it carries the mark it wrote, or names the account already held.
_TAB_NONCE = re.compile(r"[A-Za-z0-9_-]{16,64}")


def _tab_nonce(value: object) -> str:
    """`value` when it is a well-formed tab mark, else empty."""
    return value if isinstance(value, str) and _TAB_NONCE.fullmatch(value) else ""


@router.get("/oauth/sso")
async def dashboard_sso(request: Request) -> Response:
    """The dashboard's "Sign in with SSO" button: the org's own connection on its host,
    else the deployment's IdP. Under `oidc_jit_org_mode=personal`, `org` on a cell host
    names the org to sign in to: one with no host of its own, where the shared host's
    routing sends a sign-in (`platform_signin`)."""
    from server.auth import identity_index

    named = request.query_params.get("org", "")
    # Before the registry read and the sealed cookie, as a password sign-in measures it.
    if refusal := sent_name_refusal("org", named):
        raise OAuthError("invalid_request", 400, description=refusal)
    connection = await host_connection()
    if connection is None and settings.oauth_login_provider != "oidc":
        raise OAuthError("sso_not_configured", 404)
    tab_nonce = _tab_nonce(request.query_params.get("n", ""))
    data = {"tab_nonce": tab_nonce} if tab_nonce else {}
    if named and not org_host.current() and identity_index.personal():
        waiting = await _org_not_active_here(named, request)
        if waiting is not None:
            return waiting
        data["org"] = named
    return await start_oidc_login(
        "dashboard", client_address(request), connection=connection, **data
    )


# Reloads of the page that waits for a new org's registry row on a cell host.
_SET_UP_RELOADS = 15  # not a setting: 30 s, well past one sync and one cell-state read


async def _org_not_active_here(org: str, request: Request) -> Response | None:
    """None when this cell holds `org` active. With no registry row the page reloads, at
    most `_SET_UP_RELOADS` times, counted in its `w`: a personal org can be placed on this
    cell a moment before the replica has it. A cell's registry holds only its own orgs, so
    an org of another cell, a moved org or a typo then answers 404, as any other state
    does at once."""
    from server.core import org_registry

    state = (await org_registry.lookup(org)).state
    if state == "active":
        return None
    w = request.query_params.get("w", "")[:2]
    reloads = int(w) if w.isdecimal() else 0
    if state is None and reloads < _SET_UP_RELOADS:
        again = urlencode({**request.query_params, "w": str(reloads + 1)})
        return html_page(
            "Sign in to Loom",
            "<h2>Your org is being set up</h2><p>This page reloads in a moment.</p>",
            503,
            headers={"Retry-After": "2", "Refresh": f"2; url=/oauth/sso?{again}"},
        )
    raise OAuthError("invalid_request", 404, description="no such org here")


async def signin_denied(email: str, reason: str, *, provider: str = "oidc") -> None:
    """Audit a sign-in that reached a person and was refused: who, why and through which
    `provider` (`oidc`, `password`), never a credential."""
    await audit.emit(
        "auth.signin_denied",
        org="-",
        namespace="-",
        actor=email or "-",
        subject={"provider": provider, "reason": reason},
    )


def denied_page(reason: str) -> Response:
    return html_page(
        "Sign-in denied",
        f"<h2>Sign-in denied</h2><p>{html.escape(reason)}.</p>",
        403,
    )


def expired_sign_in() -> Response:
    return html_page(
        "Sign in to Loom",
        "<h2>This sign-in has expired</h2><p>Start it again from where you began.</p>",
        400,
    )


def sign_in_unavailable(restart: str) -> Response:
    """Loom could not finish a sign-in it may not resume: the IdP's code is
    spent, so `restart` (where it began) starts a fresh one."""
    return html_page(
        "Sign in to Loom",
        "<h2>Sign-in is unavailable right now</h2>"
        f'<p><a href="{html.escape(restart)}">Start again</a> in a minute.</p>',
        503,
    )


def restart_url(pending: dict[str, Any]) -> str:
    """Where the sign-in `pending` carries began, to begin it once more."""
    if pending["kind"] == "dashboard":
        # The dashboard's gate, which starts the sign-in again with a fresh tab nonce: the
        # click on this page is a same-origin load, the only kind it starts SSO for.
        return "/me?sign_in=sso"
    if pending["kind"] == "device":
        return "/oauth/device?" + urlencode({"user_code": pending["user_code"]})
    if pending["kind"] == "org_claim":
        return "/org/claim"  # the claim is posted again, never put in a link
    if pending["kind"] == "alias_confirm":
        from server.auth import alias_proof

        return alias_proof.PLACE  # where the person presses Confirm again
    if pending["kind"] == "delegation":  # the bot's link, opened again
        from server.auth import consent

        return f"{consent.PAGE_PATH}?" + urlencode({"state": pending["link"]})
    if pending["kind"] == "org_host":  # the org host's cookie still holds its binder
        keys = ("org", "b", "offline", *(("p",) if pending.get("p") else ()))
        return "/oauth/platform?" + urlencode({k: pending[k] for k in keys})
    return "/oauth/authorize?" + urlencode(
        {
            "response_type": "code",
            "client_id": pending["client_id"],
            "redirect_uri": pending["redirect_uri"],
            "code_challenge": pending["code_challenge"],
            "code_challenge_method": "S256",
            "state": pending["mcp_state"],
        }
    )


@router.get("/oauth/callback")
async def oidc_callback(request: Request) -> Response:
    try:
        response: Response = await _finish_oidc_login(request)
    except OAuthError as e:  # answered here, so its cookie goes too
        response = oauth_error_response(request, e)
    state = request.query_params.get("state", "")
    # Refused before the IdP exchange (it is away, or this address is over its
    # limit): the IdP code is unspent and a retry needs the round trip still.
    retryable = response.status_code in (429, 502)
    if state and not retryable:
        response.delete_cookie(_state_cookie(state), path="/oauth/callback")
    return response


class _StartAgain(Exception):
    """The IdP refused the code: a stale one, so the person starts again."""


class _Spent(Exception):
    """The IdP's code was exchanged but the sign-in could not finish."""


# States whose code is being exchanged in this process: an IdP code is spent
# once, so a second callback of the same sign-in waits for nothing.
_exchanging: set[str] = set()


async def _with_userinfo_at_sign_in(
    claims: dict[str, Any], access_token: str, provider: oidc.Provider
) -> dict[str, Any]:
    """`claims` completed from UserInfo for a sign-in. An ID token with its own
    `email_verified` reads UserInfo only for the group, so UserInfo being away costs only
    the group: the person signs in on the ID token's own claims, without the
    admin role. Away while `email_verified` is missing raises, and the sign-in
    starts again."""
    from server.auth import oidc

    try:
        return await oidc.with_userinfo(claims, access_token, provider=provider)
    except oidc.PROVIDER_AWAY as e:
        if "email_verified" not in claims:
            raise
        log.warning("oidc callback: UserInfo is away (%s); signing in without the group", e)
        return claims


async def _exchange_at_idp(
    request: Request, code: str, pending: dict[str, Any], address: str, provider: oidc.Provider
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The IdP's tokens and verified id_token claims for `code`, completed from
    its UserInfo endpoint (`_with_userinfo_at_sign_in`). A code it refuses raises
    _StartAgain and counts against `address`; a fault on its side (its outage,
    a rejected client secret) answers 502 and counts not. Its discovery or keys
    away once the code is spent, or its UserInfo away for an ID token without
    `email_verified`, raise _Spent: a reload cannot finish."""
    from server.auth import oidc

    try:
        if not await oidc.check_callback_issuer(
            request.query_params.get("iss", ""), provider=provider
        ):
            raise OAuthError("invalid_issuer")
        tokens = await oidc.exchange_code(
            code=code,
            redirect_uri=_oidc_callback_url(org_connections.Via.from_pending(pending).org),
            code_verifier=pending["code_verifier"],
            provider=provider,
        )
    except OAuthError:
        await _failed_callbacks_by_address.record(address)
        raise
    except httpx.HTTPStatusError as e:
        # Its response body stays in the log, not the browser.
        log.warning("oidc callback: the identity provider answered %s", e.response.status_code)
        if e.response.status_code == 400 and oidc.error_code(e.response) == "invalid_grant":
            await _failed_callbacks_by_address.record(address)
            raise _StartAgain from e  # a stale or made-up code
        raise OAuthError("temporarily_unavailable", 502) from e
    except httpx.TransportError as e:  # the IdP is away
        log.warning("oidc callback: identity provider exchange failed: %s", type(e).__name__)
        raise OAuthError("temporarily_unavailable", 502) from e
    except Exception as e:  # any other exchange failure refuses the login (re-raised)
        await _failed_callbacks_by_address.record(address)
        log.warning("oidc callback: identity provider exchange refused: %s", type(e).__name__)
        raise OAuthError("oidc_error") from e
    try:
        id_claims = await oidc.verify_id_token(
            tokens.get("id_token", ""), nonce=pending["nonce"], provider=provider
        )
        id_claims = await _with_userinfo_at_sign_in(
            id_claims, str(tokens["access_token"]), provider
        )
    except oidc.PROVIDER_AWAY as e:
        log.warning(
            "oidc callback: the identity provider's discovery, keys or UserInfo are away: %s", e
        )
        await oidc.revoke(str(tokens.get("refresh_token") or ""), provider=provider)
        raise _Spent from e
    except Exception as e:  # any other ID token or UserInfo failure refuses the login (re-raised)
        await _failed_callbacks_by_address.record(address)
        log.warning("oidc callback: the ID token or its UserInfo was refused: %s", type(e).__name__)
        raise OAuthError("oidc_error") from e
    return tokens, id_claims


async def _finish_oidc_login(request: Request) -> Response:
    from server.auth import oidc, platform_signin

    state = request.query_params.get("state", "")
    if not state:
        return expired_sign_in()
    pending = _pending_from(request, state)
    if pending is None:
        return expired_sign_in()
    kind = pending["kind"]
    address = address_key(client_address(request))
    if await _failed_callbacks_by_address.blocked(address):
        log_refused("callback", address)
        return html_page(
            "Sign in to Loom",
            "<h2>Too many failed sign-ins from here</h2><p>Try again in 15 minutes.</p>",
            429,
            headers={"Retry-After": "900"},
        )
    error = request.query_params.get("error", "")
    if (
        kind == "org_host"
        and pending.get("prompt") == "none"
        and error in platform_signin.NEEDS_THE_PERSON
    ):
        # The IdP needs the person after all: the same round trip again, shown to them.
        return await start_oidc_login(
            "org_host",
            client_address(request),
            org=pending["org"],
            b=pending["b"],
            offline=pending["offline"],
        )
    if error:
        # Cancelled at the IdP, or refused there. A device grant stays pending:
        # who cancelled is unknown, so it is no reason to end anyone's sign-in.
        await _failed_callbacks_by_address.record(address)
        await signin_denied("", "cancelled at the identity provider")
        return denied_page("The identity provider did not sign you in; try again")
    code = request.query_params.get("code", "")
    if not code:
        raise OAuthError("invalid_request")
    if state in _exchanging:  # the same callback twice at once: an IdP code is spent once
        return expired_sign_in()
    connection = None
    if org_connections.Via.from_pending(pending).connection_id:
        # Changed, disabled or gone since the start: its code is exchanged nowhere.
        connection = await pending_connection(pending)
        if connection is None:
            return expired_sign_in()
    provider = connection.provider() if connection else oidc.env()
    if refreshes(kind, pending):
        try:
            # The IdP's refresh token would have nowhere to be kept: its code stays unspent.
            require_sealable()
        except SealingUnavailable:
            return sign_in_unavailable(restart_url(pending))
    _exchanging.add(state)
    try:
        tokens, id_claims = await _exchange_at_idp(request, code, pending, address, provider)
    except _StartAgain:
        return expired_sign_in()
    except _Spent:
        return sign_in_unavailable(restart_url(pending))
    finally:
        _exchanging.discard(state)
    _note_vouched(pending, connection, id_claims)
    upstream = str(tokens.get("refresh_token") or "")
    # The IdP vouched for this person: only now is the round trip marked used,
    # so a callback nobody signed in for writes nothing.
    try:
        first = await store.use_once(f"callback:{state}", pending["exp"])
    except claims.Busy:  # Keeper cannot answer right now
        await oidc.revoke(upstream, provider=provider)
        return sign_in_unavailable(restart_url(pending))
    if not first:
        await oidc.revoke(upstream, provider=provider)
        return expired_sign_in()
    return await _hand_off_vouched(pending, address, id_claims, upstream, connection)


async def _hand_off_vouched(
    pending: dict[str, Any],
    address: str,
    id_claims: dict[str, Any],
    upstream: str,
    connection: org_connections.Connection | None,
) -> Response:
    """The answer to a round trip the IdP vouched for, from the flow its `kind` started: an
    org claim, an alias confirmation, a sign-in handed to its org's host, a platform
    sign-in routed elsewhere, else the sign-in to the verified email's account."""
    from server.auth import oidc, platform_signin

    kind = pending["kind"]
    email = oidc.verified_email(id_claims)
    if kind == "org_claim":
        from server.auth import org_claims

        return await org_claims.finish_oidc(pending, email, upstream)
    if kind == "alias_confirm":
        from server.auth import alias_proof

        return await alias_proof.finish_oidc(pending, email, upstream)
    if kind == "org_host":
        return await platform_signin.hand_to_org_host(pending, email, id_claims, upstream)
    if email and platform_signin.routes(pending):
        return await platform_signin.route_platform_sign_in(
            address, pending, email, id_claims, upstream
        )
    return await finish_sign_in(pending, email, id_claims, upstream, connection)


async def finish_sign_in(
    pending: dict[str, Any],
    email: str,
    verified_claims: dict[str, Any],
    upstream: str,
    connection: org_connections.Connection | None = None,
) -> Response:
    """Sign the verified `email` in to its account, or answer why not."""
    from server.auth import oidc

    if pending["kind"] == "delegation":
        from server.auth import delegation_page

        # The consent link's checks, its org's cell among them, before any account is read.
        if (refused := await delegation_page.link_refusal(pending)) is not None:
            await revoke_at(pending, upstream)  # the approval keeps no IdP token
            return refused
    resolved = await _account_for(email, pending, upstream, connection) if email else None
    if isinstance(resolved, Response):
        return resolved
    if resolved is None or isinstance(resolved, _Denied):
        provider = connection.provider() if connection else oidc.env()
        return await no_account(pending, resolved, email, verified_claims, upstream, provider)
    return await _signed_in_as(pending, resolved, upstream, email, verified_claims=verified_claims)


def _platform_org(pending: dict[str, Any]) -> str:
    """The org a sign-in through the deployment's IdP signs in to, whose accounts alone it
    reads: an org host's own, under either mode (`platform_signin.finish_hand_off`), or the
    org the shared host's routing named under `oidc_jit_org_mode=personal`; '' through an
    org's own connection and for a sign-in that names none."""
    if org_connections.Via.from_pending(pending).connection_id:
        return ""
    return str(pending.get("org", ""))


def _note_vouched(
    pending: dict[str, Any],
    connection: org_connections.Connection | None,
    id_claims: dict[str, Any],
) -> None:
    """Set the roles and the hosted domain (`hd`, which a domain join reads) from the
    verified claims (the ID token's, completed from UserInfo), whatever the sealed round
    trip carried: an account link or a chooser finishes from the stored sign-in, without
    the token. An org's own IdP confers no platform role: its sign-in carries the
    connection's roles."""
    from server.auth import oidc

    if connection is None:
        matched = oidc.in_platform_admin_group(id_claims)
        pending["matched_admin_group"] = settings.oidc_platform_admin_group if matched else ""
        hd = id_claims.get("hd")
        pending["hd"] = hd if isinstance(hd, str) else ""
    else:
        pending["matched_admin_group"] = ""
        pending["connection_roles"] = connection.roles(id_claims)


class _Denied(NamedTuple):
    """A verified email that signs in to no account: the audit reason, and the page's text
    when it is not that reason with the usual advice."""

    reason: str
    shown: str = ""


async def no_account(
    pending: dict[str, Any],
    resolved: _Denied | None,
    email: str,
    id_claims: dict[str, Any],
    upstream: str,
    provider: oidc.Provider,
) -> Response:
    """The page for a verified sign-in that reaches no account; its IdP token is revoked
    and a device sign-in it was for is denied."""
    from server.auth import device, oidc

    if resolved is None:
        resolved = _Denied("no loom account for this email" if email else "verified email required")
    await signin_denied(str(id_claims.get("email") or ""), resolved.reason)
    await oidc.revoke(upstream, provider=provider)
    if pending["kind"] == "device":
        await device.deny(pending.get("user_code", ""))
    return denied_page(resolved.shown or f"{resolved.reason}; ask your Loom operator for access")


async def pending_connection(pending: dict[str, Any]) -> org_connections.Connection | None:
    """The org connection a sign-in in flight started at, while it serves at the version
    it had then; None once it changed, was disabled or is gone."""
    via = org_connections.Via.from_pending(pending)
    connection = await org_connections.serving(via.org)
    if connection is None or (connection.connection_id, connection.version) != (
        via.connection_id,
        via.version,
    ):
        return None
    return connection


async def connection_serves(via: org_connections.Via) -> bool:
    """Whether the connection a code or grant came through still serves at its issuer;
    true for the deployment's own IdP. A read that fails raises: nothing is minted."""
    return not via.connection_id or via.names(await org_connections.serving(via.org))


async def _connection_idp(via: org_connections.Via) -> oidc.Provider | None:
    """The IdP of the connection `via` names while it serves at its issuer; None once it
    no longer does, or when it cannot be read (Loom then calls no IdP)."""
    try:
        connection = await org_connections.serving(via.org)
    except Exception as e:  # noqa: BLE001 — a best-effort revocation must not fail its caller
        log.warning("oauth: the org's sign-in connection could not be read: %s", e)
        return None
    return connection.provider() if via.names(connection) else None


async def revoke_at_idp(token: str, via: org_connections.Via) -> None:
    """Revoke an IdP refresh token at the IdP it came from (best effort): the connection
    `via` names while it still serves, or the deployment's IdP."""
    from server.auth import oidc

    if not token:
        return
    if not via.connection_id:
        await oidc.revoke(token, provider=oidc.env())
        return
    provider = await _connection_idp(via)
    if provider is not None:
        await oidc.revoke(token, provider=provider)


async def revoke_at(pending: dict[str, Any], token: str) -> None:
    """Revoke a sign-in's IdP refresh token at the IdP it came from (best effort)."""
    await revoke_at_idp(token, org_connections.Via.from_pending(pending))


async def _account_for(
    email: str,
    pending: dict[str, Any],
    upstream: str,
    connection: org_connections.Connection | None = None,
) -> Identity | Response | _Denied | None:
    """The account a verified `email` signs in to, a page to answer instead
    (link a password account, or try again later), why it signs in to none,
    or None: no account. Through an org's own `connection`, only that org's accounts; on an
    org host, or under `oidc_jit_org_mode=personal`, only those of the org the sign-in names
    (`_platform_org`). JIT writes nothing in an org a call is refused in, and the person is
    told why."""
    from server.auth.jit import finish_unfinished_account, jit_provision_for_email
    from server.auth.login import SignInUnavailable, resolve_identity_for_email

    org = connection.org if connection is not None else ""
    within = _platform_org(pending)
    try:
        # Resolve ownership read-only before borrowing a canonical owner's work alias.
        existing = await resolve_identity_for_email(email, org=org, platform_org=within)
        subject, at = (existing[0], existing[1]) if existing is not None else (email, org or within)
        if await scim.refuses_subject(subject, org=at, verified_email=email):
            return _Denied(_SIGN_IN_REFUSED)
        if existing is None and await sso_links.reaching(email, org=org, platform_org=within):
            return _Denied("this email's accounts do not resolve to one account")
        await finish_unfinished_account(email, org=org, platform_org=within)
        resolved = await resolve_identity_for_email(email, org=org, platform_org=within)
        if resolved is not None:
            return resolved
        if await sso_links.reaching(email, org=org, platform_org=within):
            # Reachable accounts that disagree (owners, orgs) fail closed.
            return _Denied("this email's accounts do not resolve to one account")
        unlinked = await sso_links.unlinked_accounts(email, org=org, platform_org=within)
        if unlinked:
            # Their password account: proving it links it, no new one is made.
            return await _offer_link(pending, email, upstream, sorted({a["org"] for a in unlinked}))
        # No account — auto-provision one if JIT is on (else stay fail-closed).
        return await jit_provision_for_email(
            email, connection=connection, platform_org=within, hd=str(pending.get("hd", ""))
        )
    except (OrgSuspendedError, OrgNotFoundError) as e:
        return _Denied(*_org_refusal(e))
    except SignInUnavailable as e:
        log.warning("oidc callback: the account could not be read: %s", e)
        await revoke_at(pending, upstream)
        return sign_in_unavailable(restart_url(pending))


_SIGN_IN_REFUSED = "this account is not allowed to sign in"


async def _signed_in_as(
    pending: dict[str, Any],
    identity: Identity,
    upstream: str,
    email: str,
    *,
    verified_claims: dict[str, Any] | None = None,
) -> Response:
    """Carry on the sign-in `pending` began, as `identity`. Every SSO sign-in
    ends here, so the resolved identity is checked before the next grant."""
    from server.auth import device

    host = org_host.current()
    if host and identity[1] != host:
        # An org host signs in to its own org only: its reads keep to it (`_platform_org`),
        # and this is the last check.
        await signin_denied(identity[0], "account of another org")
        await revoke_at(pending, upstream)
        if pending["kind"] == "device":
            await device.deny(pending["user_code"])
        return denied_page("this email's account is in another org; sign in at that org's address")
    if refused := await _refused_sign_in(
        identity[0], pending, upstream, org=identity[1], verified_email=email
    ):
        return refused
    via = org_connections.Via.from_pending(pending)
    if via.connection_id:
        # The roles the org's own IdP vouched for at the callback; never a platform role.
        identity = (identity[0], identity[1], identity[2], list(pending["connection_roles"]))
    else:
        # The group the callback matched, while it is still the one named: a link page can
        # be finished after the operator changed or cleared the setting.
        matched = pending.get("matched_admin_group")
        if matched and matched == settings.oidc_platform_admin_group:
            from server.auth.login import with_platform_admin

            identity = (identity[0], identity[1], identity[2], with_platform_admin(identity[3]))
    if verified_claims is not None:
        try:
            await sso_links.attest_domain(email, identity[1], identity[0], verified_claims)
        except Exception:  # noqa: BLE001 — spent sign-ins must revoke upstream on any failed write
            log.warning("oidc callback: reader identity evidence unavailable")
            await revoke_at(pending, upstream)
            return sign_in_unavailable(restart_url(pending))
    if pending["kind"] == "device":
        return await device.signed_in(
            pending["user_code"],
            identity,
            upstream,
            verified_email=email,
            via=via,
        )
    if pending["kind"] == "dashboard":
        return await _dashboard_signed_in(
            identity, pending, verified_email=email, upstream=upstream
        )
    if pending["kind"] == "delegation":
        from server.auth import delegation_page

        await revoke_at(pending, upstream)  # the approval keeps no IdP token
        return await delegation_page.consent_page(pending, identity, email)
    return await _connect_consent(pending, identity, upstream, verified_email=email)


async def _refused_sign_in(
    subject: str,
    pending: dict[str, Any],
    upstream: str,
    *,
    org: str = "",
    verified_email: str = "",
    provider: str = "oidc",
) -> Response | None:
    """A person refused by provisioning or by a login handle no token carries
    (`login.handle_refusal`), an org a call is refused in (`login.refuse_unadmitted_org`),
    a retryable read failure, or None to carry on. `provider`: how the person signed in,
    for the refusal's audit row (`signin_denied`)."""
    from server.auth import device
    from server.auth.login import SignInUnavailable

    try:
        why, shown = await _sign_in_refusal(subject, org, verified_email)
    except (SignInUnavailable, BackendUnavailableError):
        await revoke_at(pending, upstream)
        return sign_in_unavailable(restart_url(pending))
    if not why:
        return None
    await signin_denied(subject, why, provider=provider)
    await revoke_at(pending, upstream)
    if pending["kind"] == "device":
        await device.deny(pending["user_code"])
    return denied_page(shown)


async def _sign_in_refusal(subject: str, org: str, verified_email: str) -> tuple[str, str]:
    """Why `subject` signs in to nothing, for the audit row and for the page; ('', '')
    when they may sign in. An org is checked only when the sign-in names one."""
    from server.auth.login import handle_refusal, refuse_unadmitted_org

    if refused := handle_refusal(subject):
        return "reserved login handle", refused
    if org:
        try:
            await refuse_unadmitted_org(org)
        except (OrgSuspendedError, OrgNotFoundError) as e:
            return _org_refusal(e)
    if await scim.refuses_subject(subject, org=org, verified_email=verified_email):
        return _SIGN_IN_REFUSED, f"{_SIGN_IN_REFUSED}; ask your Loom operator for access"
    return "", ""


def _org_refusal(e: OrgSuspendedError | OrgNotFoundError) -> tuple[str, str]:
    """The audit reason and the page's text for a sign-in to an org a call is refused in,
    whether the org check or JIT refused it."""
    why = "org not active" if isinstance(e, OrgSuspendedError) else "org not registered"
    return why, e.message


def _link_cookie(ticket: str) -> str:
    """The cookie binding a link ticket to the browser that did the IdP round
    trip, one per ticket so two sign-ins in one browser keep theirs: a ticket
    seen elsewhere (a log, a shared screen) finishes nothing on its own."""
    return f"loom_link_{token_id(ticket)[:12]}"


async def _offer_link(
    pending: dict[str, Any], email: str, upstream: str, orgs: list[str]
) -> Response:
    """The link page for the password accounts of `email` in `orgs`."""
    ticket, binding = secrets.token_urlsafe(32), secrets.token_urlsafe(16)
    try:
        await store.save_pending(
            token_id(ticket),
            {
                "kind": "link",
                "email": email,
                "orgs": orgs,
                "binding": token_id(binding),
                "sign_in": pending,
                "upstream_refresh": seal(UPSTREAM_PURPOSE, upstream),
            },
        )
    except (claims.Busy, SealingUnavailable):
        await revoke_at(pending, upstream)
        return sign_in_unavailable(restart_url(pending))
    response = _link_page(ticket, email, orgs)
    response.set_cookie(
        _link_cookie(ticket),
        binding,
        max_age=PENDING_TTL,
        path="/oauth/link",
        secure=settings.oauth_issuer.startswith("https://"),
        httponly=True,
        samesite="strict",  # posted only from the link page itself
    )
    return response


def _link_page(
    ticket: str, email: str, orgs: list[str], error: str = "", status_code: int = 200
) -> Response:
    message = f'<p class="error">{html.escape(error)}</p>' if error else ""
    # The password names an account in one org: several orgs hold one, the person picks.
    if len(orgs) > 1:
        options = "".join(
            f'<option value="{html.escape(o)}">{html.escape(o)}</option>' for o in orgs
        )
        org = f'<select name="org" aria-label="Org">{options}</select>'
    else:
        org = f'<input type="hidden" name="org" value="{html.escape(orgs[0] if orgs else "")}">'
    return html_page(
        "Sign in to Loom",
        f"""<h2>Link your Loom account</h2>
<p>A Loom account with a password already uses <b>{html.escape(email)}</b>.
Enter that password once, and single sign-on opens this account from now on,
with all of its namespaces and data.</p>{message}
<form method="post" action="/oauth/link">
<input type="hidden" name="ticket" value="{ticket}">
{org}
<input name="password" type="password" placeholder="Loom password"
       autocomplete="current-password" required>
<button type="submit">Link and continue</button>
<button type="submit" name="decision" value="not_mine" class="secondary" formnovalidate>
That isn't my account</button>
</form>
<p>No longer know it? Your Loom operator can link it for you.</p>""",
        status_code,
    )


@router.post("/oauth/link")
async def link_account(request: Request) -> Response:
    """The person the IdP vouched for proves the password of the account that
    names their email; that account is then theirs under SSO."""
    from server.auth.login import LoginThrottled, resolve_user_credentials

    f = await form_body(request)
    ticket = f.get("ticket", "")
    held = await store.pending(token_id(ticket))
    binding = token_id(request.cookies.get(_link_cookie(ticket), ""))
    if (
        held is None
        or held.get("kind") != "link"
        or not secrets.compare_digest(binding, held.get("binding", ""))
    ):
        return expired_sign_in()
    upstream, lost = unseal_or_lost(UPSTREAM_PURPOSE, held["upstream_refresh"])
    if lost:  # nothing can ask the IdP about this sign-in again: it starts over
        return expired_sign_in()
    email, sign_in = held["email"], held["sign_in"]
    orgs = held.get("orgs", [])
    proven = None
    if f.get("decision") != "not_mine":
        org = f.get("org", "")
        if org not in orgs:
            return _link_page(ticket, email, orgs, "Pick the org of the account.", 400)
        try:
            proven = await resolve_user_credentials(
                email, f.get("password", ""), address=client_address(request), org=org
            )
        except LoginThrottled:
            return _link_page(
                ticket, email, orgs, "Too many failed attempts. Try again later.", 429
            )
        if proven is None:
            return _link_page(ticket, email, orgs, "That is not the account's password.", 401)
    if await store.take_pending(token_id(ticket)) is None:
        return expired_sign_in()  # the form sent twice: the other one carries on
    # Before any link or account is written: the page may have been open since before
    # a deactivation, and what it wrote would be reachable but never revoked.
    if refused := await _refused_sign_in(
        proven[0] if proven else email,
        sign_in,
        upstream,
        org=proven[1] if proven else "",
        verified_email=email,
    ):
        refused.delete_cookie(_link_cookie(ticket), path="/oauth/link")
        return refused
    try:
        if proven is None:
            response = await _declined_password_account(email, sign_in, upstream)
        else:
            response = await _link_proven(email, proven, f.get("password", ""), sign_in, upstream)
    except Exception as e:  # noqa: BLE001 — the ticket is spent: the person starts again
        log.warning("oauth: linking %s's account failed: %r", email, e)
        await revoke_at(sign_in, upstream)
        response = sign_in_unavailable(restart_url(sign_in))
    response.delete_cookie(_link_cookie(ticket), path="/oauth/link")
    return response


async def _link_proven(
    email: str, proven: Identity, password: str, sign_in: dict[str, Any], upstream: str
) -> Response:
    from server.auth.login import resolve_identity_for_email
    from server.auth.passwords import verify_password_off_loop
    from server.core.ch import own_write_reads

    subject, org, namespaces, _ = proven
    via = org_connections.Via.from_pending(sign_in)
    if via.connection_id and await pending_connection(sign_in) is None:
        # Changed since the callback: nothing is linked through it.
        await revoke_at(sign_in, upstream)
        return expired_sign_in()
    # The password proves the accounts behind its own hash, not every one the
    # identity reaches (a restricted namespace granted to it) or names the email.
    within = _platform_org(sign_in)
    accounts = [
        (a["org"], a["namespace"])
        for a in await sso_links.unlinked_accounts(email, org=via.org, platform_org=within)
        if a["org"] == org
        and a["namespace"] in namespaces
        and await verify_password_off_loop(a["password_hash"], password)
    ]
    accounts = await sso_links.link_live(email, accounts, "self", issuer=via.issuer)
    await audit.emit(
        "auth.sso_linked",
        org=org,
        namespace="-",
        actor=subject,
        subject={"email": email, "by": "self", "namespaces": [ns for _, ns in accounts]},
    )
    with own_write_reads():
        resolved = await resolve_identity_for_email(email, org=via.org, platform_org=within)
    if resolved is None:  # its accounts disagree (orgs, owners): the guard holds
        await signin_denied(email, "linked account does not resolve")
        await revoke_at(sign_in, upstream)
        return denied_page("this email names several accounts; ask your Loom operator")
    return await _signed_in_as(sign_in, resolved, upstream, email)


async def _declined_password_account(
    email: str, sign_in: dict[str, Any], upstream: str
) -> Response:
    """Someone else registered the address with a password. In the org JIT
    provisions into, no second account is made beside it: a password sign-in
    with the address would still find that account, and a revocation of the
    address would reach both (`aliases.spellings`), so the person is sent to
    the operator, who frees the address by releasing that account. One in
    another org shares nothing with the JIT org, and the person goes on to an
    account of their own. Through an org's own connection the JIT org is that org, and on
    an org host or under `oidc_jit_org_mode=personal` the org the sign-in names. A JIT org
    a call is refused in is denied as at the callback (`_account_for`)."""
    from server.auth import device
    from server.auth.jit import jit_provision_for_email
    from server.auth.login import SignInUnavailable

    connection = None
    if org_connections.Via.from_pending(sign_in).connection_id:
        connection = await pending_connection(sign_in)
        if connection is None:  # changed since the callback: nothing is made through it
            await revoke_at(sign_in, upstream)
            return expired_sign_in()
    connection_org = connection.org if connection is not None else ""
    within = _platform_org(sign_in)
    declined = await sso_links.unlinked_accounts(email, org=connection_org, platform_org=within)
    # The signal an operator looks for when an address was squatted.
    await audit.emit(
        "auth.sso_link_declined",
        org="-",
        namespace="-",
        actor=email,
        subject={"namespaces": [a["namespace"] for a in declined]},
    )
    if any(a["org"] == (connection_org or within or settings.oidc_jit_org) for a in declined):
        reason = "another account uses this email"
        shown = f"{reason}; ask your Loom operator to release it"
        identity = None
    else:
        reason = "no loom account for this email"
        shown = f"{reason}; ask your Loom operator for access"
        try:
            identity = await jit_provision_for_email(
                email, connection=connection, platform_org=within, hd=str(sign_in.get("hd", ""))
            )
        except (OrgSuspendedError, OrgNotFoundError) as e:
            reason, shown = _org_refusal(e)
            identity = None
        except SignInUnavailable as e:
            log.warning("oidc sign-in: no account made: %s", e)
            await revoke_at(sign_in, upstream)
            return sign_in_unavailable(restart_url(sign_in))
    if identity is None:
        await signin_denied(email, reason)
        await revoke_at(sign_in, upstream)
        if sign_in["kind"] == "device":
            await device.deny(sign_in["user_code"])
        return denied_page(shown)
    return await _signed_in_as(sign_in, identity, upstream, email)


async def _connect_consent(
    pending: dict[str, Any],
    identity: Identity,
    upstream_refresh: str,
    verified_email: str = "",
    *,
    provider: str = "oidc",
) -> Response:
    """Under OIDC the IdP may sign the user in without a single click, so the
    MCP client gets its code only after the user approves here, on a page that
    names the client and where the authorization goes. A public client's page, after
    either sign-in, shows what it would read as the person (`delegation_page`).
    `provider`: how the person signed in (`_refused_sign_in`)."""
    if refused := await _refused_sign_in(
        identity[0],
        pending,
        upstream_refresh,
        org=identity[1],
        verified_email=verified_email,
        provider=provider,
    ):
        return refused
    if client_metadata.is_url_client(pending["client_id"]):
        from server.auth import delegation_page

        await revoke_at(pending, upstream_refresh)  # its approval keeps no IdP token
        return await delegation_page.public_client_page(pending, identity, verified_email)
    client = await store.get_client(pending["client_id"])
    if client is None:
        raise OAuthError("invalid_client")
    ticket = secrets.token_urlsafe(32)
    try:
        await store.save_pending(
            token_id(ticket),
            {
                "kind": "connect",
                "client_id": pending["client_id"],
                "redirect_uri": pending["redirect_uri"],
                "code_challenge": pending["code_challenge"],
                "mcp_state": pending["mcp_state"],
                "identity": list(identity),
                "verified_email": scim.normalized(verified_email),
                "since": int(time.time()),  # the identity was resolved now
                "upstream_refresh": seal(UPSTREAM_PURPOSE, upstream_refresh),
                "sign_in": org_connections.Via.from_pending(pending).pending_fields(),
            },
        )
    except (claims.Busy, SealingUnavailable):
        await revoke_at(pending, upstream_refresh)
        return sign_in_unavailable(restart_url(pending))
    subject, org = identity[0], identity[1]
    sent_to = destination(pending["redirect_uri"])
    return html_page(
        "Connect Loom",
        f"""<h2>Connect <b>{html.escape(client["client_name"])}</b> to Loom?</h2>
<p>Signed in as <b>{html.escape(subject)}</b> ({html.escape(org)}).</p>
<p>Approving lets this client read and write your memories. Loom sends the
authorization to <b>{html.escape(sent_to)}</b>.</p>
<form method="post" action="/oauth/authorize/approve">
<input type="hidden" name="ticket" value="{ticket}">
<button type="submit" name="decision" value="approve">Approve</button>
<button type="submit" name="decision" value="deny" class="secondary">Deny</button>
</form>""",
    )


@connect_router.post("/oauth/authorize/approve")
async def connect_approve(request: Request) -> Response:
    from server.auth.login import SignInUnavailable

    f = await form_body(request)
    try:
        # The consent page posts to the host that served it, whose issuer the client discovered.
        return await _decide_connect(f, iss=issuer(request))
    except SignInUnavailable:
        return html_page(
            "Connect Loom",
            "<h2>Provisioning cannot be checked</h2><p>Go back and submit your choice again.</p>",
            503,
            headers={"Retry-After": "5"},
        )
    except claims.Busy:  # nothing was spent: the same choice can be sent again
        return html_page(
            "Connect Loom",
            "<h2>Loom is busy</h2><p>Go back and submit your choice again in a moment.</p>",
            503,
        )


async def _decide_connect(f: dict[str, str], *, iss: str) -> Response:
    from server.auth import delegation_page

    ticket = token_id(f.get("ticket", ""))
    expired = html_page("Connect Loom", "<h2>This approval has expired</h2>", 400)
    pending = await store.pending(ticket)
    if pending is not None and pending.get("kind") == delegation_page.PUBLIC_CLIENT:
        decision = f.get("decision", "")
        return await delegation_page.decide_public_client(ticket, pending, decision, iss=iss)
    if pending is None or pending.get("kind") != "connect":
        return expired
    subject, org, namespaces, roles = pending["identity"]
    approved = f.get("decision") == "approve"
    sign_in = pending.get("sign_in", {})
    via = org_connections.Via.from_pending(sign_in)
    upstream, lost = unseal_or_lost(UPSTREAM_PURPOSE, pending["upstream_refresh"])
    if approved and (lost or (via.connection_id and await pending_connection(sign_in) is None)):
        # The sign-in's IdP token does not open, or its connection changed since the
        # callback: nothing is minted.
        if await store.take_pending(ticket) is not None:
            await revoke_at(sign_in, upstream)
        return expired
    client = {
        "client_id": pending["client_id"],
        "redirect_uri": pending["redirect_uri"],
        "code_challenge": pending["code_challenge"],
    }
    # Minted before the ticket is spent, so a failed write leaves the approval
    # to submit again; of two submits only the one that spends the ticket answers.
    answer = None
    if approved:
        answer = await _redirect_with_code(
            client,
            (subject, org, namespaces, roles),
            upstream_refresh=upstream,
            state=pending["mcp_state"],
            since=pending["since"],
            iss=iss,
            verified_email=pending.get("verified_email", ""),
            via=via,
        )
    if await store.take_pending(ticket) is None:
        return expired  # the other submit answered
    await audit.emit(
        "auth.connect_approved" if approved else "auth.connect_denied",
        org=org,
        namespace="-",
        actor=subject,
        subject={
            "client_id": pending["client_id"],
            "redirect_uri": pending["redirect_uri"],
            **({"roles": roles} if approved else {}),  # what the approval minted
        },
    )
    if answer is not None:
        return answer
    await revoke_at(sign_in, upstream)
    return back_to_client(
        client["redirect_uri"], {"error": "access_denied"}, pending["mcp_state"], iss=iss
    )


def session_access_token(
    subject: str,
    org: str,
    namespaces: list[str],
    roles: list[str],
    *,
    family: str,
    issued_at: int,
    client_id: str,
) -> str:
    """The access token of sign-in session `family`, minted at its sign-in and at each
    refresh: the person's own, for `oauth_access_token_ttl_seconds`, naming the session
    (`sid`) so that ending the session ends it. A session of Loom's own sign-in (the
    dashboard's, `loom login`'s) is first-party: what it mints is bounded like the person,
    not by this token's lifetime (`delegation._child_ttl`), and an act only the person may
    take accepts it (`sessions.is_primary_session`). A third-party MCP client's session is
    not, and mints nothing that outlives it. The dashboard's carries its sign-in mark
    (`sign_in_client`)."""
    from server.auth.device import DEVICE_CLIENT_ID

    dashboard = client_id == sign_in_client.CLIENT_ID
    return mint_token(
        subject=subject,
        org=org,
        namespaces=namespaces,
        roles=roles,
        ttl_seconds=settings.oauth_access_token_ttl_seconds,
        is_service_account=False,
        session_id=family or None,
        first_party=dashboard or client_id == DEVICE_CLIENT_ID,
        issued_at=issued_at,
        sign_in_client=sign_in_client.DASHBOARD if dashboard else None,
        credential_kind="person",
    )


async def _dashboard_signed_in(
    identity: Identity, pending: dict[str, Any], *, verified_email: str = "", upstream: str = ""
) -> Response:
    """Deliver a short-lived token at `/me`, which never redirects to another origin."""
    from server.auth.login import roles_at_issue
    from server.auth.revocation import subjects_revoked

    subject, org, namespaces, roles = identity
    if refused := await _refused_sign_in(
        subject, pending, upstream, org=org, verified_email=verified_email
    ):
        return refused
    # The identity was resolved before any issue time: its org_admin is read again after
    # one, as the revocations are, so a removal either read misses postdates the token.
    # An org connection's roles come from its IdP's groups at the callback instead.
    from_connection = bool(org_connections.Via.from_pending(pending).connection_id)
    roles, issued_at = await roles_at_issue(subject, org, roles, from_connection=from_connection)
    try:
        revoked = await subjects_revoked([subject], issued_at=issued_at, org=org)
    except Exception as e:  # noqa: BLE001 — unchecked, nobody is signed in: the user retries
        log.warning("dashboard sign-in: revocations not read: %s", e)
        return sign_in_unavailable(restart_url(pending))
    if revoked:
        await signin_denied(subject, "revoked")
        return denied_page("this account's tokens are revoked")
    family = new_jti()
    token = session_access_token(
        subject,
        org,
        namespaces,
        roles,
        family=family,
        issued_at=issued_at,
        client_id=sign_in_client.CLIENT_ID,
    )
    await audit.emit(
        "auth.sso_signin",
        org=org,
        namespace="-",
        actor=subject,
        subject={"client": "dashboard", "family": family, "namespaces": namespaces, "roles": roles},
    )
    # Checked again on the way out, so nothing but a well-formed mark is ever put in the URL.
    tab_nonce = _tab_nonce(pending.get("tab_nonce"))
    # In the query, where a dashboard that predates the mark ignores it: the fragment stays
    # the token alone.
    query = f"?n={tab_nonce}" if tab_nonce else ""
    return RedirectResponse(url=f"/me{query}#token={token}", status_code=302)


# --------------------------------------------------------------------------
# Token endpoint
# --------------------------------------------------------------------------
def _invalid_grant(description: str = "") -> OAuthError:
    return OAuthError("invalid_grant", description=description)


def _ended_session_error() -> OAuthError:
    return _invalid_grant("this session has ended; sign in again")


def _refuse_lost_upstream(grant: Grant | Device) -> None:
    """Refuse a spent credential whose stored IdP refresh token does not open
    (`upstream_lost`): the IdP vouched for its session and nothing can ask it again,
    whatever the sign-in mode is. Called before any await, so no failure puts the grant
    back with no token where one was held."""
    if grant.get("upstream_lost"):
        raise _invalid_grant("sign in again")


class OrgSuspendedGrantError(OAuthError):
    """A grant of a suspended org mints nothing. Not invalid_grant: a refresh is refused
    before its token is spent, so the session refreshes again once the org is active, as
    long as its refresh token and the IdP's are both still live."""

    def __init__(self, org: str) -> None:
        super().__init__("access_denied", 403, description=f"org {quoted_name(org)} is suspended")


async def _refuse_unadmitted_grant(org: str) -> None:
    """Refuse a grant in an org the registry does not admit (`login.refuse_unadmitted_org`):
    `OrgSuspendedGrantError`, or invalid_grant for one missing where it is required."""
    from server.auth.login import refuse_unadmitted_org

    try:
        await refuse_unadmitted_org(org)
    except OrgSuspendedError:
        raise OrgSuspendedGrantError(org) from None
    except OrgNotFoundError:
        raise _invalid_grant(f"org {quoted_name(org)} is not registered here") from None


class Issued(NamedTuple):
    """A session's tokens, as the token endpoint answers them, and what its access token
    carries that a caller reports: the roles read at the issue and the expiry (unix
    seconds)."""

    body: dict[str, Any]
    roles: list[str]
    expires_at: int


async def issue_tokens(
    grant: Grant | Device, client_id: str, since: int, generation: int = 0
) -> dict[str, Any]:
    """`issue_session`'s token endpoint body."""
    return (await issue_session(grant, client_id, since, generation)).body


async def issue_session(
    grant: Grant | Device, client_id: str, since: int, generation: int = 0
) -> Issued:
    """An access token for the grant's session, and the next refresh token.
    Under OIDC, or through an org's own connection, a session with no IdP refresh token
    gets no Loom refresh token: nothing could tell Loom the user was deactivated, so the
    session ends with its access token. A subject revoked since `since` (when the grant was
    issued) gets nothing; that is read from ClickHouse, not this process's
    snapshot, and a failed read raises so the caller puts the credential back.
    `generation` is the refresh token's place in its session's rotations. An org the
    registry does not admit gets nothing (`_refuse_unadmitted_grant`): these grants mint with
    no call the gate checks. A subject no token carries (`login.handle_refusal`) gets
    nothing either, from a grant an older build saved for it too."""
    from server.auth.login import handle_refusal, roles_at_issue
    from server.auth.revocation import subjects_revoked

    if refused := handle_refusal(grant["subject"]):
        raise _invalid_grant(refused)
    await _refuse_unadmitted_grant(grant["org"])
    if await scim.refuses_subject(
        grant["subject"], org=grant["org"], verified_email=grant.get("verified_email", "")
    ):
        raise _invalid_grant("this person cannot sign in under the cell's provisioning policy")
    # Before the reads: a revocation after them postdates the tokens. The grant's roles were
    # read by an earlier request (an authorize, a device sign-in, the last refresh), so
    # org_admin is read again here. A failed read raises, as a failed revocation read does.
    from_connection = bool(grant.get("connection_id"))
    roles, issued_at = await roles_at_issue(
        grant["subject"],
        grant["org"],
        list(grant["roles"]),
        read_must_answer=True,
        from_connection=from_connection,
    )
    if await subjects_revoked([grant["subject"]], issued_at=since, org=grant["org"]):
        raise _invalid_grant("this account's tokens are revoked")
    access = session_access_token(
        grant["subject"],
        grant["org"],
        list(grant["namespaces"]),
        roles,
        family=grant["family"],
        issued_at=issued_at,
        client_id=client_id,
    )
    body = {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": settings.oauth_access_token_ttl_seconds,
        "scope": "loom",
    }
    done = Issued(body, roles, issued_at + settings.oauth_access_token_ttl_seconds)
    by_idp = settings.oauth_login_provider == "oidc" or from_connection
    if by_idp and not grant["upstream_refresh"]:
        return done
    refresh = secrets.token_urlsafe(32)
    await store.save_refresh(
        refresh,
        {
            "client_id": client_id,
            "redirect_uri": "",
            "code_challenge": "",
            "subject": grant["subject"],
            "org": grant["org"],
            "namespaces": list(grant["namespaces"]),
            "roles": roles,
            "exp": issued_at + _REFRESH_TTL,
            "family": grant["family"],
            "generation": generation,
            "upstream_refresh": grant["upstream_refresh"],
            "verified_email": scim.normalized(grant.get("verified_email", "")),
            "held": grant.get("held", {}),  # a rotation swaps from the token it spent
            "connection_id": grant.get("connection_id", ""),
            "connection_issuer": grant.get("connection_issuer", ""),
        },
    )
    body["refresh_token"] = refresh
    return done


async def password_session(identity: Identity, since: int, *, address: str) -> Issued:
    """The first tokens of the dashboard session a password sign-in or a self sign-up starts
    (`login.login` after the password, the login handle and the org were checked;
    `self_signup` once the account is written): a new session family for the dashboard's
    client (`sign_in_client.CLIENT_ID`), its access and refresh tokens issued as every
    session's first tokens are (`issue_first_session`: the provisioning policy, the org admin row
    and the revocations of the subject since `since`, read before the mint). The dashboard
    refreshes the access token at `/oauth/token` and ends the session at `/oauth/revoke`,
    as `loom login` does. At most `_password_sessions_by_account` and, from the client
    `address`, `_password_sessions_by_address` start an hour. Audited as
    `auth.password_signin`, and a refused person as `auth.signin_denied`. Raises OAuthError:
    429 past a limit (`Retry-After`), a refusal, or 503 `temporarily_unavailable` when the
    limits or the provisioning policy could not be read or the session could not be issued
    in time, which the person retries."""
    subject, org, namespaces, roles = identity
    await admit_password_session(identity, address=address)
    family = new_jti()
    grant: Grant = {
        "client_id": sign_in_client.CLIENT_ID,
        "redirect_uri": "",
        "code_challenge": "",
        "subject": subject,
        "org": org,
        "namespaces": namespaces,
        "roles": roles,
        "exp": since + _REFRESH_TTL,
        "family": family,
        "upstream_refresh": "",
    }
    try:
        done = await issue_first_session(grant, sign_in_client.CLIENT_ID, since, _nothing_spent)
    except OAuthError as e:
        if e.status_code != 503:  # the person refused, not Loom unable to answer
            await signin_denied(subject, e.description or e.error, provider="password")
        raise
    await audit.emit(
        "auth.password_signin",
        org=org,
        namespace="-",
        actor=subject,
        subject={
            "client": "dashboard",
            "family": family,
            "namespaces": namespaces,
            "roles": done.roles,
        },
    )
    return done


async def admit_password_session(identity: Identity, *, address: str) -> None:
    """Count a good password that starts a session (a dashboard sign-in, a sign-up, the
    authorize form's, the device page's) against its account's and its client address's
    hourly limits, or raise: 429 past either, or while this process checks as many as it
    takes at once; 503 when the counts or the provisioning policy cannot be read, so an
    unread limit admits nothing.

    Counted once the provisioning read answered, so a read that fails spends nothing. The
    sign-in's own check of the policy comes later and reads the same `authz.remembered` key,
    so while the memo keeps it (`LOOM_GRANT_CACHE_TTL_SECONDS`) no statement is added and
    that check cannot fail after the count. A person the policy refuses is counted too: a
    good password releases its sign-in attempt (`login.throttled`), so this count is what
    bounds the audit row and the device denial of their refusal."""
    from server.auth.login import SignInUnavailable

    subject, org, _namespaces, _roles = identity
    try:
        await scim.refuses_subject(subject, org=org)
    except (SignInUnavailable, BackendUnavailableError) as e:
        raise _unavailable() from e
    account, by_address = f"{org}/{subject}", address_key(address)
    gates = [(_password_sessions_by_account, account), (_password_sessions_by_address, by_address)]
    try:
        admitted = await allow_all_or_busy(gates)
    except Busy:
        raise _sessions_throttled("Too many sign-ins at once; try again in a second.", 1) from None
    except Exception as e:  # a limit that cannot be read admits no session
        log.warning("oauth: the password session limits could not be read: %r", e)
        raise _unavailable() from e
    if admitted:
        return
    if known_over(_password_sessions_by_account, account):
        _warn_once_a_minute(
            "account session",
            "oauth: too many sign-in sessions for %s in org %s; refused",
            subject,
            org,
        )
    if known_over(_password_sessions_by_address, by_address):
        log_refused("session", address)
    message = "Too many sign-ins for this account or from this address; try again later."
    raise _sessions_throttled(message, _password_sessions_by_account.window_s)


def _sessions_throttled(message: str, retry_after_s: int) -> OAuthError:
    return OAuthError(
        "temporarily_unavailable",
        429,
        description=message,
        headers={"Retry-After": str(retry_after_s)},
    )


async def _nothing_spent() -> None:
    """A password sign-in spends no credential that a failed issue would put back."""


def setting_cap(field: str) -> int:
    """A setting's upper bound (its `le=`), whatever a deployment sets it to."""
    metadata = Settings.model_fields[field].metadata
    return int(next(m.le for m in metadata if hasattr(m, "le")))


def _late_issue_s() -> int:
    """How long after a session ends one of its credentials may still be issued
    tokens: a device grant put back and redeemed just before its expiry, its
    issue in flight to the deadline (a code expires sooner)."""
    from server.auth.device import _DEVICE_TTL

    return _DEVICE_TTL + int(_REFRESH_DEADLINE_S)


def _session_row_s() -> int:
    """How long an ended session's revocation row lasts: past every token it
    minted, at the setting caps so no setting changed during a roll shortens it."""
    from server.auth.revocation import CLOCK_SKEW_S

    access_ttl = setting_cap("oauth_access_token_ttl_seconds")
    leeway = setting_cap("jwt_leeway_seconds")
    # CLOCK_SKEW_S: between the replicas that mint and verify.
    return access_ttl + leeway + CLOCK_SKEW_S + _late_issue_s()


def _outlived_its_tokens(ended_at: int) -> bool:
    """Whether a session ended at `ended_at` has outlived every token it
    minted: its key answers alone, and no revocation row is needed."""
    return time.time() >= ended_at + _session_row_s()


def _ended_key_until() -> int:
    """How long an ended session's key is kept: past every refresh-token grant of
    its family, one an issue saves after the end included, so `session_families`
    never lists an ended family whose key is gone."""
    return int(time.time()) + _REFRESH_TTL + _late_issue_s()


async def _end_key(family: str, create_until: int | None = None) -> FamilyEnd | None:
    """end_family with _ended_key_until(); None when Keeper could not end the key."""
    try:
        return await store.end_family(family, _ended_key_until(), create_until)
    except claims.Busy as e:
        log.warning("oauth: could not end session %s's key: %s", family, e)
        return None


def _row_until(end: FamilyEnd | None) -> datetime:
    """When a session's revocation row may lapse: about a day after its key
    ended, 30 days from now while the key may still refresh."""
    if end is None:
        return datetime.fromtimestamp(time.time() + _REFRESH_TTL, UTC)
    return datetime.fromtimestamp(end.at + _session_row_s(), UTC)


async def end_session(grant: Grant | Device, reason: str) -> FamilyEnd | None:
    """End the grant's session family: its key refuses its refresh tokens, and a
    revocation row stops its access tokens. Tokens minted from a `loom login` or
    dashboard sign-in session are their owner's to revoke: an automatic verdict
    that could be wrong (a lost answer looks like a replay) never reaches them.
    Those a third-party MCP client's session minted name the session in their
    `parents` (`delegation.delegate`) and end with it. The IdP refresh token
    of the refresh token the key named is revoked now, since its client may
    never present it again.

    When the revocation cannot be written, a `revocation_owed` row stands in
    for it: the revocation snapshot every process loads counts the family as
    revoked. Raises only when neither is confirmed written: a write whose
    commit answer was lost may be in force. Returns how the key ended: None
    when Keeper could not end it."""
    family = grant["family"]
    assert family, "a grant with no family (a pending device grant) names no session"
    # Any key read as absent is created ended and kept as long as an existing one.
    end = await _end_key(family)
    # Ended by another request: its row is written again only while a token may verify.
    if end is not None and not end.by_this_call and _outlived_its_tokens(end.at):
        return end
    try:
        await _write_session_revocation(grant, end, reason)
    finally:  # even when the row failed: a retry finds the key naming no current token
        await _revoke_current_upstream(end)
    return end


async def _write_session_revocation(
    grant: Grant | Device, end: FamilyEnd | None, reason: str
) -> None:
    from server.auth.revocation import revoke, revoked_here

    family = grant["family"]
    try:
        await revoke(family, expires_at=_row_until(end), reason=reason, revoked_by="oauth")
    except Exception:  # the owed row stands in for it, or the error goes on
        log.exception("oauth: revoking session %s failed; recording it as owed", family)
        try:
            await store.owe_revocation(family, reason)
        except Exception:
            # The key ended all the same: audit why now, since a retry writes
            # the row under its own reason and a replay's would be lost.
            if end is not None and end.by_this_call:
                await _audit_ended(grant, reason)
            raise
        revoked_here(family)  # other processes read the owed row at their next refresh
    await _audit_ended(grant, reason)


async def _revoke_current_upstream(end: FamilyEnd | None) -> None:
    """Revoke the IdP token of the refresh token the key named when this call
    ended it. Without the deployment's IdP, only a session of an org connection holds
    one, and only where the connection of the grant's org serves."""
    if end is None or end.current_token_id is None:
        return
    own_idp = settings.oauth_login_provider == "oidc"
    if not own_idp and org_connections.deployment_refusal():
        return
    try:
        current = await store.refresh_grant(end.current_token_id)
        if current is not None and (
            own_idp or not await org_connections.serve_refusal(current["org"])
        ):
            await _revoke_upstream(current)
    except Exception:  # the session has ended either way
        log.exception("oauth: could not revoke the identity provider token of an ended session")


async def _audit_ended(grant: Grant | Device, reason: str) -> None:
    await audit.emit(
        "auth.session_revoked",
        org=grant["org"],
        namespace="-",
        actor=grant["subject"],
        subject={"family": grant["family"], "client_id": grant["client_id"], "reason": reason},
    )


async def put_back(saving: Coroutine[Any, Any, None]) -> None:
    """Return a spent credential from a request that failed or is being
    cancelled: held to its end, within _PUT_BACK_S, even if a cancellation
    comes (shutdown drains it before ClickHouse goes), and a failure logged
    from inside it, so it neither hides the request's own outcome nor goes
    unseen. A refresh token put back into a session that ended meanwhile is
    not the client's again: the IdP token its grant holds, rotated by the
    failed refresh or not, is revoked instead."""

    async def logged() -> None:
        try:
            async with asyncio.timeout(_PUT_BACK_S):
                try:
                    await saving
                except SessionEnded as e:  # a logout ended it while the request ran
                    await _revoke_upstream(e.grant)
        except Exception as e:  # noqa: BLE001 — the request's own outcome is what goes on
            log.warning("oauth: could not put a credential back: %r", e)

    await shielded.shielded(logged(), name="oauth put-back")


def _unavailable() -> OAuthError:
    return OAuthError("temporarily_unavailable", 503, headers={"Retry-After": "5"})


_REPLAYED = (
    "this session was ended because a spent {what} was presented again: "
    "a copy of it is in other hands, or an answer was lost"
)


async def end_replayed_session(e: CodeReplayed, what: str) -> OAuthError:
    """A spent credential came back: a copy is in other hands, or a client lost
    an answer. Either way the session ends; its owner signs in again, told why,
    so a theft is not taken for an expiry. While the end is not recorded
    anywhere, the answer is "retry", not a final refusal. An absent key (a
    first issue not saved yet) is created ended, so that issue's save fails."""
    family = e.grant["family"]
    if not family:  # no session to end
        return _invalid_grant(_REPLAYED.format(what=what))
    if await _revocation_stored(family):  # a logout or an earlier replay ended it
        log.warning("oauth: a spent %s of ended session %s was presented again", what, family)
        return _ended_session_error()
    try:
        end = await end_session(e.grant, f"{what} replayed")
    except Exception:  # neither row is confirmed written: the presenter is told to retry
        log.exception("oauth: ending a replayed %s's session failed", what)
        return _unavailable()
    # A logout or a replay ended it before: no new theft.
    if end is not None and not end.by_this_call:
        log.warning("oauth: a spent %s of ended session %s was presented again", what, family)
        return _ended_session_error()
    await _revoke_upstream(e.grant)  # may be rotated already
    return _invalid_grant(_REPLAYED.format(what=what))


async def _refuse_ended_session(e: SessionEnded) -> OAuthError:
    """Refuse the current credential of a session its key says has ended."""
    if not await _record_ended_session(e, "ended session presented again"):
        return _unavailable()
    return _ended_session_error()


async def _record_ended_session(e: SessionEnded, reason: str) -> bool:
    """While the ended session's tokens may verify, write its revocation row if it
    is missing and revoke the IdP token the credential holds; past that the key
    answers alone. False when the row is not confirmed written: the presenter retries."""
    if _outlived_its_tokens(e.ended_at):
        return True
    if not await _revocation_stored(e.grant["family"]):
        try:
            await end_session(e.grant, reason)
        except Exception:  # neither row is confirmed written
            log.exception("oauth: writing ended session %s's revocation failed", e.grant["family"])
            return False
    await _revoke_upstream(e.grant)
    return True


async def _authorization_code_grant(f: dict[str, str]) -> dict[str, Any]:
    client_id = f.get("client_id", "")
    if client_metadata.is_url_client(client_id):
        return await _public_client_code_grant(f)
    code, verifier = f.get("code", ""), f.get("code_verifier", "")

    def presented_right(g: Grant) -> bool:
        return g["redirect_uri"] == f.get("redirect_uri", "") and verify_pkce_s256(
            verifier, g["code_challenge"]
        )

    try:
        grant = await store.take_code(code, client_id, presented_right)  # single-use
    except CodeReplayed as e:
        # Only the client itself (its verifier) presents it again: a leaked
        # code alone was refused above, unspent.
        raise await end_replayed_session(e, "authorization code") from None
    if grant is None:
        raise _invalid_grant()
    return await issue_first_tokens(
        grant, client_id, grant["since"], lambda: store.save_code(code, grant)
    )


async def issue_first_tokens(
    grant: Grant | Device,
    client_id: str,
    since: int,
    put_back_credential: Callable[[], Coroutine[Any, Any, None]],
) -> dict[str, Any]:
    """`issue_first_session`'s token endpoint body."""
    return (await issue_first_session(grant, client_id, since, put_back_credential)).body


async def issue_first_session(
    grant: Grant | Device,
    client_id: str,
    since: int,
    put_back_credential: Callable[[], Coroutine[Any, Any, None]],
) -> Issued:
    """The first tokens of a code's or a device grant's session, within
    _REFRESH_DEADLINE_S (the issue-in-flight term of _late_issue_s). After
    Loom's own failure or a cancellation, `put_back_credential` returns the
    spent credential, so the client's retry is no replay. A credential whose IdP
    token does not open is refused and stays spent (`_refuse_lost_upstream`)."""
    _refuse_lost_upstream(grant)
    try:
        async with asyncio.timeout(_REFRESH_DEADLINE_S):
            return await issue_session(grant, client_id, since=since)
    except OAuthError:
        raise  # a refusal stands
    except SessionEnded as e:  # a replay of the credential ended the session meanwhile
        raise await _refuse_ended_session(e) from None
    except asyncio.CancelledError:  # cancelled at shutdown: the credential is the client's again
        await put_back(put_back_credential())
        raise
    except Exception as e:  # Loom's own failure, or past the deadline
        log.warning("oauth: issuing the first tokens of session %s failed: %r", grant["family"], e)
        await put_back(put_back_credential())
        raise _unavailable() from e


async def _ask_identity_provider(
    grant: Grant, refresh_token: str, provider: oidc.Provider
) -> oidc.Refreshed:
    """Spend the session's IdP refresh token; the IdP refusing means the user
    is gone there (deactivated, signed out everywhere), so the session ends.
    Returns the IdP refresh token to keep and the ID and access tokens issued
    with it."""
    from server.auth import oidc

    if not grant["upstream_refresh"]:
        raise _invalid_grant("sign in again")  # signed in before SSO was on
    try:
        return await oidc.refresh(grant["upstream_refresh"], provider=provider)
    except oidc.UpstreamRefused:
        # Family only: the IdP also says this when its refresh token merely
        # expired, which is no reason to end the person's machine tokens.
        if grant.get("taken_over"):  # likely the token the dead process had rotated
            await end_session(grant, "identity provider refused a taken-over refresh")
            unfinished = "this sign-in's last refresh did not finish; sign in again"
            raise _invalid_grant(unfinished) from None
        await end_session(grant, "identity provider refused the user")
        raise _invalid_grant("the identity provider ended this session") from None
    except oidc.UpstreamUnavailable as e:
        # Not the user's fault: put the spent token back so the retry works.
        log.warning("oauth refresh: identity provider unavailable: %s", e)
        await put_back(store.save_refresh(refresh_token, grant))
        raise OAuthError("temporarily_unavailable", 503, headers={"Retry-After": "5"}) from e


async def _revocation_stored(family: str) -> bool:
    """Whether the session's revocation row (or its owed row) is stored; unknown
    counts as not."""
    try:
        return await store.revocation_stored(family)
    except Exception:  # unreadable: ending it again only replaces its stored reason
        log.exception("oauth: could not read whether session %s has ended", family)
        return False


async def _revoke_upstream(grant: Grant | Device) -> None:
    """Best effort: revoke the IdP refresh token a credential of an ended or
    refused session holds, until the IdP accepts; a mark written after that stops
    later paths, such as a client retrying a dead token or a second path that ends
    the session, from calling again. A token a refresh rotated as the session
    ended has its own mark and is revoked too. A session of an org's connection that no
    longer serves at its issuer calls no IdP."""
    upstream = grant["upstream_refresh"]
    if not upstream:
        return
    from server.auth import oidc

    via = org_connections.Via.from_session(grant)
    if via.connection_id:
        provider = await _connection_idp(via)
        if provider is None:
            return
    elif settings.oauth_login_provider == "oidc":
        provider = oidc.env()
    else:
        return

    # Kept for the row window: past it an ended session's credentials call no IdP.
    key, until = f"idp_revoked:{token_id(upstream)}", int(time.time()) + _session_row_s()
    try:
        if await store.used(key):
            return
    except claims.Busy:
        pass  # unknown: one more IdP call rather than a token left live
    if await oidc.revoke(upstream, provider=provider):
        try:
            await store.use_once(key, until)
        except claims.Busy:
            log.warning("oauth: could not mark the IdP token of an ended session revoked")


# A first issue's provisioning decision may take its whole budget and still leave
# _ISSUE_READS_S for the issue's own reads and writes (an org admin's row,
# subjects_revoked, the grant row, the key swap). A refresh or a first issue runs for at
# most _REFRESH_DEADLINE_S, a failed one's put-back for _PUT_BACK_S more, each with one
# undo (claims.UNDO_S): 55 s, inside the SDK's 60-second wait and _ABANDONED_S.
# not a setting: _REFRESH_DEADLINE_S is derived from it and must stay inside the SDK's wait
_ISSUE_READS_S = 5.0
_REFRESH_DEADLINE_S = scim_people.SCIM_DECISION_S + _ISSUE_READS_S
_PUT_BACK_S = 10.0

# The refresh tokens this process refused for a suspended org, by token id: (org,
# client_id), until the grant's exp. A refused client asks again at its own call rate;
# while the org stays suspended, its token is refused from the registry alone, with no
# grant read. A grant row's org, client_id and exp never change, so an entry stays true.
_suspended_refresh: TtlCache[str, tuple[str, str]] = TtlCache(
    _REFRESH_TTL, name="auth.suspended_refresh", maxsize=100_000, fresh_s=RECENT_USE_S
)


async def _refuse_held_suspension(rid: str, client_id: str) -> None:
    """Refuse a token this process refused for a suspended org while the org is still
    suspended. An entry that no longer fits (another client, the org in any other state)
    is dropped, and the full path answers."""
    from server.core import org_registry

    held = _suspended_refresh.get(rid)
    if held is None:
        return
    org, held_client = held
    try:
        state = (await org_registry.lookup(org)).state
    except BackendUnavailableError:
        raise _unavailable() from None
    if held_client == client_id and state == "suspended":
        raise OrgSuspendedGrantError(org)
    _suspended_refresh.pop(rid)


async def _admit_refresh(rid: str, g: Grant) -> None:
    """take_refresh's check before the spend: the token of an org that is not active is
    refused unspent, with no IdP call and nothing to put back, and held in
    `_suspended_refresh` when the org is suspended, the one state the held check answers.
    An org the registry lacks is refused after the spend (`_refresh_session`), so its token
    is retired and its IdP token revoked. A grant holding an IdP token is refused unspent
    while no value can be sealed: the IdP rotates that token, and neither the next grant nor
    a put-back could keep its successor. A public client's is refused unspent while
    delegation is turned off or not every replica checks delegation tokens
    (`_delegation_admitted`), and while not every replica finds its grant, as during a
    rollback (`PUBLIC_REFRESH_MIGRATION`): a logout or a replay there would end nothing."""
    from server.auth.login import refuse_unadmitted_org

    try:
        if g.get("kind") == "delegation":
            await _delegation_admitted()
            if not await instances.fleet_at_cached(PUBLIC_REFRESH_MIGRATION):
                raise OAuthError(
                    "temporarily_unavailable",
                    503,
                    description="a public client refreshes once every replica can end its session",
                    headers={"Retry-After": "30"},
                )
        await refuse_unadmitted_org(g["org"])
        if g["upstream_refresh"]:
            require_sealable()
    except OrgSuspendedError as e:
        if e.extra["state"] == "suspended":
            _suspended_refresh.put(rid, (g["org"], g["client_id"]), ttl_s=g["exp"] - time.time())
        raise OrgSuspendedGrantError(g["org"]) from None
    except OrgNotFoundError:
        pass
    except BackendUnavailableError:
        raise _unavailable() from None  # nothing spent yet


async def _refresh_token_grant(f: dict[str, str]) -> dict[str, Any]:
    # A public client identifies itself on refresh (RFC 6749 §6), and the
    # token refreshes only for the client it was issued to; a mismatch is
    # refused unconsumed.
    client_id = f.get("client_id", "")
    if not client_id:
        raise OAuthError("invalid_request", description="client_id required")
    refresh_token = f.get("refresh_token", "")
    rid = token_id(refresh_token)
    deadline = asyncio.get_running_loop().time() + _REFRESH_DEADLINE_S
    try:
        async with asyncio.timeout_at(deadline):
            await _refuse_held_suspension(rid, client_id)
            grant = await store.take_refresh(  # rotates
                refresh_token, client_id, lambda g: _admit_refresh(rid, g)
            )
    except CodeReplayed as e:
        raise await end_replayed_session(e, "refresh token") from None
    except SessionEnded as e:
        raise await _refuse_ended_session(e) from None
    except SessionRetired:  # a refused refresh asked again: nothing more is written
        raise _ended_session_error() from None
    except TimeoutError:  # the spend, if it landed, was undone (claims.swap)
        raise _unavailable() from None
    if grant is None:
        raise _invalid_grant()
    try:
        async with asyncio.timeout_at(deadline):
            return await _refresh_session(grant, refresh_token)
    except OrgSuspendedGrantError:  # suspended while this refresh ran: kept for reactivation
        await put_back(store.save_refresh(refresh_token, grant))  # with any IdP token it rotated
        raise
    except OAuthError as e:
        if e.status_code != 503:  # refused for good: no token replaces this one
            await store.retire_refresh(grant)
            await _revoke_upstream(grant)  # the IdP's, rotated before the refusal or not
        raise  # an answer: refused, or retry later with the token put back
    except SessionEnded as e:  # ended meanwhile (a logout): nothing to put back
        raise await _refuse_ended_session(e) from None
    except asyncio.CancelledError:  # cancelled at shutdown: the token is the client's again
        await put_back(store.save_refresh(refresh_token, grant))
        raise
    except Exception as e:  # Loom's failure, too slow, or the group check's provider away: retry
        log.warning("oauth: refreshing a session failed: %r", e)
        await put_back(store.save_refresh(refresh_token, grant))  # with the IdP token it rotated
        raise _unavailable() from e


async def _refresh_session(grant: Grant, refresh_token: str) -> dict[str, Any]:
    """The refresh grant's checks and new tokens, once the old token is spent. A public
    client's grant reads as a person under their consent (`_refresh_delegation`)."""
    if grant.get("kind") == "delegation":
        return await _refresh_delegation(grant)
    _refuse_lost_upstream(grant)  # first: a failure below puts the grant back
    from server.auth.login import refreshed_roles, with_platform_admin

    # exp is always saved as mint time + _REFRESH_TTL.
    issued_at = int(grant["exp"]) - _REFRESH_TTL
    # Read from storage, not this process's snapshot: a session ended a moment
    # ago on another process (or owed its revocation) mints nothing more.
    if await store.revocation_stored(grant["family"]):
        raise _invalid_grant()
    if await scim.refuses_subject(
        grant["subject"], org=grant["org"], verified_email=grant.get("verified_email", "")
    ):
        raise _invalid_grant("this person cannot sign in under the cell's provisioning policy")
    # Again before the IdP call: an org suspended since the spend rotates no IdP token, and
    # an org the registry lacks, which `admit` let through, is refused here.
    await _refuse_unadmitted_grant(grant["org"])
    from server.auth import oidc

    id_token = access_token = ""
    connection = None
    if grant.get("connection_id"):
        connection = await _session_connection(grant)
        grant["upstream_refresh"], id_token, access_token = await _ask_identity_provider(
            grant, refresh_token, connection.provider()
        )
    elif pg.enabled() and grant["org"] in await org_connections.closed_orgs():
        # Signed in another way before the org's own connection served: the org's
        # people now sign in through it.
        raise _invalid_grant("this org signs in through its identity provider; sign in again")
    elif settings.oauth_login_provider == "oidc":
        grant["upstream_refresh"], id_token, access_token = await _ask_identity_provider(
            grant, refresh_token, oidc.env()
        )
    elif grant["upstream_refresh"] or grant.get("verified_email"):
        # Signed in through SSO, which is off: nothing vouches for the user. The verified
        # email marks such a session where its grant holds no IdP token.
        raise _invalid_grant("single sign-on is off here; sign in again")
    # The grant is a sign-in snapshot; each refresh re-checks the account
    # is still active and re-derives its roles, so neither a released
    # account nor a removed host rides a rolling 30-day chain (org_admin:
    # `issue_tokens`).
    roles = await refreshed_roles(grant["subject"], grant["org"], list(grant["roles"]))
    if roles is None:
        await end_session(grant, "account no longer active")
        raise _invalid_grant()
    if connection is not None:
        roles = await _connection_roles(grant, connection, id_token, access_token)
    # Asked only when LOOM_PLATFORM_ADMINS did not keep the role, of a session that held it.
    elif "platform_admin" not in roles and "platform_admin" in grant["roles"]:
        if await _still_in_group(grant, oidc.env(), id_token, access_token):
            roles = with_platform_admin(roles)
        else:
            log.info("oauth refresh: session %s refreshes without platform_admin", grant["family"])
    return await issue_tokens(
        {**grant, "roles": roles},
        grant["client_id"],
        since=issued_at,
        generation=grant.get("generation", 0) + 1,
    )


async def _refresh_delegation(grant: Grant) -> dict[str, Any]:
    """A public client's next tokens, once its old refresh token is spent: no key and no
    prompt, the token and its client id alone. Refused when a logout or a replay ended its
    session on another replica, or its org is not admitted; `consent.refresh_public`
    checks the consent the token was issued under and mints the access token, and the next
    refresh token rotates in the same session. A store that cannot be read raises past
    here, and `_refresh_token_grant` puts the token back. Never `issue_tokens`: that
    mints the person's own token, with no bot and no bound."""
    from server.auth import consent

    since = int(time.time())  # before anything is read: see _machine_tokens
    if await store.revocation_stored(grant["family"]):
        raise _invalid_grant()
    await _refuse_unadmitted_grant(grant["org"])
    try:
        body = await consent.refresh_public(
            grant["org"],
            grant["subject"],
            client_id=grant["client_id"],
            consent_id=grant.get("consent_id", ""),
            issued_at=int(grant["exp"]) - _REFRESH_TTL,  # exp is always mint time + TTL
            since=since,
            session=grant["family"],
        )
    except machines.Refused as e:
        raise _refused(e) from None
    generation = grant.get("generation", 0) + 1
    refresh = secrets.token_urlsafe(32)
    # Swapped from the token this refresh spent (`held`), as a session's rotation is.
    await store.save_refresh(
        refresh, {**grant, "exp": since + _REFRESH_TTL, "generation": generation}
    )
    log.debug(
        "oauth: public client %s refreshed in %s (generation %d)",
        grant["client_id"],
        grant["org"],
        generation,
    )
    return {**body, "refresh_token": refresh}


async def _session_connection(grant: Grant) -> org_connections.Connection:
    """The org connection a session of one refreshes through: the org's serving connection,
    while it is the one the session signed in at, at the same issuer. Otherwise (deleted,
    disabled, another issuer, or connections no longer serve) the session ends with no IdP
    call."""
    connection = await org_connections.serving(grant["org"])
    if not org_connections.Via.from_session(grant).names(connection):
        await end_session(grant, "the org's sign-in connection changed")
        raise _invalid_grant("this org's sign-in changed; sign in again")
    return connection


async def _connection_roles(
    grant: Grant, connection: org_connections.Connection, id_token: str, access_token: str
) -> list[str]:
    """The roles a session of an org connection refreshes with: org_admin while the
    refreshed ID token still lists the admin group, else the lower of the role the session
    held and the connection's role now. Never more than the session held."""
    held = list(grant["roles"])
    if "org_admin" in held and await _still_in_group(
        grant, connection.provider(), id_token, access_token
    ):
        return ["org_admin"]
    return ["viewer"] if "viewer" in (*held, connection.jit_role) else ["writer"]


async def _still_in_group(
    grant: Grant, provider: oidc.Provider, id_token: str, access_token: str
) -> bool:
    """Whether the ID token the IdP issued with this refresh, completed from its UserInfo
    endpoint with the access token issued beside it (`oidc.with_userinfo`), still puts the
    session's person in the provider's group (`LOOM_OIDC_PLATFORM_ADMIN_GROUP`, or an org
    connection's admin group). Asked only of a session that held the group's role
    (`_refresh_session`), so it never promotes. A missing token, one that fails
    verification or one for another verified email answers no: the role ends. Discovery,
    the provider's keys or its UserInfo endpoint away raise `oidc.PROVIDER_AWAY`, and the
    refresh is retried."""
    from server.auth import oidc

    if not provider.group:
        return False
    email = scim.normalized(str(grant.get("verified_email") or ""))
    if not id_token or not email:
        return False
    try:
        id_claims = await oidc.verify_id_token_without_nonce(id_token, provider=provider)
        id_claims = await oidc.with_userinfo(id_claims, access_token, provider=provider)
    except oidc.PROVIDER_AWAY:
        raise  # the refresh is retried with its token put back
    except Exception as e:  # noqa: BLE001 — an ID token or UserInfo that fails confers no role
        log.warning(
            "oauth refresh: the refreshed ID token or its UserInfo was refused: %s",
            type(e).__name__,
        )
        return False
    same = scim.normalized(oidc.verified_email(id_claims)) == email
    return same and oidc.in_group(id_claims, provider.group)


def _refused(e: machines.Refused) -> OAuthError:
    status = {"invalid_client": 401, "temporarily_unavailable": 503}.get(e.error, 400)
    headers = {"Retry-After": str(e.retry_after_s)} if e.retry_after_s else None
    return OAuthError(e.error, status, description=e.description, headers=headers, extra=e.extra)


def _client_assertion(f: dict[str, str]) -> str:
    """The form's `private_key_jwt` client assertion; invalid_client without one."""
    assertion = f.get("client_assertion", "")
    if f.get("client_assertion_type") != machines.ASSERTION_TYPE or not assertion:
        raise OAuthError(
            "invalid_client", 401, description="send a private_key_jwt client assertion"
        )
    return assertion


async def _verified_assertion(
    assertion: str, client_id: str, audiences: list[str]
) -> machines.Machine:
    """The bot a key's client assertion proves, made for one of `audiences`, its `jti`
    spent once; invalid_client otherwise."""
    try:
        m, proof = await machines.verify_assertion(assertion, client_id, audiences)
    except machines.Refused as e:
        raise _refused(e) from None
    if not await store.use_once(
        f"assertion:{token_id(m['name'] + ':' + str(proof['jti']))}", int(proof["exp"]) + 60
    ):
        raise OAuthError(
            "invalid_client", 401, description="this client assertion was used already"
        )
    return m


async def _client_credentials_grant(
    f: dict[str, str], audiences: list[str], *, jkt: str = ""
) -> dict[str, Any]:
    """Exchange a bot's key proof for a token within its lifetime limit, bound to the DPoP
    key `jkt` when one is given. A public client, named by its client ID URL, holds no key
    to prove."""
    if client_metadata.is_url_client(f.get("client_id", "")):
        raise OAuthError(
            "invalid_client",
            401,
            description="a public client holds no key; use the authorization code flow",
        )
    assertion = _client_assertion(f)
    since = int(time.time())  # before the bot is read: see _machine_tokens
    try:
        asked = machines.asked_lifetime(f.get("expires_in"))  # before its assertion is spent
    except machines.Refused as e:
        raise _refused(e) from None
    m = await _verified_assertion(assertion, f.get("client_id", ""), audiences)
    ttl = machines.token_lifetime(m, asked)
    return await _machine_tokens(m, since, since + ttl, {"by": "key"}, jkt=jkt)


async def _delegation_admitted() -> None:
    """Refuse a delegation grant before anything is read or spent: 503 with a 30-second
    retry until every live process checks delegation tokens, and `unauthorized_client`
    while delegation is turned off. Neither is counted in `loom.auth.delegation`: no key
    is proved yet, so any caller could raise the count."""
    from server.auth import consent

    if not await instances.fleet_at_cached(consent.DELEGATION_MIGRATION):
        raise OAuthError(
            "temporarily_unavailable",
            503,
            description="delegation tokens wait until every replica can check them",
            headers={"Retry-After": "30"},
        )
    if not settings.auth_delegation_enabled:
        raise OAuthError(
            "unauthorized_client", description="delegation is turned off in this deployment"
        )


def _aud_principal(f: dict[str, str]) -> str | None:
    """The audience a delegation grant asks its token to be bound to (`aud_principal`),
    None for none. RFC 8693's `audience` names a target service, never a principal, and
    is not read."""
    return f.get("aud_principal", "").strip() or None


async def _delegation_code_grant(
    f: dict[str, str], audiences: list[str], *, jkt: str = ""
) -> dict[str, Any]:
    """A consented bot redeems the code a person's approval sent it, proving its key, for
    an access token that reads as the person and a refresh grant (`consent.redeem_code`):
    the token is bound to `jkt` when given, and to the consented audience its optional
    `aud_principal` names."""
    from server.auth import consent

    assertion = _client_assertion(f)
    since = int(time.time())  # before the bot or the consent is read: see _machine_tokens
    await _delegation_admitted()
    m = await _verified_assertion(assertion, f.get("client_id", ""), audiences)
    try:
        return await consent.redeem_code(
            m,
            code=f.get("code", ""),
            redirect_uri=f.get("redirect_uri", ""),
            code_verifier=f.get("code_verifier", ""),
            since=since,
            jkt=jkt,
            audience=_aud_principal(f),
        )
    except machines.Refused as e:
        raise _refused(e) from None
    except LoomServerError:  # any failed read, a 504 too: an OAuth client reads `error` only
        raise _unavailable() from None


async def _public_client_code_grant(f: dict[str, str]) -> dict[str, Any]:
    """A public client redeems the code a person's approval sent it, with its PKCE verifier
    and no key, for an access token that reads as the person (`consent.redeem_public_code`)
    and the first refresh token of a session of its own, which rotates at each refresh
    (`_refresh_delegation`) and names the consent, so another consent never continues it.
    The code answers the access token alone, and the client authorizes again for the next,
    until every live process runs `PUBLIC_REFRESH_MIGRATION`, and when the refresh grant,
    saved once the code is spent, cannot be saved."""
    from server.auth import consent

    since = int(time.time())  # before the bot or the consent is read: see _machine_tokens
    await _delegation_admitted()
    client_id = f.get("client_id", "")
    family = new_jti() if await instances.fleet_at_cached(PUBLIC_REFRESH_MIGRATION) else ""
    try:
        body, approved = await consent.redeem_public_code(
            client_id=client_id,
            code=f.get("code", ""),
            redirect_uri=f.get("redirect_uri", ""),
            code_verifier=f.get("code_verifier", ""),
            since=since,
            session=family,
        )
    except machines.Refused as e:
        raise _refused(e) from None
    except LoomServerError:  # any failed read, a 504 too: an OAuth client reads `error` only
        raise _unavailable() from None
    if not family:
        return body
    refresh = secrets.token_urlsafe(32)
    grant: Grant = {
        "client_id": client_id,
        "redirect_uri": "",
        "code_challenge": "",
        "subject": approved.person,
        "org": approved.org,
        "namespaces": [],
        "roles": [],
        "exp": since + _REFRESH_TTL,  # what a refresh reads its issue time back from
        "family": family,
        "generation": 0,
        "upstream_refresh": "",
        "kind": "delegation",
        "consent_id": approved.consent_id,
    }
    try:
        await store.save_refresh(refresh, grant)
    except Exception as e:  # noqa: BLE001 — the spent code's access token is still answered
        log.warning("oauth: saving a public client's first refresh token failed: %r", e)
        return body
    return {**body, "refresh_token": refresh}


async def _delegation_exchange_grant(
    f: dict[str, str], audiences: list[str], *, jkt: str = ""
) -> dict[str, Any]:
    """A consented bot exchanges, with a proof of its key as `actor_token`, its refresh
    grant (`subject_token` a refresh_token, `consent.exchange`) or a person assertion
    naming a member of a group an org admin consented for (`subject_token` a jwt,
    `consent.exchange_for_member`) for an access token that reads as the person, bound to
    `jkt` when given and to the consented audience its optional `aud_principal` names (a
    group consent binds none). The optional `consent_code_challenge`, `consent_return_url`
    and `consent_client_state` let a `delegation_required` refusal carry a consent link."""
    from server.auth import consent

    subject_type = f.get("subject_token_type")
    if (
        f.get("actor_token_type") != machines.JWT_TOKEN_TYPE
        or subject_type not in (machines.REFRESH_TOKEN_TYPE, machines.JWT_TOKEN_TYPE)
        or not f.get("subject_token")
    ):
        raise OAuthError(
            "invalid_request",
            description="send the bot's client assertion as actor_token (a jwt), and as "
            "subject_token its refresh grant (a refresh_token) or a person assertion (a jwt)",
        )
    member = subject_type == machines.JWT_TOKEN_TYPE
    since = int(time.time())  # before the bot or the consent is read: see _machine_tokens
    await _delegation_admitted()
    # Before either assertion is spent, so the bot resends both while they are fresh.
    if member and not await instances.fleet_at_cached(consent.ADMIN_CONSENT_MIGRATION):
        raise OAuthError(
            "temporarily_unavailable",
            503,
            description="group-consent tokens wait until every replica can check them",
            headers={"Retry-After": "30"},
        )
    m = await _verified_assertion(f["actor_token"], f.get("client_id", ""), audiences)
    try:
        params = consent.link_params(f, m)
    except machines.Refused as e:
        raise _refused(e) from None
    # Counted against the bot's exchange limit once its key is proved, as a workload's is.
    await _admit_exchange(m["name"], "", org=m["org"])
    try:
        audience = _aud_principal(f)
        if member:
            return await consent.exchange_for_member(
                m,
                f["subject_token"],
                audiences=audiences,
                since=since,
                params=params,
                jkt=jkt,
                audience=audience,
            )
        return await consent.exchange(
            m, f["subject_token"], since=since, params=params, jkt=jkt, audience=audience
        )
    except machines.Refused as e:
        raise _refused(e) from None
    except LoomServerError:  # any failed read, a 504 too: an OAuth client reads `error` only
        raise _unavailable() from None


async def _token_exchange_grant(f: dict[str, str], *, jkt: str = "") -> dict[str, Any]:
    """Exchange a workload token without outliving its proof or the bot's limit, bound to
    the DPoP key `jkt` when one is given."""
    token = f.get("subject_token", "")
    if f.get("subject_token_type") not in machines.SUBJECT_TOKEN_TYPES or not token:
        raise OAuthError("invalid_request", description="send the workload's OIDC token as a jwt")
    since = int(time.time())  # before the bot is read: see _machine_tokens
    agent = own = ""
    try:
        asked = machines.asked_lifetime(f.get("expires_in"))  # before anything is counted
        client_id = f.get("client_id", "")
        if client_id:
            m, proof = await machines.verify_workload(token, client_id)
        else:
            m, proof = await machines.verify_any_workload(token)
        if m["agent_claim"]:
            agent = agents.agent_of(m, proof)
        await _admit_exchange(m["name"], agent, org=m["org"])
        if agent:
            own = await agents.ensure_namespace(m, agent)
    except machines.Refused as e:
        raise _refused(e) from None
    except (GrantBusyError, BackendUnavailableError):
        # Its first exchange running elsewhere now, or its trust moved to another org or
        # changed since it was read: the retry is judged by the trust as it is then.
        raise _unavailable() from None
    # The token never outlives the proof, nor its lifetime from `since`: its
    # issue time, which revocation is judged by.
    ends = min(int(proof["exp"]), since + machines.token_lifetime(m, asked))
    how = {"by": "workload", "workload_sub": str(proof["sub"])}
    issued = await _machine_tokens(m, since, ends, how, agent, own, jkt=jkt)
    return {**issued, "issued_token_type": machines.ACCESS_TOKEN_TYPE}


# Seconds both exchange limits count over (LOOM_WORKLOAD_EXCHANGES_PER_*).
_EXCHANGE_WINDOW_S = 600  # not a setting: the window both limits are stated over


async def _admit_exchange(trust: str, agent: str, *, org: str) -> None:
    """Count a verified exchange against its trust and, if any, its agent, in a check
    slot that counts under `org`, the org of the trust; refuse it with 429 over a limit,
    503 when this process hands that org no check slot."""
    per_trust = Attempts(
        "oauth.exchange", settings.workload_exchanges_per_trust, _EXCHANGE_WINDOW_S
    )
    gates = [(per_trust, trust)]
    if agent:
        per_agent = Attempts(
            "oauth.exchange.agent", settings.workload_exchanges_per_agent, _EXCHANGE_WINDOW_S
        )
        gates.append((per_agent, f"{trust}:{agent}"))
    # Counted as `admit` counts a sign-in, never released once admitted: one
    # refused at its recount (renewals of one agent racing) is released under
    # every gate it was counted under, so it spends none of the trust's room.
    try:
        async with slot(org):
            admitted = await admit(gates) is not None
    except Busy:
        _warn_once_a_minute(
            "exchange.busy", "oauth: too busy to count an exchange for trust %s; 503", trust
        )
        raise _unavailable() from None
    if admitted:
        return
    _warn_once_a_minute(
        f"exchange:{trust}",
        "oauth: exchange for trust %s%s over its limit; refused",
        trust,
        f" (agent {agent})" if agent else "",
    )
    raise OAuthError(
        "temporarily_unavailable",
        429,
        description="too many token exchanges for this trust or agent; retry later",
        headers={"Retry-After": "60"},
    )


async def _machine_tokens(
    m: machines.Machine,
    since: int,
    ends: int,
    how: dict[str, str],
    agent: str = "",
    own: str = "",
    *,
    jkt: str = "",
) -> dict[str, Any]:
    """The token for bot `m`, or for its `agent` on the agent's `own`
    namespace, good until `ends` (epoch seconds), bound to the DPoP key `jkt` when one
    is given (`token_type: DPoP`). `since` was taken before `m`
    was read, so a disable the read missed has a later cutoff, and revokes
    this token. An agent's token names the trust as its parent: disabling the
    trust ends every agent's. It also names what the agent was granted
    (`agents.with_grants`); a revoked grant caps the claim at once
    (`authz.claim_cap`). A platform-admin bot's token carries that role and
    every namespace, and no namespace roles, which the admin gates refuse."""
    from server.auth.revocation import subjects_revoked

    trust = machines.subject(m["name"])
    subject = agents.subject(m["name"], agent) if agent else trust
    # A bot is no person an org's own SCIM token provisions.
    if await subjects_revoked([trust, subject], issued_at=since, org=""):
        raise OAuthError("invalid_client", 401, description="this bot is revoked")
    admin = bool(m.get("platform_admin", False)) and not agent  # never an agent's
    if admin:
        from server.core.ch import get_client

        if not await machines.platform_admin_tokens_ready(get_client()):
            raise OAuthError(
                "temporarily_unavailable",
                503,
                description="platform-admin tokens require every replica to finish the rollout",
            )
    ns_roles: list[tuple[str, str]] = []
    if not admin:
        ns_roles = ([(own, "writer")] if own else []) + await machines.live_roles(m)
        if agent:
            ns_roles = await agents.with_grants(m, agent, ns_roles)
        if not ns_roles:
            raise OAuthError(
                "invalid_client", 401, description="none of this bot's namespaces is active"
            )
    jti, now = new_jti(), int(time.time())
    if ends - now < 30:  # its proof runs out (verify's leeway, a slow lookup)
        raise OAuthError("invalid_grant", description="the proof has run out")
    token = mint_token(
        subject=subject,
        org=m["org"],
        namespaces=["*"] if admin else [ns for ns, _ in ns_roles],
        roles=["platform_admin"] if admin else [],
        ns_roles=None if admin else dict(ns_roles),
        ttl_seconds=ends - since,  # dated `since`, it ends when its proof does
        is_service_account=True,
        jti=jti,
        issued_at=since,
        parent_subjects=[trust] if agent else None,
        parent_iats=[since] if agent else None,
        # The bot's token flags (`BotFlags.in_token`), on an agent's token too; none on an
        # unflagged bot's.
        bot_flags=bot_flags.to_claim(bot_flags.from_row(m)),
        cnf_jkt=jkt,
        # An agent of a workload trust, or the bot itself.
        credential_kind="workload" if agent else "registered_bot",
    )
    await audit.emit(
        "auth.machine_token",
        org=m["org"],
        namespace="-",
        actor=subject,
        subject={
            "jti": jti,
            **how,
            "ttl_s": ends - since,
            **({"platform_admin": True} if admin else {}),
            **({"bound": True} if jkt else {}),
        },
    )
    token_type = "DPoP" if jkt else "Bearer"
    return {"access_token": token, "token_type": token_type, "expires_in": ends - now}


@router.post("/oauth/token")
async def token(request: Request) -> JSONResponse:
    from server.auth import device
    from server.core.ch import set_query_tag

    set_query_tag("auth.oauth_token")  # this route is not under the transports

    f = await form_body(request)
    grant_type = f.get("grant_type", "")
    iss = issuer(request)
    # What a bot's key assertion is made for, so one made for another endpoint is refused.
    audiences = [f"{iss}/oauth/token", iss]
    # A bot proving its key redeems a person's delegation code.
    bot_code = bool(f.get("client_assertion") or f.get("client_assertion_type"))
    # Only the grants a bot proves its key or workload for are bound; a person's sign-in
    # stays a bearer session. The proof is checked before any grant spends its assertion.
    binds = grant_type in ("client_credentials", machines.TOKEN_EXCHANGE) or (
        grant_type == "authorization_code" and bot_code
    )
    try:
        jkt = await dpop.token_endpoint_key(request) if binds else ""
    except dpop.ProofError as e:
        raise OAuthError(
            "invalid_dpop_proof", description=f"the DPoP proof was refused: {e}"
        ) from None
    grants: dict[str, Callable[[dict[str, str]], Coroutine[Any, Any, dict[str, Any]]]] = {
        "authorization_code": lambda f: (
            _delegation_code_grant(f, audiences, jkt=jkt)
            if bot_code
            else _authorization_code_grant(f)
        ),
        "refresh_token": _refresh_token_grant,
        device.DEVICE_GRANT: device.device_code_grant,
        "client_credentials": lambda f: _client_credentials_grant(f, audiences, jkt=jkt),
        # With an actor token, a consented bot exchanges its refresh grant.
        machines.TOKEN_EXCHANGE: lambda f: (
            _delegation_exchange_grant(f, audiences, jkt=jkt)
            if f.get("actor_token")
            else _token_exchange_grant(f, jkt=jkt)
        ),
    }
    if grant_type not in grants:
        raise OAuthError("unsupported_grant_type")
    body = await grants[grant_type](f)  # Keeper not answering is _busy_response's
    if grant_type == machines.TOKEN_EXCHANGE:  # the pinned answer (`route_contracts`)
        body = TokenExchangeAnswer.answered(body)
    return JSONResponse(body, headers={"Cache-Control": "no-store", SESSIONS_HEADER: "1"})


@router.post("/oauth/revoke")
async def revoke_token(request: Request) -> Response:
    """RFC 7009 token revocation: `loom logout`. A refresh token ends its whole
    session, an access token Loom issued ends just that token's session. The
    answer is 200 whatever the token was (§2.2), so it tells a caller nothing."""
    from server.auth.jwt import TokenError, verify_token

    f = await form_body(request)
    token_value = f.get("token", "")
    client_id = f.get("client_id", "")
    if not client_id:
        # A public client names itself (RFC 7009 §2.1); without it a refresh
        # token could not be matched, and logout would quietly do nothing.
        raise OAuthError("invalid_request", description="client_id required")
    if await _log_out_refresh_token(token_value, client_id):
        return Response(status_code=200)
    try:
        info = verify_token(token_value)
    except TokenError:
        return Response(status_code=200)  # unknown, expired or already revoked
    from server.auth.gateway import is_end_user

    if is_end_user(info):
        # Its `jti` is its issuer's choice, and the revocation list is
        # deployment-wide: an issuer would name another org's token or subject.
        # It lives minutes; its issuer stops signing for the user instead.
        return Response(status_code=200)
    await _log_out_access_token(info)
    return Response(status_code=200)


async def _log_out_refresh_token(token: str, client_id: str) -> bool:
    """A refresh token ends its whole session; False when it is not one Loom
    issued to `client_id`. A session that ended already is only confirmed, so its
    first reason stands."""
    try:
        spent = await store.take_refresh(token, client_id)
    except SessionEnded as e:  # its key ended: a logout, a replay, a refusal that ended it
        if not await _record_ended_session(e, "logout (session already ended)"):
            raise _unavailable() from None
        return True
    except SessionRetired as e:  # a refusal or an older build's logout: it may not have ended
        await _log_out_spent(e.grant, "logout (token already retired)")
        return True
    except CodeReplayed as e:  # an old copy: a later token was issued
        await _log_out_spent(e.grant, "logout (token already spent)")
        return True
    if spent is None:
        return False
    if await _revocation_stored(spent["family"]):
        # Ended with its key left current (an older build, a busy Keeper):
        # nothing replaces the token this logout took.
        try:
            await store.retire_refresh(spent)
        except Exception:  # its session has ended: an unretired key refreshes nothing
            log.exception("oauth: logout could not retire a token of ended session")
    else:
        await _end_for_logout(spent, "logout")
    # The IdP's current token: a replay or an old copy that ended the session never held it.
    await _revoke_upstream(spent)
    return True


async def _log_out_spent(grant: Grant | Device, reason: str) -> None:
    """Log out through a token already spent or retired: end its session unless
    its revocation row is stored."""
    if not grant["family"] or await _revocation_stored(grant["family"]):
        return
    end = await _end_for_logout(grant, reason)
    if end is None or not _outlived_its_tokens(end.at):  # else its key ended long ago
        await _revoke_upstream(grant)


async def _end_for_logout(grant: Grant | Device, reason: str) -> FamilyEnd | None:
    try:
        return await end_session(grant, reason)
    except Exception as e:  # neither row is confirmed written: the client is told to retry
        log.exception("oauth: logout could not end session %s", grant["family"])
        raise _unavailable() from e


async def _log_out_access_token(info: AuthInfo) -> None:
    """A session's access token ends its whole session; any other token itself,
    until it expires."""
    from server.auth.revocation import revoke

    key = info.session_id or info.token_id
    if not key:
        return
    until: datetime | None
    end: FamilyEnd | None = None
    if info.session_id:
        # A session with no key has no refresh token to stop (dashboard SSO, OIDC
        # without an IdP refresh token): the ended key made for it lasts as its row.
        end = await _end_key(info.session_id, int(time.time()) + _session_row_s())
        until = _row_until(end)
    else:
        until = datetime.fromtimestamp(info.expires_at, UTC) if info.expires_at else None
    try:
        await revoke(key, expires_at=until, reason="logout", revoked_by=info.subject)
    except Exception as e:  # not revoked: the client is told to retry, not that it worked
        log.exception("oauth: logout could not revoke %s", key)
        # The key ended all the same: audit the logout now, since the next
        # presentation writes the row under its own reason.
        if end is not None and end.by_this_call:
            await _audit_logout(info)
        raise _unavailable() from e
    finally:  # even when the row failed: a retry finds the key naming no current token
        await _revoke_current_upstream(end)
    await _audit_logout(info)


async def _audit_logout(info: AuthInfo) -> None:
    await audit.emit(
        "auth.session_revoked",
        org=info.org,
        namespace="-",
        actor=info.subject,
        subject={"family": info.session_id, "jti": info.token_id, "reason": "logout"},
    )


def _busy_response(request: Request, exc: Exception) -> JSONResponse:
    """Keeper could not answer a sign-in step: retryable, wherever it was."""
    log.warning("oauth: %s answered 503: %s", request.url.path, exc)
    return oauth_error_response(request, _unavailable())


def attach(app: Any) -> None:
    """Mount sign-in wherever there is something to sign in to, and MCP
    connect (dynamic client registration, an opt-in surface) only when enabled."""
    from server.auth import alias_proof, delegation_page, device, oidc, platform_signin

    if settings.auth_actually_required() or settings.oauth_enabled:
        oidc.validate_config()  # fail fast if provider=oidc but IdP config missing
        app.add_exception_handler(OAuthError, oauth_error_response)
        app.add_exception_handler(claims.Busy, _busy_response)
        app.include_router(router)
        app.include_router(platform_signin.router)
        app.include_router(alias_proof.router)
        app.include_router(delegation_page.router)
        app.include_router(device.router)
    if settings.oauth_enabled:
        app.include_router(connect_router)
